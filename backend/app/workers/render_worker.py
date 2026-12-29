"""Independent, persistent FFmpeg render worker with QC-gated assets."""
import argparse
from datetime import timedelta
import json
import logging
from pathlib import Path
import time
from uuid import uuid4
import threading

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.core.logging import configure_logging
from app.database.models import (ClipCandidate, EditVersion, QualityReport, RenderAsset,
                                 RenderJob, StreamEvent, TranscriptSegment, utc_now)
from app.database.session import make_engine, make_session_factory
from app.editing.edl import EditPlan
from app.quality.technical import validate_render
from app.quality.editorial import review_editorial, spoken_boundary_errors
from app.rendering.captions import captionable_transcript, write_captions
from app.rendering.ffmpeg import render_video
from app.rendering.preview import create_contact_sheet
from app.rendering.source import materialize_source, source_parts
from app.ingestion.media_tools import probe_media
from app.publishing.jobs import queue_after_qc
from app.workflow.finalization import finish_finalizing_jobs


log = logging.getLogger(__name__)


class RenderWorker:
    def __init__(self, sessions: sessionmaker[Session], storage_dir: Path):
        self.sessions = sessions
        self.storage_dir = storage_dir.resolve()
        self.worker_id = uuid4().hex

    def claim_next(self) -> str | None:
        stale = utc_now() - timedelta(minutes=2)
        with self.sessions.begin() as session:
            ids = session.scalars(select(RenderJob.id).where(
                (RenderJob.state == "QUEUED") |
                ((RenderJob.state == "RUNNING") & (RenderJob.claimed_at < stale)))
                .order_by(RenderJob.created_at).limit(10)).all()
            for render_id in ids:
                result = session.execute(update(RenderJob).where(RenderJob.id == render_id)
                    .where((RenderJob.state == "QUEUED") |
                           ((RenderJob.state == "RUNNING") & (RenderJob.claimed_at < stale)))
                    .values(state="RUNNING", worker_id=self.worker_id, claimed_at=utc_now(),
                            attempt=RenderJob.attempt + 1, error=None))
                if result.rowcount == 1:
                    return render_id
        return None

    def _heartbeat(self, render_id: str, stop: threading.Event) -> None:
        while not stop.wait(20):
            try:
                with self.sessions.begin() as session:
                    session.execute(update(RenderJob).where(RenderJob.id == render_id,
                                                            RenderJob.worker_id == self.worker_id,
                                                            RenderJob.state == "RUNNING")
                                    .values(claimed_at=utc_now()))
            except Exception:
                log.exception("Render heartbeat failed for %s", render_id)

    def run_once(self) -> bool:
        render_id = self.claim_next()
        if render_id is None:
            return bool(finish_finalizing_jobs(self.sessions))
        stop = threading.Event()
        heart = threading.Thread(target=self._heartbeat, args=(render_id, stop), daemon=True)
        heart.start()
        try:
            self._render(render_id)
        except Exception as exc:
            log.exception("Render %s failed", render_id)
            with self.sessions.begin() as session:
                render = session.get(RenderJob, render_id)
                if render and render.worker_id == self.worker_id:
                    render.state = "FAILED"
                    render.error = str(exc)[:2000]
                    render.worker_id = None
                    render.claimed_at = None
        finally:
            stop.set()
            heart.join(timeout=5)
        finish_finalizing_jobs(self.sessions)
        return True

    def _render(self, render_id: str) -> None:
        with self.sessions() as session:
            render = session.get(RenderJob, render_id)
            version = session.get(EditVersion, render.edit_version_id)
            if version is None:
                raise ValueError("Edit version missing")
            candidate = version.project.candidate
            plan = EditPlan.model_validate(version.edl.timeline)
            if plan.candidate_id != candidate.id:
                raise ValueError("EDL belongs to another candidate")
            parts = source_parts(session, candidate, self.storage_dir,
                                 plan.source_range.start, plan.source_range.end)
            transcript = list(session.scalars(select(TranscriptSegment).where(
                TranscriptSegment.job_id == candidate.job_id,
                TranscriptSegment.start_seconds < plan.source_range.end,
                TranscriptSegment.end_seconds > plan.source_range.start)))
            events = list(session.scalars(select(StreamEvent).where(
                StreamEvent.job_id == candidate.job_id,
                StreamEvent.start_seconds < plan.source_range.end,
                StreamEvent.end_seconds > plan.source_range.start)))
            caption_transcript = captionable_transcript(transcript, plan)
            job_id, candidate_id = candidate.job_id, candidate.id
        source_metadata = probe_media(parts[0].path)
        source_video = next((item for item in source_metadata.get("streams", [])
                             if item.get("codec_type") == "video"), None)
        source_aspect = (float(source_video["width"]) / float(source_video["height"])
                         if source_video and source_video.get("width") and source_video.get("height") else 16 / 9)
        directory = self.storage_dir / "streams" / job_id / "exports" / candidate_id / render_id
        if not directory.resolve().is_relative_to(self.storage_dir):
            raise ValueError("Render destination escapes storage")
        directory.mkdir(parents=True, exist_ok=True)
        project_path = directory / "project.json"
        pending_project = directory / "project.part.json"
        pending_project.write_text(json.dumps({
            "edit_plan": plan.model_dump(mode="json"),
            "source_parts": [{"path": part.path.relative_to(self.storage_dir).as_posix(),
                              "start": part.start, "end": part.end} for part in parts],
        }, indent=2), encoding="utf-8")
        pending_project.replace(project_path)
        mezzanine = directory / "source.part.mp4"
        output = directory / "render.part.mp4"
        try:
            final = next((path for path in (directory / "render.mp4", directory / "render.failed.mp4") if path.is_file()), None)
            already_rendered = final is not None
            encoder_used = "unknown_recovered"
            if final is not None:
                has_audio = any(item.get("codec_type") == "audio" for item in probe_media(parts[0].path).get("streams", []))
                has_captions = (directory / "captions.ass").is_file()
                quality = validate_render(final, plan.source_range.end - plan.source_range.start,
                                          plan.canvas.fps, has_audio, bool(caption_transcript), has_captions)
            else:
                preset = get_settings().render_preset
                has_audio = materialize_source(parts, mezzanine, preset)
                has_captions = write_captions(directory / "captions.ass", plan, caption_transcript)
                encoder_used = render_video(mezzanine, output, plan, has_audio, has_captions,
                                            preset, get_settings().render_encoder)
                quality = validate_render(output, plan.source_range.end - plan.source_range.start,
                                          plan.canvas.fps, has_audio, bool(caption_transcript), has_captions)
            omitted = len(transcript) - len(caption_transcript)
            if omitted:
                quality.results["warnings"].append(
                    f"{omitted} low-confidence speech segment(s) omitted from captions")
            editorial = review_editorial(plan, events, transcript, source_aspect)
            quality.results.update({key: value for key, value in editorial.items() if key != "warnings"})
            quality.results["warnings"].extend(editorial["warnings"])
            boundary_errors = spoken_boundary_errors(plan, transcript)
            if boundary_errors:
                quality.results["critical"].extend(boundary_errors)
                quality.results["technical_score"] = max(0, quality.results["technical_score"] - 25 * len(boundary_errors))
                quality = type(quality)(False, quality.results)
            if not already_rendered:
                final = directory / ("render.mp4" if quality.passed else "render.failed.mp4")
                output.replace(final)
            contact_sheet = directory / "contact_sheet.jpg"
            if not contact_sheet.is_file():
                try:
                    create_contact_sheet(final, contact_sheet)
                except (OSError, ValueError):
                    log.exception("Contact sheet unavailable for render %s", render_id)
            with self.sessions.begin() as session:
                render = session.get(RenderJob, render_id)
                if render.worker_id != self.worker_id:
                    raise RuntimeError("Render claim was lost")
                asset = RenderAsset(render_job_id=render_id, relative_path=final.relative_to(self.storage_dir).as_posix(),
                                    profile={"width": 1080, "height": 1920, "fps": plan.canvas.fps,
                                             "codec": "h264", "encoder": encoder_used,
                                             "audio": has_audio, "captions": has_captions})
                session.add(asset)
                session.flush()
                session.add(QualityReport(render_asset_id=asset.id, passed=quality.passed, results=quality.results))
                render.state = "COMPLETED" if quality.passed else "FAILED_QC"
                render.error = None if quality.passed else "; ".join(quality.results["critical"])
                render.worker_id = None
                render.claimed_at = None
                if quality.passed:
                    queue_after_qc(session, render, asset)
        finally:
            mezzanine.unlink(missing_ok=True)

    def run_forever(self) -> None:
        log.info("Render worker started: %s", self.worker_id)
        while True:
            self.run_once()
            time.sleep(2)


def main() -> None:
    parser = argparse.ArgumentParser(description="Render approved edit plans locally")
    parser.add_argument("--once", action="store_true", help="Process one queued render and exit")
    args = parser.parse_args()
    configure_logging(get_settings().log_level)
    engine = make_engine()
    try:
        worker = RenderWorker(make_session_factory(engine), get_settings().storage_dir)
        if args.once:
            worker.run_once()
        else:
            worker.run_forever()
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
