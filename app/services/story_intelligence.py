"""Direct Google Drive -> Gemini video analysis; no local video files are written."""
from __future__ import annotations

import json
import re
import time
from typing import Any

import requests
from google.auth.transport.requests import AuthorizedSession

from app.config import settings
from app.services.google_drive import get_credentials


GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
UPLOAD_BASE = "https://generativelanguage.googleapis.com/upload/v1beta"


def _json_from_model(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    cleaned = re.sub(r"^\x60{3}(?:json)?\s*|\s*\x60{3}$", "", cleaned, flags=re.I)
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Gemini returned a non-object analysis")
    return data


def analyze_drive_video(asset) -> dict[str, Any]:
    """Stream the Drive video to Gemini Files API, analyze it, then delete the Gemini file."""
    api_key = settings.gemini_api_key.strip()
    if not api_key:
        raise RuntimeError("Gemini API key is not configured. Add GEMINI_API_KEY in Railway Variables.")
    credentials = get_credentials()
    if not credentials:
        raise RuntimeError("Google Drive connection expired. Reconnect Google Drive in Settings.")

    drive_session = AuthorizedSession(credentials)
    drive_url = f"https://www.googleapis.com/drive/v3/files/{asset.drive_file_id}"
    drive_response = drive_session.get(
        drive_url, params={"alt": "media"}, stream=True, timeout=(30, 1800)
    )
    if drive_response.status_code >= 400:
        detail = drive_response.text[:500]
        drive_response.close()
        raise RuntimeError(f"Google Drive video stream failed ({drive_response.status_code}): {detail}")

    file_size = int(asset.file_size or drive_response.headers.get("Content-Length") or 0)
    mime_type = asset.mime_type if asset.mime_type and asset.mime_type.startswith("video/") else "video/mp4"
    gemini_file_name = None
    try:
        start = requests.post(
            f"{UPLOAD_BASE}/files",
            params={"key": api_key},
            headers={
                "X-Goog-Upload-Protocol": "resumable",
                "X-Goog-Upload-Command": "start",
                "X-Goog-Upload-Header-Content-Length": str(file_size),
                "X-Goog-Upload-Header-Content-Type": mime_type,
                "Content-Type": "application/json",
            },
            json={"file": {"displayName": asset.filename}},
            timeout=(30, 60),
        )
        start.raise_for_status()
        upload_url = start.headers.get("X-Goog-Upload-URL") or start.headers.get("x-goog-upload-url")
        if not upload_url:
            raise RuntimeError("Gemini did not return a resumable upload URL")

        # Send bounded, independently acknowledged chunks. A single multi-GB
        # streaming POST is more vulnerable to long-lived TLS EOFs on hosted networks.
        upload_session = requests.Session()
        chunk_size = 8 * 1024 * 1024
        offset = 0
        chunks = (part for part in drive_response.iter_content(chunk_size=chunk_size) if part)
        current = next(chunks, None)

        while current is not None:
            following = next(chunks, None)
            is_last = following is None
            pending = current
            retries = 0
            while pending:
                command = "upload, finalize" if is_last else "upload"
                try:
                    part = upload_session.post(
                        upload_url,
                        headers={
                            "X-Goog-Upload-Offset": str(offset),
                            "X-Goog-Upload-Command": command,
                            "Content-Length": str(len(pending)),
                        },
                        data=pending,
                        timeout=(30, 300),
                    )
                    if 400 <= part.status_code < 500 and part.status_code != 429:
                        raise RuntimeError(
                            f"Gemini rejected upload chunk at byte {offset} "
                            f"({part.status_code}): {part.text[:1000]}"
                        )
                    part.raise_for_status()
                    if is_last:
                        finalized = part
                    offset += len(pending)
                    pending = b""
                    retries = 0
                except RuntimeError:
                    raise
                except requests.RequestException as upload_error:
                    retries += 1
                    if retries > 4:
                        raise RuntimeError(
                            f"Gemini resumable upload failed after {retries - 1} retries "
                            f"at byte {offset}: {upload_error}"
                        ) from upload_error
                    time.sleep(min(2 ** retries, 12))
                    try:
                        status = upload_session.post(
                            upload_url,
                            headers={"X-Goog-Upload-Command": "query", "Content-Length": "0"},
                            data=b"",
                            timeout=(30, 120),
                        )
                        status.raise_for_status()
                        received = int(status.headers.get("X-Goog-Upload-Size-Received", offset))
                    except requests.RequestException:
                        continue
                    if received < offset or received > offset + len(pending):
                        raise RuntimeError(
                            f"Gemini upload offset mismatch: expected {offset}, server reports {received}"
                        ) from upload_error
                    accepted = received - offset
                    offset = received
                    if accepted:
                        pending = pending[accepted:]
                    if not pending and is_last:
                        # The last chunk may have been accepted even if its final
                        # acknowledgement was lost. Ask the session to finalize.
                        finalized = upload_session.post(
                            upload_url,
                            headers={
                                "X-Goog-Upload-Offset": str(offset),
                                "X-Goog-Upload-Command": "finalize",
                                "Content-Length": "0",
                            },
                            data=b"",
                            timeout=(30, 180),
                        )
                        finalized.raise_for_status()
            current = following

        if current is None and offset == 0:
            raise RuntimeError("Google Drive returned an empty video file; nothing can be analyzed.")
        if "finalized" not in locals():
            raise RuntimeError("Gemini did not finalize the video upload.")
        file_info = finalized.json().get("file", finalized.json())
        gemini_file_name = file_info.get("name")
        file_uri = file_info.get("uri")
        if not gemini_file_name or not file_uri:
            raise RuntimeError("Gemini file upload completed without a usable file URI")
    finally:
        drive_response.close()

    try:
        deadline = time.time() + 240
        while time.time() < deadline:
            check = requests.get(
                f"{GEMINI_API_BASE}/{gemini_file_name}",
                params={"key": api_key},
                timeout=(20, 40),
            )
            check.raise_for_status()
            state = check.json().get("state", "ACTIVE")
            if state == "ACTIVE":
                break
            if state == "FAILED":
                raise RuntimeError("Gemini could not process this video file")
            time.sleep(3)
        else:
            raise TimeoutError("Gemini video preparation timed out")

        prompt = f"""
You are AIS Story Intelligence, the factual video-story analyst for a creator workflow.
Analyze the ENTIRE video from beginning to end, in chronological order. Do not infer the whole
video from its opening frames. Understand spoken commentary, dialogue, on-screen action, game
events and story progression where present.

SOURCE FILE: {asset.filename}

Create creator-ready metadata that is compelling but strictly relevant to what is actually
visible or audible in this video. Never invent people, events, game names, outcomes, claims,
or details not supported by the video. A curiosity-driven title must create a genuine question
or tension answered by this exact video; do not use misleading clickbait. Hashtags, tags and
caption must all match the actual subject and language of the video. If a detail is uncertain,
say so in accuracy_notes rather than guessing.

TECHNICAL WEBCAM SIZE AND PLACEMENT TASK — REQUIRED:
Review the ENTIRE original video timeline for the creator's own streamer webcam / facecam picture-in-picture box. This is a separate technical measurement task; do not spend tokens describing gameplay for this field. Identify ONLY the small live creator webcam rectangle, not NPCs, game characters, HUD, minimap, captions, logos, borders or decorative graphics.
Measure the webcam rectangle on the original full video frame. Return:
- visible: true only when the creator webcam is clearly distinguishable; otherwise false.
- position: e.g. lower-left, lower-right, upper-left, upper-right, or other.
- bbox_normalized: four integers [left, top, width, height], each on a 0..1000 scale relative to the full source frame, origin at top-left. Coordinates must tightly surround the complete webcam box, not the whole gameplay frame. Include only a small margin.
- reference_time: timestamp of a clear frame where this placement was checked.
- confidence: 0.0 to 1.0 based on visual certainty.
- notes: short factual explanation of the measured size and location.
Check at least two clear points in the video. If the overlay stays fixed, return its stable bounding box. If it moves or resizes, use the clearest representative position and explain that in notes. Do not guess coordinates. If you cannot isolate it confidently, set visible=false and bbox_normalized=null.
Do NOT crop or edit anything during this analysis. The next Thumbnail Studio stage will use your measured coordinates to crop the webcam from its two reference frames.\n\nReturn ONLY valid JSON with this structure:
{{
 "video_summary": "Concise factual summary of the whole video",
 "story_beats": [{{"time":"MM:SS or unknown","event":"What happens at this point"}}],
 "curiosity_hook": "The strongest truthful curiosity angle",
 "recommended_title": "Best curiosity-driven, accurate title",
 "title_options": ["Alternative title 1","Alternative title 2","Alternative title 3"],
 "streamer_webcam": {{
   "visible": true,
   "position": "lower-left",
   "bbox_normalized": [18, 640, 205, 245],
   "reference_time": "MM:SS",
   "confidence": 0.95,
   "notes": "The creator facecam overlay occupies the lower-left corner."
 }},
 "thumbnail_concept": {{
   "main_scene":"Specific moment/subject from the video to feature",
   "composition":"Subject placement, crop, background and visual hierarchy",
   "emotion":"Authentic emotion or tension shown",
   "overlay_text":"Very short readable thumbnail text, or empty string",
   "color_direction":"Palette and contrast suitable for this exact scene",
   "avoid":"Elements that would misrepresent the video"
 }},
 "caption": "Platform-ready caption grounded in the video",
 "hashtags": ["#RelevantHashtag"],
 "tags": ["Relevant search tag"],
 "content_category": "Most accurate category",
 "video_language": "Detected spoken/on-screen language or unknown",
 "accuracy_notes": ["Any uncertainty or important factual limitation"]
}}

Keep title_options to 3, hashtags to 3-8, tags to 5-15, and story_beats to the meaningful
chronological moments only. Do not add generic unrelated hashtags. Output plain JSON, no markdown.
"""
        # Automatic model failover: try the configured model first, then current
        # stable Flash alternatives when a model is temporarily overloaded.
        configured_model = settings.gemini_model.strip() or "gemini-3.8-flash"
        fallback_models = [
            "gemini-3.8-flash",
            "gemini-3.5-flash",
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
        ]
        model_chain = list(dict.fromkeys([configured_model, *fallback_models]))
        response = None
        model_used = None
        model_errors = []
        for candidate_model in model_chain:
            candidate_response = requests.post(
                f"{GEMINI_API_BASE}/models/{candidate_model}:generateContent",
                params={"key": api_key},
                headers={"Content-Type": "application/json"},
                json={
                    "contents": [{
                        "parts": [
                            {"fileData": {"mimeType": mime_type, "fileUri": file_uri}},
                            {"text": prompt},
                        ]
                    }],
                    "generationConfig": {
                        "temperature": 0.35,
                        "responseMimeType": "application/json",
                        "maxOutputTokens": 8192,
                    },
                },
                timeout=(30, 900),
            )
            if candidate_response.status_code < 400:
                response = candidate_response
                model_used = candidate_model
                break
            detail = candidate_response.text[:700]
            model_errors.append(f"{candidate_model}: HTTP {candidate_response.status_code} {detail}")
            # Model overload/unavailability and transient server failures can be
            # recovered by switching to another supported model. Do not hide
            # authentication, permission, malformed request, or quota errors.
            if candidate_response.status_code not in {500, 502, 503, 504}:
                raise RuntimeError(
                    f"Gemini analysis failed on {candidate_model} "
                    f"({candidate_response.status_code}): {detail}"
                )
            time.sleep(1)
        if response is None or model_used is None:
            raise RuntimeError(
                "All Gemini models are temporarily unavailable. Tried automatic fallback: "
                + " | ".join(model_errors)
            )
        body = response.json()
        parts = body.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        text = next((part.get("text", "") for part in parts if part.get("text")), "")
        if not text:
            raise RuntimeError("Gemini returned no analysis text for this video")
        result = _json_from_model(text)
        result["_model"] = model_used
        result["_configured_model"] = configured_model
        result["_model_switched"] = model_used != configured_model
        result["_model_attempts"] = [item.split(": HTTP", 1)[0] for item in model_errors] + [model_used]
        result["_source_file"] = asset.filename
        return result
    finally:
        if gemini_file_name:
            try:
                requests.delete(
                    f"{GEMINI_API_BASE}/{gemini_file_name}",
                    params={"key": api_key},
                    timeout=(10, 30),
                )
            except requests.RequestException:
                pass
