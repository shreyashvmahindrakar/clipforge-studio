from pathlib import Path

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from app.database.models import (Base, ClipCandidate, ClipProject, EditVersion, LayoutProfile,
                                 StreamEvent, StreamJob, StreamSource, TranscriptSegment)
from app.database.session import make_engine, make_session_factory
from app.director.edit_planner import ensure_edit_plan
from app.editing.edl import CaptionStyle, EditPlan, LayoutCut, SourceRange
from app.editing.patch import SetAudio, SetTransition, apply_operations
from app.rendering.captions import write_captions
from app.main import (CreateVersionRequest, EditPatchRequest, app, create_edit_version,
                      get_candidate_project, patch_edit_version)


def test_creator_reaction_plan_is_versioned_and_preserves_gameplay_action(tmp_path: Path, monkeypatch) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'edit.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            source = StreamSource(source_uri="owned.ts", platform="local_file", capabilities={})
            job = StreamJob(source=source, state="COMPLETED", settings={})
            candidate = ClipCandidate(job=job, start_seconds=100, end_seconds=130,
                                      category="multimodal_moment", score=75)
            session.add(candidate)
            session.flush()
            session.add(LayoutProfile(source_id=source.id,
                                      regions={"facecam_region": {"x": 0.75, "y": 0.05, "width": 0.2, "height": 0.25},
                                               "protected_regions": [{"x": 0, "y": 0.8, "width": 0.2, "height": 0.2}]},
                                      confidence=None, user_confirmed=True))
            session.add(StreamEvent(job_id=job.id, start_seconds=109, end_seconds=112,
                                    category="high_motion", evidence={"source": "measured"}))
            speech = TranscriptSegment(job_id=job.id, start_seconds=111, end_seconds=115,
                                       text="No way, did you see that?", words=[])
            session.add(speech)
            session.flush()
            speech_id = speech.id
            first = ensure_edit_plan(session, candidate)
            assert first is not None and first.version_number == 1
            plan = EditPlan.model_validate(first.edl.timeline)
            assert any(item.mode == "facecam_reaction" for item in plan.video_segments)
            assert any(item.mode == "gameplay_full" and item.reason.startswith("Measured gameplay")
                       for item in plan.video_segments)
            assert plan.video_segments[-1].end == 30
            assert ensure_edit_plan(session, candidate) is None
            project = session.scalar(select(ClipProject))
            assert project is not None
            assert len(list(session.scalars(select(EditVersion)))) == 1
            candidate.end_seconds = 128
            second = ensure_edit_plan(session, candidate)
            assert second is not None and second.version_number == 2
            assert second.edl.timeline["source_range"]["end"] == 128
        monkeypatch.setattr(app.state, "sessions", sessions, raising=False)
        project_view = get_candidate_project(candidate.id)
        revised = project_view.versions[-1].timeline.model_copy(deep=True)
        revised.caption_style.font_size = 48
        saved = create_edit_version(project.id, CreateVersionRequest(timeline=revised,
                                                                     change_reason="Manual caption size", expected_version=2))
        assert saved.version_number == 3 and saved.timeline.caption_style.font_size == 48
        versions = get_candidate_project(candidate.id).versions
        assert [item.version_number for item in versions] == [1, 2, 3]
        assert versions[1].timeline.caption_style.font_size == 56
        with pytest.raises(HTTPException) as stale:
            create_edit_version(project.id, CreateVersionRequest(timeline=revised,
                                                                 change_reason="Outdated agent edit", expected_version=2))
        assert stale.value.status_code == 409
        assert stale.value.detail["latest_version"] == 3
        patched = patch_edit_version(project.id, EditPatchRequest(expected_version=3,
            operations=[{"operation": "trim_source", "start": 102, "end": 126},
                        {"operation": "set_layout", "start": 7, "end": 10,
                         "mode": "facecam_reaction", "reason": "Focus on the spoken reaction"},
                        {"operation": "set_caption_style", "font_size": 42},
                        {"operation": "set_caption_text", "segment_id": speech_id,
                         "text": "No way, did you see that crash?"},
                        {"operation": "set_audio", "gain_db": -3, "normalise": True},
                        {"operation": "set_transition", "at": 7, "kind": "crossfade", "duration": 0.2}],
            reason="Shorten context and emphasize reaction"))
        assert patched.version_number == 4
        assert patched.timeline.source_range.start == 102
        assert patched.timeline.source_range.end == 126
        assert patched.timeline.caption_style.font_size == 42
        assert patched.timeline.caption_overrides[0].text == "No way, did you see that crash?"
        assert patched.timeline.audio.gain_db == -3 and patched.timeline.audio.normalise
        assert patched.timeline.transitions[0].at == 7
        assert any(cut.mode == "facecam_reaction" and cut.start <= 7 and cut.end >= 10
                   for cut in patched.timeline.video_segments)
        assert get_candidate_project(candidate.id).versions[2].timeline.caption_style.font_size == 48
        with pytest.raises(HTTPException) as stale_patch:
            patch_edit_version(project.id, EditPatchRequest(expected_version=3,
                operations=[{"operation": "set_caption_style", "font_size": 36}],
                reason="Outdated caption edit"))
        assert stale_patch.value.status_code == 409
        with pytest.raises(HTTPException) as unrelated_caption:
            patch_edit_version(project.id, EditPatchRequest(expected_version=4,
                operations=[{"operation": "set_caption_text",
                             "segment_id": "00000000-0000-0000-0000-000000000000",
                             "text": "Unrelated speech"}],
                reason="Reject unrelated transcript correction"))
        assert unrelated_caption.value.status_code == 422
        assert stale_patch.value.detail["latest_version"] == 4
        with sessions.begin() as session:
            assert ensure_edit_plan(session, session.get(ClipCandidate, candidate.id)) is None
    finally:
        engine.dispose()


def test_pinned_top_facecam_template_wins_over_action_layout(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'top-facecam.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            source = StreamSource(source_uri="carryminati.ts", platform="local_file", capabilities={})
            job = StreamJob(source=source, state="COMPLETED", settings={})
            candidate = ClipCandidate(job=job, start_seconds=10, end_seconds=40,
                                      category="multimodal_moment", score=85)
            session.add(candidate)
            session.flush()
            session.add(LayoutProfile(
                source_id=source.id,
                regions={"facecam_region": {"x": 0.02, "y": 0.03, "width": 0.2, "height": 0.23},
                         "facecam_layout": "top", "protected_regions": []},
                confidence=1.0, user_confirmed=True))
            session.flush()
            session.add(StreamEvent(job_id=job.id, start_seconds=15, end_seconds=20,
                                    category="high_motion", evidence={"source": "measured"}))
            version = ensure_edit_plan(session, candidate)
            assert version is not None
            plan = EditPlan.model_validate(version.edl.timeline)
            assert len(plan.video_segments) == 1
            assert plan.video_segments[0].mode == "facecam_top"
            assert plan.video_segments[0].facecam_region is not None
    finally:
        engine.dispose()


def test_edit_plan_rejects_missing_footage_and_uncalibrated_creator_crop() -> None:
    plan = {
        "candidate_id": "candidate",
        "source_range": {"start": 10, "end": 40},
        "video_segments": [{"start": 0, "end": 10, "mode": "gameplay_full", "reason": "context"},
                           {"start": 11, "end": 30, "mode": "gameplay_full", "reason": "action"}],
    }
    with pytest.raises(ValidationError, match="without gaps or overlaps"):
        EditPlan.model_validate(plan)
    plan["video_segments"][1]["start"] = 10
    plan["video_segments"][1]["mode"] = "facecam_reaction"
    with pytest.raises(ValidationError, match="calibrated facecam"):
        EditPlan.model_validate(plan)


def test_typed_audio_and_crossfade_edits_reject_ignored_effects(tmp_path: Path) -> None:
    plan = EditPlan(candidate_id="candidate", source_range=SourceRange(start=0, end=3),
                    video_segments=[LayoutCut(start=0, end=1.5, mode="gameplay_full", reason="Game"),
                                    LayoutCut(start=1.5, end=3, mode="gameplay_full", reason="Reaction")])
    revised = apply_operations(plan, [SetAudio(operation="set_audio", gain_db=-3, normalise=True),
                                      SetTransition(operation="set_transition", at=1.5,
                                                    kind="crossfade", duration=0.2)])
    assert revised.audio.gain_db == -3 and revised.audio.normalise
    assert revised.transitions[0].at == 1.5
    cut = apply_operations(revised, [SetTransition(operation="set_transition", at=1.5, kind="cut")])
    assert cut.transitions == []
    with pytest.raises(ValidationError, match="Crossfade must sit"):
        EditPlan.model_validate({**plan.model_dump(), "transitions": [{"at": 1.1, "duration": 0.2}]})
    with pytest.raises(ValidationError):
        EditPlan.model_validate({**plan.model_dump(), "effects": [{"zoom": 1.2}]})
    with pytest.raises(ValidationError):
        EditPlan.model_validate({**plan.model_dump(), "audio": {"source": "generated"}})
    words = [{"start": index * 0.2, "end": index * 0.2 + 0.15, "text": "go"} for index in range(10)]
    speech = [TranscriptSegment(job_id="job", start_seconds=0, end_seconds=2, text="go " * 10, words=words)]
    one_line = plan.model_copy(update={"caption_style": CaptionStyle(max_lines=1)})
    three_lines = plan.model_copy(update={"caption_style": CaptionStyle(max_lines=3)})
    assert write_captions(tmp_path / "one.ass", one_line, speech)
    assert write_captions(tmp_path / "three.ass", three_lines, speech)
    assert "\\N" not in (tmp_path / "one.ass").read_text(encoding="utf-8")
    assert "\\N" in (tmp_path / "three.ass").read_text(encoding="utf-8")
    spaced = [TranscriptSegment(job_id="job", start_seconds=0.1, end_seconds=0.6, text="go now",
                                words=[{"start": 0.1, "end": 0.2, "text": "go"},
                                       {"start": 0.5, "end": 0.6, "text": "now"}])]
    assert write_captions(tmp_path / "spaced.ass", plan, spaced)
    assert r"{\k40}go" in (tmp_path / "spaced.ass").read_text(encoding="utf-8")
