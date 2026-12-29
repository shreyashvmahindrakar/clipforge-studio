from pathlib import Path
import os
import subprocess
import sys

import pytest

from sqlalchemy import select

from app.analysis.pipeline import merge_observations
from app.analysis.event_merger import persist_observation
from app.analysis.facecam import MediaPipeFaceProvider, Region, correlate_visible_speech
from app.analysis.transcription import FasterWhisperProvider, Speech
from app.analysis.vision import Observation
from app.database.models import Base, CaptureSegment, ModelRegistry, StreamEvent, StreamJob, StreamSource, TranscriptSegment, utc_now
from app.database.session import make_engine, make_session_factory
from app.ingestion.media_tools import executables
from app.workers.analysis_worker import AnalysisWorker


def test_temporal_event_merging() -> None:
    events = [Observation(1, 2, "high_motion", {"score": 0.2}),
              Observation(2.3, 3, "high_motion", {"score": 0.3}),
              Observation(5, 5, "scene_change", {"score": 1})]
    merged = merge_observations(events)
    assert len(merged) == 2
    assert merged[0].start == 1 and merged[0].end == 3
    assert len(merged[0].evidence["samples"]) == 2


def test_speech_needs_sustained_visible_mouth_motion() -> None:
    utterance = Speech(0, 2, "No way", "en", 0.9, [])
    frames = [Observation(at, at + 0.5, "face_visible", {"jaw_open": value})
              for at, value in ((0, 0.05), (0.5, 0.2), (1, 0.1), (1.5, 0.25))]
    likely = correlate_visible_speech(frames, [utterance])
    assert len(likely) == 1 and likely[0].category == "creator_speaking_likely"
    assert correlate_visible_speech(frames[:1], [utterance]) == []


def test_database_merging_respects_capture_gap(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'merge.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            source = StreamSource(source_uri=str(tmp_path / "source.mp4"), platform="local_file", capabilities={})
            job = StreamJob(source=source, state="COMPLETED", settings={})
            session.add(job)
            session.flush()
            persist_observation(session, job.id, "one", 0.0, Observation(1, 2, "high_motion", {"score": 0.2}))
            persist_observation(session, job.id, "two", 0.0, Observation(2.2, 3, "high_motion", {"score": 0.3}))
            assert len(session.scalars(select(StreamEvent).where(StreamEvent.category == "high_motion")).all()) == 1
            session.add(StreamEvent(job_id=job.id, start_seconds=3.2, end_seconds=3.2,
                                    category="capture_gap", evidence={"reason": "missing footage"}))
            session.flush()
            persist_observation(session, job.id, "three", 0.0, Observation(3.4, 4, "high_motion", {"score": 0.4}))
            assert len(session.scalars(select(StreamEvent).where(StreamEvent.category == "high_motion")).all()) == 2
    finally:
        engine.dispose()


def test_cross_segment_motion_samples_keep_absolute_times(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'focus.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            source = StreamSource(source_uri=str(tmp_path / "owned.mp4"), platform="local_file", capabilities={})
            job = StreamJob(source=source, state="COMPLETED", settings={})
            session.add(job)
            session.flush()
            region = {"x": 0.4, "y": 0.3, "width": 0.1, "height": 0.2}
            persist_observation(session, job.id, "first", 10.0,
                                Observation(0.5, 1, "motion_focus",
                                            {"timestamp_seconds": 1, "important_region": region}))
            persist_observation(session, job.id, "second", 11.0,
                                Observation(0.5, 1, "motion_focus",
                                            {"samples": [
                                                {"timestamp_seconds": 0.8, "important_region": region},
                                                {"timestamp_seconds": 1, "important_region": region}]}))
            events = session.scalars(select(StreamEvent).where(StreamEvent.category == "motion_focus")).all()
            assert len(events) == 1
            assert [sample["timestamp_seconds"] for sample in events[0].evidence["samples"]] == [11, 11.8, 12]
            assert events[0].evidence["sample_count"] == 3
    finally:
        engine.dispose()


def test_analysis_worker_persists_measured_scene(tmp_path: Path) -> None:
    ffmpeg, _ = executables()
    storage = tmp_path / "storage"
    storage.mkdir()
    video = storage / "scene.ts"
    result = subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "color=c=black:size=160x90:rate=25:d=2",
        "-f", "lavfi", "-i", "color=c=white:size=160x90:rate=25:d=2",
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]",
        "-c:v", "libx264", "-g", "25", "-bf", "0", "-f", "mpegts", str(video),
    ], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    engine = make_engine(f"sqlite:///{tmp_path / 'analysis.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            source = StreamSource(source_uri=str(video), platform="local_file", capabilities={}, rights_confirmed_at=utc_now())
            job = StreamJob(source=source, state="COMPLETED", settings={})
            segment = CaptureSegment(job=job, sequence=1, relative_path="scene.ts", source_start_seconds=10.0,
                                     duration_seconds=4.0, capture_started_at=utc_now())
            session.add(segment)
            session.flush()
            segment_id = segment.id
        worker = AnalysisWorker(sessions, storage)
        assert worker.run_once()
        with sessions() as session:
            assert session.get(CaptureSegment, segment_id).analysis_state == "COMPLETED"
            events = session.scalars(select(StreamEvent).where(StreamEvent.category == "scene_change")).all()
            assert events and events[0].start_seconds >= 10.0
            assert events[0].evidence["source"] == "measured"
        assert not worker.run_once()
        with sessions.begin() as session:
            second = CaptureSegment(job_id=job.id, sequence=2, relative_path="scene.ts", source_start_seconds=20.0,
                                    duration_seconds=4.0, capture_started_at=utc_now())
            session.add(second)
            session.flush()
            second_id = second.id
        repo = Path(__file__).resolve().parents[2]
        child_env = dict(os.environ, CLIPFORGE_DATABASE_URL=f"sqlite:///{tmp_path / 'analysis.db'}",
                         CLIPFORGE_STORAGE_DIR=str(storage), PYTHONPATH=str(repo / "backend"))
        child = subprocess.run([sys.executable, "-m", "app.workers.analysis_worker", "--once"],
                               cwd=repo, env=child_env, capture_output=True, text=True, timeout=20)
        assert child.returncode == 0, child.stderr
        with sessions() as session:
            segment = session.get(CaptureSegment, second_id)
            assert segment.analysis_state == "COMPLETED", segment.analysis_error
    finally:
        engine.dispose()


@pytest.mark.skipif(not os.environ.get("CLIPFORGE_TEST_SPEECH_WAV"), reason="Requires a rights-cleared speech WAV")
def test_local_whisper_transcribes_supplied_speech() -> None:
    wave = Path(os.environ["CLIPFORGE_TEST_SPEECH_WAV"])
    assert wave.is_file()
    speech = FasterWhisperProvider().transcribe(wave)
    expected = os.environ.get("CLIPFORGE_TEST_SPEECH_EXPECTED", "crash")
    assert any(expected.lower() in item.text.lower() for item in speech)
    assert all(word["end"] >= word["start"] for item in speech for word in item.words)
    assert sum(len(item.words) for item in speech) >= 4


@pytest.mark.skipif(not os.environ.get("CLIPFORGE_TEST_ANALYSIS_VIDEO"), reason="Requires rights-cleared video with speech")
def test_analysis_worker_persists_word_timed_transcript(tmp_path: Path) -> None:
    video = Path(os.environ["CLIPFORGE_TEST_ANALYSIS_VIDEO"]).resolve()
    storage = (Path(__file__).resolve().parents[2] / "storage").resolve()
    assert video.is_file() and video.is_relative_to(storage)
    engine = make_engine(f"sqlite:///{tmp_path / 'speech.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            source = StreamSource(source_uri=str(video), platform="local_file", capabilities={}, rights_confirmed_at=utc_now())
            job = StreamJob(source=source, state="COMPLETED", settings={})
            segment = CaptureSegment(job=job, sequence=1, relative_path=video.relative_to(storage).as_posix(),
                                     source_start_seconds=42.0, duration_seconds=3.0, capture_started_at=utc_now())
            session.add(segment)
            session.flush()
            segment_id = segment.id
        assert AnalysisWorker(sessions, storage).run_once()
        with sessions() as session:
            segment = session.get(CaptureSegment, segment_id)
            assert segment.analysis_state == "COMPLETED", segment.analysis_error
            transcript = session.scalar(select(TranscriptSegment))
            assert transcript is not None and "crash" in transcript.text.lower()
            assert transcript.start_seconds >= 42.0
            assert transcript.words and transcript.words[0]["start"] >= 42.0
            assert session.scalar(select(ModelRegistry)) is not None
    finally:
        engine.dispose()


@pytest.mark.skipif(not os.environ.get("CLIPFORGE_TEST_FACECAM_IMAGE"), reason="Requires a rights-cleared face image")
def test_mediapipe_detects_and_tracks_embedded_facecam(tmp_path: Path) -> None:
    image = Path(os.environ["CLIPFORGE_TEST_FACECAM_IMAGE"])
    model = Path(__file__).resolve().parents[2] / "storage" / "models" / "face_landmarker.task"
    assert image.is_file() and model.is_file()
    video = tmp_path / "facecam.mp4"
    ffmpeg, _ = executables()
    result = subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=15:d=5",
        "-loop", "1", "-i", str(image),
        "-filter_complex", "[1:v]crop=220:230:100:0,scale=230:230[face];[0:v][face]overlay=x=400:y=0:shortest=1[v]",
        "-map", "[v]", "-t", "5", "-c:v", "libx264", "-bf", "0", str(video),
    ], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    provider = MediaPipeFaceProvider(model)
    detection = provider.detect_layout(video)
    assert detection.region is not None, detection
    assert detection.region.x > 0.55 and detection.region.y < 0.2
    assert detection.confidence >= 0.6
    observations = provider.track(video, detection.region)
    assert len(observations) >= 3
    assert all(item.category == "face_visible" for item in observations)
    assert all(Region.model_validate(item.evidence["region"]) for item in observations)


def test_mediapipe_retries_transient_windows_native_handle_error(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import mediapipe as mp

    model = tmp_path / "face_landmarker.task"
    model.write_bytes(b"test-model")
    marker = object()
    calls = []

    def create(_options):
        calls.append(True)
        if len(calls) == 1:
            raise OSError(0, "Transient invalid handle", None, -1073741816)
        return marker

    monkeypatch.setattr(mp.tasks.vision.FaceLandmarker, "create_from_options", staticmethod(create))
    assert MediaPipeFaceProvider(model)._landmarker() is marker
    assert len(calls) == 2
