"""Persistent entities. Media processing is introduced in later phases."""
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return str(uuid4())


class Base(DeclarativeBase):
    pass


class Identity:
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class UserSettings(Identity, Base):
    __tablename__ = "user_settings"
    settings: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)


class ConnectedAccount(Identity, Base):
    __tablename__ = "connected_accounts"
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    account_label: Mapped[str] = mapped_column(String(255), nullable=False)
    credential_ref: Mapped[str | None] = mapped_column(String(512))
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(255))
    policy: Mapped[str] = mapped_column(String(32), default="PRIVATE_ONLY", server_default="PRIVATE_ONLY", nullable=False)
    daily_limit: Mapped[int] = mapped_column(Integer, default=3, server_default="3", nullable=False)
    notify_subscribers: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StreamSource(Identity, Base):
    __tablename__ = "stream_sources"
    source_uri: Mapped[str] = mapped_column(Text, nullable=False)
    platform: Mapped[str] = mapped_column(String(64), nullable=False)
    capabilities: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    rights_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StreamJob(Identity, Base):
    __tablename__ = "stream_jobs"
    source_id: Mapped[str] = mapped_column(ForeignKey("stream_sources.id"), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="CREATED")
    settings: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)
    worker_id: Mapped[str | None] = mapped_column(String(128))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    capture_attempt: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text)
    source: Mapped[StreamSource] = relationship()
    segments: Mapped[list["CaptureSegment"]] = relationship(back_populates="job")
    events: Mapped[list["StreamEvent"]] = relationship(back_populates="job")
    candidates: Mapped[list["ClipCandidate"]] = relationship(back_populates="job")


class CaptureSegment(Identity, Base):
    __tablename__ = "capture_segments"
    __table_args__ = (UniqueConstraint("job_id", "sequence", name="uq_capture_job_sequence"),
                      Index("ix_capture_segments_job_start", "job_id", "source_start_seconds"))
    job_id: Mapped[str] = mapped_column(ForeignKey("stream_jobs.id"), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    relative_path: Mapped[str] = mapped_column(Text, nullable=False)
    source_start_seconds: Mapped[float | None] = mapped_column(Float)
    duration_seconds: Mapped[float | None] = mapped_column(Float)
    capture_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    checksum_sha256: Mapped[str | None] = mapped_column(String(64))
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    analysis_state: Mapped[str] = mapped_column(String(32), default="PENDING", server_default="PENDING", nullable=False)
    analysis_worker_id: Mapped[str | None] = mapped_column(String(128))
    analysis_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    analysis_error: Mapped[str | None] = mapped_column(Text)
    job: Mapped[StreamJob] = relationship(back_populates="segments")


class StreamEvent(Identity, Base):
    __tablename__ = "stream_events"
    __table_args__ = (Index("ix_stream_events_job_start", "job_id", "start_seconds"),)
    job_id: Mapped[str] = mapped_column(ForeignKey("stream_jobs.id"), nullable=False)
    start_seconds: Mapped[float] = mapped_column(Float, nullable=False)
    end_seconds: Mapped[float] = mapped_column(Float, nullable=False)
    category: Mapped[str] = mapped_column(String(128), nullable=False)
    evidence: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    job: Mapped[StreamJob] = relationship(back_populates="events")


class TranscriptSegment(Identity, Base):
    __tablename__ = "transcript_segments"
    __table_args__ = (Index("ix_transcript_job_start", "job_id", "start_seconds"),)
    job_id: Mapped[str] = mapped_column(ForeignKey("stream_jobs.id"), nullable=False)
    start_seconds: Mapped[float] = mapped_column(Float, nullable=False)
    end_seconds: Mapped[float] = mapped_column(Float, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    language: Mapped[str | None] = mapped_column(String(32))
    confidence: Mapped[float | None] = mapped_column(Float)
    words: Mapped[list] = mapped_column(JSON, default=list, nullable=False)


class MediaAsset(Identity, Base):
    __tablename__ = "media_assets"
    job_id: Mapped[str | None] = mapped_column(ForeignKey("stream_jobs.id"))
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    relative_path: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)


class ClipCandidate(Identity, Base):
    __tablename__ = "clip_candidates"
    __table_args__ = (UniqueConstraint("job_id", "anchor_event_id", name="uq_candidate_job_anchor"),)
    job_id: Mapped[str] = mapped_column(ForeignKey("stream_jobs.id"), nullable=False)
    start_seconds: Mapped[float] = mapped_column(Float, nullable=False)
    end_seconds: Mapped[float] = mapped_column(Float, nullable=False)
    category: Mapped[str] = mapped_column(String(128), nullable=False)
    score: Mapped[float | None] = mapped_column(Float)
    reasons: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    score_breakdown: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}", nullable=False)
    evidence_event_ids: Mapped[list] = mapped_column(JSON, default=list, server_default="[]", nullable=False)
    anchor_event_id: Mapped[str | None] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(32), default="PENDING", nullable=False)
    job: Mapped[StreamJob] = relationship(back_populates="candidates")
    project: Mapped["ClipProject | None"] = relationship(back_populates="candidate")


class ClipProject(Identity, Base):
    __tablename__ = "clip_projects"
    candidate_id: Mapped[str] = mapped_column(ForeignKey("clip_candidates.id"), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    candidate: Mapped[ClipCandidate] = relationship(back_populates="project")
    versions: Mapped[list["EditVersion"]] = relationship(back_populates="project")


class EditDecisionList(Identity, Base):
    __tablename__ = "edit_decision_lists"
    schema_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    timeline: Mapped[dict] = mapped_column(JSON, nullable=False)


class EditVersion(Identity, Base):
    __tablename__ = "edit_versions"
    __table_args__ = (UniqueConstraint("project_id", "version_number", name="uq_edit_project_version"),)
    project_id: Mapped[str] = mapped_column(ForeignKey("clip_projects.id"), nullable=False)
    edl_id: Mapped[str] = mapped_column(ForeignKey("edit_decision_lists.id"), unique=True, nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    change_reason: Mapped[str | None] = mapped_column(Text)
    project: Mapped[ClipProject] = relationship(back_populates="versions")
    edl: Mapped[EditDecisionList] = relationship()


class RenderJob(Identity, Base):
    __tablename__ = "render_jobs"
    edit_version_id: Mapped[str] = mapped_column(ForeignKey("edit_versions.id"), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="QUEUED")
    error: Mapped[str | None] = mapped_column(Text)
    worker_id: Mapped[str | None] = mapped_column(String(128))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)


class RenderAsset(Identity, Base):
    __tablename__ = "render_assets"
    render_job_id: Mapped[str] = mapped_column(ForeignKey("render_jobs.id"), nullable=False)
    relative_path: Mapped[str] = mapped_column(Text, nullable=False)
    profile: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)


class QualityReport(Identity, Base):
    __tablename__ = "quality_reports"
    render_asset_id: Mapped[str] = mapped_column(ForeignKey("render_assets.id"), unique=True, nullable=False)
    passed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    results: Mapped[dict] = mapped_column(JSON, nullable=False)


class PackagingJob(Identity, Base):
    __tablename__ = "packaging_jobs"
    render_job_id: Mapped[str] = mapped_column(ForeignKey("render_jobs.id"), unique=True, nullable=False)
    state: Mapped[str] = mapped_column(String(32), default="QUEUED", nullable=False)
    context_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    result_json: Mapped[dict | None] = mapped_column(JSON)
    model_name: Mapped[str | None] = mapped_column(String(128))
    error: Mapped[str | None] = mapped_column(Text)
    worker_id: Mapped[str | None] = mapped_column(String(128))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class PublishingJob(Identity, Base):
    __tablename__ = "publishing_jobs"
    __table_args__ = (UniqueConstraint("render_asset_id", "destination", name="uq_publish_asset_destination"),)
    render_asset_id: Mapped[str] = mapped_column(ForeignKey("render_assets.id"), nullable=False)
    destination: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(32), default="QUEUED", nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    privacy_status: Mapped[str] = mapped_column(String(32), default="private", nullable=False)
    notify_subscribers: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    worker_id: Mapped[str | None] = mapped_column(String(128))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    bytes_uploaded: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0", nullable=False)
    upload_session_blob: Mapped[str | None] = mapped_column(Text)


class PublishedVideo(Identity, Base):
    __tablename__ = "published_videos"
    publishing_job_id: Mapped[str] = mapped_column(ForeignKey("publishing_jobs.id"), unique=True, nullable=False)
    remote_id: Mapped[str] = mapped_column(String(255), nullable=False)
    privacy_status: Mapped[str] = mapped_column(String(32), nullable=False)
    processing_status: Mapped[str | None] = mapped_column(String(32))
    scheduled_publish_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuditLog(Identity, Base):
    __tablename__ = "audit_logs"
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(128), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(36), nullable=False)
    details: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)


class ModelRegistry(Identity, Base):
    __tablename__ = "model_registry"
    identifier: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    version: Mapped[str] = mapped_column(String(128), nullable=False)
    file_path: Mapped[str | None] = mapped_column(Text)
    license: Mapped[str | None] = mapped_column(String(255))
    required_memory_mb: Mapped[int | None] = mapped_column(Integer)
    tasks: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    device: Mapped[str | None] = mapped_column(String(64))
    quantization: Mapped[str | None] = mapped_column(String(64))
    performance: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)


class LayoutProfile(Identity, Base):
    __tablename__ = "layout_profiles"
    source_id: Mapped[str] = mapped_column(ForeignKey("stream_sources.id"), nullable=False)
    regions: Mapped[dict] = mapped_column(JSON, nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float)
    user_confirmed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class StyleProfile(Identity, Base):
    __tablename__ = "style_profiles"
    name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    settings: Mapped[dict] = mapped_column(JSON, nullable=False)
