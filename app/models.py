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
