import uuid
from datetime import datetime,timezone
from sqlalchemy import String,Text,DateTime,ForeignKey,JSON,Integer,Boolean
from sqlalchemy.orm import Mapped,mapped_column,relationship
from app.database import Base
def utcnow(): return datetime.now(timezone.utc)
class Content(Base):
 __tablename__='content_items'
 id:Mapped[str]=mapped_column(String(36),primary_key=True,default=lambda:str(uuid.uuid4()))
 original_filename:Mapped[str]=mapped_column(String(500)); media_path:Mapped[str]=mapped_column(String(1000)); file_size:Mapped[int]=mapped_column(Integer,default=0)
 title:Mapped[str]=mapped_column(String(100),default=''); description:Mapped[str]=mapped_column(Text,default=''); tags:Mapped[list]=mapped_column(JSON,default=list); metadata_approved:Mapped[bool]=mapped_column(Boolean,default=False)
 created_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),default=utcnow)
 jobs=relationship('PublishJob',back_populates='content',cascade='all, delete-orphan')
class PublishJob(Base):
 __tablename__='publish_jobs'
 id:Mapped[str]=mapped_column(String(36),primary_key=True,default=lambda:str(uuid.uuid4())); content_id:Mapped[str]=mapped_column(ForeignKey('content_items.id'),index=True)
 platform:Mapped[str]=mapped_column(String(30),default='youtube'); scheduled_at:Mapped[datetime|None]=mapped_column(DateTime(timezone=True),nullable=True); status:Mapped[str]=mapped_column(String(30),default='queued'); result_json:Mapped[dict]=mapped_column(JSON,default=dict)
 created_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),default=utcnow); content=relationship('Content',back_populates='jobs')

class DriveSource(Base):
 __tablename__='drive_sources'
 id:Mapped[int]=mapped_column(Integer,primary_key=True,default=1)
 folder_id:Mapped[str]=mapped_column(String(255),default='')
 folder_name:Mapped[str]=mapped_column(String(500),default='')
 last_synced_at:Mapped[datetime|None]=mapped_column(DateTime(timezone=True),nullable=True)
 created_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),default=utcnow)
class DriveAsset(Base):
 __tablename__='drive_assets'
 id:Mapped[str]=mapped_column(String(36),primary_key=True,default=lambda:str(uuid.uuid4()))
 drive_file_id:Mapped[str]=mapped_column(String(255),unique=True,index=True)
 source_folder_id:Mapped[str]=mapped_column(String(255),default='')
 filename:Mapped[str]=mapped_column(String(500))
 mime_type:Mapped[str]=mapped_column(String(150),default='video/*')
 file_size:Mapped[int]=mapped_column(Integer,default=0)
 modified_at:Mapped[str]=mapped_column(String(80),default='')
 status:Mapped[str]=mapped_column(String(30),default='discovered')
 last_seen_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),default=utcnow)
 forwarded_at:Mapped[datetime|None]=mapped_column(DateTime(timezone=True),nullable=True)
 error_message:Mapped[str]=mapped_column(Text,default='')

class StoryAnalysis(Base):
 __tablename__='story_analyses'
 id:Mapped[str]=mapped_column(String(36),primary_key=True,default=lambda:str(uuid.uuid4()))
 drive_asset_id:Mapped[str]=mapped_column(ForeignKey('drive_assets.id'),unique=True,index=True)
 status:Mapped[str]=mapped_column(String(30),default='queued',index=True)
 output_json:Mapped[dict]=mapped_column(JSON,default=dict)
 error_message:Mapped[str]=mapped_column(Text,default='')
 created_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),default=utcnow)
 started_at:Mapped[datetime|None]=mapped_column(DateTime(timezone=True),nullable=True)
 completed_at:Mapped[datetime|None]=mapped_column(DateTime(timezone=True),nullable=True)


class ThumbnailReview(Base):
 __tablename__='thumbnail_reviews'
 id:Mapped[str]=mapped_column(String(36),primary_key=True,default=lambda:str(uuid.uuid4()))
 story_analysis_id:Mapped[str]=mapped_column(ForeignKey('story_analyses.id'),unique=True,index=True)
 drive_asset_id:Mapped[str]=mapped_column(ForeignKey('drive_assets.id'),index=True)
 status:Mapped[str]=mapped_column(String(30),default='queued',index=True)
 images_json:Mapped[list]=mapped_column(JSON,default=list)
 final_image_path:Mapped[str]=mapped_column(String(1200),default='')
 final_image_mime:Mapped[str]=mapped_column(String(100),default='')
 error_message:Mapped[str]=mapped_column(Text,default='')
 created_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),default=utcnow)
 completed_at:Mapped[datetime|None]=mapped_column(DateTime(timezone=True),nullable=True)
 approved_at:Mapped[datetime|None]=mapped_column(DateTime(timezone=True),nullable=True)
