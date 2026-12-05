"""YouTube Data API v3 resumable uploader for AIS AUTO."""
from pathlib import Path
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError

def upload_video(content, credentials) -> dict:
    path = Path(content.media_path)
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError("Video file is missing or empty")
    if not content.metadata_approved:
        raise ValueError("Metadata approval is required")
    title = (content.title or "").strip()
    if not title or len(title) > 100:
        raise ValueError("YouTube title must contain 1-100 characters")
    tags = content.tags or []
    if len(tags) > 30 or sum(len(str(t)) for t in tags) > 500:
        raise ValueError("YouTube tags exceed the supported limit")
    youtube = build("youtube", "v3", credentials=credentials, cache_discovery=False)
    body = {
        "snippet": {"title": title, "description": content.description or "", "tags": tags,
                    "categoryId": "22"},
        "status": {"privacyStatus": "private"},
    }
    media = MediaFileUpload(str(path), chunksize=8 * 1024 * 1024, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    try:
        while response is None:
            _, response = request.next_chunk()
    except HttpError as exc:
        if getattr(exc.resp, "status", None) == 429:
            exc.publish_status = "retryable"
        else:
            exc.publish_status = "ambiguous"
        raise
    except Exception as exc:
        exc.publish_status = "ambiguous"
        raise
    video_id = response.get("id")
    if not video_id:
        error = RuntimeError("YouTube upload returned no video ID")
        error.publish_status = "ambiguous"
        raise error
    return {"id": video_id, "url": f"https://www.youtube.com/watch?v={video_id}"}
