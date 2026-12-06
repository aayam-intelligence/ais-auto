"""AIS AUTO dry-run worker with persisted, truthful execution telemetry."""
from __future__ import annotations
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from app.models import Content, PublishJob
from app.config import settings

def _now():
    return datetime.now(timezone.utc)

def _due(job: PublishJob, now: datetime) -> bool:
    scheduled = job.scheduled_at
    if scheduled is None:
        return True
    if scheduled.tzinfo is None:
        scheduled = scheduled.replace(tzinfo=timezone.utc)
    return scheduled <= now

def _snapshot(job, started, stages, logs, status="processing", progress=0, current_step="Queued"):
    elapsed = round(perf_counter() - started, 2)
    remaining = round(elapsed * (100 - progress) / progress, 2) if progress > 0 and progress < 100 else (0 if progress >= 100 else None)
    job.result_json = {
        "mode": settings.publish_mode, "status": status, "progress_percent": progress,
        "current_step": current_step, "stages": stages, "logs": logs,
        "started_at": job.result_json.get("started_at") or _now().isoformat(),
        "elapsed_seconds": elapsed, "estimated_remaining_seconds": remaining,
    }

def _stage(name, label, state, progress, message, at=None):
    return {"key": name, "label": label, "status": state, "progress_percent": progress,
            "message": message, "updated_at": (at or _now()).isoformat()}

def _execute_job(db: Session, job: PublishJob, content: Content | None, started: float):
    logs = []
    stages = [
        _stage("claim", "Queue claim", "completed", 15, "Job claimed by worker"),
        _stage("approval", "Metadata approval", "pending", 15, "Waiting for approval validation"),
        _stage("source", "Source file validation", "pending", 15, "Waiting for file validation"),
        _stage("dry_run", "Dry-run publishing check", "pending", 15, "No external upload will be performed"),
    ]
    def save(progress, step, status="processing"):
        _snapshot(job, started, stages, logs, status, progress, step)
        db.commit()
    logs.append({"time": _now().isoformat(), "level": "info", "message": "Worker claimed publishing job"})
    save(15, "Queue claim complete")
    if not content or not content.metadata_approved:
        stages[1] = _stage("approval", "Metadata approval", "failed", 15, "Approved content is required")
        job.status = "blocked"
        logs.append({"time": _now().isoformat(), "level": "error", "message": "Blocked: approved metadata is missing"})
        _snapshot(job, started, stages, logs, "failed", 15, "Metadata approval failed")
        db.commit()
        return
    stages[1] = _stage("approval", "Metadata approval", "completed", 40, "Owner approval verified")
    logs.append({"time": _now().isoformat(), "level": "success", "message": "Owner metadata approval verified"})
    save(40, "Metadata approval verified")
    if not _due(job, _now()):
        job.status = "queued"
        stages[2] = _stage("source", "Source file validation", "pending", 40, "Scheduled time has not arrived")
        _snapshot(job, started, stages, logs, "queued", 40, "Waiting for scheduled time")
        db.commit()
        return
    if not Path(content.media_path).is_file():
        stages[2] = _stage("source", "Source file validation", "failed", 40, "Source media file is missing")
        job.status = "failed"
        logs.append({"time": _now().isoformat(), "level": "error", "message": "Source media file is missing"})
        _snapshot(job, started, stages, logs, "failed", 40, "Source validation failed")
        db.commit()
        return
    stages[2] = _stage("source", "Source file validation", "completed", 70, "Source file exists and is readable")
    logs.append({"time": _now().isoformat(), "level": "success", "message": "Source file validation passed"})
    save(70, "Source file validation complete")
    if settings.publish_mode == "dry_run":
        stages[3] = _stage("dry_run", "Dry-run publishing check", "completed", 100, "Metadata and source validated; upload not performed")
        job.status = "dry_run"
        logs.append({"time": _now().isoformat(), "level": "success", "message": "Dry-run completed. No YouTube upload was attempted."})
        _snapshot(job, started, stages, logs, "completed", 100, "Dry-run validation completed")
    else:
        stages[3] = _stage("dry_run", "Dry-run publishing check", "failed", 70, "Live publishing is locked in this release")
        job.status = "blocked"
        logs.append({"time": _now().isoformat(), "level": "warning", "message": "Live publishing remains locked"})
        _snapshot(job, started, stages, logs, "failed", 70, "Live publishing is locked")
    db.commit()

def process_due_jobs(db: Session, credentials_provider=None, limit: int = 5) -> dict:
    """Claim due jobs atomically. This worker is restricted to safe dry-run validation."""
    now = _now()
    ids = list(db.scalars(
        select(PublishJob.id).where(
            PublishJob.status == "queued",
            (PublishJob.scheduled_at.is_(None)) | (PublishJob.scheduled_at <= now),
        ).order_by(PublishJob.scheduled_at.asc(), PublishJob.created_at.asc()).limit(limit)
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
        if not job:
            continue
        started = perf_counter()
        content = db.get(Content, job.content_id)
        _execute_job(db, job, content, started)
        processed.append({"job_id": jid, "status": job.status,
                          "progress_percent": (job.result_json or {}).get("progress_percent", 0),
                          "elapsed_seconds": (job.result_json or {}).get("elapsed_seconds", 0)})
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
    if not _due(job, _now()):
        raise RuntimeError("Scheduled time has not arrived yet")
    job.status = "processing"
    db.commit()
    started = perf_counter()
    _execute_job(db, job, content, started)
    return {"job_id": job_id, "status": job.status, "upload_performed": False,
            "result": job.result_json}
