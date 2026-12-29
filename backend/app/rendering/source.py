"""Materialize a candidate's continuous source range from indexed segments."""
from dataclasses import dataclass
from pathlib import Path
import subprocess

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import CaptureSegment, ClipCandidate, StreamEvent
from app.ingestion.media_tools import MediaToolError, executables, probe_media


@dataclass(frozen=True)
class SourcePart:
    path: Path
    start: float
    end: float


class RenderSourceError(ValueError):
    pass


def source_parts(session: Session, candidate: ClipCandidate, storage_dir: Path,
                 requested_start: float | None = None, requested_end: float | None = None) -> list[SourcePart]:
    storage = storage_dir.resolve()
    requested_start = candidate.start_seconds if requested_start is None else requested_start
    requested_end = candidate.end_seconds if requested_end is None else requested_end
    if requested_start < candidate.start_seconds - 0.002 or requested_end > candidate.end_seconds + 0.002 or requested_end <= requested_start:
        raise RenderSourceError("Edit source range leaves candidate footage")
    gap = session.scalar(select(StreamEvent.id).where(
        StreamEvent.job_id == candidate.job_id,
        StreamEvent.category.in_(["capture_gap", "capture_reconnection"]),
        StreamEvent.start_seconds > requested_start,
        StreamEvent.start_seconds < requested_end).limit(1))
    if gap is not None:
        raise RenderSourceError("Candidate crosses a recorded capture gap")
    indexed = (CaptureSegment.job_id == candidate.job_id,
               CaptureSegment.analysis_state == "COMPLETED")
    predecessor = session.scalar(select(CaptureSegment).where(
        *indexed, CaptureSegment.source_start_seconds <= requested_start,
        CaptureSegment.source_start_seconds + CaptureSegment.duration_seconds > requested_start)
        .order_by(CaptureSegment.source_start_seconds.desc()).limit(1))
    following = session.scalars(select(CaptureSegment).where(
        *indexed, CaptureSegment.source_start_seconds > requested_start,
        CaptureSegment.source_start_seconds < requested_end)
        .order_by(CaptureSegment.source_start_seconds)).all()
    segments = ([predecessor] if predecessor else []) + list(following)
    covered = requested_start
    parts: list[SourcePart] = []
    for item in segments:
        if item.source_start_seconds is None or item.duration_seconds is None:
            continue
        start, end = item.source_start_seconds, item.source_start_seconds + item.duration_seconds
        if end <= covered + 0.001 or start >= requested_end:
            continue
        if start > covered + 0.1:
            raise RenderSourceError("Candidate crosses missing source footage")
        if item.purged_at is not None:
            raise RenderSourceError("Source segment was explicitly pruned after retention")
        cut_start = max(covered, start)
        cut_end = min(end, requested_end)
        path = (storage / item.relative_path).resolve()
        if not path.is_relative_to(storage) or not path.is_file():
            raise RenderSourceError("Indexed source segment is missing or outside storage")
        parts.append(SourcePart(path, cut_start - start, cut_end - start))
        covered = cut_end
        if covered >= requested_end - 0.05:
            break
    if covered < requested_end - 0.05 or not parts:
        raise RenderSourceError("Candidate source range is not fully available")
    return parts


def materialize_source(parts: list[SourcePart], destination: Path, preset: str = "veryfast") -> bool:
    """Decode, trim and concatenate to one synchronized mezzanine; return audio presence."""
    ffmpeg, _ = executables()
    streams = [probe_media(part.path).get("streams", []) for part in parts]
    videos = [next((item for item in group if item.get("codec_type") == "video"), None) for group in streams]
    if any(item is None for item in videos):
        raise RenderSourceError("Source part has no video")
    audio_flags = [any(item.get("codec_type") == "audio" for item in group) for group in streams]
    if len(set(audio_flags)) > 1:
        raise RenderSourceError("Audio stream disappears between source segments")
    has_audio = audio_flags[0]
    width, height = int(videos[0]["width"]), int(videos[0]["height"])
    width += width % 2
    height += height % 2
    filters: list[str] = []
    for index, part in enumerate(parts):
        filters.append(f"[{index}:v:0]setpts=PTS-STARTPTS,trim=start={part.start:.3f}:end={part.end:.3f},"
                       f"setpts=PTS-STARTPTS,scale={width}:{height},fps=30,format=yuv420p[v{index}]")
        if has_audio:
            filters.append(f"[{index}:a:0]asetpts=PTS-STARTPTS,atrim=start={part.start:.3f}:end={part.end:.3f},"
                           f"asetpts=PTS-STARTPTS,aresample=async=1:first_pts=0[a{index}]")
    if len(parts) > 1:
        inputs = "".join(f"[v{index}][a{index}]" if has_audio else f"[v{index}]"
                         for index in range(len(parts)))
        filters.append(f"{inputs}concat=n={len(parts)}:v=1:a={1 if has_audio else 0}"
                       f"[vout]{'[aout]' if has_audio else ''}")
        video_label, audio_label = "[vout]", "[aout]"
    else:
        video_label, audio_label = "[v0]", "[a0]"
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
    for part in parts:
        command.extend(["-i", str(part.path)])
    command.extend(["-filter_complex", ";".join(filters), "-map", video_label])
    if has_audio:
        command.extend(["-map", audio_label, "-c:a", "aac", "-b:a", "192k"])
    command.extend(["-c:v", "libx264", "-preset", preset, "-crf", "18",
                    "-movflags", "+faststart", str(destination)])
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MediaToolError(f"Source extraction failed: {exc}") from exc
    if result.returncode != 0:
        raise MediaToolError(f"Source extraction failed: {result.stderr[-1200:]}")
    return has_audio
