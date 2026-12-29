"""Independent per-segment analysis worker with persistent claims."""
from datetime import timedelta
import argparse
import logging
from pathlib import Path
import time
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app.analysis.pipeline import analyze_segment
from app.analysis.facecam import MediaPipeFaceProvider, Region, correlate_visible_speech, save_layout_sample
from app.analysis.gaming import GeminiGamingVision, LocalGamingVision
from app.analysis.event_merger import persist_observation
from app.analysis.transcription import FasterWhisperProvider
from app.analysis.vision import OpenCvEvidenceProvider
from app.config import get_settings
from app.core.logging import configure_logging
from app.database.models import CaptureSegment, LayoutProfile, ModelRegistry, TranscriptSegment, utc_now
from app.database.session import make_engine, make_session_factory
from app.ingestion.media_tools import probe_media
from app.intelligence.candidates import generate_candidates
from app.director.edit_planner import ensure_edit_plan
from app.workflow.finalization import queue_final_renders

log = logging.getLogger(__name__)


def scout_due(sequence: int, start: float, duration: float, interval: int) -> bool:
    """Spread optional cloud vision calls across a long captured timeline."""
    return (sequence == 1 or int(start // interval) !=
            int(max(0.0, start - duration) // interval))


class AnalysisWorker:
    def __init__(self, sessions: sessionmaker[Session], storage_dir: Path):
        self.sessions = sessions
        self.storage_dir = storage_dir.resolve()
        self.worker_id = uuid4().hex
        self.vision = OpenCvEvidenceProvider()
        settings = get_settings()
        self.game_vision: LocalGamingVision | GeminiGamingVision = (
            GeminiGamingVision(settings.gemini_model, settings.gemini_api_key_file)
            if settings.vision_provider == "gemini" else LocalGamingVision(settings.vision_model))
        self.transcriber: FasterWhisperProvider | None = None

    def claim_next(self) -> str | None:
        stale = utc_now() - timedelta(minutes=10)
        with self.sessions.begin() as session:
            ids = session.scalars(
                select(CaptureSegment.id)
                .where((CaptureSegment.analysis_state == "PENDING") |
                       ((CaptureSegment.analysis_state == "RUNNING") & (CaptureSegment.analysis_claimed_at < stale)))
                .order_by(CaptureSegment.created_at).limit(10)
            ).all()
            for segment_id in ids:
                updated = session.execute(
                    update(CaptureSegment).where(CaptureSegment.id == segment_id)
                    .where((CaptureSegment.analysis_state == "PENDING") |
                           ((CaptureSegment.analysis_state == "RUNNING") & (CaptureSegment.analysis_claimed_at < stale)))
                    .values(analysis_state="RUNNING", analysis_worker_id=self.worker_id,
                            analysis_claimed_at=utc_now(), analysis_error=None)
                )
                if updated.rowcount == 1:
                    return segment_id
        return None

    def run_once(self) -> bool:
        segment_id = self.claim_next()
        if segment_id is None:
            return bool(queue_final_renders(self.sessions))
        try:
            self._analyze(segment_id)
        except Exception as exc:
            log.exception("Analysis failed for segment %s", segment_id)
            with self.sessions.begin() as session:
                segment = session.get(CaptureSegment, segment_id)
                if segment and segment.analysis_worker_id == self.worker_id:
                    segment.analysis_state = "FAILED"
                    segment.analysis_error = str(exc)[:2000]
                    segment.analysis_worker_id = None
        queue_final_renders(self.sessions)
        return True

    def _analyze(self, segment_id: str) -> None:
        with self.sessions() as session:
            segment = session.get(CaptureSegment, segment_id)
            if segment is None:
                return
            path = (self.storage_dir / segment.relative_path).resolve()
            if not path.is_relative_to(self.storage_dir):
                raise ValueError("Segment path escapes storage directory")
            base_time = segment.source_start_seconds or 0.0
            job_id = segment.job_id
            source_id = segment.job.source_id
            sequence = segment.sequence
            layout = session.scalar(select(LayoutProfile).where(LayoutProfile.source_id == source_id))
            facecam_region = (layout.regions or {}).get("facecam_region") if layout else None
        metadata = probe_media(path)
        video = next((stream for stream in metadata.get("streams", [])
                      if stream.get("codec_type") == "video"), None)
        source_aspect = (float(video["width"]) / float(video["height"])
                         if video and video.get("width") and video.get("height") else 16 / 9)
        has_audio = any(stream.get("codec_type") == "audio" for stream in metadata.get("streams", []))
        if has_audio and self.transcriber is None:
            self.transcriber = FasterWhisperProvider()
        result = analyze_segment(path, self.vision, self.transcriber if has_audio else None)
        settings = get_settings()
        inspect_scene = (settings.vision_provider != "gemini" or
                         scout_due(sequence, base_time, segment.duration_seconds or 0,
                                   settings.gemini_scout_interval_seconds))
        game_observations = self.game_vision.observe(path, result.observations) if inspect_scene else []
        result.observations.extend(game_observations)
        if sequence == 1:
            save_layout_sample(path, self.storage_dir / "streams" / job_id / "analysis" / "layout_sample.jpg")
        face_model = self.storage_dir / "models" / "face_landmarker.task"
        detected_layout = None
        face_observations = []
        if face_model.is_file():
            face_provider = MediaPipeFaceProvider(face_model)
            if layout is None and sequence == 1:
                detected_layout = face_provider.detect_layout(path)
                facecam_region = detected_layout.region.model_dump() if detected_layout.region else None
            if facecam_region:
                face_observations = face_provider.track(path, Region.model_validate(facecam_region))
                face_observations.extend(correlate_visible_speech(face_observations, result.speech))
        with self.sessions.begin() as session:
            segment = session.get(CaptureSegment, segment_id)
            if segment.analysis_worker_id != self.worker_id:
                raise RuntimeError("Analysis claim was lost")
            for observation in result.observations:
                persist_observation(session, job_id, segment_id, base_time, observation)
            if detected_layout is not None:
                existing_layout = session.scalar(select(LayoutProfile).where(LayoutProfile.source_id == source_id))
                if existing_layout is None:
                    session.add(LayoutProfile(source_id=source_id, regions={
                        "gameplay_region": {"x": 0, "y": 0, "width": 1, "height": 1},
                        "facecam_region": facecam_region, "protected_regions": [],
                        "method": "mediapipe_face_landmarker", "sampled_frames": detected_layout.sampled_frames,
                        "matched_frames": detected_layout.matched_frames,
                    }, confidence=detected_layout.confidence, user_confirmed=False))
                elif existing_layout.user_confirmed:
                    face_observations = []
            for observation in face_observations:
                persist_observation(session, job_id, segment_id, base_time, observation)
            for speech in result.speech:
                words = [{**word, "start": base_time + word["start"], "end": base_time + word["end"]} for word in speech.words]
                session.add(TranscriptSegment(
                    job_id=job_id, start_seconds=base_time + speech.start, end_seconds=base_time + speech.end,
                    text=speech.text, language=speech.language, confidence=speech.confidence, words=words,
                ))
            if self.transcriber is not None:
                existing = session.scalar(select(ModelRegistry).where(ModelRegistry.identifier == self.transcriber.identifier))
                if existing is None:
                    session.add(ModelRegistry(
                        identifier=self.transcriber.identifier, version=self.transcriber.version,
                        file_path=str(self.transcriber.model_path),
                        license="MIT" if self.transcriber.identifier in {
                            "Systran/faster-whisper-tiny", "Systran/faster-whisper-base",
                            "Systran/faster-whisper-small"} else None,
                        tasks=["transcription", "voice_activity"], device=get_settings().whisper_device,
                        quantization=get_settings().whisper_compute_type, performance={},
                    ))
            if face_model.is_file():
                face_identifier = "google/mediapipe-face-landmarker-float16"
                if session.scalar(select(ModelRegistry.id).where(ModelRegistry.identifier == face_identifier)) is None:
                    session.add(ModelRegistry(identifier=face_identifier, version="1", file_path=str(face_model),
                                              license="Apache-2.0", tasks=["face_landmarks", "face_tracking"],
                                              device="cpu", quantization="float16", performance={}))
            if game_observations:
                identifier = f"{self.game_vision.provider_name}/{self.game_vision.model}"
                existing_model = session.scalar(select(ModelRegistry).where(ModelRegistry.identifier == identifier))
                if existing_model is None:
                    session.add(ModelRegistry(identifier=identifier,
                                              version=self.game_vision.digest or self.game_vision.model,
                                              tasks=["gaming_event_recognition"],
                                              device="cloud" if self.game_vision.provider_name == "gemini" else "local",
                                              performance={"human_review_required": True,
                                                           "frames_per_judgment": 3, "max_judgments_per_segment": 2}))
                elif self.game_vision.digest and existing_model.version != self.game_vision.digest:
                    existing_model.version = self.game_vision.digest
            segment.analysis_state = "COMPLETED"
            segment.analysis_claimed_at = None
            segment.analysis_worker_id = None
            segment.analysis_error = None
            session.flush()
            for candidate in generate_candidates(session, job_id, recent_start=base_time):
                ensure_edit_plan(session, candidate, source_aspect=source_aspect)

    def run_forever(self) -> None:
        log.info("Analysis worker started: %s", self.worker_id)
        while True:
            self.run_once()
            time.sleep(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="Analyze captured stream segments")
    parser.add_argument("--once", action="store_true", help="Analyze one pending segment and exit")
    args = parser.parse_args()
    configure_logging(get_settings().log_level)
    engine = make_engine()
    try:
        worker = AnalysisWorker(make_session_factory(engine), get_settings().storage_dir)
        if args.once:
            worker.run_once()
        else:
            worker.run_forever()
    except KeyboardInterrupt:
        log.info("Analysis worker interrupted")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
