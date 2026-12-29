"""Independent YouTube upload worker with resumable sessions and uncertain-result guard."""
import argparse
from datetime import timedelta
import logging
from pathlib import Path
import threading
import time
from uuid import uuid4

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.core.logging import configure_logging
from app.database.models import (PublishedVideo, PublishingJob, RenderAsset, utc_now)
from app.database.session import make_engine, make_session_factory
from app.publishing.credentials import protect, unprotect
from app.publishing.upload import RetryableUploadError, UncertainUploadError, get_processing_status, upload_video
from app.publishing.youtube import RetryableYoutubeError, YoutubeError, access_token


log = logging.getLogger(__name__)


class PublishWorker:
    def __init__(self, sessions: sessionmaker[Session], storage_dir: Path):
        self.sessions = sessions
        self.storage_dir = storage_dir.resolve()
        self.worker_id = uuid4().hex

    def claim_next(self) -> str | None:
        now = utc_now()
        stale = now - timedelta(minutes=3)
        available = ((PublishingJob.state.in_(["QUEUED", "RETRY", "PROCESSING"])) &
                     ((PublishingJob.next_attempt_at.is_(None)) | (PublishingJob.next_attempt_at <= now)))
        abandoned = ((PublishingJob.state == "UPLOADING") & (PublishingJob.claimed_at < stale))
        with self.sessions.begin() as session:
            ids = session.scalars(select(PublishingJob.id).where(available | abandoned)
                                  .order_by(PublishingJob.created_at).limit(10)).all()
            for job_id in ids:
                result = session.execute(update(PublishingJob).where(PublishingJob.id == job_id)
                    .where(available | abandoned).values(state="UPLOADING", worker_id=self.worker_id,
                                                         claimed_at=now, attempt=PublishingJob.attempt + 1,
                                                         error=None))
                if result.rowcount == 1:
                    return job_id
        return None

    def _heartbeat(self, job_id: str, stop: threading.Event) -> None:
        while not stop.wait(20):
            try:
                with self.sessions.begin() as session:
                    session.execute(update(PublishingJob).where(PublishingJob.id == job_id,
                                                                  PublishingJob.worker_id == self.worker_id)
                                    .values(claimed_at=utc_now()))
            except Exception:
                log.exception("Publish heartbeat failed for %s", job_id)

    def _owned(self, session, job_id: str) -> PublishingJob:
        job = session.get(PublishingJob, job_id)
        if job is None or job.worker_id != self.worker_id:
            raise RuntimeError("Publish claim was lost")
        return job

    def _save_session(self, job_id: str, url: str) -> None:
        with self.sessions.begin() as session:
            self._owned(session, job_id).upload_session_blob = protect(url)

    def _save_progress(self, job_id: str, offset: int) -> None:
        with self.sessions.begin() as session:
            self._owned(session, job_id).bytes_uploaded = offset

    def _process(self, job_id: str) -> None:
        with self.sessions() as session:
            job = self._owned(session, job_id)
            asset = session.get(RenderAsset, job.render_asset_id)
            if asset is None:
                raise YoutubeError("Rendered asset missing")
            path = (self.storage_dir / asset.relative_path).resolve()
            if not path.is_relative_to(self.storage_dir) or not path.is_file():
                raise YoutubeError("Rendered video file missing")
            published = session.scalar(select(PublishedVideo).where(PublishedVideo.publishing_job_id == job_id))
            remote_id = published.remote_id if published else None
            session_url = unprotect(job.upload_session_blob) if job.upload_session_blob else None
            metadata = job.metadata_json
            privacy, notify = job.privacy_status, job.notify_subscribers

        with httpx.Client(timeout=httpx.Timeout(120, connect=15), follow_redirects=False) as client:
            token = access_token(get_settings(), client)
            if remote_id is None:
                remote_id = upload_video(client, token, path, metadata, privacy, notify, session_url,
                                         lambda url: self._save_session(job_id, url),
                                         lambda offset: self._save_progress(job_id, offset))
                with self.sessions.begin() as session:
                    job = self._owned(session, job_id)
                    session.add(PublishedVideo(publishing_job_id=job_id, remote_id=remote_id,
                                               privacy_status=privacy, processing_status="PROCESSING"))
                    session.flush()
            status = get_processing_status(client, token, remote_id)
        with self.sessions.begin() as session:
            job = self._owned(session, job_id)
            published = session.scalar(select(PublishedVideo).where(PublishedVideo.publishing_job_id == job_id))
            published.processing_status = status
            job.state = status
            job.next_attempt_at = utc_now() + timedelta(seconds=60) if status == "PROCESSING" else None
            job.error = "YouTube rejected or failed processing" if status == "FAILED" else None
            job.worker_id = None
            job.claimed_at = None
            job.upload_session_blob = None

    def run_once(self) -> bool:
        job_id = self.claim_next()
        if job_id is None:
            return False
        stop = threading.Event()
        heart = threading.Thread(target=self._heartbeat, args=(job_id, stop), daemon=True)
        heart.start()
        try:
            self._process(job_id)
        except (RetryableUploadError, RetryableYoutubeError) as exc:
            log.warning("Publish %s retryable error: %s", job_id, exc)
            with self.sessions.begin() as session:
                job = self._owned(session, job_id)
                job.state = "RETRY" if job.attempt < 5 else "FAILED"
                job.error = str(exc)[:2000]
                job.next_attempt_at = (utc_now() + timedelta(seconds=min(300, 2 ** job.attempt * 10))) if job.state == "RETRY" else None
                job.worker_id = None
                job.claimed_at = None
        except (UncertainUploadError, YoutubeError, OSError, ValueError) as exc:
            log.warning("Publish %s stopped: %s", job_id, exc)
            with self.sessions.begin() as session:
                job = self._owned(session, job_id)
                job.state = "NEEDS_REVIEW" if isinstance(exc, UncertainUploadError) else "FAILED"
                job.error = str(exc)[:2000]
                job.next_attempt_at = None
                job.worker_id = None
                job.claimed_at = None
        except Exception:
            log.exception("Unexpected publish worker failure for %s", job_id)
            raise
        finally:
            stop.set()
            heart.join(timeout=5)
        return True


def main() -> None:
    parser = argparse.ArgumentParser(description="ClipForge independent YouTube publishing worker")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    settings = get_settings()
    configure_logging(settings.log_level)
    engine = make_engine()
    worker = PublishWorker(make_session_factory(engine), settings.storage_dir)
    try:
        if args.once:
            worker.run_once()
        else:
            while True:
                if not worker.run_once():
                    time.sleep(3)
    except KeyboardInterrupt:
        log.info("Publish worker stopped")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
