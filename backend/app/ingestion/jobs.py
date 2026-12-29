"""Persistent job commands shared by API and worker."""
from datetime import datetime, timedelta, timezone
import shutil
from urllib.parse import urlsplit
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.core.state_machine import ALLOWED, JobState, transition
from app.database.models import CaptureSegment, StreamJob, StreamSource, utc_now
from app.ingestion.sources import local_path
from app.ingestion.safe_http import RemoteSourceError, validate_hls_url
from app.ingestion.youtube import canonical_youtube_url


class JobError(ValueError):
    pass


def create_job(session: Session, source_uri: str, rights_confirmed: bool,
               candidate_min_seconds: int = 25, candidate_max_seconds: int = 60) -> StreamJob:
    if not rights_confirmed:
        raise JobError("Source rights must be confirmed before capture")
    if not 5 <= candidate_min_seconds <= candidate_max_seconds <= 300:
        raise JobError("Candidate duration must be between 5 and 300 seconds, with minimum no greater than maximum")
    if source_uri.lower().startswith(("https://", "http://")):
        try:
            host = (urlsplit(source_uri).hostname or "").lower()
        except ValueError as exc:
            raise JobError("Malformed source URL") from exc
        if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}:
            canonical_source = canonical_youtube_url(source_uri)
            platform = "youtube"
        else:
            validate_hls_url(source_uri)
            canonical_source = source_uri
            platform = "direct_hls"
    else:
        path = local_path(source_uri)
        canonical_source = str(path)
        platform = "local_hls" if path.suffix.lower() == ".m3u8" else "local_file"
    settings = get_settings()
    settings.storage_dir.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(settings.storage_dir).free
    if free < settings.min_free_gb * 1024**3:
        raise JobError(f"Insufficient storage: {free // 1024**2} MiB free")
    source = StreamSource(
        source_uri=canonical_source, platform=platform,
        capabilities={}, rights_confirmed_at=utc_now(),
    )
    job = StreamJob(source=source, state=JobState.CREATED.value, settings={
        "segment_seconds": settings.segment_seconds,
        "candidate_min_seconds": candidate_min_seconds,
        "candidate_max_seconds": candidate_max_seconds,
        "auto_render_limit": settings.auto_render_limit,
        "auto_highlight_limit": settings.auto_highlight_limit,
        "source_retention_days": settings.source_retention_days,
    })
    session.add(job)
    session.flush()
    return job


def get_job(session: Session, job_id: str) -> StreamJob:
    job = session.get(StreamJob, job_id)
    if job is None:
        raise JobError("Job not found")
    return job


def list_jobs(session: Session, offset: int = 0, limit: int = 200) -> list[StreamJob]:
    return list(session.scalars(select(StreamJob).order_by(StreamJob.created_at.desc(), StreamJob.id)
                                .offset(offset).limit(limit)))


def control_job(session: Session, job_id: str, action: str) -> StreamJob:
    job = get_job(session, job_id)
    state = JobState(job.state)
    if action == "pause":
        if state not in {JobState.PROBING, JobState.WAITING_FOR_STREAM, JobState.CONNECTING, JobState.CAPTURING}:
            raise JobError(f"Cannot pause job in {state}")
        transition(job, JobState.PAUSED)
    elif action == "resume":
        if state not in {JobState.PAUSED, JobState.FAILED, JobState.DRAINING}:
            raise JobError(f"Cannot resume job in {state}")
        if state == JobState.FAILED and (job.settings or {}).get("failure_phase") in {"analysis", "render"}:
            raise JobError("Processing failed; use retry processing instead of resuming capture")
        if state == JobState.DRAINING:
            capabilities = job.source.capabilities or {}
            duration = capabilities.get("duration_seconds") if capabilities.get("duration_known") else None
            captured_end = session.scalar(select(func.max(
                CaptureSegment.source_start_seconds + CaptureSegment.duration_seconds
            )).where(CaptureSegment.job_id == job.id)) or 0.0
            if not duration or captured_end >= duration * 0.98:
                raise JobError("Capture is already complete; nothing remains to resume")
        transition(job, JobState.RECOVERING)
        job.consecutive_failures = 0
    elif action == "stop":
        if state == JobState.CREATED:
            transition(job, JobState.STOPPED)
        elif state in {JobState.WAITING_FOR_STREAM, JobState.PAUSED, JobState.RECOVERING} and job.worker_id is None:
            finish_requested_stop(session, job)
        elif JobState.STOPPING in ALLOWED[state]:
            transition(job, JobState.STOPPING)
        else:
            raise JobError(f"Cannot stop job in {state}")
    else:
        raise JobError("Unknown action")
    session.flush()
    return job


def finish_requested_stop(session: Session, job: StreamJob) -> None:
    """After media is flushed, keep captured footage moving through analysis and rendering."""
    target = JobState.DRAINING if segment_count(session, job.id) else JobState.STOPPED
    transition(job, target)
    job.worker_id = None


def segment_count(session: Session, job_id: str) -> int:
    return session.scalar(select(func.count()).select_from(CaptureSegment).where(CaptureSegment.job_id == job_id)) or 0


def worker_online(job: StreamJob) -> bool:
    if job.worker_id is None or job.heartbeat_at is None:
        return False
    stamp = job.heartbeat_at.replace(tzinfo=timezone.utc) if job.heartbeat_at.tzinfo is None else job.heartbeat_at
    return stamp > datetime.now(timezone.utc) - timedelta(seconds=30)
