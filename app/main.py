import uuid,hashlib,secrets\nfrom fastapi.responses import FileResponse
from pathlib import Path
from datetime import datetime,timezone
from fastapi import FastAPI,Depends,HTTPException,Header,UploadFile,File
from pydantic import BaseModel,Field
from sqlalchemy.orm import Session
from sqlalchemy import select
from app.config import settings
from app.database import Base,engine,get_db
from app.models import Content,PublishJob
app=FastAPI(title=settings.app_name,version='1.0.0')
@app.on_event('startup')
def startup(): Base.metadata.create_all(bind=engine)
def owner(token):
 if not settings.ais_owner_token: raise HTTPException(503,'AIS_OWNER_TOKEN is not configured')
 if not token or not secrets.compare_digest(token,settings.ais_owner_token): raise HTTPException(401,'Owner authorization required')
class Metadata(BaseModel): title:str=Field(min_length=1,max_length=100); description:str=Field(default='',max_length=5000); tags:list[str]=Field(default_factory=list,max_length=30)
class Schedule(BaseModel): scheduled_at:datetime|None=None
@app.get('/',include_in_schema=False)\ndef dashboard(): return FileResponse('app/dashboard.html')\n@app.get('/health')
def health(): return {'status':'ok','service':'AIS AUTO'}
@app.get('/api/status')
def status(): return {'service':'AIS AUTO','platforms':['youtube'],'publish_mode':settings.publish_mode,'auto_publish_enabled':settings.auto_publish_enabled,'youtube_privacy_status':settings.youtube_privacy_status,'live_upload_enabled':settings.publish_mode=='live' and settings.auto_publish_enabled}
@app.post('/api/content')
async def upload(file:UploadFile=File(...),db:Session=Depends(get_db),x_ais_owner_token:str|None=Header(default=None)):
 owner(x_ais_owner_token); suffix=Path(file.filename or '').suffix.lower()
 if suffix not in {'.mp4','.mov','.m4v','.webm'}: raise HTTPException(400,'Unsupported video format')
 path=Path(settings.storage_dir)/(uuid.uuid4().hex+suffix); h=hashlib.sha256(); size=0
 with path.open('wb') as out:
  while chunk:=await file.read(1024*1024):
   size+=len(chunk)
   if size>2*1024*1024*1024: path.unlink(missing_ok=True); raise HTTPException(413,'Video exceeds 2 GB')
   h.update(chunk); out.write(chunk)
 row=Content(original_filename=file.filename or path.name,media_path=str(path),file_size=size); db.add(row); db.commit(); db.refresh(row)
 return {'id':row.id,'filename':row.original_filename,'size':size,'sha256':h.hexdigest(),'metadata_approved':False}
@app.put('/api/content/{cid}/metadata')
def metadata(cid:str,body:Metadata,db:Session=Depends(get_db),x_ais_owner_token:str|None=Header(default=None)):
 owner(x_ais_owner_token); row=db.get(Content,cid)
 if not row: raise HTTPException(404,'Content not found')
 row.title=body.title; row.description=body.description; row.tags=body.tags; row.metadata_approved=False; db.commit(); return {'id':cid,'metadata_approved':False,'message':'Explicit approval is still required'}
@app.post('/api/content/{cid}/approve')
def approve(cid:str,db:Session=Depends(get_db),x_ais_owner_token:str|None=Header(default=None)):
 owner(x_ais_owner_token); row=db.get(Content,cid)
 if not row: raise HTTPException(404,'Content not found')
 if not row.title.strip(): raise HTTPException(409,'Add a title first')
 row.metadata_approved=True; db.commit(); return {'id':cid,'metadata_approved':True}
@app.post('/api/content/{cid}/schedule')
def schedule(cid:str,body:Schedule,db:Session=Depends(get_db),x_ais_owner_token:str|None=Header(default=None)):
 owner(x_ais_owner_token); row=db.get(Content,cid)
 if not row: raise HTTPException(404,'Content not found')
 if not row.metadata_approved: raise HTTPException(409,'Metadata approval required')
 when=body.scheduled_at or datetime.now(timezone.utc); job=PublishJob(content_id=cid,platform='youtube',scheduled_at=when,status='queued',result_json={}); db.add(job); db.commit(); db.refresh(job)
 return {'job_id':job.id,'status':job.status,'scheduled_at':when.isoformat(),'platform':'youtube'}
@app.get('/api/jobs')
def jobs(db:Session=Depends(get_db)):
 return [{'id':j.id,'content_id':j.content_id,'platform':j.platform,'scheduled_at':j.scheduled_at,'status':j.status,'result':j.result_json} for j in db.scalars(select(PublishJob).order_by(PublishJob.created_at.desc()).limit(100)).all()]
@app.post('/api/jobs/{jid}/dry-run')
def dryrun(jid:str,db:Session=Depends(get_db),x_ais_owner_token:str|None=Header(default=None)):
 owner(x_ais_owner_token); job=db.get(PublishJob,jid)
 if not job: raise HTTPException(404,'Job not found')
 content=db.get(Content,job.content_id)
 if not content or not content.metadata_approved: raise HTTPException(409,'Approved metadata required')
 job.status='dry_run'; job.result_json={'upload_performed':False,'mode':'dry_run','checked_at':datetime.now(timezone.utc).isoformat()}; db.commit(); return {'job_id':jid,'status':'dry_run','upload_performed':False}
