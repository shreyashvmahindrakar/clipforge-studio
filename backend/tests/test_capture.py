from datetime import timedelta
from dataclasses import replace
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.core.state_machine import JobState, transition
from app.database.models import Base, CaptureSegment, StreamEvent, StreamJob, StreamSource, utc_now
from app.database.session import make_engine, make_session_factory
from app.ingestion.jobs import JobError, control_job, create_job
from app.ingestion.media_tools import executables
from app.ingestion.sources import LocalFileAdapter, SourceError, local_path
from app.workers.stream_worker import StreamWorker


def test_state_transitions_and_source_guards(tmp_path: Path) -> None:
    with pytest.raises(SourceError):
        local_path("https://example.com/stream.m3u8")
    with pytest.raises(SourceError):
        local_path("relative.mp4")
    playlist = tmp_path / "bad.m3u8"
    playlist.write_text("#EXTM3U\nhttps://example.com/segment.ts\n")
    with pytest.raises(SourceError):
        LocalFileAdapter().probe(str(playlist))
    playlist.write_text("#EXTM3U\n../private.ts\n")
    with pytest.raises(SourceError):
        LocalFileAdapter().probe(str(playlist))
    job = StreamJob(state="CREATED", settings={}, source_id="source")
    transition(job, JobState.PROBING)
    with pytest.raises(ValueError):
        transition(job, JobState.COMPLETED)


def test_recovered_live_attempt_maps_restarted_pts_after_previous_segment(tmp_path: Path) -> None:
    ffmpeg, _ = executables()
    sample = tmp_path / "live-sample.ts"
    result = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                             "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=25",
                             "-t", "2", "-c:v", "libx264", "-f", "mpegts", str(sample)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    engine = make_engine(f"sqlite:///{tmp_path / 'live-reconnect.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    storage = tmp_path / "storage"
    worker = StreamWorker(sessions, storage)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="local-live", platform="local_hls",
                                                capabilities={"is_live": True}), state="RECOVERING", settings={})
            session.add(job)
            session.flush()
            job_id = job.id
        first_dir = storage / "streams" / job_id / "source" / "attempt_001"
        second_dir = storage / "streams" / job_id / "source" / "attempt_002"
        first_dir.mkdir(parents=True)
        second_dir.mkdir(parents=True)
        first_part = first_dir / "segment_000001.part.ts"
        shutil.copy2(sample, first_part)
        worker._finalize_part(job_id, first_part, 0.0, None)
        with sessions() as session:
            first = session.scalar(select(CaptureSegment).where(CaptureSegment.job_id == job_id))
            assert first.source_start_seconds == pytest.approx(0.0)
            expected = first.source_start_seconds + first.duration_seconds
        # The second attempt has the same raw PTS origin and was renamed before a crash.
        shutil.copy2(sample, second_dir / "segment_000002.ts")
        worker._reconcile_files(job_id)
        with sessions() as session:
            segments = session.scalars(select(CaptureSegment).where(CaptureSegment.job_id == job_id)
                                       .order_by(CaptureSegment.sequence)).all()
            assert len(segments) == 2
            assert segments[1].source_start_seconds == pytest.approx(expected)
    finally:
        engine.dispose()


def test_capture_segments_and_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ffmpeg, _ = executables()
    source = tmp_path / "sample.mp4"
    result = subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-t", "6", "-c:v", "libx264", "-g", "25", "-c:a", "aac", str(source),
    ], capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr

    get_settings.cache_clear()
    monkeypatch.setenv("CLIPFORGE_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("CLIPFORGE_SEGMENT_SECONDS", "2")
    monkeypatch.setenv("CLIPFORGE_MIN_FREE_GB", "0")
    get_settings.cache_clear()
    engine = make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    from app.database.models import Base
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            with pytest.raises(JobError):
                create_job(session, str(source), False)
            job = create_job(session, str(source), True)
            job_id = job.id
        worker = StreamWorker(sessions, tmp_path / "storage")
        assert worker.run_once()
        with sessions() as session:
            job = session.get(StreamJob, job_id)
            assert job.state == "DRAINING", job.last_error
            segments = session.scalars(select(CaptureSegment).order_by(CaptureSegment.sequence)).all()
            assert len(segments) >= 2
            assert [s.sequence for s in segments] == list(range(1, len(segments) + 1))
            assert all(s.checksum_sha256 and (tmp_path / "storage" / s.relative_path).is_file() for s in segments)
            assert not list((tmp_path / "storage").rglob("*.part.ts"))

        # A stale capture is put into recovery and reconciles an already indexed file.
        with sessions.begin() as session:
            job = session.get(StreamJob, job_id)
            job.state = "CAPTURING"
            job.heartbeat_at = utc_now() - timedelta(minutes=2)
        assert worker.reconcile_stale_jobs() == 1
        with sessions() as session:
            assert session.get(StreamJob, job_id).state == "RECOVERING"
            assert len(session.scalars(select(CaptureSegment)).all()) == len(segments)
        with sessions.begin() as session:
            session.get(StreamJob, job_id).state = "COMPLETED"

        with sessions.begin() as session:
            recovered = create_job(session, str(source), True)
            recovered.state = "CAPTURING"
            recovered.capture_attempt = 1
            recovered.heartbeat_at = utc_now() - timedelta(minutes=2)
            recovered_id = recovered.id
        copied_dir = tmp_path / "storage" / "streams" / recovered_id / "source" / "attempt_001"
        copied_dir.mkdir(parents=True)
        shutil.copy2(tmp_path / "storage" / segments[0].relative_path, copied_dir / "segment_000001.ts")
        assert worker.run_once()
        with sessions() as session:
            restored = session.get(StreamJob, recovered_id)
            assert restored.state == "DRAINING", restored.last_error
            restored_segments = session.scalars(
                select(CaptureSegment).where(CaptureSegment.job_id == recovered_id).order_by(CaptureSegment.sequence)
            ).all()
            assert len(restored_segments) >= 2
            assert restored_segments[0].sequence == 1
            assert restored_segments[0].checksum_sha256 == segments[0].checksum_sha256

        with sessions.begin() as session:
            with pytest.raises(JobError, match="already complete"):
                control_job(session, recovered_id, "resume")

        real_probe = LocalFileAdapter.probe
        monkeypatch.setattr(LocalFileAdapter, "probe", lambda self, uri: replace(
            real_probe(self, uri), duration_known=True, duration_seconds=60.0))
        with sessions.begin() as session:
            incomplete_id = create_job(session, str(source), True).id
        assert worker.run_once()
        with sessions() as session:
            incomplete = session.get(StreamJob, incomplete_id)
            assert incomplete.state == "RECOVERING"
            assert "continuing from the last segment" in incomplete.last_error
        with sessions.begin() as session:
            session.get(StreamJob, incomplete_id).state = "DRAINING"
            assert control_job(session, incomplete_id, "resume").state == "RECOVERING"
    finally:
        engine.dispose()
        get_settings.cache_clear()


def test_local_live_hls_can_be_paused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ffmpeg, _ = executables()
    source_root = Path(__file__).resolve().parents[2] / "storage" / "test_sources"
    source_dir = source_root / uuid4().hex
    source_dir.mkdir(parents=True)
    playlist = source_dir / "live.m3u8"
    result = subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
        "-i", "testsrc2=size=320x180:rate=25", "-t", "5", "-c:v", "libx264", "-g", "25",
        "-f", "hls", "-hls_time", "1", "-hls_list_size", "0", "-hls_playlist_type", "event", str(playlist),
    ], capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    playlist.write_text(playlist.read_text().replace("#EXT-X-ENDLIST", ""))
    assert LocalFileAdapter().probe(str(playlist)).is_live

    monkeypatch.setenv("CLIPFORGE_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("CLIPFORGE_SEGMENT_SECONDS", "2")
    monkeypatch.setenv("CLIPFORGE_MIN_FREE_GB", "0")
    get_settings.cache_clear()
    engine = make_engine(f"sqlite:///{tmp_path / 'live.db'}")
    from app.database.models import Base
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job_id = create_job(session, str(playlist), True).id
        worker = StreamWorker(sessions, tmp_path / "storage")
        thread = threading.Thread(target=worker.run_once, daemon=True)
        thread.start()
        deadline = time.monotonic() + 15
        state = "CREATED"
        while time.monotonic() < deadline:
            with sessions() as session:
                state = session.get(StreamJob, job_id).state
            if state == "CAPTURING":
                break
            time.sleep(0.2)
        assert state == "CAPTURING"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not list((tmp_path / "storage").rglob("segment_*.part.ts")):
            time.sleep(0.2)
        with sessions.begin() as session:
            control_job(session, job_id, "pause")
        thread.join(timeout=15)
        assert not thread.is_alive()
        with sessions() as session:
            status = session.get(StreamJob, job_id)
            assert status.state == "PAUSED", status.last_error
            assert session.scalar(select(CaptureSegment).where(CaptureSegment.job_id == job_id)) is not None, [str(p) for p in (tmp_path / "storage").rglob("*")]
        with sessions.begin() as session:
            assert control_job(session, job_id, "stop").state == "DRAINING"
    finally:
        engine.dispose()
        get_settings.cache_clear()
        if source_dir.resolve().is_relative_to(source_root.resolve()):
            shutil.rmtree(source_dir)


def test_worker_process_captures_without_api(tmp_path: Path) -> None:
    ffmpeg, _ = executables()
    source = tmp_path / "independent.mp4"
    created = subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
        "-i", "testsrc2=size=160x90:rate=25", "-t", "4", "-c:v", "libx264", "-g", "25", str(source),
    ], capture_output=True, text=True, timeout=30, check=False)
    assert created.returncode == 0, created.stderr
    db = tmp_path / "independent.db"
    env = dict(os.environ, CLIPFORGE_DATABASE_URL=f"sqlite:///{db}",
               CLIPFORGE_STORAGE_DIR=str(tmp_path / "storage"), CLIPFORGE_SEGMENT_SECONDS="2", CLIPFORGE_MIN_FREE_GB="0")
    repo = Path(__file__).resolve().parents[2]
    migrated = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                              cwd=repo, env=env, capture_output=True, text=True, timeout=30, check=False)
    assert migrated.returncode == 0, migrated.stderr
    engine = make_engine(f"sqlite:///{db}")
    sessions = make_session_factory(engine)
    with sessions.begin() as session:
        path = source.resolve()
        from app.database.models import StreamSource
        job = StreamJob(source=StreamSource(source_uri=str(path), platform="local_file", capabilities={}, rights_confirmed_at=utc_now()),
                        state="CREATED", settings={"segment_seconds": 2})
        session.add(job)
        session.flush()
        job_id = job.id
    process = subprocess.Popen([sys.executable, "-m", "app.workers.stream_worker"], cwd=repo,
                               env=dict(env, PYTHONPATH=str(repo / "backend")), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 25
        state = "CREATED"
        while time.monotonic() < deadline:
            with sessions() as session:
                current = session.get(StreamJob, job_id)
                state, last_error = current.state, current.last_error
            if state in {"DRAINING", "FAILED"}:
                break
            time.sleep(0.3)
        assert state == "DRAINING", last_error
        with sessions() as session:
            assert session.scalar(select(CaptureSegment).where(CaptureSegment.job_id == job_id)) is not None
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        engine.dispose()
