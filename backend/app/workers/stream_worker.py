"""Independent, restartable single-job capture worker.

Run multiple instances to process multiple simultaneous jobs. SQLite claims are atomic.
"""
from collections import deque
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.core.logging import configure_logging
from app.core.state_machine import JobState, transition
from app.database.models import CaptureSegment, StreamEvent, StreamJob, utc_now
from app.database.session import make_engine, make_session_factory
from app.ingestion.media_tools import MediaToolError, executables, media_timing
from app.ingestion.hls_mirror import RemoteHlsMirror
from app.ingestion.safe_http import RemoteSourceError
from app.ingestion.sources import LocalFileAdapter, SourceError
from app.ingestion.youtube import YouTubeSourceAdapter
from app.ingestion.jobs import finish_requested_stop

log = logging.getLogger(__name__)
PART_PATTERN = re.compile(r"^segment_(\d{6})\.part\.ts$")
FINAL_PATTERN = re.compile(r"^segment_(\d{6})\.ts$")


class CaptureError(RuntimeError):
    pass


def _aware(stamp: datetime | None) -> datetime | None:
    if stamp is None:
        return None
    return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp


class StreamWorker:
    def __init__(self, sessions: sessionmaker[Session], storage_dir: Path, worker_id: str | None = None):
        self.sessions = sessions
        self.storage_dir = storage_dir.resolve()
        self.worker_id = worker_id or f"{os.getpid()}-{uuid4().hex[:8]}"

    def reconcile_stale_jobs(self) -> int:
        cutoff = utc_now() - timedelta(seconds=30)
        with self.sessions.begin() as session:
            result = session.execute(
                update(StreamJob)
                .where(StreamJob.state.in_([JobState.PROBING.value, JobState.CONNECTING.value, JobState.CAPTURING.value]))
                .where((StreamJob.heartbeat_at < cutoff) | (StreamJob.heartbeat_at.is_(None)))
                .values(state=JobState.RECOVERING.value, worker_id=None, last_error="Worker heartbeat expired")
            )
            return result.rowcount

    def claim_next(self) -> str | None:
        with self.sessions.begin() as session:
            ids = session.scalars(
                select(StreamJob.id)
                .where(StreamJob.state.in_([JobState.CREATED.value, JobState.RECOVERING.value, JobState.WAITING_FOR_STREAM.value]))
                .order_by(StreamJob.created_at)
                .limit(10)
            ).all()
            for job_id in ids:
                result = session.execute(
                    update(StreamJob)
                    .where(StreamJob.id == job_id)
                    .where(StreamJob.state.in_([JobState.CREATED.value, JobState.RECOVERING.value, JobState.WAITING_FOR_STREAM.value]))
                    .values(state=JobState.PROBING.value, worker_id=self.worker_id, heartbeat_at=utc_now())
                )
                if result.rowcount == 1:
                    return job_id
        return None

    def run_once(self) -> bool:
        self.reconcile_stale_jobs()
        job_id = self.claim_next()
        if job_id is None:
            return False
        heartbeat_stop = threading.Event()
        heartbeat_thread = threading.Thread(target=self._heartbeat_loop, args=(job_id, heartbeat_stop), daemon=True)
        heartbeat_thread.start()
        try:
            self._run_job(job_id)
        except (CaptureError, SourceError, RemoteSourceError, MediaToolError, OSError, subprocess.SubprocessError) as exc:
            log.exception("Capture job %s failed", job_id)
            with self.sessions.begin() as session:
                job = session.get(StreamJob, job_id)
                if job and job.state not in {JobState.STOPPED.value, JobState.COMPLETED.value}:
                    job.last_error = str(exc)[:2000]
                    if job.state == JobState.STOPPING.value:
                        finish_requested_stop(session, job)
                    elif job.state != JobState.PAUSED.value:
                        transition(job, JobState.FAILED)
                    job.worker_id = None
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=6)
        return True

    def _heartbeat_loop(self, job_id: str, stop: threading.Event) -> None:
        while not stop.wait(5):
            try:
                with self.sessions.begin() as session:
                    session.execute(
                        update(StreamJob).where(StreamJob.id == job_id, StreamJob.worker_id == self.worker_id)
                        .where(StreamJob.state.in_([JobState.PROBING.value, JobState.CONNECTING.value, JobState.CAPTURING.value]))
                        .values(heartbeat_at=utc_now())
                    )
            except Exception:
                log.exception("Failed to update worker heartbeat for %s", job_id)

    def run_forever(self) -> None:
        log.info("Stream worker started: %s", self.worker_id)
        while True:
            self.run_once()
            time.sleep(2)

    def _run_job(self, job_id: str) -> None:
        adapter = LocalFileAdapter()
        self._reconcile_files(job_id)
        with self.sessions() as session:
            job = session.get(StreamJob, job_id)
            if job is None:
                return
            source_uri = job.source.source_uri
            source_platform = job.source.platform
        remote = source_platform == "direct_hls"
        youtube = source_platform.startswith("youtube")
        youtube_adapter = YouTubeSourceAdapter() if youtube else None
        mirror = RemoteHlsMirror(
            source_uri, self.storage_dir / "streams" / job_id / "remote_mirror" / uuid4().hex
        ) if remote else None
        try:
            probe = (mirror.probe() if mirror else youtube_adapter.probe(source_uri)
                     if youtube_adapter else adapter.probe(source_uri))
        except (SourceError, RemoteSourceError) as exc:
            with self.sessions.begin() as session:
                job = session.get(StreamJob, job_id)
                waiting = ("no segments yet" in str(exc).lower() or "http 404" in str(exc).lower()
                           or "http 503" in str(exc).lower() or "not playable yet" in str(exc).lower())
                local_playlist = not remote and not youtube and Path(source_uri).suffix.lower() == ".m3u8"
                if job and job.state == JobState.PROBING.value and (local_playlist or (remote and waiting) or (youtube and waiting)):
                    job.last_error = str(exc)[:2000]
                    transition(job, JobState.WAITING_FOR_STREAM)
                    job.worker_id = None
                    if mirror and not any(mirror.directory.iterdir()):
                        mirror.directory.rmdir()
                    return
            raise
        with self.sessions.begin() as session:
            job = session.get(StreamJob, job_id)
            if job.state != JobState.PROBING.value:
                if job.state == JobState.STOPPING.value:
                    finish_requested_stop(session, job)
                else:
                    job.worker_id = None
                return
            job.source.capabilities = probe.capabilities()
            job.source.platform = probe.platform
            job.last_error = None
            transition(job, JobState.CONNECTING)
            job.capture_attempt += 1
            attempt = job.capture_attempt
            last = session.scalar(
                select(CaptureSegment).where(CaptureSegment.job_id == job_id).order_by(CaptureSegment.sequence.desc()).limit(1)
            )
            source_root = self.storage_dir / "streams" / job_id / "source"
            incomplete_sequences = [int(match.group(1)) for path in source_root.rglob("segment_*.incomplete.ts")
                                    if (match := re.fullmatch(r"segment_(\d{6})\.incomplete\.ts", path.name))]
            next_sequence = max([0 if last is None else last.sequence, *incomplete_sequences]) + 1
            # Each capture attempt gets its own media PTS origin. Map that origin
            # onto the end of the indexed timeline, including a live reconnect.
            resume_seconds = 0.0 if last is None else (last.source_start_seconds or 0.0) + (last.duration_seconds or 0.0)
            previous_capture = _aware(last.capture_started_at) if last else None
            if probe.is_live and previous_capture:
                session.add(StreamEvent(
                    job_id=job_id, start_seconds=resume_seconds, end_seconds=resume_seconds,
                    category="capture_reconnection",
                    evidence={"previous_capture_at": previous_capture.isoformat(), "resumed_at": utc_now().isoformat(), "gap_duration_unknown": True},
                ))
        attempt_dir = self.storage_dir / "streams" / job_id / "source" / f"attempt_{attempt:03d}"
        attempt_dir.mkdir(parents=True, exist_ok=False)
        ffmpeg, _ = executables()
        input_args = (youtube_adapter.capture_input(source_uri, resume_seconds) if youtube_adapter
                      else adapter.capture_input(str(mirror.playlist_path) if mirror else source_uri))
        if resume_seconds and not probe.is_live and youtube_adapter is None:
            input_args = ["-ss", f"{resume_seconds:.3f}", *input_args]
        audio_map = youtube_adapter.audio_map if youtube_adapter else "0:a?"
        command = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-n", *input_args,
            "-map", "0:v:0", "-map", audio_map, "-c", "copy", "-f", "segment",
            "-segment_time", str(get_settings().segment_seconds), "-segment_format", "mpegts",
            "-segment_start_number", str(next_sequence),
            str(attempt_dir / "segment_%06d.part.ts"),
        ]
        log.info("Starting capture for job %s attempt %s", job_id, attempt)
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if mirror:
            mirror.start()
        errors: deque[str] = deque(maxlen=25)
        threading.Thread(target=self._read_errors, args=(process, errors), daemon=True).start()
        with self.sessions.begin() as session:
            job = session.get(StreamJob, job_id)
            if job.state == JobState.CONNECTING.value:
                transition(job, JobState.CAPTURING)
        stopped_by_user = False
        last_heartbeat = 0.0
        base_pts: float | None = None
        try:
            while process.poll() is None:
                time.sleep(0.25)
                now = time.monotonic()
                if now - last_heartbeat >= 2:
                    with self.sessions.begin() as session:
                        job = session.get(StreamJob, job_id)
                        if job.state in {JobState.PAUSED.value, JobState.STOPPING.value}:
                            stopped_by_user = True
                        else:
                            job.heartbeat_at = utc_now()
                    last_heartbeat = now
                if stopped_by_user:
                    self._graceful_stop(process)
                    break
                if mirror and mirror.error:
                    self._graceful_stop(process)
                    break
                parts = sorted(attempt_dir.glob("segment_*.part.ts"))
                for part in parts[:-1]:
                    try:
                        base_pts = self._finalize_part(job_id, part, resume_seconds, base_pts)
                    except MediaToolError:
                        # An open segment can appear before its writer has finished flushing.
                        continue
                if shutil.disk_usage(self.storage_dir).free < get_settings().min_free_gb * 1024**3:
                    with self.sessions.begin() as session:
                        job = session.get(StreamJob, job_id)
                        if job.state == JobState.CAPTURING.value:
                            transition(job, JobState.PAUSED)
                            job.last_error = "Capture paused: free disk space below configured minimum"
                    stopped_by_user = True
                    self._graceful_stop(process)
                    break
        finally:
            if mirror:
                mirror.stop()
            if process.poll() is None:
                self._graceful_stop(process)
            for part in sorted(attempt_dir.glob("segment_*.part.ts")):
                try:
                    base_pts = self._finalize_part(job_id, part, resume_seconds, base_pts)
                except MediaToolError as exc:
                    self._mark_incomplete(job_id, part, exc)
        if errors:
            log.warning("FFmpeg messages for %s: %s", job_id, " | ".join(errors)[-2000:])
        captured_count = sum(1 for path in attempt_dir.glob("segment_*.ts") if FINAL_PATTERN.fullmatch(path.name))
        with self.sessions.begin() as session:
            job = session.get(StreamJob, job_id)
            job.worker_id = None
            if job.state == JobState.STOPPING.value:
                finish_requested_stop(session, job)
            elif job.state == JobState.PAUSED.value:
                pass
            elif mirror and mirror.error:
                job.last_error = mirror.error[:2000]
                job.consecutive_failures = 1 if captured_count else job.consecutive_failures + 1
                transition(job, JobState.RECOVERING if (probe.is_live or youtube) and job.consecutive_failures < 5 else JobState.FAILED)
            elif process.returncode == 0 and captured_count:
                captured_end = session.scalar(select(func.max(
                    CaptureSegment.source_start_seconds + CaptureSegment.duration_seconds
                )).where(CaptureSegment.job_id == job_id)) or 0.0
                known_duration = probe.duration_seconds if probe.duration_known and not probe.is_live else None
                if known_duration and captured_end < known_duration * 0.98:
                    # A clean FFmpeg exit is not proof that a long replay was fully served.
                    job.consecutive_failures = (0 if captured_count >= 2
                                                else job.consecutive_failures + 1)
                    job.last_error = (f"Replay capture stopped at {captured_end:.1f} of "
                                      f"{known_duration:.1f} seconds; continuing from the last segment")
                    transition(job, JobState.RECOVERING if job.consecutive_failures < 5
                               else JobState.FAILED)
                else:
                    transition(job, JobState.DRAINING)
                    job.consecutive_failures = 0
                    gaps = session.scalar(select(StreamEvent.id).where(StreamEvent.job_id == job_id, StreamEvent.category == "capture_gap").limit(1))
                    job.last_error = "Capture completed with missing or invalid footage; inspect capture events" if gaps else None
            elif process.returncode == 0 and probe.is_live:
                job.last_error = "Live source produced no usable segments"
                transition(job, JobState.WAITING_FOR_STREAM)
            else:
                job.last_error = "\n".join(errors)[-2000:] or ("No usable segments were captured" if process.returncode == 0 else f"FFmpeg exited {process.returncode}")
                job.consecutive_failures = 1 if captured_count else job.consecutive_failures + 1
                transition(job, JobState.RECOVERING if (probe.is_live or youtube) and job.consecutive_failures < 5 else JobState.FAILED)

    @staticmethod
    def _read_errors(process: subprocess.Popen, errors: deque[str]) -> None:
        assert process.stderr is not None
        for line in process.stderr:
            errors.append(re.sub(r"https?://\S+", "[URL]", line.decode(errors="replace")).strip())

    @staticmethod
    def _graceful_stop(process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        try:
            if process.stdin:
                process.stdin.write(b"q\n")
                process.stdin.flush()
            process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    def _finalize_part(self, job_id: str, part: Path, resume_seconds: float, base_pts: float | None) -> float | None:
        match = PART_PATTERN.fullmatch(part.name)
        if match is None:
            return base_pts
        sequence = int(match.group(1))
        final = part.with_name(f"segment_{sequence:06d}.ts")
        if final.exists():
            raise CaptureError(f"Refusing to overwrite segment {final}")
        start_pts, duration = media_timing(part)
        part.replace(final)
        if base_pts is None:
            base_pts = start_pts if start_pts is not None else 0.0
        source_start = resume_seconds + max(0.0, (start_pts if start_pts is not None else base_pts) - base_pts)
        checksum = hashlib.sha256()
        with final.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(block)
        with self.sessions.begin() as session:
            if session.scalar(select(CaptureSegment.id).where(CaptureSegment.job_id == job_id, CaptureSegment.sequence == sequence)):
                return base_pts
            previous = session.scalar(
                select(CaptureSegment).where(CaptureSegment.job_id == job_id).order_by(CaptureSegment.sequence.desc()).limit(1)
            )
            if previous and sequence != previous.sequence + 1:
                session.add(StreamEvent(job_id=job_id, start_seconds=source_start or 0.0,
                                        end_seconds=source_start or 0.0, category="capture_gap",
                                        evidence={"expected_sequence": previous.sequence + 1, "actual_sequence": sequence}))
            session.add(CaptureSegment(
                job_id=job_id, sequence=sequence, relative_path=final.relative_to(self.storage_dir).as_posix(),
                source_start_seconds=source_start, duration_seconds=duration,
                capture_started_at=datetime.fromtimestamp(final.stat().st_ctime, timezone.utc), checksum_sha256=checksum.hexdigest(),
            ))
        return base_pts

    def _mark_incomplete(self, job_id: str, part: Path, error: MediaToolError) -> None:
        match = PART_PATTERN.fullmatch(part.name)
        if match is None:
            return
        sequence = int(match.group(1))
        incomplete = part.with_name(f"segment_{sequence:06d}.incomplete.ts")
        if incomplete.exists():
            raise CaptureError(f"Refusing to overwrite incomplete segment {incomplete}")
        part.replace(incomplete)
        with self.sessions.begin() as session:
            previous = session.scalar(
                select(CaptureSegment).where(CaptureSegment.job_id == job_id).order_by(CaptureSegment.sequence.desc()).limit(1)
            )
            position = 0.0 if previous is None else (previous.source_start_seconds or 0.0) + (previous.duration_seconds or 0.0)
            session.add(StreamEvent(
                job_id=job_id, start_seconds=position, end_seconds=position, category="capture_gap",
                evidence={"sequence": sequence, "reason": str(error), "relative_path": incomplete.relative_to(self.storage_dir).as_posix()},
            ))
        log.warning("Incomplete capture segment %s: %s", incomplete, error)

    def _reconcile_files(self, job_id: str) -> None:
        root = self.storage_dir / "streams" / job_id / "source"
        if not root.exists():
            return
        with self.sessions() as session:
            indexed = set(session.scalars(select(CaptureSegment.sequence).where(CaptureSegment.job_id == job_id)))
        def resume_position() -> float:
            with self.sessions() as session:
                previous = session.scalar(
                    select(CaptureSegment).where(CaptureSegment.job_id == job_id)
                    .order_by(CaptureSegment.sequence.desc()).limit(1)
                )
                return 0.0 if previous is None else (previous.source_start_seconds or 0.0) + (previous.duration_seconds or 0.0)
        for attempt in sorted(root.glob("attempt_*")):
            for part in sorted(attempt.glob("segment_*.part.ts")):
                match = PART_PATTERN.fullmatch(part.name)
                if match and int(match.group(1)) not in indexed:
                    try:
                        self._finalize_part(job_id, part, resume_position(), None)
                        indexed.add(int(match.group(1)))
                    except MediaToolError as exc:
                        self._mark_incomplete(job_id, part, exc)
            for final in sorted(attempt.glob("segment_*.ts")):
                match = FINAL_PATTERN.fullmatch(final.name)
                if match and int(match.group(1)) not in indexed:
                    # A crash may occur after rename but before the database commit.
                    part = final.with_name(f"segment_{match.group(1)}.part.ts")
                    final.replace(part)
                    self._finalize_part(job_id, part, resume_position(), None)
                    indexed.add(int(match.group(1)))


def main() -> None:
    configure_logging(get_settings().log_level)
    engine = make_engine()
    worker = StreamWorker(make_session_factory(engine), get_settings().storage_dir)
    try:
        worker.run_forever()
    except KeyboardInterrupt:
        log.info("Stream worker interrupted")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
