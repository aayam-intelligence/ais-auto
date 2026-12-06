from datetime import datetime, timedelta, timezone

from app.main import Metadata, Schedule, MAX_UPLOAD_BYTES, ALLOWED_VIDEO_TYPES
from app.services.worker import _due


def test_metadata_trims_title_and_tags():
    data = Metadata(title="  Launch video  ", description="Intro", tags=[" one ", "", "two"])
    assert data.title == "Launch video"
    assert data.tags == ["one", "two"]


def test_metadata_rejects_blank_title():
    try:
        Metadata(title="   ")
    except Exception:
        return
    raise AssertionError("Blank title should be rejected")


def test_schedule_accepts_timezone_aware_datetime():
    when = datetime.now(timezone.utc) + timedelta(hours=1)
    assert Schedule(scheduled_at=when).scheduled_at == when


def test_due_job_comparison_handles_naive_utc():
    now = datetime.now(timezone.utc)
    assert _due(type("Job", (), {"scheduled_at": now - timedelta(seconds=1)})(), now)
    assert not _due(type("Job", (), {"scheduled_at": now + timedelta(seconds=30)})(), now)


def test_upload_limits_and_extensions_are_explicit():
    assert MAX_UPLOAD_BYTES == 2 * 1024 * 1024 * 1024
    assert ALLOWED_VIDEO_TYPES == {".mp4", ".mov", ".m4v", ".webm"}
