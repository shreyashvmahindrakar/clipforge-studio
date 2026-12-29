from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app.database.models import (Base, CaptureSegment, ClipCandidate, StreamJob,
                                 StreamSource, utc_now)
from app.database.session import make_engine, make_session_factory
from app.rendering.source import RenderSourceError, source_parts
from app.workflow.retention import prune_source_segments


def test_source_pruning_requires_retention_and_explicit_confirmation(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'retention.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    storage = tmp_path / "storage"
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned", platform="local_file", capabilities={}),
                            state="COMPLETED", settings={
                                "source_retention_days": 30,
                                "completed_at": (utc_now() - timedelta(days=31)).isoformat()})
            session.add(job)
            session.flush()
            job_id = job.id
            relative = f"streams/{job_id}/source/attempt_001/segment_000001.ts"
            session.add(CaptureSegment(job_id=job_id, sequence=1, relative_path=relative,
                                       source_start_seconds=0, duration_seconds=2,
                                       capture_started_at=utc_now(), analysis_state="COMPLETED"))
            session.add(ClipCandidate(job_id=job_id, start_seconds=0, end_seconds=2,
                                      category="multimodal_moment", score=70))
        path = storage / relative
        path.parent.mkdir(parents=True)
        path.write_bytes(b"indexed original footage")
        unindexed = path.with_name("segment_000002.ts")
        unindexed.write_bytes(b"not in database")
        with sessions.begin() as session:
            job = session.get(StreamJob, job_id)
            preview = prune_source_segments(session, storage, job)
            assert not preview["removed"] and preview["file_count"] == 1
            assert path.is_file()
        with sessions.begin() as session:
            result = prune_source_segments(session, storage, session.get(StreamJob, job_id), confirm=True)
            assert result["removed_count"] == 1
        assert not path.exists() and unindexed.is_file()
        with sessions() as session:
            segment = session.scalar(select(CaptureSegment).where(CaptureSegment.job_id == job_id))
            assert segment.purged_at is not None
            candidate = session.scalar(select(ClipCandidate).where(ClipCandidate.job_id == job_id))
            with pytest.raises(RenderSourceError, match="pruned"):
                source_parts(session, candidate, storage)
    finally:
        engine.dispose()


def test_source_pruning_rejects_incomplete_workflow_and_early_date(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'retention-guards.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned", platform="local_file", capabilities={}),
                            state="DRAINING", settings={"completed_at": utc_now().isoformat(),
                                                        "source_retention_days": 30})
            session.add(job)
            session.flush()
            job_id = job.id
        with sessions.begin() as session:
            job = session.get(StreamJob, job_id)
            with pytest.raises(ValueError, match="completed capture workflow"):
                prune_source_segments(session, tmp_path, job, confirm=True)
            job.state = "COMPLETED"
        with sessions.begin() as session:
            with pytest.raises(ValueError, match="not expired"):
                prune_source_segments(session, tmp_path, session.get(StreamJob, job_id), confirm=True)
    finally:
        engine.dispose()


def test_source_pruning_rejects_index_path_outside_job(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'unsafe-retention.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned", platform="local_file", capabilities={}),
                            state="COMPLETED", settings={"completed_at": (utc_now() - timedelta(days=31)).isoformat(),
                                                         "source_retention_days": 30})
            session.add(job)
            session.flush()
            job_id = job.id
            session.add(CaptureSegment(job_id=job_id, sequence=1,
                                       relative_path="streams/another-job/source/attempt_001/segment_000001.ts",
                                       source_start_seconds=0, duration_seconds=2,
                                       capture_started_at=utc_now(), analysis_state="COMPLETED"))
        with sessions.begin() as session:
            with pytest.raises(ValueError, match="does not match"):
                prune_source_segments(session, tmp_path, session.get(StreamJob, job_id), confirm=True)
    finally:
        engine.dispose()
