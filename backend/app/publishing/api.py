"""Loopback account connection, policy and QC-gated upload queue endpoints."""
from datetime import datetime, timedelta, timezone
import hashlib
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
import httpx
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.config import get_settings
from app.database.models import (AuditLog, ConnectedAccount, EditVersion, PackagingJob, PublishedVideo,
                                 PublishingJob, QualityReport, RenderAsset, RenderJob, UserSettings, utc_now)
from app.packaging.timing import TimingPreferences, TimingRecommendation, recommend_time
from app.packaging.insights import ChannelInsights, fetch_channel_insights
from app.publishing.youtube import YoutubeError, access_token, begin_oauth, finish_oauth
from app.publishing.schedule import get_owned_video, parse_publish_at, schedule_public_video


router = APIRouter(prefix="/api/youtube", tags=["youtube"])
Policy = Literal["PRIVATE_ONLY", "REVIEW_REQUIRED", "AUTO_UNLISTED", "AUTO_PUBLIC"]
Privacy = Literal["private", "unlisted", "public"]


class AccountResponse(BaseModel):
    connected: bool
    channel_id: str | None = None
    channel_title: str | None = None
    policy: Policy = "PRIVATE_ONLY"
    daily_limit: int = 3
    notify_subscribers: bool = False


class PolicyRequest(BaseModel):
    policy: Policy
    daily_limit: int = Field(default=3, ge=1, le=20)
    notify_subscribers: bool = False
    acknowledge_auto_public: bool = False


class PublishRequest(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=5000)
    tags: list[str] = Field(default_factory=list, max_length=20)
    privacy_status: Privacy = "private"
    notify_subscribers: bool = False
    approved_for_external_upload: bool = False
    allow_additional_version: bool = False


class PublishResponse(BaseModel):
    id: str
    render_asset_id: str
    state: str
    privacy_status: str
    title: str
    bytes_uploaded: int
    attempt: int
    error: str | None
    video_id: str | None
    processing_status: str | None
    scheduled_publish_at: str | None = None


class RetryPublishRequest(BaseModel):
    confirmed_no_remote_duplicate: bool = False


class PackagingRequest(BaseModel):
    game_name: str = Field(default="", max_length=80)
    creator_note: str = Field(default="", max_length=500)
    regenerate: bool = False


class PackagingResponse(BaseModel):
    id: str
    render_job_id: str
    state: str
    context: dict
    result: dict | None
    error: str | None


class TimingResponse(BaseModel):
    preferences: TimingPreferences
    recommendation: TimingRecommendation


class ScheduleRequest(BaseModel):
    publish_at_utc: datetime
    approved_for_publication: bool = False


def _account(session) -> ConnectedAccount | None:
    return session.scalar(select(ConnectedAccount).where(ConnectedAccount.provider == "youtube"))


def _account_response(account: ConnectedAccount | None) -> AccountResponse:
    if account is None:
        return AccountResponse(connected=False)
    return AccountResponse(connected=account.enabled, channel_id=account.external_id,
                           channel_title=account.account_label, policy=account.policy,
                           daily_limit=account.daily_limit,
                           notify_subscribers=account.notify_subscribers)


def _publish_response(session, job: PublishingJob) -> PublishResponse:
    published = session.scalar(select(PublishedVideo).where(PublishedVideo.publishing_job_id == job.id))
    return PublishResponse(id=job.id, render_asset_id=job.render_asset_id, state=job.state,
                           privacy_status=published.privacy_status if published else job.privacy_status,
                           title=job.metadata_json.get("title", ""),
                           bytes_uploaded=job.bytes_uploaded, attempt=job.attempt, error=job.error,
                           video_id=published.remote_id if published else None,
                           processing_status=published.processing_status if published else None,
                           scheduled_publish_at=(published.scheduled_publish_at.replace(tzinfo=timezone.utc).isoformat()
                                                 if published and published.scheduled_publish_at else None))


def _packaging_response(job: PackagingJob) -> PackagingResponse:
    return PackagingResponse(id=job.id, render_job_id=job.render_job_id, state=job.state,
                             context=job.context_json, result=job.result_json, error=job.error)


def _timing_preferences(session) -> TimingPreferences:
    settings = session.scalar(select(UserSettings).order_by(UserSettings.created_at).limit(1))
    return TimingPreferences.model_validate((settings.settings or {}).get("youtube_timing", {})) if settings else TimingPreferences()


@router.get("/insights", response_model=ChannelInsights)
def get_youtube_insights(request: Request) -> ChannelInsights:
    with request.app.state.sessions() as session:
        account = _account(session)
        if account is None or not account.enabled:
            return ChannelInsights(available=False, reason="Connect a YouTube channel to inspect recent audience performance.")
    with httpx.Client(timeout=20, follow_redirects=False) as client:
        return fetch_channel_insights(get_settings(), client)


@router.get("/timing", response_model=TimingResponse)
def get_youtube_timing(request: Request) -> TimingResponse:
    with request.app.state.sessions() as session:
        preferences = _timing_preferences(session)
        return TimingResponse(preferences=preferences, recommendation=recommend_time(preferences))


@router.put("/timing", response_model=TimingResponse)
def save_youtube_timing(request: Request, preferences: TimingPreferences) -> TimingResponse:
    with request.app.state.sessions.begin() as session:
        row = session.scalar(select(UserSettings).order_by(UserSettings.created_at).limit(1))
        if row is None:
            row = UserSettings(settings={})
            session.add(row)
            session.flush()
        row.settings = {**(row.settings or {}), "youtube_timing": preferences.model_dump(mode="json")}
        session.add(AuditLog(actor="local_user", action="save_youtube_timing", entity_type="user_settings",
                             entity_id=row.id, details={"timezone": preferences.timezone,
                                                        "window_count": len(preferences.windows)}))
        return TimingResponse(preferences=preferences, recommendation=recommend_time(preferences))


@router.post("/renders/{render_id}/packaging", response_model=PackagingResponse, status_code=202)
def queue_packaging_draft(request: Request, render_id: str, draft: PackagingRequest) -> PackagingResponse:
    with request.app.state.sessions.begin() as session:
        render = session.get(RenderJob, render_id)
        if render is None or render.state != "COMPLETED":
            raise HTTPException(status_code=409, detail="A completed render is required")
        asset = session.scalar(select(RenderAsset).where(RenderAsset.render_job_id == render_id))
        quality = session.scalar(select(QualityReport).where(QualityReport.render_asset_id == asset.id)) if asset else None
        if asset is None or quality is None or not quality.passed:
            raise HTTPException(status_code=409, detail="The render must pass technical QC before packaging")
        storage = get_settings().storage_dir.resolve()
        path = (storage / asset.relative_path).resolve()
        if not path.is_relative_to(storage) or not path.is_file():
            raise HTTPException(status_code=409, detail="Rendered video file is missing")
        context = {"game_name": draft.game_name.strip(), "creator_note": draft.creator_note.strip()}
        job = session.scalar(select(PackagingJob).where(PackagingJob.render_job_id == render_id))
        if job is not None:
            if job.state == "RUNNING":
                return _packaging_response(job)
            if not draft.regenerate and job.state in {"QUEUED", "COMPLETED"} and job.context_json == context:
                return _packaging_response(job)
            job.state = "QUEUED"
            job.context_json = context
            job.result_json = None
            job.error = None
            job.worker_id = None
            job.claimed_at = None
        else:
            job = PackagingJob(render_job_id=render_id, state="QUEUED", context_json=context)
            session.add(job)
            session.flush()
        session.add(AuditLog(actor="local_user", action="queue_youtube_packaging", entity_type="packaging_job",
                             entity_id=job.id, details={"render_id": render_id}))
        return _packaging_response(job)


@router.get("/renders/{render_id}/packaging", response_model=PackagingResponse)
def get_packaging_draft(request: Request, render_id: str) -> PackagingResponse:
    with request.app.state.sessions() as session:
        job = session.scalar(select(PackagingJob).where(PackagingJob.render_job_id == render_id))
        if job is None:
            raise HTTPException(status_code=404, detail="No metadata draft for this render")
        return _packaging_response(job)


@router.get("/account", response_model=AccountResponse)
def get_youtube_account(request: Request) -> AccountResponse:
    with request.app.state.sessions() as session:
        return _account_response(_account(session))


@router.post("/connect")
def connect_youtube() -> dict[str, str]:
    try:
        return {"authorization_url": begin_oauth(get_settings())}
    except YoutubeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/oauth/callback", response_class=HTMLResponse)
def youtube_oauth_callback(request: Request, state: str = "", code: str = "", error: str = "") -> HTMLResponse:
    if error or not code or not state:
        return HTMLResponse("<h1>YouTube connection cancelled</h1><p>Return to ClipForge Studio.</p>", status_code=400)
    try:
        with httpx.Client(timeout=20, follow_redirects=False) as client:
            channel_id, title, credential_ref = finish_oauth(get_settings(), state, code, client)
    except (YoutubeError, ValueError) as exc:
        return HTMLResponse("<h1>YouTube connection failed</h1><p>Return to ClipForge Studio and try again.</p>", status_code=400)
    with request.app.state.sessions.begin() as session:
        account = _account(session)
        if account is None:
            account = ConnectedAccount(provider="youtube", account_label=title,
                                       external_id=channel_id, credential_ref=credential_ref,
                                       enabled=True, policy="PRIVATE_ONLY", daily_limit=3,
                                       notify_subscribers=False, last_verified_at=utc_now())
            session.add(account)
        else:
            account.account_label = title
            account.external_id = channel_id
            account.credential_ref = credential_ref
            account.enabled = True
            account.last_verified_at = utc_now()
            account.policy = "PRIVATE_ONLY"
        session.flush()
        session.add(AuditLog(actor="local_user", action="connect_youtube", entity_type="connected_account",
                             entity_id=account.id, details={"channel_id": channel_id}))
    return HTMLResponse("<h1>YouTube connected</h1><p>Return to ClipForge Studio to review upload policy.</p>")


@router.put("/policy", response_model=AccountResponse)
def update_youtube_policy(request: Request, update: PolicyRequest) -> AccountResponse:
    if update.policy == "AUTO_PUBLIC" and not update.acknowledge_auto_public:
        raise HTTPException(status_code=422, detail="Explicit acknowledgement is required for automatic public publishing")
    with request.app.state.sessions.begin() as session:
        account = _account(session)
        if account is None or not account.enabled:
            raise HTTPException(status_code=409, detail="Connect a YouTube channel first")
        account.policy = update.policy
        account.daily_limit = update.daily_limit
        account.notify_subscribers = update.notify_subscribers
        session.add(AuditLog(actor="local_user", action="update_youtube_policy", entity_type="connected_account",
                             entity_id=account.id, details={"policy": update.policy, "daily_limit": update.daily_limit,
                                                            "notify_subscribers": update.notify_subscribers}))
        return _account_response(account)


@router.post("/renders/{render_id}/publish", response_model=PublishResponse, status_code=202)
def queue_youtube_publish(request: Request, render_id: str, publish: PublishRequest) -> PublishResponse:
    if not publish.approved_for_external_upload:
        raise HTTPException(status_code=422, detail="Explicit approval is required for this external upload")
    if any(not tag.strip() or len(tag) > 100 for tag in publish.tags):
        raise HTTPException(status_code=422, detail="Tags must be 1–100 characters")
    with request.app.state.sessions.begin() as session:
        account = _account(session)
        if account is None or not account.enabled:
            raise HTTPException(status_code=409, detail="Connect a YouTube channel first")
        if account.policy == "PRIVATE_ONLY" and publish.privacy_status != "private":
            raise HTTPException(status_code=409, detail="Current policy only permits private uploads")
        if account.policy == "AUTO_UNLISTED" and publish.privacy_status == "public":
            raise HTTPException(status_code=409, detail="Current policy does not permit public uploads")
        render = session.get(RenderJob, render_id)
        if render is None or render.state != "COMPLETED":
            raise HTTPException(status_code=409, detail="A completed render is required")
        asset = session.scalar(select(RenderAsset).where(RenderAsset.render_job_id == render_id))
        quality = session.scalar(select(QualityReport).where(QualityReport.render_asset_id == asset.id)) if asset else None
        if asset is None or quality is None or not quality.passed:
            raise HTTPException(status_code=409, detail="The render must pass technical QC before publishing")
        storage = get_settings().storage_dir.resolve()
        path = (storage / asset.relative_path).resolve()
        if not path.is_relative_to(storage) or not path.is_file():
            raise HTTPException(status_code=409, detail="Rendered video file is missing")
        existing = session.scalar(select(PublishingJob).where(PublishingJob.render_asset_id == asset.id,
                                                              PublishingJob.destination == "youtube"))
        if existing:
            return _publish_response(session, existing)
        version = session.get(EditVersion, render.edit_version_id)
        another_version = session.scalar(select(PublishingJob.id)
            .join(RenderAsset, PublishingJob.render_asset_id == RenderAsset.id)
            .join(RenderJob, RenderAsset.render_job_id == RenderJob.id)
            .join(EditVersion, RenderJob.edit_version_id == EditVersion.id)
            .where(EditVersion.project_id == version.project_id,
                   PublishingJob.destination == "youtube"))
        if another_version and not publish.allow_additional_version:
            raise HTTPException(status_code=409, detail="Another version of this clip is already queued or uploaded; explicitly allow an additional version")
        midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        count = session.scalar(select(func.count()).select_from(PublishingJob)
                               .where(PublishingJob.destination == "youtube", PublishingJob.created_at >= midnight))
        if count >= account.daily_limit:
            raise HTTPException(status_code=429, detail="YouTube daily upload limit reached")
        key = hashlib.sha256(f"youtube:{account.external_id}:{asset.id}".encode()).hexdigest()
        job = PublishingJob(render_asset_id=asset.id, destination="youtube", state="QUEUED",
                            idempotency_key=key, metadata_json={"title": publish.title.strip(),
                                                                 "description": publish.description,
                                                                 "tags": [tag.strip() for tag in publish.tags]},
                            privacy_status=publish.privacy_status,
                            notify_subscribers=publish.notify_subscribers and account.notify_subscribers)
        session.add(job)
        session.flush()
        session.add(AuditLog(actor="local_user", action="queue_youtube_publish", entity_type="publishing_job",
                             entity_id=job.id, details={"render_id": render_id,
                                                        "privacy_status": publish.privacy_status}))
        return _publish_response(session, job)


@router.get("/publishing-jobs", response_model=list[PublishResponse])
def list_youtube_publishing_jobs(request: Request) -> list[PublishResponse]:
    with request.app.state.sessions() as session:
        jobs = session.scalars(select(PublishingJob).where(PublishingJob.destination == "youtube")
                               .order_by(PublishingJob.created_at.desc()).limit(100)).all()
        return [_publish_response(session, item) for item in jobs]


@router.get("/publishing-jobs/{job_id}", response_model=PublishResponse)
def get_youtube_publishing_job(request: Request, job_id: str) -> PublishResponse:
    with request.app.state.sessions() as session:
        job = session.get(PublishingJob, job_id)
        if job is None or job.destination != "youtube":
            raise HTTPException(status_code=404, detail="Publishing job not found")
        return _publish_response(session, job)


@router.post("/publishing-jobs/{job_id}/refresh-remote", response_model=PublishResponse)
def refresh_remote_video(request: Request, job_id: str) -> PublishResponse:
    with request.app.state.sessions() as session:
        job = session.get(PublishingJob, job_id)
        account = _account(session)
        published = session.scalar(select(PublishedVideo).where(PublishedVideo.publishing_job_id == job_id))
        if job is None or published is None or account is None or not account.enabled:
            raise HTTPException(status_code=404, detail="Connected uploaded video not found")
        video_id, channel_id = published.remote_id, account.external_id
    try:
        with httpx.Client(timeout=20, follow_redirects=False) as client:
            item = get_owned_video(client, access_token(get_settings(), client), video_id, channel_id)
    except YoutubeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    with request.app.state.sessions.begin() as session:
        published = session.scalar(select(PublishedVideo).where(PublishedVideo.publishing_job_id == job_id))
        published.privacy_status = item.get("status", {}).get("privacyStatus", published.privacy_status)
        published.scheduled_publish_at = parse_publish_at(item.get("status", {}))
        return _publish_response(session, session.get(PublishingJob, job_id))


@router.post("/publishing-jobs/{job_id}/schedule-public", response_model=PublishResponse)
def schedule_publication(request: Request, job_id: str, schedule: ScheduleRequest) -> PublishResponse:
    if not schedule.approved_for_publication:
        raise HTTPException(status_code=422, detail="Explicit approval is required to schedule public visibility")
    when = schedule.publish_at_utc
    if when.tzinfo is None:
        raise HTTPException(status_code=422, detail="Publication time must include a time zone")
    when = when.astimezone(timezone.utc)
    if when < utc_now() + timedelta(hours=1) or when > utc_now() + timedelta(days=365):
        raise HTTPException(status_code=422, detail="Choose a time one hour to one year in the future")
    with request.app.state.sessions() as session:
        account = _account(session)
        job = session.get(PublishingJob, job_id)
        published = session.scalar(select(PublishedVideo).where(PublishedVideo.publishing_job_id == job_id))
        if account is None or not account.enabled or account.policy not in {"REVIEW_REQUIRED", "AUTO_PUBLIC"}:
            raise HTTPException(status_code=409, detail="Set a public-capable review policy before scheduling")
        if job is None or job.destination != "youtube" or job.state != "COMPLETED" or published is None:
            raise HTTPException(status_code=409, detail="A completed YouTube upload is required")
        if published.privacy_status != "private":
            raise HTTPException(status_code=409, detail="Only a private video can be scheduled")
        video_id, channel_id = published.remote_id, account.external_id
    try:
        with httpx.Client(timeout=25, follow_redirects=False) as client:
            token = access_token(get_settings(), client)
            item = schedule_public_video(client, token, video_id, channel_id, when)
    except YoutubeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    with request.app.state.sessions.begin() as session:
        published = session.scalar(select(PublishedVideo).where(PublishedVideo.publishing_job_id == job_id))
        published.scheduled_publish_at = parse_publish_at(item.get("status", {}))
        published.privacy_status = "private"
        session.add(AuditLog(actor="local_user", action="schedule_youtube_publication",
                             entity_type="published_video", entity_id=published.id,
                             details={"video_id": video_id, "publish_at_utc": when.isoformat()}))
        return _publish_response(session, session.get(PublishingJob, job_id))


@router.post("/publishing-jobs/{job_id}/retry", response_model=PublishResponse)
def retry_youtube_publishing_job(request: Request, job_id: str,
                                 retry: RetryPublishRequest) -> PublishResponse:
    with request.app.state.sessions.begin() as session:
        job = session.get(PublishingJob, job_id)
        if job is None or job.destination != "youtube":
            raise HTTPException(status_code=404, detail="Publishing job not found")
        if job.state not in {"FAILED", "NEEDS_REVIEW"}:
            raise HTTPException(status_code=409, detail="Only failed or review-needed uploads can be retried")
        published = session.scalar(select(PublishedVideo).where(PublishedVideo.publishing_job_id == job_id))
        if published:
            raise HTTPException(status_code=409, detail="A remote video already exists; inspect it instead of uploading again")
        if job.state == "NEEDS_REVIEW":
            if not retry.confirmed_no_remote_duplicate:
                raise HTTPException(status_code=422, detail="Confirm that the channel has no duplicate before starting a new session")
            job.upload_session_blob = None
            job.bytes_uploaded = 0
        job.state = "QUEUED"
        job.error = None
        job.attempt = 0
        job.next_attempt_at = None
        session.add(AuditLog(actor="local_user", action="retry_youtube_publish", entity_type="publishing_job",
                             entity_id=job.id, details={"confirmed_no_remote_duplicate": retry.confirmed_no_remote_duplicate}))
        return _publish_response(session, job)
