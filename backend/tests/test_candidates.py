from pathlib import Path
import math
import subprocess
import wave

from sqlalchemy import select

from app.database.models import (Base, CaptureSegment, ClipCandidate, ClipProject, EditVersion, StreamEvent,
                                 StreamJob, StreamSource, TranscriptSegment, utc_now)
from app.database.session import make_engine, make_session_factory
from app.intelligence.candidates import Coverage, _align_spoken_boundaries, generate_candidates, load_policy
from app.intelligence.highlights import select_highlights
from app.ingestion.media_tools import executables
from app.workers.analysis_worker import AnalysisWorker


def _segment(job: StreamJob, sequence: int, start: float, duration: float) -> CaptureSegment:
    return CaptureSegment(job=job, sequence=sequence, relative_path=f"source/{sequence:06d}.ts",
                          source_start_seconds=start, duration_seconds=duration,
                          capture_started_at=utc_now(), analysis_state="COMPLETED")


def test_candidate_window_expands_to_whole_spoken_segments() -> None:
    policy = load_policy()[1]
    speech = [TranscriptSegment(job_id="job", start_seconds=25.45, end_seconds=26.05,
                                text="Drive the car", words=[]),
              TranscriptSegment(job_id="job", start_seconds=52.9, end_seconds=54.2,
                                text="Turn right", words=[])]
    assert _align_spoken_boundaries(26, 53, speech, Coverage(0, 120), policy) == (25.45, 54.2)


def test_candidates_use_multimodal_evidence_and_are_idempotent(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'candidate.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned.ts", platform="local_file", capabilities={}),
                            state="COMPLETED", settings={"candidate_min_seconds": 25, "candidate_max_seconds": 40})
            session.add_all([_segment(job, 1, 0, 30), _segment(job, 2, 30, 30)])
            session.flush()
            session.add_all([
                StreamEvent(job_id=job.id, start_seconds=12, end_seconds=14, category="high_motion",
                            evidence={"source": "measured", "score": 0.22}),
                StreamEvent(job_id=job.id, start_seconds=14, end_seconds=14.5, category="scene_change",
                            evidence={"source": "measured"}),
                StreamEvent(job_id=job.id, start_seconds=13, end_seconds=14, category="audio_peak",
                            evidence={"source": "measured", "rms": 0.4}),
                StreamEvent(job_id=job.id, start_seconds=47, end_seconds=48, category="audio_peak",
                            evidence={"source": "measured", "rms": 0.5}),
            ])
            session.add(TranscriptSegment(job_id=job.id, start_seconds=12.5, end_seconds=15,
                                          text="No way, did you see that?", words=[]))
            session.flush()
            first = generate_candidates(session, job.id)
            assert len(first) == 1
            candidate_id = first[0].id
            assert first[0].start_seconds <= 12 and first[0].end_seconds >= 15
            assert first[0].score >= 38
            assert first[0].category == "multimodal_moment"
            assert any("reaction phrase" in reason for reason in first[0].reasons)
            assert first[0].score_breakdown["components"]["visual"] > 0
            assert first[0].score_breakdown["components"]["novelty"] == 50
            assert first[0].score_breakdown["novelty_method"] == "unknown_without_textured_frame_hashes"
            assert len(first[0].evidence_event_ids) >= 3
            generate_candidates(session, job.id)
            assert [item.id for item in session.scalars(select(ClipCandidate))] == [candidate_id]
    finally:
        engine.dispose()


def test_candidates_never_bridge_recorded_gap(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'gap.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned.ts", platform="local_file", capabilities={}),
                            state="COMPLETED", settings={"candidate_min_seconds": 25, "candidate_max_seconds": 60})
            session.add_all([_segment(job, 1, 0, 30), _segment(job, 2, 30, 30)])
            session.flush()
            session.add_all([
                StreamEvent(job_id=job.id, start_seconds=28, end_seconds=29, category="high_motion",
                            evidence={"source": "measured", "score": 0.2}),
                StreamEvent(job_id=job.id, start_seconds=27, end_seconds=29, category="audio_peak",
                            evidence={"source": "measured", "rms": 0.3}),
                StreamEvent(job_id=job.id, start_seconds=30, end_seconds=30, category="capture_gap",
                            evidence={"reason": "missing source footage"}),
                StreamEvent(job_id=job.id, start_seconds=34, end_seconds=35, category="high_motion",
                            evidence={"source": "measured", "score": 0.2}),
                StreamEvent(job_id=job.id, start_seconds=34, end_seconds=35, category="audio_peak",
                            evidence={"source": "measured", "rms": 0.3}),
            ])
            session.flush()
            generate_candidates(session, job.id)
            candidates = list(session.scalars(select(ClipCandidate).order_by(ClipCandidate.start_seconds)))
            assert len(candidates) == 2
            assert candidates[0].end_seconds <= 30
            assert candidates[1].start_seconds >= 30
    finally:
        engine.dispose()


def test_repeated_visual_moment_is_not_selected_twice(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'repeat.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned.ts", platform="local_file", capabilities={}),
                            state="COMPLETED", settings={})
            session.add_all([_segment(job, 1, 0, 30), _segment(job, 2, 60, 30)])
            session.flush()
            samples = [{"score": 0.25, "frame_hash": "1234567890abcdef"},
                       {"score": 0.28, "frame_hash": "fedcba0987654321"}]
            for at in (12, 72):
                session.add(StreamEvent(job_id=job.id, start_seconds=at, end_seconds=at + 2,
                                        category="high_motion", evidence={"source": "measured", "samples": samples}))
                session.add(StreamEvent(job_id=job.id, start_seconds=at + 1, end_seconds=at + 2,
                                        category="audio_peak", evidence={"source": "measured", "rms": 0.3}))
            session.flush()
            generate_candidates(session, job.id)
            candidates = list(session.scalars(select(ClipCandidate)))
            assert len(candidates) == 1
            assert candidates[0].score_breakdown["components"]["novelty"] == 100
    finally:
        engine.dispose()


def test_semantic_event_gets_a_short_event_centred_window(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'semantic.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned.ts", platform="local_file", capabilities={}),
                            state="COMPLETED", settings={})
            session.add(_segment(job, 1, 0, 90))
            session.flush()
            for at in (10, 20, 30, 40):
                session.add(StreamEvent(job_id=job.id, start_seconds=at, end_seconds=at + 1,
                                        category="high_motion", evidence={"score": 0.2}))
            semantic = StreamEvent(job_id=job.id, start_seconds=40, end_seconds=42,
                                   category="vehicle_collision",
                                   evidence={"confidence": 0.9,
                                             "visual_evidence": "The car hits the barrier"})
            session.add_all([semantic, StreamEvent(job_id=job.id, start_seconds=41, end_seconds=42,
                                                   category="audio_peak", evidence={"rms": 0.4})])
            session.flush()
            candidates = generate_candidates(session, job.id)
            centered = next(item for item in candidates if item.anchor_event_id == semantic.id)
            assert 39 <= centered.start_seconds <= 40
            assert 60 <= centered.end_seconds <= 65
            assert centered.score_breakdown["semantic_anchor"] is True
    finally:
        engine.dispose()


def test_still_scene_dialogue_is_proposed_but_not_auto_selected_without_review(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'dialogue.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned.ts", platform="local_file", capabilities={}),
                            state="COMPLETED", settings={})
            session.add(_segment(job, 1, 0, 60))
            session.flush()
            session.add_all([
                TranscriptSegment(job_id=job.id, start_seconds=13, end_seconds=15,
                                  text="Where is that car going now?", confidence=0.85, words=[]),
                TranscriptSegment(job_id=job.id, start_seconds=17, end_seconds=19,
                                  text="It went into the river again!", confidence=0.86, words=[]),
            ])
            session.add(ClipCandidate(job_id=job.id, anchor_event_id="old-motion",
                                      start_seconds=10, end_seconds=35,
                                      category="multimodal_moment", score=90,
                                      score_breakdown={"semantic_anchor": False}))
            session.flush()
            candidates = generate_candidates(session, job.id)
            assert len(candidates) == 1
            assert candidates[0].category == "dialogue_scout"
            assert candidates[0].score_breakdown["dialogue_anchor"] is True
            assert candidates[0].start_seconds <= 13 < 19 <= candidates[0].end_seconds
            assert select_highlights(candidates, [], list(session.scalars(select(TranscriptSegment))),
                                     list(session.scalars(select(CaptureSegment))), None).selected_ids == []
            assert [item.id for item in generate_candidates(session, job.id)] == [candidates[0].id]
    finally:
        engine.dispose()


def test_specific_event_survives_an_existing_generic_window(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'overlap.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned.ts", platform="local_file", capabilities={}),
                            state="COMPLETED", settings={})
            session.add(_segment(job, 1, 0, 90))
            session.flush()
            session.add(ClipCandidate(job_id=job.id, anchor_event_id="old-motion",
                                      start_seconds=35, end_seconds=60, category="multimodal_moment",
                                      score=80, score_breakdown={"semantic_anchor": False}))
            event = StreamEvent(job_id=job.id, start_seconds=42, end_seconds=44,
                                category="vehicle_collision",
                                evidence={"confidence": 0.9, "visual_evidence": "The car hits a barrier"})
            session.add_all([event, StreamEvent(job_id=job.id, start_seconds=43, end_seconds=44,
                                                category="audio_peak", evidence={"rms": 0.4})])
            session.flush()
            generate_candidates(session, job.id)
            candidates = list(session.scalars(select(ClipCandidate)))
            assert any(item.anchor_event_id == event.id for item in candidates)
    finally:
        engine.dispose()


def test_worker_candidate_pass_limits_history_but_manual_backfill_remains_available(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'recent-candidates.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri="owned.ts", platform="local_file", capabilities={}),
                            state="CAPTURING", settings={})
            session.add_all([_segment(job, 1, 0, 30), _segment(job, 2, 1000, 30)])
            session.flush()
            job_id = job.id
            for at in (12, 1012):
                session.add(StreamEvent(job_id=job_id, start_seconds=at, end_seconds=at + 2,
                                        category="high_motion", evidence={"score": 0.3}))
                session.add(StreamEvent(job_id=job_id, start_seconds=at, end_seconds=at + 2,
                                        category="audio_peak", evidence={"rms": 0.4}))
            session.flush()
            recent = generate_candidates(session, job_id, recent_start=1000)
            assert len(recent) == 1 and recent[0].start_seconds >= 1000
            backfill = generate_candidates(session, job_id)
            assert any(item.start_seconds < 30 for item in backfill)
    finally:
        engine.dispose()


def test_real_media_analysis_creates_candidate(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    audio = storage / "pulse.wav"
    with wave.open(str(audio), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        samples = bytearray()
        for index in range(26 * 16000):
            value = int(24000 * math.sin(2 * math.pi * 440 * index / 16000)) if 11 <= index / 16000 < 13 else 0
            samples.extend(value.to_bytes(2, "little", signed=True))
        stream.writeframes(samples)
    video = storage / "moment.ts"
    ffmpeg, _ = executables()
    result = subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "color=c=black:size=160x90:rate=25:d=10",
        "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=25:d=6",
        "-f", "lavfi", "-i", "color=c=black:size=160x90:rate=25:d=10",
        "-i", str(audio), "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
        "-map", "[v]", "-map", "3:a", "-c:v", "libx264", "-g", "25", "-bf", "0",
        "-c:a", "aac", "-f", "mpegts", str(video),
    ], capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stderr
    engine = make_engine(f"sqlite:///{tmp_path / 'media.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            job = StreamJob(source=StreamSource(source_uri=str(video), platform="local_file", capabilities={}),
                            state="COMPLETED", settings={})
            segment = _segment(job, 1, 0, 26)
            segment.relative_path = "moment.ts"
            segment.analysis_state = "PENDING"
            session.add(segment)
        worker = AnalysisWorker(sessions, storage)

        class NoSpeech:
            identifier = "test/no-speech"
            version = "1"
            model_path = storage

            def transcribe(self, path: Path) -> list:
                return []

        worker.transcriber = NoSpeech()  # Speech inference is covered by separate model tests.
        assert worker.run_once()
        with sessions() as session:
            assert session.scalar(select(CaptureSegment)).analysis_state == "COMPLETED"
            candidate = session.scalar(select(ClipCandidate))
            assert candidate is not None
            assert 25 <= candidate.end_seconds - candidate.start_seconds <= 60
            assert candidate.score_breakdown["components"]["visual"] > 0
            assert candidate.score_breakdown["components"]["audio"] > 0
            assert session.scalar(select(ClipProject)).candidate_id == candidate.id
            assert session.scalar(select(EditVersion)).version_number == 1
    finally:
        engine.dispose()
