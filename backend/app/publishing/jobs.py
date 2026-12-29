"""Automatic upload queue policy applied only after a render passes QC."""
from datetime import datetime, timezone
import hashlib

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database.models import (AuditLog, ConnectedAccount, EditVersion, PublishingJob,
                                 RenderAsset, RenderJob)


def queue_after_qc(session: Session, render: RenderJob, asset: RenderAsset) -> PublishingJob | None:
    account = session.scalar(select(ConnectedAccount).where(ConnectedAccount.provider == "youtube",
                                                           ConnectedAccount.enabled.is_(True)))
    if (account is None or not account.external_id or not account.credential_ref
            or account.policy not in {"AUTO_UNLISTED", "AUTO_PUBLIC"}):
        return None
    existing = session.scalar(select(PublishingJob).where(PublishingJob.render_asset_id == asset.id,
                                                          PublishingJob.destination == "youtube"))
    if existing:
        return existing
    midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    count = session.scalar(select(func.count()).select_from(PublishingJob)
                           .where(PublishingJob.destination == "youtube", PublishingJob.created_at >= midnight))
    if count >= account.daily_limit:
        return None
    version = session.get(EditVersion, render.edit_version_id)
    if version is None:
        return None
    another_version = session.scalar(select(PublishingJob.id)
        .join(RenderAsset, PublishingJob.render_asset_id == RenderAsset.id)
        .join(RenderJob, RenderAsset.render_job_id == RenderJob.id)
        .join(EditVersion, RenderJob.edit_version_id == EditVersion.id)
        .where(EditVersion.project_id == version.project_id,
               PublishingJob.destination == "youtube"))
    if another_version:
        return None
    privacy = "public" if account.policy == "AUTO_PUBLIC" else "unlisted"
    title = version.project.title.strip()[:100] or "ClipForge highlight"
    key = hashlib.sha256(f"youtube:{account.external_id}:{asset.id}".encode()).hexdigest()
    job = PublishingJob(render_asset_id=asset.id, destination="youtube", state="QUEUED",
                        idempotency_key=key, metadata_json={"title": title, "description": "", "tags": []},
                        privacy_status=privacy, notify_subscribers=account.notify_subscribers)
    session.add(job)
    session.flush()
    session.add(AuditLog(actor="configured_policy", action="queue_youtube_publish",
                         entity_type="publishing_job", entity_id=job.id,
                         details={"policy": account.policy, "render_id": render.id}))
    return job
