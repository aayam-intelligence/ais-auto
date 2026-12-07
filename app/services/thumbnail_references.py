"""Prepare four real reference screenshots from a Google Drive video for manual thumbnail design.

The source video is streamed directly from Drive into FFmpeg; it is never saved as a local
intermediate video. Only the four requested still images and review metadata are persisted.
"""
from __future__ import annotations

import base64
import json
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
                          "shocked", "shock", "scream", "screams", "funny", "hilarious",
                          "smile", "confused", "excited", " streamer", "streamer")
        action_words = ("secret", "stash", "reveal", "opens", "finds", "discovers",
                        "steal", "takes", "escape", "chase", "crash", "fight", "mission",
                        "club", "drive", "arrives", "unexpected", "turns", "leaves",
                        "surprise", "action", "important")
        reaction_score = sum(2 for word in reaction_words if word in low)
        action_score = sum(2 for word in action_words if word in low)
        candidates.append({
            "seconds": seconds, "time": _stamp(seconds), "event": event,
            "reaction_score": reaction_score, "action_score": action_score,
            "index": index,
        })
    if not candidates:
        raise RuntimeError("Story Intelligence did not return usable timestamps. Re-run Story Intelligence before preparing screenshots.")

    def choose(pool: list[dict], fallback: list[dict]) -> list[dict]:
        ordered = sorted(pool or fallback, key=lambda item: (item["reaction_score"] + item["action_score"], -item["index"]), reverse=True)
        selected = []
        for item in ordered:
            if all(abs(item["seconds"] - prev["seconds"]) >= 2.0 for prev in selected):
                selected.append(item)
            if len(selected) == 2:
                break
        if len(selected) < 2:
            for item in sorted(candidates, key=lambda x: x["seconds"]):
                if all(abs(item["seconds"] - prev["seconds"]) >= 2.0 for prev in selected):
                    selected.append(item)
                if len(selected) == 2:
                    break
        return selected

    webcam_pool = sorted(candidates, key=lambda x: (x["reaction_score"], -x["index"]), reverse=True)
    action_pool = sorted(candidates, key=lambda x: (x["action_score"], x["reaction_score"], -x["index"]), reverse=True)
    webcam = choose([x for x in webcam_pool if x["reaction_score"] > 0], webcam_pool)
    action = choose([x for x in action_pool if x["action_score"] > 0], action_pool)
    # Keep the four screenshot timestamps distinct when the story timeline allows it.
    used = [x["seconds"] for x in webcam]
    for item in action:
        if any(abs(item["seconds"] - value) < 2 for value in used):
            replacement = next((x for x in action_pool if all(abs(x["seconds"] - value) >= 2 for value in used)), None)
            if replacement:
                item = replacement
        if all(abs(item["seconds"] - value) >= 2 for value in used):
            used.append(item["seconds"])
    return [
        {"kind": "webcam", **webcam[0]},
        {"kind": "webcam", **webcam[1]},
        {"kind": "moment", **action[0]},
        {"kind": "moment", **action[1]},
    ]


def _extract_four_frames(asset, moments: list[dict], output_dir: Path) -> list[Path]:
    credentials = get_credentials()
    if not credentials:
        raise RuntimeError("Google Drive connection expired. Reconnect Google Drive in Settings.")
    session = AuthorizedSession(credentials)
    url = f"https://www.googleapis.com/drive/v3/files/{asset.drive_file_id}"
    response = session.get(url, params={"alt": "media"}, stream=True, timeout=(30, 1800))
    if response.status_code >= 400:
        detail = response.text[:700]
        response.close()
        raise RuntimeError(f"Google Drive video stream failed ({response.status_code}): {detail}")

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
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
               "-filter_complex", filter_graph, *maps]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    stream_error = None
    try:
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            if chunk:
                process.stdin.write(chunk)
        process.stdin.close()
        stderr = process.stderr.read().decode("utf-8", "replace")[-3000:]
        code = process.wait(timeout=1800)
        if code != 0:
            raise RuntimeError(f"Video frame extraction failed: {stderr or 'FFmpeg exited with an error'}")
    except Exception as exc:
        stream_error = exc
        if process.poll() is None:
            process.kill()
        process.wait()
    finally:
        response.close()
        if process.stdin and not process.stdin.closed:
            process.stdin.close()
        if process.stderr:
            process.stderr.close()
    if stream_error:
        raise stream_error
    missing = [str(path.name) for path in paths if not path.exists() or path.stat().st_size < 1000]
    if missing:
        raise RuntimeError("Could not extract all four video screenshots. Missing frames: " + ", ".join(missing))
    return paths


def _detect_webcam_boxes(paths: list[Path]) -> list[dict | None]:
    """Ask the configured text/vision model for webcam inset bounds; safely fall back to full frames."""
    api_key = settings.gemini_api_key.strip()
    if not api_key:
        return [None, None]
    parts = [{
        "text": (
            "Inspect these two actual video screenshots. For each image, locate the streamer webcam/"
            "facecam inset, if one is clearly visible. Return ONLY JSON: "
            '{"frames":[{"index":0,"bbox":[x,y,width,height],"confidence":0.0},'
            '{"index":1,"bbox":[x,y,width,height],"confidence":0.0}]}. '
            "Coordinates are normalized 0-1000 from top-left. If no distinct webcam inset exists, "
            "set bbox to null. Do not mistake an in-game face or portrait for the webcam."
        )
    }]
    for index, path in enumerate(paths[:2]):
        parts.append({"text": f"Screenshot index {index}."})
        parts.append({"inlineData": {"mimeType": "image/jpeg", "data": base64.b64encode(path.read_bytes()).decode("ascii")}})
    model = settings.gemini_model.strip() or "gemini-flash-latest"
    try:
        response = requests.post(
            f"{GEMINI_API_BASE}/models/{model}:generateContent",
            params={"key": api_key},
            headers={"Content-Type": "application/json"},
            json={"contents": [{"role": "user", "parts": parts}],
                  "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json", "maxOutputTokens": 1024}},
            timeout=(20, 120),
        )
        response.raise_for_status()
        body = response.json()
        text = next((p.get("text", "") for p in body.get("candidates", [{}])[0].get("content", {}).get("parts", []) if p.get("text")), "")
        data = json.loads(text)
        result = []
        for row in (data.get("frames") or [])[:2]:
            bbox = row.get("bbox")
            confidence = float(row.get("confidence") or 0)
            if not isinstance(bbox, list) or len(bbox) != 4 or confidence < 0.55:
                result.append(None)
                continue
            x, y, w, h = [max(0, min(1000, int(v))) for v in bbox]
            if w < 80 or h < 80 or w * h > 700000:
                result.append(None)
            else:
                result.append({"bbox": [x, y, w, h], "confidence": confidence})
        return (result + [None, None])[:2]
    except Exception:
        return [None, None]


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
            margin_x = int((right - left) * 0.08)
            margin_y = int((bottom - top) * 0.08)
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
