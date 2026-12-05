import uuid
import hashlib
import secrets
from pathlib import Path
from datetime import datetime, timezone

from fastapi import FastAPI, Depends, HTTPException, Header, UploadFile, File
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from sqlalchemy import select

from app.config import settings
from app.database import Base, engine, get_db
from app.models import Content, PublishJob
from app.services.worker import run_dry_run, process_due_jobs

app = FastAPI(title=settings.app_name, version="1.1.0")

@app.on_event("startup")
def startup():
    Base.metadata.create_all(bind=engine)
    Path(settings.storage_dir).mkdir(parents=True, exist_ok=True)

def owner(token):
    if not settings.ais_owner_token:
        raise HTTPException(503, "AIS_OWNER_TOKEN is not configured")
    if not token or not secrets.compare_digest(token, settings.ais_owner_token):
        raise HTTPException(401, "Owner authorization required")

class Metadata(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=5000)
    tags: list[str] = Field(default_factory=list, max_length=30)

class Schedule(BaseModel):
    scheduled_at: datetime | None = None

@app.get("/", include_in_schema=False)
def dashboard():
    return FileResponse("app/dashboard.html")

@app.get("/health")
def health():
    return {"status": "ok", "service": "AIS AUTO"}

@app.get("/api/status")
def status():
    return {"service":"AIS AUTO","platforms":["youtube"],"publish_mode":settings.publish_mode,
            "auto_publish_enabled":settings.auto_publish_enabled,
            "youtube_privacy_status":"private",
            "live_upload_enabled":settings.publish_mode=="live" and settings.auto_publish_enabled,
            "oauth_setup":"deferred","worker":"ready","drive_cleanup":False}

@app.post("/api/content")
async def upload(file: UploadFile = File(...), db: Session = Depends(get_db),
                 x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in {".mp4", ".mov", ".m4v", ".webm"}:
        raise HTTPException(400, "Unsupported video format")
    path = Path(settings.storage_dir) / (uuid.uuid4().hex + suffix)
    digest = hashlib.sha256()
    size = 0
    try:
        with path.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > 2 * 1024 * 1024 * 1024:
                    raise HTTPException(413, "Video exceeds 2 GB")
                digest.update(chunk); out.write(chunk)
        row = Content(original_filename=file.filename or path.name, media_path=str(path), file_size=size)
        db.add(row); db.commit(); db.refresh(row)
    except Exception:
        path.unlink(missing_ok=True); raise
    finally:
        await file.close()
    return {"id":row.id,"filename":row.original_filename,"size":size,
            "sha256":digest.hexdigest(),"metadata_approved":False}

@app.put("/api/content/{cid}/metadata")
def metadata(cid: str, body: Metadata, db: Session = Depends(get_db),
             x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    row=db.get(Content,cid)
    if not row: raise HTTPException(404,"Content not found")
    row.title=body.title; row.description=body.description; row.tags=body.tags
    row.metadata_approved=False
    db.commit()
    return {"id":cid,"metadata_approved":False,"message":"Explicit approval is still required"}

@app.post("/api/content/{cid}/approve")
def approve(cid: str, db: Session = Depends(get_db),
            x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    row=db.get(Content,cid)
    if not row: raise HTTPException(404,"Content not found")
    if not row.title.strip(): raise HTTPException(409,"Add a title first")
    row.metadata_approved=True; db.commit()
    return {"id":cid,"metadata_approved":True}

@app.post("/api/content/{cid}/schedule")
def schedule(cid: str, body: Schedule, db: Session = Depends(get_db),
             x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    row=db.get(Content,cid)
    if not row: raise HTTPException(404,"Content not found")
    if not row.metadata_approved: raise HTTPException(409,"Metadata approval required")
    existing=db.scalars(select(PublishJob).where(PublishJob.content_id==cid,
        PublishJob.status.in_(["queued","processing","published","dry_run"]))).first()
    if existing: raise HTTPException(409,f"Content already has a {existing.status} publishing job")
    when=body.scheduled_at or datetime.now(timezone.utc)
    if when.tzinfo is None: when=when.replace(tzinfo=timezone.utc)
    job=PublishJob(content_id=cid,platform="youtube",scheduled_at=when,status="queued",result_json={})
    db.add(job); db.commit(); db.refresh(job)
    return {"job_id":job.id,"status":job.status,"scheduled_at":when.isoformat(),"platform":"youtube"}

@app.get("/api/jobs")
def jobs(db: Session = Depends(get_db)):
    return [{"id":j.id,"content_id":j.content_id,"platform":j.platform,"scheduled_at":j.scheduled_at,
             "status":j.status,"result":j.result_json} for j in
            db.scalars(select(PublishJob).order_by(PublishJob.created_at.desc()).limit(100)).all()]

@app.post("/api/jobs/{jid}/dry-run")
def dryrun(jid: str, db: Session = Depends(get_db),
           x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    try: return run_dry_run(db,jid)
    except LookupError as exc: raise HTTPException(404,str(exc))
    except RuntimeError as exc: raise HTTPException(409,str(exc))

@app.post("/api/worker/run")
def worker_run(db: Session = Depends(get_db),
               x_ais_owner_token: str | None = Header(default=None)):
    owner(x_ais_owner_token)
    if settings.publish_mode == "live":
        raise HTTPException(409,"Live worker execution is locked until the deferred YouTube OAuth setup is completed")
    return process_due_jobs(db, credentials_provider=None, limit=20)
