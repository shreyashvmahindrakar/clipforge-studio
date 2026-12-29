from pathlib import Path
import base64
import subprocess
from datetime import timedelta

from sqlalchemy import select

from app.config import get_settings
from app.database.models import (Base, CaptureSegment, ClipCandidate, StreamEvent,
                                 StreamJob, StreamSource, utc_now)
from app.database.session import make_engine, make_session_factory
from app.intelligence.editorial_review import (StoryJudgment, _audio_for_candidate,
                                               review_targets)
from app.intelligence.highlights import select_highlights
from app.ingestion.media_tools import executables, probe_media
from app.workflow.finalization import finish_finalizing_jobs, queue_final_renders
from app.workers.analysis_worker import scout_due


def _candidate(start: float, score: float = 80) -> ClipCandidate:
    return ClipCandidate(id=f"candidate-{start}", job_id="job", start_seconds=start,
                         end_seconds=start + 30, category="multimodal_moment",
                         score=score, score_breakdown={})


def _good_review(event_type: str = "action") -> dict:
    return {"state": "COMPLETED", "event_type": event_type, "setup_clear": True,
            "payoff_clear": True, "menu_or_idle": False, "creator_reacts": True,
            "concrete_evidence": "The character reacts to a visible outcome",
            "confidence": 0.9}


def _event(start: float, category: str, confidence: float = 0.9) -> StreamEvent:
    return StreamEvent(job_id="job", start_seconds=start, end_seconds=start + 2,
                       category=category, evidence={"confidence": confidence,
                                                    "visual_evidence": "A visible event occurs"})


def _segment(start: float, duration: float) -> CaptureSegment:
    return CaptureSegment(job_id="job", sequence=int(start) + 1,
                          relative_path="source.ts", source_start_seconds=start,
                          duration_seconds=duration, capture_started_at=utc_now(),
                          analysis_state="COMPLETED")


def test_activity_alone_is_not_a_highlight_and_menu_blocks_event() -> None:
    generic, action, menu = [_candidate(at) for at in (0, 240, 480)]
    action.score_breakdown = {"editorial_review": _good_review()}
    menu.score_breakdown = {"editorial_review": _good_review()}
    events = [_event(248, "vehicle_collision"), _event(488, "unexpected_reveal"),
              _event(490, "menu_navigation")]
    result = select_highlights([generic, action, menu], events, [], [_segment(0, 600)], None)
    assert result.selected_ids == [action.id]
    assert result.rejected[generic.id] == "whole_moment_review_required"
    assert result.rejected[menu.id] == "menu_loading_or_idle"


def test_three_frame_event_label_alone_does_not_auto_render() -> None:
    candidate = _candidate(20)
    result = select_highlights([candidate], [_event(28, "unexpected_reveal")],
                               [], [_segment(0, 100)], None)
    assert result.selected_ids == []
    assert result.rejected[candidate.id] == "whole_moment_review_required"


def test_dialogue_needs_original_audio_evidence() -> None:
    candidate = _candidate(20)
    candidate.score_breakdown = {"editorial_review": _good_review("dialogue")}
    result = select_highlights([candidate], [], [], [_segment(0, 100)], None)
    assert result.selected_ids == []
    assert result.rejected[candidate.id] == "editorial_review_found_no_complete_event"
    candidate.score_breakdown["editorial_review"]["audio_available"] = True
    candidate.score_breakdown["editorial_review"]["dialogue_clear"] = True
    candidate.score_breakdown["editorial_review"]["key_line"] = "What happened to the car?"
    assert select_highlights([candidate], [], [], [_segment(0, 100)], None).selected_ids == [candidate.id]


def test_story_review_can_find_later_event_and_reject_weak_semantic_label() -> None:
    weak = _candidate(0, 99)
    strong = _candidate(700, 72)
    weak.score_breakdown = {"editorial_review": {
        "state": "COMPLETED", "event_type": "none", "setup_clear": False,
        "payoff_clear": False, "menu_or_idle": True, "confidence": 0.95}}
    strong.score_breakdown = {"editorial_review": {
        "state": "COMPLETED", "event_type": "reveal", "setup_clear": True,
        "payoff_clear": True, "menu_or_idle": False, "creator_reacts": True,
        "concrete_evidence": "A character opens a door and reveals a crashed car",
        "confidence": 0.92}}
    result = select_highlights([weak, strong], [_event(8, "vehicle_collision")],
                               [], [_segment(0, 1000)], None)
    assert result.selected_ids == [strong.id]
    assert result.rejected[weak.id] == "editorial_review_found_no_complete_event"


def test_incomplete_known_recording_blocks_automatic_selection() -> None:
    candidate = _candidate(10)
    result = select_highlights([candidate], [_event(18, "vehicle_collision")],
                               [], [_segment(0, 100)], 1000)
    assert result.selected_ids == []
    assert result.reason == "source_incomplete"
    assert result.coverage_fraction == 0.1


def test_review_targets_span_timeline_before_filling_by_score() -> None:
    candidates = [_candidate(at, score=100 - at / 500)
                  for at in (0, 40, 1000, 1040, 2000, 2040, 3000, 3040)]
    chosen = review_targets(candidates, source_end=4000, budget=4)
    starts = {next(item.start_seconds for item in candidates if item.id == key) for key in chosen}
    assert starts == {0, 1000, 2000, 3000}


def test_review_scout_prefers_specific_event_over_generic_motion_in_same_chapter() -> None:
    generic = _candidate(100, 92)
    event = _candidate(140, 75)
    event.score_breakdown = {"semantic_anchor": True}
    chosen = review_targets([generic, event], source_end=1000, budget=1)
    assert chosen == [event.id]


def test_review_scout_considers_dialogue_over_generic_motion() -> None:
    generic = _candidate(100, 90)
    dialogue = _candidate(140, 75)
    dialogue.score_breakdown = {"dialogue_anchor": True}
    assert review_targets([generic, dialogue], source_end=1000, budget=1) == [dialogue.id]


def test_gemini_scout_calls_are_spread_across_the_recording() -> None:
    assert scout_due(1, 0, 30, 600)
    assert not scout_due(2, 30, 30, 600)
    assert not scout_due(20, 570, 30, 600)
    assert scout_due(21, 600, 30, 600)


def test_story_review_extracts_only_candidate_audio(tmp_path: Path) -> None:
    ffmpeg, _ = executables()
    source = tmp_path / "clip.ts"
    result = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                             "-f", "lavfi", "-i", "color=size=160x90:rate=25:duration=4",
                             "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                             "-c:v", "libx264", "-c:a", "aac", "-f", "mpegts", str(source)],
                            capture_output=True, timeout=30)
    assert result.returncode == 0
    candidate = ClipCandidate(job_id="job", start_seconds=0.5, end_seconds=3.5,
                              category="gaming_action", score=80)
    segment = _segment(0, 4)
    segment.relative_path = "clip.ts"
    encoded = _audio_for_candidate(tmp_path, candidate, [segment])
    assert encoded is not None
    audio = tmp_path / "review.mp3"
    audio.write_bytes(base64.b64decode(encoded))
    assert 2.8 <= float(probe_media(audio)["format"]["duration"]) <= 3.3


def test_finalizer_keeps_partial_recording_for_review_without_rendering(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'partial.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned", platform="local_file",
                                                capabilities={"duration_known": True, "duration_seconds": 1000}),
                            state="DRAINING", settings={})
            session.add(job)
            session.flush()
            job_id = job.id
            session.add(CaptureSegment(job_id=job_id, sequence=1, relative_path="source.ts",
                                       source_start_seconds=0, duration_seconds=100,
                                       capture_started_at=utc_now(), analysis_state="COMPLETED"))
            session.add(ClipCandidate(job_id=job_id, start_seconds=10, end_seconds=40,
                                      category="gaming_action", score=90))
            session.add(StreamEvent(job_id=job_id, start_seconds=18, end_seconds=20,
                                    category="vehicle_collision",
                                    evidence={"confidence": 0.9, "visual_evidence": "A crash"}))
        assert queue_final_renders(sessions) == 1
        with sessions() as session:
            job = session.get(StreamJob, job_id)
            assert job.settings["highlight_selection"]["reason"] == "source_incomplete"
            assert session.scalar(select(ClipCandidate)).status == "REVIEW_ONLY"
            assert job.settings["final_render_ids"] == []
        assert finish_finalizing_jobs(sessions) == 1
        with sessions() as session:
            assert session.get(StreamJob, job_id).state == "COMPLETED"
    finally:
        engine.dispose()


def test_gemini_story_review_persists_verdict_without_real_network(tmp_path: Path, monkeypatch) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'review.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned", platform="local_file", capabilities={}),
                            state="DRAINING", settings={})
            session.add(job)
            session.flush()
            job_id = job.id
            session.add(CaptureSegment(job_id=job_id, sequence=1, relative_path="source.ts",
                                       source_start_seconds=0, duration_seconds=60,
                                       capture_started_at=utc_now(), analysis_state="COMPLETED"))
            session.add(ClipCandidate(job_id=job_id, start_seconds=10, end_seconds=40,
                                      category="multimodal_moment", score=80, score_breakdown={}))

        class FakeGemini:
            last_error = None

            def __init__(self, *_args):
                pass

            def ready(self):
                return True

            def generate(self, _parts, _schema, max_output_tokens=500):
                assert max_output_tokens == 500
                return StoryJudgment(event_type="reveal", setup_clear=True, payoff_clear=True,
                                     menu_or_idle=False, creator_reacts=True,
                                     summary="The door reveals a crash",
                                     concrete_evidence="The character opens a door onto a wrecked car",
                                     confidence=0.9)

        monkeypatch.setenv("CLIPFORGE_VISION_PROVIDER", "gemini")
        get_settings.cache_clear()
        monkeypatch.setattr("app.intelligence.editorial_review.GeminiJsonClient", FakeGemini)
        monkeypatch.setattr("app.intelligence.editorial_review._review_parts",
                            lambda *_args: [{"text": "frames"}])
        assert queue_final_renders(sessions) == 0
        assert queue_final_renders(sessions) == 1
        with sessions() as session:
            job = session.get(StreamJob, job_id)
            candidate = session.scalar(select(ClipCandidate))
            assert job.settings["editorial_review"]["state"] == "DONE"
            assert job.settings["editorial_review"]["reviewed_count"] == 1
            assert candidate.status == "AUTO_QUEUED"
            assert candidate.score_breakdown["editorial_review"]["event_type"] == "reveal"
    finally:
        get_settings.cache_clear()
        engine.dispose()


def test_transient_story_model_failure_waits_before_retry(tmp_path: Path, monkeypatch) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'retry.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned", platform="local_file", capabilities={}),
                            state="DRAINING", settings={})
            session.add(job)
            session.flush()
            job_id = job.id
            session.add(CaptureSegment(job_id=job_id, sequence=1, relative_path="source.ts",
                                       source_start_seconds=0, duration_seconds=60,
                                       capture_started_at=utc_now(), analysis_state="COMPLETED"))
            session.add(ClipCandidate(job_id=job_id, start_seconds=10, end_seconds=40,
                                      category="multimodal_moment", score=80, score_breakdown={}))

        class UnavailableGemini:
            calls = 0
            last_error = "temporary_service_failure"

            def __init__(self, *_args):
                pass

            def ready(self):
                return True

            def generate(self, *_args, **_kwargs):
                self.__class__.calls += 1
                return None

        monkeypatch.setenv("CLIPFORGE_VISION_PROVIDER", "gemini")
        get_settings.cache_clear()
        monkeypatch.setattr("app.intelligence.editorial_review.GeminiJsonClient", UnavailableGemini)
        monkeypatch.setattr("app.intelligence.editorial_review._review_parts",
                            lambda *_args: [{"text": "frames"}])
        assert queue_final_renders(sessions) == 0
        assert queue_final_renders(sessions) == 0
        with sessions() as session:
            job = session.get(StreamJob, job_id)
            candidate = session.scalar(select(ClipCandidate))
            assert job.settings["editorial_review"]["state"] == "RUNNING"
            assert job.settings["editorial_review"]["failure_attempts"] == 1
            assert job.settings["editorial_review"]["retry_at"]
            assert candidate.status == "PENDING"
            assert "editorial_review" not in candidate.score_breakdown
        assert UnavailableGemini.calls == 1
        for attempt in (2, 3):
            with sessions.begin() as session:
                job = session.get(StreamJob, job_id)
                progress = {**job.settings["editorial_review"],
                            "retry_at": (utc_now() - timedelta(seconds=1)).isoformat()}
                job.settings = {**job.settings, "editorial_review": progress}
            assert queue_final_renders(sessions) == (1 if attempt == 3 else 0)
        with sessions() as session:
            job = session.get(StreamJob, job_id)
            candidate = session.scalar(select(ClipCandidate))
            assert job.settings["editorial_review"]["state"] == "UNAVAILABLE"
            assert job.settings["highlight_selection"]["selected_candidate_ids"] == []
            assert candidate.status == "REVIEW_ONLY"
        assert UnavailableGemini.calls == 3
    finally:
        get_settings.cache_clear()
        engine.dispose()
