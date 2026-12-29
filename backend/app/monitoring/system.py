"""Bounded local resource metrics and safe temporary-render cleanup."""
import os
from pathlib import Path
import time

from fastapi import APIRouter, Request
import psutil
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.config import get_settings
from app.database.models import (AuditLog, CaptureSegment, PackagingJob, PublishingJob, RenderJob, StreamJob)


router = APIRouter(prefix="/api/system", tags=["system"])
_storage_cache: dict[str, tuple[float, int, int, bool]] = {}
WORKER_MODULES = {"stream": "app.workers.stream_worker", "analysis": "app.workers.analysis_worker",
                  "render": "app.workers.render_worker", "publish": "app.workers.publish_worker",
                  "packaging": "app.workers.packaging_worker"}


def _storage_scan(root: Path) -> tuple[int, int, bool]:
    key = str(root.resolve())
    cached = _storage_cache.get(key)
    if cached and time.monotonic() - cached[0] < 30:
        return cached[1:]
    total, files = 0, 0
    stack = [root]
    truncated = False
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        try:
                            total += entry.stat(follow_symlinks=False).st_size
                            files += 1
                        except FileNotFoundError:
                            continue
                    if files >= 50_000:
                        truncated = True
                        break
        except (FileNotFoundError, PermissionError):
            continue
        if truncated:
            break
    _storage_cache[key] = (time.monotonic(), total, files, truncated)
    return total, files, truncated


def _workers() -> dict[str, int]:
    counts = {name: 0 for name in WORKER_MODULES}
    for process in psutil.process_iter(attrs=["cmdline"]):
        try:
            command = " ".join(process.info["cmdline"] or [])
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            continue
        for name, module in WORKER_MODULES.items():
            if module in command:
                counts[name] += 1
    return counts


def _state_counts(session, model) -> dict[str, int]:
    column = model.analysis_state if model is CaptureSegment else model.state
    return {state: count for state, count in session.execute(
        select(column, func.count()).group_by(column)).all()}


@router.get("/metrics")
def system_metrics(request: Request) -> dict:
    storage = get_settings().storage_dir.resolve()
    storage.mkdir(parents=True, exist_ok=True)
    disk = psutil.disk_usage(str(storage))
    memory = psutil.virtual_memory()
    bytes_used, files, truncated = _storage_scan(storage)
    with request.app.state.sessions() as session:
        states = {"capture": _state_counts(session, StreamJob),
                  "analysis": _state_counts(session, CaptureSegment),
                  "render": _state_counts(session, RenderJob),
                  "packaging": _state_counts(session, PackagingJob),
                  "publish": _state_counts(session, PublishingJob)}
    return {"cpu_percent": psutil.cpu_percent(interval=0.1),
            "memory_percent": memory.percent, "memory_available_gb": round(memory.available / 1e9, 2),
            "disk_percent": disk.percent, "disk_free_gb": round(disk.free / 1e9, 2),
            "project_storage_bytes": bytes_used, "project_storage_files": files,
            "project_storage_scan_truncated": truncated,
            "worker_processes": _workers(), "states": states}


class PruneRequest(BaseModel):
    min_age_hours: int = Field(default=24, ge=24, le=24 * 365)
    confirm: bool = False


@router.post("/prune-render-temporaries")
def prune_render_temporaries(request: Request, settings: PruneRequest) -> dict:
    """Remove only stale, regenerable render.part.mp4/source.part.mp4 files."""
    storage = get_settings().storage_dir.resolve()
    cutoff = time.time() - settings.min_age_hours * 3600
    with request.app.state.sessions.begin() as session:
        active = set(session.scalars(select(RenderJob.id).where(RenderJob.state.in_(["QUEUED", "RUNNING"]))))
        candidates: list[tuple[Path, int]] = []
        for path in (storage / "streams").glob("*/exports/*/*/*.part.mp4"):
            if path.name not in {"render.part.mp4", "source.part.mp4"} or path.parent.name in active:
                continue
            resolved = path.resolve()
            if not resolved.is_relative_to(storage) or not resolved.is_file():
                continue
            try:
                stat = resolved.stat()
            except FileNotFoundError:
                continue
            if stat.st_mtime < cutoff:
                candidates.append((resolved, stat.st_size))
            if len(candidates) >= 1000:
                break
        if settings.confirm:
            for path, _ in candidates:
                path.unlink(missing_ok=True)
            session.add(AuditLog(actor="local_user", action="prune_render_temporaries",
                                 entity_type="storage", entity_id="00000000-0000-0000-0000-000000000000",
                                 details={"files": len(candidates), "bytes": sum(size for _, size in candidates)}))
            _storage_cache.pop(str(storage), None)
        return {"removed": settings.confirm, "file_count": len(candidates),
                "bytes": sum(size for _, size in candidates),
                "paths": [str(path.relative_to(storage)) for path, _ in candidates[:100]],
                "limited": len(candidates) == 1000}
