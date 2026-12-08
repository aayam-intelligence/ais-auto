"""Prepare four real reference screenshots from a Google Drive video for manual thumbnail design.

The source video is streamed directly from Drive into FFmpeg; it is never saved as a local
intermediate video. Only the four requested still images and review metadata are persisted.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import imageio_ffmpeg
import requests
from PIL import Image
from google.auth.transport.requests import AuthorizedSession

from app.config import settings
from app.services.google_drive import get_credentials

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
logger = logging.getLogger(__name__)


def _seconds(value: Any) -> float | None:
    text = str(value or "").strip()
    match = re.search(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:\.(\d+))?", text)
    if not match:
        return None
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2))
    seconds = int(match.group(3))
    fraction = float("0." + (match.group(4) or "0"))
    return hours * 3600 + minutes * 60 + seconds + fraction


def _stamp(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


def _select_moments(analysis: dict) -> list[dict]:
    beats = analysis.get("story_beats") or []
    candidates = []
    for index, beat in enumerate(beats):
        if not isinstance(beat, dict):
            continue
        seconds = _seconds(beat.get("time"))
        event = str(beat.get("event") or "").strip()
        if seconds is None or not event:
            continue
        low = event.lower()
        reaction_words = ("laugh", "laughed", "joke", "react", "reaction", "surprise",
                          "shocked", "shock", "scream", "funny", "hilarious", "smile",
                          "confused", "excited", "streamer")
        action_words = ("secret", "stash", "reveal", "opens", "finds", "discovers",
                        "steal", "takes", "escape", "chase", "crash", "fight", "mission",
                        "club", "drive", "arrives", "unexpected", "turns", "leaves",
                        "surprise", "action", "important")
        candidates.append({
            "seconds": seconds, "time": _stamp(seconds), "event": event,
            "reaction_score": sum(2 for word in reaction_words if word in low),
            "action_score": sum(2 for word in action_words if word in low),
            "index": index,
        })
    if len(candidates) < 2:
        raise RuntimeError("Story Intelligence needs at least two timestamped story beats to prepare reference screenshots.")

    def pick(pool: list[dict], excluded: list[float], count: int) -> list[dict]:
        chosen = []
        for item in pool:
            if all(abs(item["seconds"] - value) >= 1.5 for value in excluded + [x["seconds"] for x in chosen]):
                chosen.append(item)
            if len(chosen) == count:
                break
        return chosen

    ordered_reactions = sorted(candidates, key=lambda x: (x["reaction_score"], -x["index"]), reverse=True)
    webcam = pick([x for x in ordered_reactions if x["reaction_score"] > 0] or ordered_reactions, [], 2)
    if len(webcam) < 2:
        webcam = pick(sorted(candidates, key=lambda x: x["seconds"]), [], 2)

    ordered_actions = sorted(candidates, key=lambda x: (x["action_score"], x["reaction_score"], -x["index"]), reverse=True)
    moments = pick([x for x in ordered_actions if x["action_score"] > 0] or ordered_actions,
                   [x["seconds"] for x in webcam], 2)
    if len(moments) < 2:
        moments = pick(sorted(candidates, key=lambda x: (x["action_score"], x["seconds"]), reverse=True),
                       [x["seconds"] for x in webcam], 2)
    if len(moments) < 2:
        remaining = pick(sorted(candidates, key=lambda x: x["seconds"]),
                         [x["seconds"] for x in webcam] + [x["seconds"] for x in moments], 2 - len(moments))
        moments.extend(remaining)
    if len(webcam) < 2 or len(moments) < 2:
        raise RuntimeError("The story timeline does not contain four distinct screenshot moments. Add more Story Beats or re-run Story Intelligence.")
    return [
        {"kind": "webcam", **webcam[0]},
        {"kind": "webcam", **webcam[1]},
        {"kind": "moment", **moments[0]},
        {"kind": "moment", **moments[1]},
    ]

def _extract_four_frames(asset, moments: list[dict], output_dir: Path) -> list[Path]:
    """Let FFmpeg read the authenticated, seekable Drive URL directly.

    This avoids writing a source-video copy locally and avoids piping MP4 bytes into
    a non-seekable stdin stream (which fails for MP4 files whose moov atom is at EOF).
    """
    credentials = get_credentials()
    if not credentials:
        raise RuntimeError("Google Drive connection expired. Reconnect Google Drive in Settings.")
    if not credentials.valid or not credentials.token:
        from google.auth.transport.requests import Request
        credentials.refresh(Request())
    if not credentials.token:
        raise RuntimeError("Google Drive could not provide a valid access token. Reconnect Drive in Settings.")

    paths = [output_dir / f"reference-{index + 1}.jpg" for index in range(4)]
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    branches = []
    maps = []
    for index, moment in enumerate(moments):
        branches.append(
            f"[v{index}]trim=start={moment['seconds']:.3f},setpts=PTS-STARTPTS,"
            f"scale='min(1280,iw)':-2[vout{index}]"
        )
        maps.extend(["-map", f"[vout{index}]", "-frames:v", "1", "-q:v", "3", "-y", str(paths[index])])
    filter_graph = "[0:v]split=4" + "".join(f"[v{i}]" for i in range(4)) + ";" + ";".join(branches)
    video_url = f"https://www.googleapis.com/drive/v3/files/{asset.drive_file_id}?alt=media"
    auth_header = f"Authorization: Bearer {credentials.token}\r\n"
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-rw_timeout", "180000000",
        "-headers", auth_header,
        "-i", video_url,
        "-filter_complex", filter_graph,
        *maps,
    ]
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=1800,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("FFmpeg timed out while reading the Google Drive video stream. Retry the screenshot preparation.") from exc
    if result.returncode != 0:
        # Never include the command or authorization header in logs/errors.
        detail = (result.stderr or b"").decode("utf-8", "replace")[-2500:]
        raise RuntimeError(f"FFmpeg could not read/extract frames from the authenticated Google Drive stream (exit {result.returncode}): {detail or 'No FFmpeg diagnostic was returned.'}")
    missing = [str(path.name) for path in paths if not path.exists() or path.stat().st_size < 1000]
    if missing:
        raise RuntimeError("Could not extract all four video screenshots. Missing frames: " + ", ".join(missing))
    return paths


def _fallback_streamer_inset(path: Path) -> dict | None:
    """Detect the known lower-left purple-framed streamer facecam without a model call."""
    try:
        with Image.open(path) as source:
            image = source.convert("RGB")
            width, height = image.size
            x0, x1 = 0, int(width * 0.30)
            y0, y1 = int(height * 0.30), int(height * 0.75)
            roi = image.crop((x0, y0, x1, y1))
            pixels = roi.load()
            step = max(1, min(roi.size) // 240)
            purple = 0
            for y in range(0, roi.size[1], step):
                for x in range(0, roi.size[0], step):
                    r, g, b = pixels[x, y]
                    if r > 70 and b > 90 and b > g * 1.35 and r > g * 1.25 and abs(r - b) < 130:
                        purple += 1
            sample_area = max(1, (roi.size[0] // step) * (roi.size[1] // step))
            if purple / sample_area < 0.008:
                return None
            return {"bbox": [0, 385, 245, 265], "confidence": 0.42, "method": "purple-facecam fallback"}
    except Exception as exc:
        logger.debug("Local facecam fallback skipped: %s", str(exc)[:180])
        return None


def _detect_webcam_boxes(paths: list[Path]) -> list[dict | None]:
    """Find the small streamer facecam overlay in each extracted gaming frame."""
    api_key = settings.gemini_api_key.strip()
    if not api_key:
        logger.warning("Thumbnail facecam detection skipped: Gemini API key is not configured.")
        return [None, None]
    parts = [{
        "text": (
            "You are locating a STREAMER WEBCAM / FACECAM OVERLAY inside two gaming-video screenshots. "
            "This is usually a SMALL rectangular picture-in-picture box over the gameplay, often near "
            "the lower-left or lower-right corner. It may show the streamer's real face and shoulders. "
            "Do NOT return the whole gameplay frame. Do NOT return an in-game character, HUD, minimap, "
            "subtitle, or logo. For EACH supplied screenshot, find the tight rectangle around the entire "
            "webcam inset including the person, if visibly present. Coordinates are normalized integers "
            "0..1000 in [left, top, width, height], relative to the ORIGINAL screenshot, origin top-left. "
            "Return ONLY valid JSON with exactly this shape: "
            '{"frames":[{"index":0,"bbox":[100,700,180,180],"confidence":0.8},'
            '{"index":1,"bbox":null,"confidence":0.0}]}. '
            "If a webcam box is genuinely not visible, use bbox null. A small overlay still counts; inspect "
            "all corners carefully. Confidence should reflect whether the box is the actual streamer facecam."
        )
    }]
    for index, path in enumerate(paths[:2]):
        parts.append({"text": f"Frame {index}: identify the webcam inset rectangle, not the full game image."})
        parts.append({"inlineData": {"mimeType": "image/jpeg", "data": base64.b64encode(path.read_bytes()).decode("ascii")}})
    model = settings.gemini_model.strip() or "gemini-flash-latest"
    try:
        response = requests.post(
            f"{GEMINI_API_BASE}/models/{model}:generateContent",
            params={"key": api_key},
            headers={"Content-Type": "application/json"},
            json={"contents": [{"role": "user", "parts": parts}],
                  "generationConfig": {"temperature": 0.0, "responseMimeType": "application/json", "maxOutputTokens": 1024}},
            timeout=(20, 120),
        )
        response.raise_for_status()
        body = response.json()
        text = next((p.get("text", "") for p in body.get("candidates", [{}])[0].get("content", {}).get("parts", []) if p.get("text")), "")
        data = json.loads(text)
        rows = data.get("frames") or []
        result = []
        for index in range(2):
            row = next((r for r in rows if int(r.get("index", -1)) == index), rows[index] if index < len(rows) else {})
            bbox = row.get("bbox") if isinstance(row, dict) else None
            confidence = float(row.get("confidence") or 0) if isinstance(row, dict) else 0.0
            if not isinstance(bbox, list) or len(bbox) != 4 or confidence < 0.35:
                result.append(_fallback_streamer_inset(paths[index]))
                continue
            x, y, w, h = [max(0, min(1000, int(float(v)))) for v in bbox]
            if w < 35 or h < 35 or x + w > 1000 or y + h > 1000 or w * h > 650000:
                result.append(None)
            else:
                result.append({"bbox": [x, y, w, h], "confidence": confidence})
        logger.info("Thumbnail facecam detections: %s", ["found" if item else "not confidently visible" for item in result])
        return result
    except Exception as exc:
        logger.warning("Thumbnail facecam model unavailable; trying local purple-overlay detection: %s", str(exc)[:300])
        return [_fallback_streamer_inset(path) for path in paths[:2]]


def _crop_webcam(path: Path, detection: dict | None) -> bool:
    if not detection:
        return False
    try:
        with Image.open(path) as source:
            image = source.convert("RGB")
            width, height = image.size
            x, y, w, h = detection["bbox"]
            left = int(width * x / 1000)
            top = int(height * y / 1000)
            right = int(width * (x + w) / 1000)
            bottom = int(height * (y + h) / 1000)
            margin_x = int((right - left) * 0.06)
            margin_y = int((bottom - top) * 0.06)
            left, top = max(0, left - margin_x), max(0, top - margin_y)
            right, bottom = min(width, right + margin_x), min(height, bottom + margin_y)
            if right - left < 80 or bottom - top < 80:
                return False
            image.crop((left, top, right, bottom)).save(path, format="JPEG", quality=92, optimize=True)
            return True
    except Exception:
        return False


def prepare_thumbnail_references(analysis: dict, asset, review_id: str, output_dir: str) -> list[dict]:
    moments = _select_moments(analysis)
    folder = Path(output_dir)
    folder.mkdir(parents=True, exist_ok=True)
    paths = _extract_four_frames(asset, moments, folder)
    webcam_boxes = _detect_webcam_boxes(paths[:2])
    webcam_cropped = [_crop_webcam(paths[index], webcam_boxes[index]) for index in range(2)]

    concept = analysis.get("thumbnail_concept") or {}
    if not isinstance(concept, dict):
        concept = {"main_scene": str(concept)}
    title = str(analysis.get("recommended_title") or asset.filename)
    summary = str(analysis.get("video_summary") or "")
    overlay = str(concept.get("overlay_text") or "").strip()
    palette = str(concept.get("color_direction") or concept.get("color_palette") or "")
    composition = str(concept.get("composition") or "")
    emotion = str(concept.get("emotion") or "")
    avoid = str(concept.get("avoid") or "")
    outputs = []
    for index, moment in enumerate(moments):
        is_webcam = moment["kind"] == "webcam"
        label = f"Streamer Webcam {index + 1}" if is_webcam else f"Best Video Moment {index - 1}"
        if is_webcam:
            description = (
                f"Actual source-video frame at {moment['time']}. "
                + ("The visible streamer webcam inset has been cropped for a closer reaction reference." if webcam_cropped[index]
                   else "The actual full video frame is preserved because a distinct webcam inset could not be confidently isolated.")
                + f" Scene context: {moment['event']}"
            )
            prompt = (
                f"Create a professional 16:9 gaming YouTube thumbnail using this exact streamer webcam "
                f"image as the facial-expression reference. Preserve the real expression and identity as "
                f"shown; do not invent or replace the person. Make the facecam the clear foreground focal "
                f"point with tasteful cinematic rim lighting, crisp separation and a readable background "
                f"based on the actual gameplay moment: {moment['event']}. Video title: {title}. "
                f"Suggested short overlay: {overlay or 'choose a truthful 2-4 word hook'}. "
                f"Palette: {palette}. Do not add unrelated characters, false events, logos or watermarks."
            )
        else:
            description = (
                f"Actual gameplay/source-video frame at {moment['time']}. "
                f"Best-moment candidate selected from Story Intelligence: {moment['event']}. "
                f"Use this as the factual scene reference for the final thumbnail."
            )
            prompt = (
                f"Create a premium 16:9 gaming YouTube thumbnail based on this exact gameplay screenshot. "
                f"Preserve the actual game scene, character, environment and event; enhance only the "
                f"composition, contrast, depth and cinematic lighting. Video title: {title}. "
                f"Whole-video context: {summary[:900]}. Moment: {moment['event']}. "
                f"Composition direction: {composition}. Emotion: {emotion}. "
                f"Suggested overlay: {overlay or 'choose a truthful 2-4 word hook'}. "
                f"Palette: {palette}. Avoid: {avoid}. Do not invent a different event or add watermarks."
            )
        outputs.append({
            "index": index,
            "kind": moment["kind"],
            "label": label,
            "time": moment["time"],
            "event": moment["event"],
            "image_name": paths[index].name,
            "description": description,
            "design_prompt": prompt,
            "webcam_cropped": webcam_cropped[index] if is_webcam else False,
        })
    return outputs
