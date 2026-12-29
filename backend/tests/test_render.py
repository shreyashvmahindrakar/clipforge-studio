from pathlib import Path
import os
import subprocess
import sys

from sqlalchemy import select

from app.config import get_settings
from app.database.models import (Base, CaptureSegment, ClipCandidate, ClipProject, EditDecisionList,
                                 EditVersion, QualityReport, RenderAsset, RenderJob, StreamEvent, StreamJob,
                                 StreamSource, TranscriptSegment, utc_now)
from app.database.session import make_engine, make_session_factory
from app.editing.edl import AudioPlan, CaptionOverride, CrossfadeTransition, EditPlan, LayoutCut, SourceRange
from app.ingestion.media_tools import executables, probe_media
from app.main import app, get_render_contact_sheet, get_render_video, queue_render
from app.quality.technical import validate_render
from app.quality.editorial import spoken_boundary_errors
from app.rendering.captions import captionable_transcript, write_captions
from app.rendering.ffmpeg import render_video
from app.rendering import ffmpeg as render_ffmpeg
from app.rendering.source import RenderSourceError, materialize_source, source_parts
from app.workflow.finalization import queue_final_renders
from app.core.geometry import Region
import pytest


def test_auto_encoder_falls_back_to_cpu_if_nvenc_render_fails(tmp_path: Path, monkeypatch) -> None:
    plan = EditPlan(candidate_id="candidate", source_range=SourceRange(start=0, end=3),
                    video_segments=[LayoutCut(start=0, end=3, mode="gameplay_full", reason="Gameplay")])
    monkeypatch.setattr(render_ffmpeg, "executables", lambda: ("ffmpeg", "ffprobe"))
    monkeypatch.setattr(render_ffmpeg, "probe_media", lambda path: {
        "streams": [{"codec_type": "video", "width": 320, "height": 180}]})
    monkeypatch.setattr(render_ffmpeg, "_nvenc_available", lambda executable: True)
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 1 if "h264_nvenc" in command else 0,
                                           stderr="GPU unavailable" if "h264_nvenc" in command else "")

    monkeypatch.setattr(render_ffmpeg.subprocess, "run", fake_run)
    encoder = render_video(tmp_path / "source.mp4", tmp_path / "render.mp4", plan,
                           has_audio=False, has_captions=False, encoder_mode="auto")
    assert encoder == "libx264"
    assert "h264_nvenc" in commands[0] and "libx264" in commands[1]


def test_crossfade_and_audio_adjustment_render_with_original_duration(tmp_path: Path) -> None:
    ffmpeg, _ = executables()
    source = tmp_path / "transition-source.mp4"
    created = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                              "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:d=3",
                              "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=3",
                              "-c:v", "libx264", "-c:a", "aac", str(source)],
                             capture_output=True, text=True, timeout=30)
    assert created.returncode == 0, created.stderr
    plan = EditPlan(candidate_id="transition", source_range=SourceRange(start=0, end=3),
                    video_segments=[LayoutCut(start=0, end=1.5, mode="gameplay_full", reason="Game"),
                                    LayoutCut(start=1.5, end=3, mode="gameplay_full", reason="Reaction")],
                    transitions=[CrossfadeTransition(at=1.5, duration=0.2)],
                    audio=AudioPlan(normalise=True, gain_db=-3))
    output = tmp_path / "transition.mp4"
    assert render_video(source, output, plan, True, False, preset="ultrafast", encoder_mode="cpu") == "libx264"
    quality = validate_render(output, 3, 30, True, False, False)
    assert quality.passed
    assert quality.results["audio_peak_db"] <= -0.5
    assert "Output audio approaches digital clipping" not in quality.results["warnings"]


def test_corrected_low_confidence_caption_is_versioned_into_ass(tmp_path: Path) -> None:
    speech = TranscriptSegment(id="12345678-1234-1234-1234-123456789012", job_id="job",
                               start_seconds=0.5, end_seconds=1.5,
                               text="misheard speech", confidence=0.2, words=[])
    plan = EditPlan(candidate_id="candidate", source_range=SourceRange(start=0, end=3),
                    video_segments=[LayoutCut(start=0, end=3, mode="gameplay_full", reason="Gameplay")],
                    caption_overrides=[CaptionOverride(segment_id=speech.id, text="Corrected")])
    assert captionable_transcript([speech]) == []
    corrected = captionable_transcript([speech], plan)
    assert corrected == [speech]
    path = tmp_path / "captions.ass"
    assert write_captions(path, plan, corrected)
    contents = path.read_text(encoding="utf-8")
    assert "Corrected" in contents and "misheard" not in contents


def test_captions_follow_layout_safe_areas_across_a_spoken_line(tmp_path: Path) -> None:
    face = Region(x=0.75, y=0.05, width=0.2, height=0.25)
    plan = EditPlan(candidate_id="candidate", source_range=SourceRange(start=0, end=3),
                    video_segments=[LayoutCut(start=0, end=1.5, mode="gameplay_with_facecam",
                                              facecam_region=face, reason="Pip"),
                                    LayoutCut(start=1.5, end=3, mode="vertical_split",
                                              facecam_region=face, reason="Split")])
    speech = [TranscriptSegment(job_id="job", start_seconds=0.5, end_seconds=2.5,
                                text="Look at that!", words=[
                                    {"start": 0.5, "end": 0.8, "text": "Look"},
                                    {"start": 1.1, "end": 1.4, "text": "at"},
                                    {"start": 1.6, "end": 1.9, "text": "that"},
                                    {"start": 2.2, "end": 2.5, "text": "!"}])]
    path = tmp_path / "mixed.ass"
    assert write_captions(path, plan, speech)
    lines = [line for line in path.read_text(encoding="utf-8").splitlines()
             if line.startswith("Dialogue:")]
    assert len(lines) == 2
    assert r"\an2\pos(540,1710)" in lines[0]
    assert r"\an8\pos(540,190)" in lines[1]


def test_render_worker_outputs_captioned_vertical_clip(tmp_path: Path, monkeypatch) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    source_path = storage / "source.ts"
    ffmpeg, _ = executables()
    result = subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:d=3",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=3",
        "-c:v", "libx264", "-g", "30", "-bf", "0", "-c:a", "aac",
        "-f", "mpegts", str(source_path),
    ], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    engine = make_engine(f"sqlite:///{tmp_path / 'render.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            source = StreamSource(source_uri=str(source_path), platform="local_file", capabilities={})
            job = StreamJob(source=source, state="DRAINING", settings={"auto_render_limit": 1})
            session.add(CaptureSegment(job=job, sequence=1, relative_path="source.ts",
                                       source_start_seconds=0, duration_seconds=3,
                                       capture_started_at=utc_now(), analysis_state="COMPLETED"))
            candidate = ClipCandidate(job=job, start_seconds=0, end_seconds=3,
                                      category="multimodal_moment", score=80,
                                      score_breakdown={"editorial_review": {
                                          "state": "COMPLETED", "event_type": "action",
                                          "setup_clear": True, "payoff_clear": True,
                                          "menu_or_idle": False, "creator_reacts": True,
                                          "concrete_evidence": "A car collides with the wall",
                                          "confidence": 0.9}})
            project = ClipProject(candidate=candidate, title="Test moment")
            session.add(project)
            session.flush()
            job_id = job.id
            plan = EditPlan(candidate_id=candidate.id, source_range=SourceRange(start=0, end=3),
                            video_segments=[LayoutCut(start=0, end=3, mode="gameplay_full", reason="Keep gameplay")])
            session.add(EditVersion(project=project, version_number=1, change_reason="Manual test plan",
                                    edl=EditDecisionList(schema_version=1, timeline=plan.model_dump(mode="json"))))
            session.add(TranscriptSegment(job_id=job.id, start_seconds=0.5, end_seconds=1.5,
                                          text="No way!", words=[
                                              {"start": 0.5, "end": 0.8, "text": "No"},
                                              {"start": 0.9, "end": 1.4, "text": "way!"}]))
            session.add(StreamEvent(job_id=job.id, start_seconds=1, end_seconds=2,
                                    category="vehicle_collision",
                                    evidence={"confidence": 0.9, "visual_evidence": "A car collides"}))
            session.flush()
            project_id = project.id
        monkeypatch.setattr(app.state, "sessions", sessions, raising=False)
        monkeypatch.setenv("CLIPFORGE_STORAGE_DIR", str(storage))
        get_settings.cache_clear()
        queued = queue_render(project_id)
        assert queued.state == "QUEUED"
        assert queue_render(project_id).id == queued.id
        assert queue_final_renders(sessions) == 1
        environment = dict(os.environ, CLIPFORGE_RENDER_PRESET="ultrafast",
                           CLIPFORGE_DATABASE_URL=f"sqlite:///{tmp_path / 'render.db'}",
                           CLIPFORGE_STORAGE_DIR=str(storage),
                           PYTHONPATH=str(Path(__file__).resolve().parents[2] / "backend"))
        process = subprocess.run([sys.executable, "-m", "app.workers.render_worker", "--once"],
                                 cwd=Path(__file__).resolve().parents[2], env=environment,
                                 capture_output=True, text=True, timeout=120)
        assert process.returncode == 0, process.stderr
        with sessions() as session:
            render = session.get(RenderJob, queued.id)
            assert render.state == "COMPLETED", render.error
            assert session.get(StreamJob, job_id).state == "COMPLETED"
            asset = session.scalar(select(RenderAsset))
            quality = session.scalar(select(QualityReport))
            assert asset is not None and quality.passed, quality.results if quality else None
            assert quality.results["human_review_required"] is True
            assert "visual_checks" in quality.results and "editorial_checks" in quality.results
            output = storage / asset.relative_path
            assert output.is_file() and (output.parent / "captions.ass").is_file()
            assert (output.parent / "contact_sheet.jpg").is_file()
            media = probe_media(output)
            video = next(item for item in media["streams"] if item["codec_type"] == "video")
            assert (video["width"], video["height"]) == (1080, 1920)
            assert Path(get_render_video(queued.id).path) == output
            assert Path(get_render_contact_sheet(queued.id).path).name == "contact_sheet.jpg"
        with sessions.begin() as session:
            session.scalar(select(TranscriptSegment)).confidence = 0.2
            version = session.scalar(select(EditVersion))
            low_confidence_render = RenderJob(edit_version_id=version.id, state="QUEUED")
            session.add(low_confidence_render)
            session.flush()
            low_confidence_id = low_confidence_render.id
        retried = subprocess.run([sys.executable, "-m", "app.workers.render_worker", "--once"],
                                cwd=Path(__file__).resolve().parents[2], env=environment,
                                capture_output=True, text=True, timeout=120)
        assert retried.returncode == 0, retried.stderr
        with sessions() as session:
            assert session.get(RenderJob, low_confidence_id).state == "COMPLETED"
            asset = session.scalar(select(RenderAsset).where(RenderAsset.render_job_id == low_confidence_id))
            quality = session.scalar(select(QualityReport).where(QualityReport.render_asset_id == asset.id))
            assert quality.passed
            assert any("low-confidence" in warning for warning in quality.results["warnings"])
            assert not (storage / asset.relative_path).with_name("captions.ass").exists()
    finally:
        engine.dispose()
        get_settings.cache_clear()


def test_quality_check_rejects_sustained_black_video(tmp_path: Path) -> None:
    ffmpeg, _ = executables()
    output = tmp_path / "black.mp4"
    result = subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
        "-i", "color=c=black:size=1080x1920:rate=30:d=2",
        "-c:v", "libx264", "-preset", "ultrafast", str(output),
    ], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    quality = validate_render(output, 2, 30, False, False, False)
    assert not quality.passed
    assert "sustained black interval" in "; ".join(quality.results["critical"])


def test_quality_report_warns_about_frozen_nonblack_video(tmp_path: Path) -> None:
    ffmpeg, _ = executables()
    output = tmp_path / "frozen.mp4"
    result = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                             "-f", "lavfi", "-i", "color=c=blue:s=1080x1920:r=30:d=3",
                             "-c:v", "libx264", "-preset", "ultrafast", str(output)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    quality = validate_render(output, 3, 30, False, False, False)
    assert quality.passed
    assert quality.results["frozen_intervals"]
    assert any("frozen" in warning for warning in quality.results["warnings"])


def test_all_creator_layouts_render_to_vertical_video(tmp_path: Path) -> None:
    ffmpeg, _ = executables()
    source = tmp_path / "layouts.mp4"
    result = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                             "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:d=6",
                             "-c:v", "libx264", "-bf", "0", str(source)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    face = Region(x=0.65, y=0.05, width=0.3, height=0.35)
    modes = ["gameplay_full", "gameplay_with_facecam", "vertical_split",
             "facecam_reaction", "reaction_strip", "facecam_top"]
    plan = EditPlan(candidate_id="layout-test", source_range=SourceRange(start=0, end=6),
                    video_segments=[LayoutCut(start=index, end=index + 1, mode=mode,
                                              facecam_region=None if mode == "gameplay_full" else face,
                                              reason="Test layout") for index, mode in enumerate(modes)])
    output = tmp_path / "layouts-vertical.mp4"
    render_video(source, output, plan, False, False, preset="ultrafast")
    video = next(item for item in probe_media(output)["streams"] if item["codec_type"] == "video")
    assert (video["width"], video["height"]) == (1080, 1920)
    assert validate_render(output, 6, 30, False, False, False).passed


def test_source_assembly_spans_segments_but_rejects_recorded_gap(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    ffmpeg, _ = executables()
    result = subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:d=6",
        "-c:v", "libx264", "-g", "60", "-bf", "0", "-f", "segment", "-segment_time", "2",
        "-segment_format", "mpegts", str(storage / "segment_%02d.ts"),
    ], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    files = sorted(storage.glob("segment_*.ts"))
    assert len(files) == 3
    engine = make_engine(f"sqlite:///{tmp_path / 'segments.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned", platform="local_file", capabilities={}),
                            state="COMPLETED", settings={})
            candidate = ClipCandidate(job=job, start_seconds=1, end_seconds=5,
                                      category="multimodal_moment", score=70)
            session.add(candidate)
            for index, file in enumerate(files):
                session.add(CaptureSegment(job=job, sequence=index + 1, relative_path=file.name,
                                           source_start_seconds=index * 2, duration_seconds=2,
                                           capture_started_at=utc_now(), analysis_state="COMPLETED"))
            session.flush()
            parts = source_parts(session, candidate, storage)
            assert len(parts) == 3
            output = storage / "assembled.mp4"
            assert not materialize_source(parts, output, preset="ultrafast")
            assert abs(float(probe_media(output)["format"]["duration"]) - 4) < 0.2
            session.add(StreamEvent(job_id=job.id, start_seconds=3, end_seconds=3,
                                    category="capture_gap", evidence={"reason": "missing"}))
            session.flush()
            with pytest.raises(RenderSourceError, match="recorded capture gap"):
                source_parts(session, candidate, storage)
    finally:
        engine.dispose()


def test_editorial_quality_flags_cut_through_spoken_sentence() -> None:
    plan = EditPlan(candidate_id="candidate", source_range=SourceRange(start=2, end=6),
                    video_segments=[LayoutCut(start=0, end=4, mode="gameplay_full", reason="Preview")])
    transcript = [TranscriptSegment(job_id="job", start_seconds=1, end_seconds=3,
                                    text="A sentence begins", words=[]),
                  TranscriptSegment(job_id="job", start_seconds=5, end_seconds=7,
                                    text="A sentence continues", words=[])]
    assert len(spoken_boundary_errors(plan, transcript)) == 2
