"""Independent local vision worker for reviewable YouTube metadata drafts."""
import argparse
from dataclasses import replace
from datetime import timedelta
import logging
from pathlib import Path
import threading
import time
from uuid import uuid4

import httpx

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app.analysis.gemini_client import GeminiJsonClient
from app.config import get_settings
from app.core.logging import configure_logging
from app.database.models import PackagingJob, utc_now
from app.database.session import make_engine, make_session_factory
from app.packaging.draft import collect_evidence, generate_draft
from app.packaging.insights import fetch_channel_insights


log = logging.getLogger(__name__)


class PackagingWorker:
    def __init__(self, sessions: sessionmaker[Session], storage_dir: Path):
        self.sessions = sessions
        self.storage_dir = storage_dir.resolve()
        self.worker_id = uuid4().hex
        settings = get_settings()
        self.gemini = (GeminiJsonClient(settings.gemini_model, settings.gemini_api_key_file)
                       if settings.vision_provider == "gemini" else None)

    def claim_next(self) -> str | None:
        stale = utc_now() - timedelta(minutes=5)
        with self.sessions.begin() as session:
            ids = session.scalars(select(PackagingJob.id).where(
                (PackagingJob.state == "QUEUED") |
                ((PackagingJob.state == "RUNNING") & (PackagingJob.claimed_at < stale)))
                .order_by(PackagingJob.created_at).limit(10)).all()
            for job_id in ids:
                changed = session.execute(update(PackagingJob).where(PackagingJob.id == job_id)
                    .where((PackagingJob.state == "QUEUED") |
                           ((PackagingJob.state == "RUNNING") & (PackagingJob.claimed_at < stale)))
                    .values(state="RUNNING", worker_id=self.worker_id, claimed_at=utc_now(),
                            attempt=PackagingJob.attempt + 1, error=None))
                if changed.rowcount == 1:
                    return job_id
        return None

    def _heartbeat(self, job_id: str, stop: threading.Event) -> None:
        while not stop.wait(20):
            try:
                with self.sessions.begin() as session:
                    session.execute(update(PackagingJob).where(PackagingJob.id == job_id,
                                                               PackagingJob.worker_id == self.worker_id,
                                                               PackagingJob.state == "RUNNING")
                                    .values(claimed_at=utc_now()))
            except Exception:
                log.exception("Packaging heartbeat failed for %s", job_id)

    def run_once(self) -> bool:
        job_id = self.claim_next()
        if job_id is None:
            return False
        stop = threading.Event()
        heart = threading.Thread(target=self._heartbeat, args=(job_id, stop), daemon=True)
        heart.start()
        try:
            with self.sessions() as session:
                job = session.get(PackagingJob, job_id)
                context = job.context_json or {}
                evidence = collect_evidence(session, job.render_job_id, self.storage_dir,
                                            context.get("game_name", ""),
                                            context.get("creator_note", ""))
            with httpx.Client(timeout=20, follow_redirects=False) as client:
                insights = fetch_channel_insights(get_settings(), client)
            if insights.examples:
                evidence = replace(evidence, channel_examples=[item.model_dump() for item in insights.examples])
            result = generate_draft(evidence, get_settings().packaging_model, gemini=self.gemini)
            if not insights.available and insights.reason:
                result.warnings.append(insights.reason)
            with self.sessions.begin() as session:
                job = session.get(PackagingJob, job_id)
                if job is None or job.worker_id != self.worker_id:
                    raise RuntimeError("Packaging claim was lost")
                job.state = "COMPLETED"
                job.result_json = result.model_dump(mode="json")
                job.model_name = result.model
                job.error = None
                job.worker_id = None
                job.claimed_at = None
        except Exception as exc:
            log.exception("Packaging %s failed", job_id)
            with self.sessions.begin() as session:
                job = session.get(PackagingJob, job_id)
                if job is not None and job.worker_id == self.worker_id:
                    job.state = "FAILED"
                    job.error = str(exc)[:2000]
                    job.worker_id = None
                    job.claimed_at = None
        finally:
            stop.set()
            heart.join(timeout=5)
        return True

    def run_forever(self) -> None:
        log.info("Packaging worker started: %s", self.worker_id)
        while True:
            self.run_once()
            time.sleep(2)


def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare local vision-assisted video metadata")
    parser.add_argument("--once", action="store_true", help="Process one queued draft and exit")
    args = parser.parse_args()
    configure_logging(get_settings().log_level)
    engine = make_engine()
    try:
        worker = PackagingWorker(make_session_factory(engine), get_settings().storage_dir)
        if args.once:
            worker.run_once()
        else:
            worker.run_forever()
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
