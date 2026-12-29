"""Explicit, bounded deletion of indexed source media after the retention period."""
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import (AuditLog, CaptureSegment, ClipCandidate, ClipProject,
                                 EditVersion, RenderJob, StreamJob, utc_now)


ATTEMPT = re.compile(r"attempt_\d{3,}")
SEGMENT = re.compile(r"segment_\d{6}\.ts")


def _segment_path(storage: Path, job_id: str, relative_path: str) -> Path:
    parts = PurePosixPath(relative_path).parts
    if (len(parts) != 5 or parts[:3] != ("streams", job_id, "source")
            or not ATTEMPT.fullmatch(parts[3]) or not SEGMENT.fullmatch(parts[4])):
        raise ValueError("Indexed segment path does not match the job's source directory")
    path = storage.joinpath(*parts)
    resolved = path.resolve()
    if not resolved.is_relative_to(storage) or resolved != path.absolute():
        raise ValueError("Indexed segment path is redirected or outside storage")
    return path


def prune_source_segments(session: Session, storage_dir: Path, job: StreamJob,
                          confirm: bool = False) -> dict:
    """Preview or delete up to 1,000 indexed source segments from one completed job."""
    if job.state != "COMPLETED":
        raise ValueError("Source cleanup requires a completed capture workflow")
    settings = job.settings or {}
    completed_at = settings.get("completed_at")
    if not isinstance(completed_at, str):
        raise ValueError("This job has no verified workflow completion timestamp")
    try:
        completed = datetime.fromisoformat(completed_at)
    except ValueError as exc:
        raise ValueError("Workflow completion timestamp is invalid") from exc
    if completed.tzinfo is None:
        completed = completed.replace(tzinfo=timezone.utc)
    days = int(settings.get("source_retention_days", 30))
    if not 1 <= days <= 3650:
        raise ValueError("Source retention period is invalid")
    eligible_at = completed + timedelta(days=days)
    if utc_now() < eligible_at:
        raise ValueError(f"Source retention period has not expired; eligible after {eligible_at.isoformat()}")
    active_render = session.scalar(select(RenderJob.id)
        .join(EditVersion, RenderJob.edit_version_id == EditVersion.id)
        .join(ClipProject, EditVersion.project_id == ClipProject.id)
        .join(ClipCandidate, ClipProject.candidate_id == ClipCandidate.id)
        .where(ClipCandidate.job_id == job.id, RenderJob.state.in_(["QUEUED", "RUNNING"]))
        .limit(1))
    if active_render:
        raise ValueError("A render still needs this job's source footage")
    storage = storage_dir.resolve()
    segments = session.scalars(select(CaptureSegment).where(
        CaptureSegment.job_id == job.id, CaptureSegment.purged_at.is_(None))
        .order_by(CaptureSegment.sequence).limit(1001)).all()
    limited = len(segments) > 1000
    candidates: list[tuple[CaptureSegment, Path, int]] = []
    missing_segments: list[CaptureSegment] = []
    missing = 0
    for segment in segments[:1000]:
        path = _segment_path(storage, job.id, segment.relative_path)
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            missing += 1
            missing_segments.append(segment)
            continue
        if not path.is_file():
            raise ValueError("Indexed source path is not a regular file")
        candidates.append((segment, path, size))
    removed = 0
    removed_bytes = 0
    if confirm:
        for segment in missing_segments:
            segment.purged_at = utc_now()
        for segment, path, size in candidates:
            try:
                path.unlink()
            except FileNotFoundError:
                missing += 1
                segment.purged_at = utc_now()
                continue
            segment.purged_at = utc_now()
            removed += 1
            removed_bytes += size
        session.add(AuditLog(actor="local_user", action="prune_source_segments",
                             entity_type="stream_job", entity_id=job.id,
                             details={"removed": removed, "bytes": removed_bytes,
                                      "retention_days": days}))
    return {"removed": confirm, "file_count": len(candidates),
            "removed_count": removed, "bytes": sum(size for _, _, size in candidates),
            "missing_count": missing, "limited": limited,
            "retention_days": days, "eligible_at": eligible_at.isoformat(),
            "paths": [str(path.relative_to(storage)) for _, path, _ in candidates[:100]]}
