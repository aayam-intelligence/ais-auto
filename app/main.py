import asyncio
import hashlib
import secrets
import re
import uuid
import logging
import threading
import io
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Depends, HTTPException, Header, UploadFile, File, Request, BackgroundTasks
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import settings
from app.database import Base, engine, get_db, SessionLocal
from app.models import Content, PublishJob, DriveSource, DriveAsset, StoryAnalysis, ThumbnailReview
from app.services.google_drive import (make_flow, signed_state, verify_state, pkce_verifier, save_credentials, get_credentials, drive_service, list_folders, validate_folder, list_video_files)
from app.services.worker import process_due_jobs, run_dry_run
from app.services.story_intelligence import analyze_drive_video
from app.services.thumbnail_references import prepare_thumbnail_references

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024
ALLOWED_VIDEO_TYPES = {".mp4", ".mov", ".m4v", ".webm"}
SCHEDULER_INTERVAL_SECONDS = 30
_scheduler_task: asyncio.Task | None = None
_story_worker_lock = threading.Lock()
_thumbnail_worker_lock = threading.Lock()


def owner(token: str | None):
    if not settings.ais_owner_token:
        raise HTTPException(503, "AIS_OWNER_TOKEN is not configured in Railway")
    if not token or not secrets.compare_digest(token, settings.ais_owner_token):
        raise HTTPException(401, "Owner authorization required")


async def dry_run_scheduler():
    """Process due jobs in safe dry-run mode only. Never performs external publishing."""
    while True:
        await asyncio.sleep(SCHEDULER_INTERVAL_SECONDS)
        # Autopilot is explicitly disabled in this release. The background
        # scheduler must stay idle; due jobs run only after an owner presses
        # Start Process or Run dry-run in the dashboard.
        if settings.publish_mode != "dry_run" or not settings.auto_publish_enabled:
            continue
        db = SessionLocal()
        try:
            process_due_jobs(db, credentials_provider=None, limit=10)
        except Exception:
            db.rollback()
        finally:
            db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _scheduler_task
    Path(settings.storage_dir).mkdir(parents=True, exist_ok=True)
    Path(settings.youtube_oauth_token_file).parent.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(bind=engine)
    _scheduler_task = asyncio.create_task(dry_run_scheduler())
    try:
        yield
    finally:
        if _scheduler_task:
            _scheduler_task.cancel()
            try:
                await _scheduler_task
            except asyncio.CancelledError:
                pass


app = FastAPI(title=settings.app_name, version="1.2.0", lifespan=lifespan)


class Metadata(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=5000)
    tags: list[str] = Field(default_factory=list, max_length=30)

    @field_validator("title")
    @classmethod
    def clean_title(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Title cannot be blank")
        return value

    @field_validator("tags")
    @classmethod
    def clean_tags(cls, values: list[str]) -> list[str]:
        cleaned = [tag.strip()[:100] for tag in values if tag and tag.strip()]
        if sum(len(tag) for tag in cleaned) > 500:
            raise ValueError("Combined tag length exceeds 500 characters")
        return cleaned


class Schedule(BaseModel):
    scheduled_at: datetime | None = None


class DriveFolderSelection(BaseModel):
    folder_id: str | None = Field(default=None, min_length=5, max_length=255)
    folder_url: str | None = Field(default=None, max_length=2048)

    @field_validator("folder_url")
    @classmethod
    def valid_drive_url(cls, value):
        if value and not re.search(r"(?:/folders/|[?&]id=)([A-Za-z0-9_-]{5,})", value):
            raise ValueError("Paste a valid Google Drive folder URL")
        return value


@app.get("/", include_in_schema=False)
def dashboard():
    return FileResponse("app/dashboard.html")


@app.get("/health")
def health():
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        storage_ok = Path(settings.storage_dir).is_dir()
        if not storage_ok:
            raise RuntimeError("Storage directory unavailable")
        return {"status": "ok", "service": "AIS AUTO", "database": "ok", "storage": "ok"}
    except Exception:
        raise HTTPException(503, "Service dependency check failed")


@app.get("/api/status")
def status():
    return {
        "service": "AIS AUTO",
        "platforms": ["youtube"],
        "publish_mode": settings.publish_mode,
        "auto_publish_enabled": settings.auto_publish_enabled,
        "youtube_privacy_status": "private",
        "live_upload_enabled": False,
        "youtube_integration": "deferred_until_final_phase",
        "scheduler": "manual_dry_run_only" if not settings.auto_publish_enabled else "active_dry_run_only",
        "scheduler_interval_seconds": SCHEDULER_INTERVAL_SECONDS,
        "owner_auth_configured": bool(settings.ais_owner_token),
        "storage_dir_configured": bool(settings.storage_dir),
        "drive_cleanup": False,
        "google_drive": {
            "oauth_client_configured": bool(settings.google_drive_oauth_client_json or Path(settings.google_drive_oauth_client_file).is_file()),
            "connected": get_credentials() is not None,
            "handoff_ready": bool(settings.drive_handoff_url),
        },
    }


@app.get("/api/content")
def list_content(db: Session = Depends(get_db),
                 x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    rows = db.scalars(select(Content).order_by(Content.created_at.desc()).limit(100)).all()
    return [{
        "id": row.id, "filename": row.original_filename, "size": row.file_size,
        "title": row.title, "description": row.description, "tags": row.tags or [],
        "metadata_approved": row.metadata_approved,
        "created_at": row.created_at,
        "file_available": Path(row.media_path).is_file(),
    } for row in rows]


@app.post("/api/content")
async def upload(file: UploadFile = File(...), db: Session = Depends(get_db),
                 x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    original_name = Path(file.filename or "upload").name
    suffix = Path(original_name).suffix.lower()
    if suffix not in ALLOWED_VIDEO_TYPES:
        raise HTTPException(400, "Unsupported video format")
    path = Path(settings.storage_dir) / (uuid.uuid4().hex + suffix)
    digest = hashlib.sha256()
    size = 0
    try:
        with path.open("wb") as output:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "Video exceeds 2 GB")
                digest.update(chunk)
                output.write(chunk)
        row = Content(original_filename=original_name, media_path=str(path), file_size=size)
        db.add(row)
        db.commit()
        db.refresh(row)
    except Exception:
        db.rollback()
        path.unlink(missing_ok=True)
        raise
    finally:
        await file.close()
    return {
        "id": row.id, "filename": row.original_filename, "size": size,
        "sha256": digest.hexdigest(), "metadata_approved": False,
    }


@app.delete("/api/content/{cid}")
def delete_content(cid: str, db: Session = Depends(get_db),
                   x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    row = db.get(Content, cid)
    if not row:
        raise HTTPException(404, "Content not found")
    active = db.scalars(select(PublishJob).where(
        PublishJob.content_id == cid,
        PublishJob.status.in_(["queued", "processing"]),
    )).first()
    if active:
        raise HTTPException(409, "Cancel or finish the active publishing job before deleting content")
    media_path = Path(row.media_path)
    db.query(PublishJob).filter(PublishJob.content_id == cid).delete(synchronize_session=False)
    db.delete(row)
    db.commit()
    media_path.unlink(missing_ok=True)
    return {"deleted": True, "id": cid, "file_removed": True}


@app.put("/api/content/{cid}/metadata")
def metadata(cid: str, body: Metadata, db: Session = Depends(get_db),
             x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    row = db.get(Content, cid)
    if not row:
        raise HTTPException(404, "Content not found")
    active_job = db.scalars(select(PublishJob).where(
        PublishJob.content_id == cid,
        PublishJob.status.in_(["queued", "processing"]),
    )).first()
    if active_job:
        raise HTTPException(409, "Remove the queued job before editing metadata")
    row.title = body.title
    row.description = body.description
    row.tags = body.tags
    row.metadata_approved = False
    db.commit()
    return {"id": cid, "metadata_approved": False, "message": "Explicit approval is still required"}


@app.post("/api/content/{cid}/approve")
def approve(cid: str, db: Session = Depends(get_db),
            x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    row = db.get(Content, cid)
    if not row:
        raise HTTPException(404, "Content not found")
    if not row.title.strip():
        raise HTTPException(409, "Add a title first")
    row.metadata_approved = True
    db.commit()
    return {"id": cid, "metadata_approved": True}


@app.post("/api/content/{cid}/schedule")
def schedule(cid: str, body: Schedule, db: Session = Depends(get_db),
             x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    row = db.get(Content, cid)
    if not row:
        raise HTTPException(404, "Content not found")
    if not row.metadata_approved:
        raise HTTPException(409, "Metadata approval required")
    if not Path(row.media_path).is_file():
        raise HTTPException(409, "Source video is missing from storage")
    existing = db.scalars(select(PublishJob).where(
        PublishJob.content_id == cid,
        PublishJob.status.in_(["queued", "processing", "published", "dry_run"]),
    )).first()
    if existing:
        raise HTTPException(409, f"Content already has a {existing.status} publishing job")
    when = body.scheduled_at or datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    when = when.astimezone(timezone.utc)
    if when < datetime.now(timezone.utc) and body.scheduled_at is not None:
        raise HTTPException(422, "Schedule time must be in the future")
    job = PublishJob(content_id=cid, platform="youtube", scheduled_at=when,
                     status="queued", result_json={})
    db.add(job)
    db.commit()
    db.refresh(job)
    return {"job_id": job.id, "status": job.status, "scheduled_at": when.isoformat(), "platform": "youtube"}


@app.get("/api/jobs")
def jobs(db: Session = Depends(get_db)):
    rows = db.scalars(select(PublishJob).order_by(PublishJob.created_at.desc()).limit(100)).all()
    return [{
        "id": j.id, "content_id": j.content_id, "platform": j.platform,
        "scheduled_at": j.scheduled_at, "status": j.status, "result": j.result_json or {},
        "created_at": j.created_at,
    } for j in rows]


@app.delete("/api/jobs/{jid}")
def delete_queued_job(jid: str, db: Session = Depends(get_db),
                      x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    job = db.get(PublishJob, jid)
    if not job:
        raise HTTPException(404, "Job not found")
    if job.status != "queued":
        raise HTTPException(409, "Only queued jobs can be removed")
    db.delete(job)
    db.commit()
    return {"deleted": True, "job_id": jid, "content_kept": True}


@app.post("/api/jobs/{jid}/dry-run")
def dryrun(jid: str, db: Session = Depends(get_db),
           x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    try:
        return run_dry_run(db, jid)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))


@app.post("/api/worker/run")
def worker_run(db: Session = Depends(get_db),
               x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    if settings.publish_mode != "dry_run":
        raise HTTPException(409, "Worker is locked outside dry-run until the final YouTube integration phase")
    return process_due_jobs(db, credentials_provider=None, limit=20)



# Google Drive Intake — metadata-only inventory; video bytes are never written locally.
@app.post("/api/drive/connect")
def drive_connect(request: Request, x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    try:
        state = signed_state()
        redirect_uri = "https://ais-auto-production.up.railway.app/api/drive/callback"
        flow = make_flow(redirect_uri, state=state, code_verifier=pkce_verifier(state))
        url, _ = flow.authorization_url(access_type="offline", include_granted_scopes="true", prompt="consent")
        return {"authorization_url": url}
    except Exception as exc:
        raise HTTPException(503, str(exc))


@app.get("/api/drive/callback")
def drive_callback(request: Request, state: str = "", code: str = "", error: str = ""):
    if error:
        return RedirectResponse(url="/?drive_error=authorization_denied#settings", status_code=303)
    if not state or not code or not verify_state(state):
        return RedirectResponse(url="/?drive_error=invalid_oauth_state#settings", status_code=303)
    try:
        redirect_uri = "https://ais-auto-production.up.railway.app/api/drive/callback"
        flow = make_flow(redirect_uri, state=state, code_verifier=pkce_verifier(state))
        flow.fetch_token(code=code)
        save_credentials(flow.credentials)
        return RedirectResponse(url="/?drive_connected=1#settings", status_code=303)
    except Exception as exc:
        logger.exception("Google Drive OAuth callback failed (%s)", type(exc).__name__)
        return RedirectResponse(url="/?drive_error=oauth_callback_failed#settings", status_code=303)


@app.get("/api/drive/status")
def drive_status(db: Session = Depends(get_db), x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    source = db.get(DriveSource, 1)
    credentials = get_credentials()
    connected = False
    if credentials:
        try:
            drive_service().files().get(fileId="root", fields="id").execute()
            connected = True
        except Exception:
            connected = False
    rows = db.scalars(select(DriveAsset).where(
        DriveAsset.source_folder_id == (source.folder_id if source else ""),
        DriveAsset.status != "missing"
    )).all()
    counts = {
        "total": len(rows),
        "pending": sum(1 for x in rows if x.status in {"discovered", "pending"}),
        "forwarded": sum(1 for x in rows if x.status == "forwarded"),
        "failed": sum(1 for x in rows if x.status == "failed"),
    }
    return {
        "connected": connected,
        "oauth_client_configured": bool(settings.google_drive_oauth_client_json or Path(settings.google_drive_oauth_client_file).is_file()),
        "folder": {"id": source.folder_id, "name": source.folder_name} if source and source.folder_id else None,
        "last_synced_at": source.last_synced_at.isoformat() if source and source.last_synced_at else None,
        "counts": counts,
        "handoff_ready": bool(settings.drive_handoff_url),
        "worker_state": "waiting_destination" if not settings.drive_handoff_url else "ready_for_destination_validation",
    }


@app.get("/api/drive/folders")
def drive_folders(x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    try:
        return {"folders": list_folders()}
    except Exception as exc:
        raise HTTPException(503, str(exc))


@app.put("/api/drive/folder")
def drive_select_folder(body: DriveFolderSelection, db: Session = Depends(get_db),
                        x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    folder_id = body.folder_id
    if body.folder_url:
        match = re.search(r"/folders/([A-Za-z0-9_-]+)", body.folder_url) or re.search(r"[?&]id=([A-Za-z0-9_-]+)", body.folder_url)
        if not match:
            raise HTTPException(400, "Could not read a folder ID from that Google Drive link")
        folder_id = match.group(1)
    if not folder_id:
        raise HTTPException(400, "Paste your Google Drive folder link first")
    try:
        folder = validate_folder(folder_id)
    except Exception as exc:
        raise HTTPException(400, str(exc))
    source = db.get(DriveSource, 1)
    if not source:
        source = DriveSource(id=1, folder_id=folder["id"], folder_name=folder["name"])
        db.add(source)
    else:
        source.folder_id, source.folder_name = folder["id"], folder["name"]
        source.last_synced_at = None
    db.commit()
    return {"selected": True, "folder": {"id": folder["id"], "name": folder["name"]}}


@app.post("/api/drive/sync")
def drive_sync(db: Session = Depends(get_db), x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    source = db.get(DriveSource, 1)
    if not source or not source.folder_id:
        raise HTTPException(409, "Select a Google Drive folder first")
    try:
        files = list_video_files(source.folder_id)
    except Exception as exc:
        raise HTTPException(503, str(exc))
    now = datetime.now(timezone.utc)
    seen_ids = {item["id"] for item in files}
    for item in files:
        row = db.scalars(select(DriveAsset).where(DriveAsset.drive_file_id == item["id"])).first()
        if not row:
            row = DriveAsset(drive_file_id=item["id"], source_folder_id=source.folder_id, filename=item.get("name", "Untitled video"),
                             mime_type=item.get("mimeType", "video/*"), file_size=int(item.get("size") or 0),
                             modified_at=item.get("modifiedTime", ""), status="discovered", last_seen_at=now)
            db.add(row)
        else:
            row.source_folder_id = source.folder_id
            row.filename = item.get("name", row.filename)
            row.file_size = int(item.get("size") or row.file_size or 0)
            row.modified_at = item.get("modifiedTime", row.modified_at)
            row.last_seen_at = now
            if row.status == "missing":
                prior = db.scalars(select(StoryAnalysis).where(StoryAnalysis.drive_asset_id == row.id)).first()
                row.status = {"completed": "analyzed", "failed": "failed", "queued": "queued", "running": "analyzing"}.get(prior.status, "discovered") if prior else "discovered"
                row.error_message = prior.error_message if prior and prior.status == "failed" else ""
    # Preserve history, but mark items absent from the latest folder scan as missing.
    if len(files) < 2000:  # Reconcile only when the Drive listing is not truncated by our safety cap.
        known_rows = db.scalars(select(DriveAsset).where(DriveAsset.source_folder_id == source.folder_id)).all()
        for row in known_rows:
            if row.drive_file_id not in seen_ids:
                row.status = "missing"
                row.error_message = "This file was not found in the selected Drive folder during the latest sync."
    source.last_synced_at = now
    db.commit()
    rows = db.scalars(select(DriveAsset).where(
        DriveAsset.source_folder_id == source.folder_id, DriveAsset.status != "missing"
    )).all()
    return {
        "scanned": len(files),
        "counts": {
            "total": len(rows),
            "pending": sum(1 for x in rows if x.status in {"discovered", "pending"}),
            "forwarded": sum(1 for x in rows if x.status == "forwarded"),
            "failed": sum(1 for x in rows if x.status == "failed"),
        },
        "last_synced_at": now.isoformat(),
        "message": "Drive inventory refreshed. Video content was not downloaded or copied.",
    }


@app.get("/api/drive/assets")
def drive_assets(db: Session = Depends(get_db), x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    source = db.get(DriveSource, 1)
    rows = db.scalars(select(DriveAsset).where(DriveAsset.source_folder_id == (source.folder_id if source else '')).order_by(DriveAsset.last_seen_at.desc()).limit(100)).all()
    return [{
        "id": x.id, "drive_file_id": x.drive_file_id, "filename": x.filename,
        "mime_type": x.mime_type, "size": x.file_size, "modified_at": x.modified_at,
        "status": x.status, "forwarded_at": x.forwarded_at.isoformat() if x.forwarded_at else None,
        "error": x.error_message,
    } for x in rows]



def _run_story_queue():
    """Run queued videos sequentially; one active Gemini analysis per service."""
    if not _story_worker_lock.acquire(blocking=False):
        return
    try:
        while True:
            db = SessionLocal()
            try:
                job = db.scalars(
                    select(StoryAnalysis).where(StoryAnalysis.status == "queued")
                    .order_by(StoryAnalysis.created_at.asc()).limit(1)
                ).first()
                if not job:
                    break
                asset = db.get(DriveAsset, job.drive_asset_id)
                if not asset:
                    job.status = "failed"
                    job.error_message = "The source video record no longer exists."
                    job.completed_at = datetime.now(timezone.utc)
                    db.commit()
                    continue
                job.status = "running"
                job.started_at = datetime.now(timezone.utc)
                asset.status = "analyzing"
                asset.error_message = ""
                db.commit()
                try:
                    output = analyze_drive_video(asset)
                    job.output_json = output
                    job.status = "completed"
                    job.error_message = ""
                    asset.status = "analyzed"
                    asset.error_message = ""
                except Exception as exc:
                    logger.exception("Story Intelligence failed for Drive asset %s", asset.id)
                    job.status = "failed"
                    job.error_message = str(exc)[:1200]
                    asset.status = "failed"
                    asset.error_message = str(exc)[:1200]
                job.completed_at = datetime.now(timezone.utc)
                db.commit()
            except Exception:
                db.rollback()
                logger.exception("Story Intelligence queue worker failed")
                break
            finally:
                db.close()
    finally:
        _story_worker_lock.release()


@app.get("/api/story/status")
def story_status(db: Session = Depends(get_db), x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    source = db.get(DriveSource, 1)
    assets = db.scalars(
        select(DriveAsset).where(
            DriveAsset.source_folder_id == (source.folder_id if source else ""),
            DriveAsset.status != "missing"
        )
    ).all()
    asset_ids = {asset.id for asset in assets}
    analyses = db.scalars(
        select(StoryAnalysis).where(StoryAnalysis.drive_asset_id.in_(asset_ids))
    ).all() if asset_ids else []
    by_status = {state: sum(1 for item in analyses if item.status == state) for state in ("queued", "running", "completed", "failed")}
    analyzed_asset_ids = {item.drive_asset_id for item in analyses}
    discovered = sum(1 for asset in assets if asset.status == "discovered" and asset.id not in analyzed_asset_ids)
    latest = max(analyses, key=lambda x: x.created_at or datetime.min.replace(tzinfo=timezone.utc), default=None)
    return {
        "configured": bool(settings.gemini_api_key.strip()),
        "model": settings.gemini_model,
        "total": len(assets),
        "queue": by_status["queued"] + discovered,
        "running": min(1, by_status["running"]),
        "completed": by_status["completed"],
        "failed": by_status["failed"],
        "latest_state": latest.status if latest else "waiting",
    }


@app.get("/api/story/results")
def story_results(db: Session = Depends(get_db), x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    source = db.get(DriveSource, 1)
    rows = db.execute(
        select(StoryAnalysis, DriveAsset)
        .join(DriveAsset, StoryAnalysis.drive_asset_id == DriveAsset.id)
        .where(StoryAnalysis.status == "completed")
        .where(DriveAsset.source_folder_id == (source.folder_id if source else ""))
        .order_by(StoryAnalysis.completed_at.desc())
        .limit(50)
    ).all()
    return [{
        "id": analysis.id,
        "filename": asset.filename,
        "completed_at": analysis.completed_at.isoformat() if analysis.completed_at else None,
        "analysis": analysis.output_json or {},
    } for analysis, asset in rows]


@app.get("/api/story/failures")
def story_failures(db: Session = Depends(get_db), x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    source = db.get(DriveSource, 1)
    if not source or not source.folder_id:
        return []
    rows = db.execute(
        select(StoryAnalysis, DriveAsset)
        .join(DriveAsset, StoryAnalysis.drive_asset_id == DriveAsset.id)
        .where(DriveAsset.source_folder_id == source.folder_id)
        .where(DriveAsset.status != "missing")
        .where(StoryAnalysis.status == "failed")
        .order_by(StoryAnalysis.completed_at.desc())
        .limit(30)
    ).all()
    return [{
        "id": analysis.id,
        "filename": asset.filename,
        "error": analysis.error_message or asset.error_message or "No error details were recorded.",
        "created_at": analysis.created_at.isoformat() if analysis.created_at else None,
        "completed_at": analysis.completed_at.isoformat() if analysis.completed_at else None,
    } for analysis, asset in rows]


@app.post("/api/story/process")
def start_story_processing(background_tasks: BackgroundTasks, db: Session = Depends(get_db),
                           x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    if not settings.gemini_api_key.strip():
        raise HTTPException(503, "Gemini API is not configured. Add GEMINI_API_KEY in Railway Variables.")
    if db.scalars(select(StoryAnalysis).where(StoryAnalysis.status == "running")).first():
        return {"state": "running", "queued": db.query(StoryAnalysis).filter(StoryAnalysis.status == "queued").count(),
                "message": "One video is already being analyzed. The single-worker queue will continue in order."}
    source = db.get(DriveSource, 1)
    if not source or not source.folder_id:
        raise HTTPException(409, "Save a Google Drive source folder before starting Story Intelligence.")
    assets = db.scalars(
        select(DriveAsset).where(DriveAsset.source_folder_id == source.folder_id)
        .where(DriveAsset.status.in_({"discovered", "failed"}))
        .order_by(DriveAsset.last_seen_at.asc())
    ).all()
    added = 0
    for asset in assets:
        existing = db.scalars(select(StoryAnalysis).where(StoryAnalysis.drive_asset_id == asset.id)).first()
        if not existing:
            db.add(StoryAnalysis(drive_asset_id=asset.id, status="queued"))
            asset.status = "queued"
            added += 1
        elif existing.status == "failed":
            # An explicit Analyze Queue click is the user's request to retry failed items.
            existing.status = "queued"
            existing.error_message = ""
            existing.completed_at = None
            asset.status = "queued"
            asset.error_message = ""
            added += 1
    db.commit()
    queued = db.query(StoryAnalysis).filter(StoryAnalysis.status == "queued").count()
    if queued:
        background_tasks.add_task(_run_story_queue)
    return {"state": "queued" if queued else "empty", "queued": queued, "added": added,
            "message": "Videos will be handed to AIS Story Intelligence and analyzed one at a time." if queued
            else "There are no new discovered videos in the selected Drive folder."}




def _run_thumbnail_queue():
    """Extract four real source-video screenshots for each queued review, one video at a time."""
    if not _thumbnail_worker_lock.acquire(blocking=False):
        return
    try:
        while True:
            db = SessionLocal()
            try:
                item = db.scalars(
                    select(ThumbnailReview).where(ThumbnailReview.status == "queued")
                    .order_by(ThumbnailReview.created_at.asc())
                ).first()
                if not item:
                    break
                item.status = "running"
                item.error_message = ""
                db.commit()
                analysis = db.get(StoryAnalysis, item.story_analysis_id)
                asset = db.get(DriveAsset, item.drive_asset_id)
                if not analysis or analysis.status != "completed" or not asset:
                    item.status = "failed"
                    item.error_message = "Completed Story Intelligence analysis or source video record is missing."
                    item.completed_at = datetime.now(timezone.utc)
                    db.commit()
                    continue
                output_dir = Path(settings.storage_dir) / "thumbnail_reviews" / item.id
                try:
                    images = prepare_thumbnail_references(
                        analysis.output_json or {}, asset, item.id, str(output_dir)
                    )
                    item.images_json = images
                    item.status = "ready"
                    item.error_message = ""
                except Exception as exc:
                    item.status = "failed"
                    item.error_message = str(exc)[:4000]
                    logger.exception("Thumbnail reference extraction failed for %s", asset.filename)
                item.completed_at = datetime.now(timezone.utc)
                db.commit()
            except Exception:
                db.rollback()
                logger.exception("Thumbnail Studio reference worker failed")
            finally:
                db.close()
    finally:
        _thumbnail_worker_lock.release()


@app.get("/api/pipeline/history")
def pipeline_history(q: str = "", db: Session = Depends(get_db),
                     x_ais_owner_token: str | None = Header(default=None)):
    """Read-only historical lookup across every Drive folder; never mutates pipeline records."""
    owner(x_ais_owner_token)
    query = q.strip()
    if not query or len(query) < 3:
        raise HTTPException(422, "Enter at least 3 characters of a video filename.")
    assets = db.scalars(
        select(DriveAsset).where(DriveAsset.filename.ilike(f"%{query}%"))
        .order_by(DriveAsset.last_seen_at.desc()).limit(50)
    ).all()
    output = []
    for asset in assets:
        story = db.scalars(select(StoryAnalysis).where(
            StoryAnalysis.drive_asset_id == asset.id
        )).first()
        review = db.scalars(select(ThumbnailReview).where(
            ThumbnailReview.drive_asset_id == asset.id
        )).first()
        images = review.images_json or [] if review else []
        review_dir = Path(settings.storage_dir) / "thumbnail_reviews" / review.id if review else None
        image_checks = []
        for item in images:
            filename = Path(str(item.get("image_name") or "")).name
            exists = bool(review_dir and filename and (review_dir / filename).is_file())
            image_checks.append({
                "index": item.get("index"), "label": item.get("label"),
                "time": item.get("time"), "exists": exists,
                "description": item.get("description", ""),
                "design_prompt": item.get("design_prompt", ""),
            })
        output.append({
            "asset_id": asset.id, "filename": asset.filename,
            "folder_id": asset.source_folder_id, "drive_status": asset.status,
            "drive_error": asset.error_message,
            "story_id": story.id if story else None,
            "story_status": story.status if story else "not_created",
            "story_error": story.error_message if story else "",
            "story_completed_at": story.completed_at.isoformat() if story and story.completed_at else None,
            "thumbnail_review_id": review.id if review else None,
            "thumbnail_status": review.status if review else "not_created",
            "thumbnail_error": review.error_message if review else "",
            "thumbnail_image_count": len(images),
            "thumbnail_images": image_checks,
            "final_image_available": bool(review and review.final_image_path and Path(review.final_image_path).is_file()),
        })
    return {"query": query, "matches": output, "count": len(output),
            "scope": "all historical Drive folders", "read_only": True}


@app.get("/api/thumbnail/status")
def thumbnail_status(db: Session = Depends(get_db), x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    source = db.get(DriveSource, 1)
    story_ids = list(db.scalars(
        select(StoryAnalysis.id)
        .join(DriveAsset, StoryAnalysis.drive_asset_id == DriveAsset.id)
        .where(StoryAnalysis.status == "completed")
        .where(DriveAsset.source_folder_id == (source.folder_id if source else ""))
        .where(DriveAsset.status != "missing")
    ).all())
    reviews = db.scalars(
        select(ThumbnailReview).where(ThumbnailReview.story_analysis_id.in_(story_ids))
    ).all() if story_ids else []
    counts = {state: sum(1 for row in reviews if row.status == state)
              for state in ("queued", "running", "rechecking", "ready", "failed", "approved")}
    waiting = sum(1 for story_id in story_ids if all(r.story_analysis_id != story_id for r in reviews))
    return {
        "total": len(story_ids),
        "queue": counts["queued"] + waiting,
        "running": min(1, counts["running"] + counts["rechecking"]),
        "ready": counts["ready"],
        "failed": counts["failed"],
        "approved": counts["approved"],
        "ready_for_publishing": counts["approved"],
        "mode": "manual_review",
        "next_department": "Publishing Department (not yet connected)",
    }


@app.get("/api/thumbnail/results")
def thumbnail_results(db: Session = Depends(get_db), x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    source = db.get(DriveSource, 1)
    rows = db.execute(
        select(StoryAnalysis, DriveAsset)
        .join(DriveAsset, StoryAnalysis.drive_asset_id == DriveAsset.id)
        .where(StoryAnalysis.status.in_({"completed", "running", "failed"}))
        .where(DriveAsset.source_folder_id == (source.folder_id if source else ""))
        .where(DriveAsset.status != "missing")
        .order_by(StoryAnalysis.completed_at.desc())
        .limit(30)
    ).all()
    output = []
    for analysis, asset in rows:
        review = db.scalars(
            select(ThumbnailReview).where(ThumbnailReview.story_analysis_id == analysis.id)
        ).first()
        output.append({
            "id": review.id if review else None,
            "story_analysis_id": analysis.id,
            "filename": asset.filename,
            "status": review.status if review else "waiting",
            "error": review.error_message if review else "",
            "images": review.images_json if review else [],
            "has_final_image": bool(review and review.final_image_path and Path(review.final_image_path).is_file()),
            "completed_at": review.completed_at.isoformat() if review and review.completed_at else None,
            "approved_at": review.approved_at.isoformat() if review and review.approved_at else None,
        })
    return output


@app.post("/api/thumbnail/prepare")
def start_thumbnail_preparation(background_tasks: BackgroundTasks, db: Session = Depends(get_db),
                                x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    if db.scalars(select(ThumbnailReview).where(ThumbnailReview.status == "running")).first():
        return {"state": "running", "message": "One video's four screenshots are already being prepared."}
    source = db.get(DriveSource, 1)
    if not source or not source.folder_id:
        raise HTTPException(409, "Save a Google Drive source folder first.")
    stories = db.execute(
        select(StoryAnalysis, DriveAsset)
        .join(DriveAsset, StoryAnalysis.drive_asset_id == DriveAsset.id)
        .where(StoryAnalysis.status == "completed")
        .where(DriveAsset.source_folder_id == source.folder_id)
        .where(DriveAsset.status != "missing")
        .order_by(StoryAnalysis.completed_at.asc())
    ).all()
    added = 0
    for analysis, asset in stories:
        review = db.scalars(
            select(ThumbnailReview).where(ThumbnailReview.story_analysis_id == analysis.id)
        ).first()
        if not review:
            db.add(ThumbnailReview(story_analysis_id=analysis.id, drive_asset_id=asset.id, status="queued"))
            added += 1
        elif review.status == "failed":
            review.status = "queued"
            review.error_message = ""
            review.completed_at = None
            added += 1
    db.commit()
    queued = db.query(ThumbnailReview).filter(ThumbnailReview.status == "queued").count()
    if queued:
        background_tasks.add_task(_run_thumbnail_queue)
    return {
        "state": "queued" if queued else "complete",
        "queued": queued,
        "added": added,
        "message": "Preparing two streamer webcam references and two best-moment screenshots, one video at a time."
        if queued else "All completed videos already have screenshot references prepared.",
    }


@app.get("/api/thumbnail/{review_id}/image/{image_index}")
def thumbnail_reference_image(review_id: str, image_index: int, db: Session = Depends(get_db),
                              x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    if image_index < 0 or image_index > 3:
        raise HTTPException(404, "Reference image not found.")
    review = db.get(ThumbnailReview, review_id)
    if not review or review.status not in {"ready", "approved"}:
        raise HTTPException(404, "Thumbnail references are not ready.")
    images = review.images_json or []
    item = next((row for row in images if row.get("index") == image_index), None)
    if not item:
        raise HTTPException(404, "Reference image metadata not found.")
    path = Path(settings.storage_dir) / "thumbnail_reviews" / review_id / Path(item["image_name"]).name
    if not path.is_file():
        raise HTTPException(404, "Reference screenshot is missing from persistent storage.")
    return FileResponse(path, media_type="image/jpeg", filename=f"{review_id}-reference-{image_index + 1}.jpg")


def _recheck_story_then_thumbnail(review_id: str):
    """Re-run Gemini's full-video review (including webcam geometry), then regenerate references."""
    # Wait for the single Story Intelligence worker instead of incorrectly marking
    # this review failed when another video is already being analyzed.
    _story_worker_lock.acquire()
    db = SessionLocal()
    try:
        review = db.get(ThumbnailReview, review_id)
        if not review:
            return
        story = db.get(StoryAnalysis, review.story_analysis_id)
        asset = db.get(DriveAsset, review.drive_asset_id)
        if not story or not asset:
            review.status = "failed"
            review.error_message = "Story Intelligence or source video record is missing."
            review.completed_at = datetime.now(timezone.utc)
            db.commit()
            return
        # A thumbnail-only recheck must not demote a previously completed Story
        # Intelligence result or mark the Drive asset failed. Keep the last good
        # analysis and reference set until the replacement has succeeded.
        try:
            output = analyze_drive_video(asset)
            story.output_json = output
            story.status = "completed"
            story.error_message = ""
            story.completed_at = datetime.now(timezone.utc)
            asset.status = "analyzed"
            asset.error_message = ""
            review.status = "queued"
            review.error_message = ""
            db.commit()
        except Exception as exc:
            logger.exception("Full-video webcam placement recheck failed for %s", asset.filename)
            review.status = "failed"
            review.error_message = "Gemini full-video webcam check failed: " + str(exc)[:3000]
            review.completed_at = datetime.now(timezone.utc)
            db.commit()
            return
    finally:
        db.close()
        _story_worker_lock.release()
    _run_thumbnail_queue()
    # A Story queue request may have arrived while this recheck held the lock.
    # Its first background attempt can have exited on the busy lock, so drain it now.
    queue_db = SessionLocal()
    try:
        has_queued_stories = queue_db.query(StoryAnalysis).filter(StoryAnalysis.status == "queued").count() > 0
    finally:
        queue_db.close()
    if has_queued_stories:
        _run_story_queue()


@app.post("/api/thumbnail/{review_id}/rebuild")
def rebuild_thumbnail_references(review_id: str, background_tasks: BackgroundTasks,
                                 db: Session = Depends(get_db),
                                 x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    review = db.get(ThumbnailReview, review_id)
    if not review or review.status not in {"ready", "failed"}:
        raise HTTPException(409, "Only a ready or failed, unapproved reference set can be rebuilt.")
    if db.scalars(select(ThumbnailReview).where(ThumbnailReview.status == "running")).first():
        raise HTTPException(409, "Another video's screenshots are being prepared. Try again when it finishes.")
    if db.scalars(select(StoryAnalysis).where(StoryAnalysis.status == "running")).first():
        raise HTTPException(409, "Story Intelligence is analyzing another video. Try again when it finishes.")
    review.status = "rechecking"
    review.error_message = ""
    review.completed_at = None
    # Keep the last successful four screenshots while the replacement is built.
    # The worker swaps images_json only after all four new screenshots are ready.
    db.commit()
    background_tasks.add_task(_recheck_story_then_thumbnail, review.id)
    return {"state": "rechecking", "message": "Gemini is rechecking the full source video for the creator webcam's exact position and size. Four reference screenshots will be regenerated from those measured coordinates."}


@app.get("/api/thumbnail/{review_id}/download-all")
def download_all_thumbnail_references(review_id: str, db: Session = Depends(get_db),
                                      x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    review = db.get(ThumbnailReview, review_id)
    if not review or review.status not in {"ready", "approved"}:
        raise HTTPException(404, "Four reference screenshots are not ready.")
    images = review.images_json or []
    if len(images) != 4:
        raise HTTPException(409, "Exactly four reference screenshots are required for the ZIP download.")
    memory_file = io.BytesIO()
    folder = Path(settings.storage_dir) / "thumbnail_reviews" / review_id
    with zipfile.ZipFile(memory_file, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for index, item in enumerate(sorted(images, key=lambda row: row.get("index", 0)), start=1):
            filename = Path(item.get("image_name", "")).name
            path = folder / filename
            if not path.is_file():
                raise HTTPException(404, f"Reference screenshot {index} is missing.")
            archive.write(path, arcname=f"{index:02d}-{item.get('label','Reference').replace('/','-')}-{item.get('time','')}.jpg")
    memory_file.seek(0)
    return StreamingResponse(memory_file, media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="{review_id}-four-reference-screenshots.zip"'})

@app.post("/api/thumbnail/{review_id}/final-image")
def upload_final_thumbnail(review_id: str, file: UploadFile = File(...),
                           db: Session = Depends(get_db),
                           x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    review = db.get(ThumbnailReview, review_id)
    if not review or review.status not in {"ready", "approved"}:
        raise HTTPException(404, "Prepare the four reference screenshots before uploading a final thumbnail.")
    mime = (file.content_type or "").lower()
    extensions = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
    if mime not in extensions:
        raise HTTPException(415, "Upload a PNG, JPEG or WebP final thumbnail.")
    folder = Path(settings.storage_dir) / "thumbnail_reviews" / review_id
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / ("final-approved" + extensions[mime])
    size = 0
    try:
        with target.open("wb") as output:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > 15 * 1024 * 1024:
                    raise HTTPException(413, "Final thumbnail must be 15 MB or smaller.")
                output.write(chunk)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    review.final_image_path = str(target)
    review.final_image_mime = mime
    if review.status == "approved":
        review.status = "ready"
        review.approved_at = None
    db.commit()
    return {"uploaded": True, "message": "Final thumbnail uploaded. Review it, then approve when ready."}


@app.get("/api/thumbnail/{review_id}/final-image")
def get_final_thumbnail(review_id: str, db: Session = Depends(get_db),
                         x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    review = db.get(ThumbnailReview, review_id)
    if not review or not review.final_image_path or not Path(review.final_image_path).is_file():
        raise HTTPException(404, "No final thumbnail has been uploaded.")
    return FileResponse(review.final_image_path, media_type=review.final_image_mime or "image/png",
                        filename=f"{review_id}-final-thumbnail")


@app.post("/api/thumbnail/{review_id}/approve")
def approve_thumbnail_review(review_id: str, db: Session = Depends(get_db),
                              x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    review = db.get(ThumbnailReview, review_id)
    if not review or review.status != "ready":
        raise HTTPException(409, "Only a prepared review can be approved.")
    if len(review.images_json or []) != 4:
        raise HTTPException(409, "All four reference screenshots must be ready before approval.")
    if not review.final_image_path or not Path(review.final_image_path).is_file():
        raise HTTPException(409, "Upload the final thumbnail you created in your external design tool before approval.")
    review.status = "approved"
    review.approved_at = datetime.now(timezone.utc)
    review.error_message = ""
    db.commit()
    return {"state": "approved", "ready_for_publishing": True,
            "message": "Thumbnail approved and marked ready for the future Publishing Department. Nothing has been published."}


@app.post("/api/drive/worker/run")
def drive_worker_run(db: Session = Depends(get_db), x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    source = db.get(DriveSource, 1)
    if not source or not source.folder_id:
        raise HTTPException(409, "Select a Google Drive folder before starting the worker")
    if not settings.drive_handoff_url:
        return {
            "state": "waiting_destination",
            "scanned": False,
            "message": "Worker is installed but safely paused: the next department endpoint has not been selected. No video was downloaded, copied, or moved.",
        }
    return {
        "state": "destination_adapter_pending",
        "scanned": False,
        "message": "Destination URL is configured, but the next department handoff contract must be confirmed before any file transfer is enabled.",
    }


@app.post("/api/drive/worker/stop")
def drive_worker_stop(x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    return {"state": "idle", "message": "No background Drive worker is running."}


@app.post("/api/drive/disconnect")
def drive_disconnect(x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    Path(settings.google_drive_token_file).unlink(missing_ok=True)
    return {"disconnected": True}
