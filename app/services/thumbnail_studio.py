import base64
import time
from pathlib import Path

import requests

from app.config import settings

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"


def build_thumbnail_prompt(analysis: dict, filename: str) -> str:
    concept = analysis.get("thumbnail_concept") or {}
    if not isinstance(concept, dict):
        concept = {"main_scene": str(concept)}
    beats = analysis.get("story_beats") or []
    beat_lines = []
    for beat in beats[:8]:
        if isinstance(beat, dict):
            beat_lines.append(f"{beat.get('time', '')}: {beat.get('event', '')}")
        else:
            beat_lines.append(str(beat))
    title = str(analysis.get("recommended_title") or filename)[:180]
    summary = str(analysis.get("video_summary") or "")[:1800]
    scene = str(concept.get("main_scene") or "")[:900]
    composition = str(concept.get("composition") or "")[:700]
    emotion = str(concept.get("emotion") or "")[:300]
    overlay = str(concept.get("overlay_text") or "").strip()[:32]
    palette = str(concept.get("color_palette") or concept.get("colors") or "")[:300]
    avoid = str(concept.get("avoid") or "")[:500]
    return f"""
Create one premium, high-click-through YouTube thumbnail for the actual video described below.
Canvas: landscape 16:9, designed for mobile readability, bold clear focal point, strong contrast,
cinematic lighting, polished creator-grade gaming thumbnail art, clean visual hierarchy.

VIDEO FILE: {filename}
TRUTHFUL VIDEO TITLE: {title}
VIDEO SUMMARY: {summary}
THUMBNAIL SCENE: {scene}
COMPOSITION: {composition}
EMOTION: {emotion}
COLOR DIRECTION: {palette}
IMPORTANT STORY BEATS:
{chr(10).join(beat_lines)}

TEXT OVERLAY (render exactly, if non-empty): {overlay or "Use no text overlay"}
ACCURACY RULES:
- Represent only the described video event; do not invent a different mission, location, character, outcome, or event.
- Do not present an unrelated real person's face or claim a real creator likeness.
- If a specific game character or creator face is not supplied as a reference image, use a clearly game-styled generic character, not a photorealistic impersonation.
- Do not add logos, watermarks, fake UI, fake brand marks, or extra text.
- Keep the key subject and any short overlay away from the outer 8 percent safe margins.
- If exact visual details are unknown, make a stylized but context-faithful gaming illustration rather than pretending to show an exact frame.
AVOID: {avoid}
Output a single finished image, no mockup, no border, no collage, no multiple variations.
""".strip()


def generate_thumbnail(analysis: dict, filename: str, output_path: str) -> tuple[str, str]:
    api_key = settings.gemini_api_key.strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured.")
    primary = settings.thumbnail_model.strip() or "gemini-3.1-flash-image"
    fallbacks = ["gemini-3.1-flash-lite-image", "gemini-3-pro-image"]
    models = list(dict.fromkeys([primary, *fallbacks]))
    prompt = build_thumbnail_prompt(analysis, filename)
    errors = []
    image_bytes = None
    used_model = None
    mime_type = "image/png"

    for model in models:
        response = requests.post(
            f"{GEMINI_API_BASE}/models/{model}:generateContent",
            params={"key": api_key},
            headers={"Content-Type": "application/json"},
            json={
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {
                    "responseModalities": ["IMAGE"],
                    "imageConfig": {
                        "aspectRatio": "16:9",
                        "imageSize": settings.thumbnail_image_size.strip() or "2K",
                    },
                },
            },
            timeout=(30, 600),
        )
        if response.status_code < 400:
            payload = response.json()
            candidates = payload.get("candidates") or []
            for candidate in candidates:
                for part in (candidate.get("content") or {}).get("parts", []):
                    inline = part.get("inlineData") or part.get("inline_data")
                    if inline and inline.get("data"):
                        image_bytes = base64.b64decode(inline["data"])
                        mime_type = inline.get("mimeType") or inline.get("mime_type") or "image/png"
                        used_model = model
                        break
                if image_bytes:
                    break
            if image_bytes:
                break
            errors.append(f"{model}: successful response contained no image data")
            # A malformed/empty success response is not a transient overload.
            break

        detail = response.text[:900]
        errors.append(f"{model}: HTTP {response.status_code} {detail}")
        if response.status_code not in {429, 500, 502, 503, 504}:
            raise RuntimeError(f"Nano Banana request failed on {model}: HTTP {response.status_code}: {detail}")
        time.sleep(1)

    if not image_bytes or not used_model:
        raise RuntimeError("Nano Banana could not generate a thumbnail. " + " | ".join(errors))

    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(image_bytes)
    return used_model, mime_type
