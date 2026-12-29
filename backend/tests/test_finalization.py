from pathlib import Path

from sqlalchemy import select

from app.database.models import (Base, CaptureSegment, ClipCandidate, RenderJob, StreamEvent,
                                 StreamJob, StreamSource, utc_now)
from app.database.session import make_engine, make_session_factory
from app.workflow.finalization import finish_finalizing_jobs, queue_final_renders, retry_failed_work


GOOD_REVIEW = {"editorial_review": {"state": "COMPLETED", "event_type": "action",
                "setup_clear": True, "payoff_clear": True, "menu_or_idle": False,
                "creator_reacts": True, "concrete_evidence": "The car hits a wall and stops",
                "confidence": 0.9}}


def test_capture_waits_for_analysis_and_selected_render_before_completion(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'workflow.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned", platform="local_file", capabilities={}),
                            state="DRAINING", settings={"auto_render_limit": 2})
            session.add(job)
            session.flush()
            job_id = job.id
            session.add(CaptureSegment(job_id=job_id, sequence=1, relative_path="segment.ts",
                                       source_start_seconds=0, duration_seconds=30,
                                       capture_started_at=utc_now(), analysis_state="PENDING"))
            session.add(ClipCandidate(job_id=job_id, start_seconds=0, end_seconds=30,
                                      category="multimodal_moment", score=75,
                                      score_breakdown=GOOD_REVIEW))
            session.add(StreamEvent(job_id=job_id, start_seconds=8, end_seconds=10,
                                    category="vehicle_collision",
                                    evidence={"confidence": 0.9, "visual_evidence": "Car hits a wall"}))
        assert queue_final_renders(sessions) == 0
        with sessions() as session:
            assert session.get(StreamJob, job_id).state == "DRAINING"
        with sessions.begin() as session:
            session.scalar(select(CaptureSegment).where(CaptureSegment.job_id == job_id)).analysis_state = "COMPLETED"
        assert queue_final_renders(sessions) == 1
        assert queue_final_renders(sessions) == 0
        with sessions() as session:
            job = session.get(StreamJob, job_id)
            assert job.state == "FINALISING"
            assert len(job.settings["final_render_ids"]) == 1
            render_id = job.settings["final_render_ids"][0]
            assert session.get(RenderJob, render_id).state == "QUEUED"
        assert finish_finalizing_jobs(sessions) == 0
        with sessions.begin() as session:
            session.get(RenderJob, render_id).state = "FAILED_QC"
        assert finish_finalizing_jobs(sessions) == 1
        with sessions() as session:
            assert session.get(StreamJob, job_id).state == "FAILED"
        with sessions.begin() as session:
            retry_failed_work(session, session.get(StreamJob, job_id))
        with sessions() as session:
            job = session.get(StreamJob, job_id)
            assert job.state == "FINALISING"
            replacement_id = job.settings["final_render_ids"][0]
            assert replacement_id != render_id
            assert session.get(RenderJob, replacement_id).state == "QUEUED"
        with sessions.begin() as session:
            session.get(RenderJob, replacement_id).state = "COMPLETED"
        assert finish_finalizing_jobs(sessions) == 1
        with sessions() as session:
            completed = session.get(StreamJob, job_id)
            assert completed.state == "COMPLETED"
            assert completed.settings["completed_at"]
    finally:
        engine.dispose()


def test_failed_segment_analysis_cannot_complete_capture(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'failed-workflow.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned", platform="local_file", capabilities={}),
                            state="DRAINING", settings={})
            session.add(job)
            session.flush()
            job_id = job.id
            session.add(CaptureSegment(job_id=job_id, sequence=1, relative_path="segment.ts",
                                       source_start_seconds=0, duration_seconds=30,
                                       capture_started_at=utc_now(), analysis_state="FAILED"))
        assert queue_final_renders(sessions) == 1
        with sessions() as session:
            job = session.get(StreamJob, job_id)
            assert job.state == "FAILED"
            assert "failed analysis" in job.last_error
        with sessions.begin() as session:
            retry_failed_work(session, session.get(StreamJob, job_id))
        with sessions() as session:
            assert session.get(StreamJob, job_id).state == "DRAINING"
            assert session.scalar(select(CaptureSegment).where(CaptureSegment.job_id == job_id)).analysis_state == "PENDING"
    finally:
        engine.dispose()


def test_final_renders_continue_in_bounded_batches_until_all_candidates_finish(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'batched-workflow.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned", platform="local_file", capabilities={}),
                            state="DRAINING", settings={"auto_render_limit": 2})
            session.add(job)
            session.flush()
            job_id = job.id
            session.add(CaptureSegment(job_id=job_id, sequence=1, relative_path="source.ts",
                                       source_start_seconds=0, duration_seconds=760,
                                       capture_started_at=utc_now(), analysis_state="COMPLETED"))
            for start, score, label in ((0, 50, "vehicle_collision"),
                                        (240, 90, "unexpected_escape"),
                                        (720, 70, "explosion")):
                session.add(ClipCandidate(job_id=job_id, start_seconds=start, end_seconds=start + 30,
                                          category="multimodal_moment", score=score,
                                          score_breakdown={"editorial_review": {
                                              **GOOD_REVIEW["editorial_review"],
                                              "event_type": "reveal" if label == "unexpected_escape" else "action"}}))
                session.add(StreamEvent(job_id=job_id, start_seconds=start + 8, end_seconds=start + 10,
                                        category=label,
                                        evidence={"confidence": 0.9, "visual_evidence": "Visible game event"}))
        assert queue_final_renders(sessions) == 1
        with sessions() as session:
            job = session.get(StreamJob, job_id)
            first_batch = job.settings["final_render_ids"]
            assert len(first_batch) == 2
            assert job.settings["final_render_count"] == 2
            assert [candidate.status for candidate in session.scalars(
                select(ClipCandidate).where(ClipCandidate.job_id == job_id)
                .order_by(ClipCandidate.score.desc()))] == ["AUTO_QUEUED", "AUTO_QUEUED", "PENDING"]
        with sessions.begin() as session:
            for render_id in first_batch:
                session.get(RenderJob, render_id).state = "COMPLETED"
        assert finish_finalizing_jobs(sessions) == 1
        with sessions() as session:
            job = session.get(StreamJob, job_id)
            assert job.state == "FINALISING"
            second_batch = job.settings["final_render_ids"]
            assert len(second_batch) == 1
            assert second_batch[0] not in first_batch
            assert job.settings["final_render_count"] == 3
        assert finish_finalizing_jobs(sessions) == 0
        with sessions.begin() as session:
            session.get(RenderJob, second_batch[0]).state = "COMPLETED"
        assert finish_finalizing_jobs(sessions) == 1
        with sessions() as session:
            job = session.get(StreamJob, job_id)
            assert job.state == "COMPLETED"
            assert job.settings["final_render_count"] == 3
    finally:
        engine.dispose()
