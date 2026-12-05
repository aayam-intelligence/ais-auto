"""AIS AUTO publishing worker. No Drive cleanup and no implicit live publishing."""
from __future__ import annotations
from datetime import datetime, timezone
from pathlib import Path
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from app.models import Content, PublishJob
from app.config import settings
from app.services.youtube_publisher import upload_video

def _now():
    return datetime.now(timezone.utc)

def _due(job: PublishJob, now: datetime) -> bool:
    scheduled = job.scheduled_at
    if scheduled is None:
        return True
    if scheduled.tzinfo is None:
        scheduled = scheduled.replace(tzinfo=timezone.utc)
    return scheduled <= now

def process_due_jobs(db: Session, credentials_provider=None, limit: int = 5) -> dict:
    """Claim due jobs atomically. Dry-run validates only; live requires supplied OAuth credentials."""
    now = _now()
    ids = list(db.scalars(
        select(PublishJob.id).where(PublishJob.status == "queued")
        .order_by(PublishJob.scheduled_at.asc(), PublishJob.created_at.asc()).limit(limit)
    ).all())
    processed = []
    for jid in ids:
        claimed = db.execute(
            update(PublishJob).where(PublishJob.id == jid, PublishJob.status == "queued")
            .values(status="processing")
        )
        db.commit()
        if claimed.rowcount != 1:
            continue
        job = db.get(PublishJob, jid)
        content = db.get(Content, job.content_id) if job else None
        if not job:
            continue
        if not content or not content.metadata_approved:
            job.status = "blocked"
            job.result_json = {"reason": "approved_content_missing"}
        elif not _due(job, now):
            job.status = "queued"
            db.commit()
            continue
        elif not Path(content.media_path).is_file():
            job.status = "failed"
            job.result_json = {"reason": "media_file_missing"}
        elif settings.publish_mode != "live":
            job.status = "dry_run"
            job.result_json = {
                "mode": "dry_run", "upload_performed": False,
                "validated_at": now.isoformat(), "file_size": content.file_size,
                "title_present": bool(content.title.strip()),
                "metadata_approved": content.metadata_approved,
            }
        elif not credentials_provider:
            job.status = "blocked_oauth"
            job.result_json = {"reason": "youtube_credentials_provider_not_configured"}
        else:
            try:
                credentials = credentials_provider()
                result = upload_video(content, credentials)
                job.status = "published"
                job.result_json = {"upload_performed": True, "youtube_video_id": result["id"],
                                   "url": result["url"], "published_at": _now().isoformat()}
            except Exception as exc:
                # Never blindly retry an upload whose remote outcome may be ambiguous.
                status = getattr(exc, "publish_status", None)
                job.status = "queued" if status == "retryable" else "review_required"
                job.result_json = {"reason": str(exc)[:500], "retry_class": status or "ambiguous"}
        db.commit()
        processed.append({"job_id": jid, "status": job.status})
    return {"processed": processed, "count": len(processed), "mode": settings.publish_mode}

def run_dry_run(db: Session, job_id: str) -> dict:
    job = db.get(PublishJob, job_id)
    if not job:
        raise LookupError("Job not found")
    if settings.publish_mode == "live":
        raise RuntimeError("Dry-run endpoint is disabled while publish mode is live")
    if job.status not in {"queued", "dry_run"}:
        raise RuntimeError(f"Job cannot be dry-run from status {job.status}")
    content = db.get(Content, job.content_id)
    if not content or not content.metadata_approved:
        raise RuntimeError("Approved metadata required")
    if not Path(content.media_path).is_file():
        raise RuntimeError("Media file is missing")
    job.status = "dry_run"
    job.result_json = {"mode": "dry_run", "upload_performed": False,
                       "validated_at": _now().isoformat(), "file_size": content.file_size}
    db.commit()
    return {"job_id": job_id, "status": job.status, "upload_performed": False}
