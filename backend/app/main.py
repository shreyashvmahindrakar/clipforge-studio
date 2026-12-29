"""Local control API for persistent media capture jobs."""
from contextlib import asynccontextmanager
from functools import lru_cache
import logging
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from alembic.script import ScriptDirectory
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.core.geometry import Region
from app.core.logging import configure_logging
from app.database.models import (AuditLog, CaptureSegment, ClipCandidate, ClipProject, EditDecisionList, EditVersion,
                                 LayoutProfile, QualityReport, RenderAsset, RenderJob, StreamEvent, StreamJob, TranscriptSegment)
from app.database.session import make_engine, make_session_factory
from app.ingestion.jobs import JobError, control_job, create_job, get_job, list_jobs, segment_count, worker_online
from app.ingestion.sources import SourceError
from app.ingestion.safe_http import RemoteSourceError
from app.intelligence.candidates import generate_candidates
from app.director.edit_planner import ensure_edit_plan
from app.editing.edl import EditPlan
from app.editing.patch import EditOperation, TrimSource, apply_operations
from app.quality.editorial import spoken_boundary_errors
from app.publishing.api import router as youtube_router
from app.monitoring.system import router as system_router
from app.workflow.finalization import retry_failed_work
from app.workflow.retention import prune_source_segments


class HealthResponse(BaseModel):
    status: str
    version: str
    database: str


class CapabilitiesResponse(BaseModel):
    phase: int
    available: list[str]
    planned: list[str]


class CreateJobRequest(BaseModel):
    source_uri: str = Field(min_length=1, max_length=4096)
    rights_confirmed: bool = False
    candidate_min_seconds: int = Field(default=25, ge=5, le=300)
    candidate_max_seconds: int = Field(default=60, ge=5, le=300)

    @model_validator(mode="after")
    def validate_duration(self) -> "CreateJobRequest":
        if self.candidate_min_seconds > self.candidate_max_seconds:
            raise ValueError("Candidate minimum duration exceeds maximum")
        return self


class JobResponse(BaseModel):
    id: str
    source_uri: str
    platform: str
    capabilities: dict
    state: str
    segment_count: int
    worker_online: bool
    last_error: str | None
    candidate_min_seconds: int
    candidate_max_seconds: int
    auto_render_limit: int
    auto_highlight_limit: int
    captured_end_seconds: float
    highlight_selection: dict | None
    editorial_review: dict | None
    failure_phase: Literal["analysis", "render"] | None
    source_retention_days: int


class UpdateJobSettingsRequest(BaseModel):
    candidate_min_seconds: int | None = Field(default=None, ge=5, le=300)
    candidate_max_seconds: int | None = Field(default=None, ge=5, le=300)
    auto_render_limit: int | None = Field(default=None, ge=0, le=100)
    auto_highlight_limit: int | None = Field(default=None, ge=0, le=100)
    source_retention_days: int | None = Field(default=None, ge=1, le=3650)

    @model_validator(mode="after")
    def require_change(self) -> "UpdateJobSettingsRequest":
        if all(value is None for value in (self.candidate_min_seconds, self.candidate_max_seconds,
                                          self.auto_render_limit, self.auto_highlight_limit,
                                          self.source_retention_days)):
            raise ValueError("Provide at least one job setting")
        return self


class CandidateResponse(BaseModel):
    id: str
    job_id: str
    start_seconds: float
    end_seconds: float
    category: str
    score: float | None
    reasons: list[str]
    score_breakdown: dict
    evidence_event_ids: list[str]
    status: str


class LayoutRequest(BaseModel):
    facecam_region: Region | None = None
    gameplay_region: Region = Field(default_factory=lambda: Region(x=0, y=0, width=1, height=1))
    protected_regions: list[Region] = Field(default_factory=list, max_length=20)
    facecam_layout: Literal["adaptive", "top"] = "adaptive"


class LayoutResponse(BaseModel):
    profile_id: str | None
    facecam_region: Region | None
    gameplay_region: Region
    protected_regions: list[Region]
    confidence: float | None
    user_confirmed: bool
    method: str | None
    sample_available: bool
    facecam_layout: Literal["adaptive", "top"] = "adaptive"


class EditVersionResponse(BaseModel):
    id: str
    version_number: int
    change_reason: str | None
    timeline: EditPlan


class ProjectResponse(BaseModel):
    id: str
    candidate_id: str
    title: str
    versions: list[EditVersionResponse]


class CreateVersionRequest(BaseModel):
    timeline: EditPlan
    change_reason: str = Field(min_length=3, max_length=1000)
    expected_version: int = Field(ge=0)


class EditPatchRequest(BaseModel):
    expected_version: int = Field(ge=1)
    operations: list[EditOperation] = Field(min_length=1, max_length=20)
    reason: str = Field(min_length=3, max_length=1000)


class RenderResponse(BaseModel):
    id: str
    edit_version_id: str
    version_number: int
    state: str
    error: str | None
    asset_id: str | None
    quality_passed: bool | None
    quality_results: dict | None


class SegmentResponse(BaseModel):
    sequence: int
    relative_path: str
    source_start_seconds: float | None
    duration_seconds: float | None
    checksum_sha256: str | None
    analysis_state: str
    analysis_error: str | None


class AnalysisSummaryResponse(BaseModel):
    total_segments: int
    completed: int
    failed: int
    pending: int
    running: int


class EventResponse(BaseModel):
    start_seconds: float
    end_seconds: float
    category: str
    evidence: dict


class TranscriptResponse(BaseModel):
    id: str
    start_seconds: float
    end_seconds: float
    text: str
    language: str | None
    confidence: float | None
    words: list


def job_response(session, job: StreamJob) -> JobResponse:
    return JobResponse(
        id=job.id, source_uri=job.source.source_uri, platform=job.source.platform,
        capabilities=job.source.capabilities, state=job.state,
        segment_count=segment_count(session, job.id), worker_online=worker_online(job), last_error=job.last_error,
        candidate_min_seconds=job.settings.get("candidate_min_seconds", 25),
        candidate_max_seconds=job.settings.get("candidate_max_seconds", 60),
        auto_render_limit=job.settings.get("auto_render_limit", get_settings().auto_render_limit),
        auto_highlight_limit=job.settings.get("auto_highlight_limit", get_settings().auto_highlight_limit),
        captured_end_seconds=session.scalar(select(func.max(
            CaptureSegment.source_start_seconds + CaptureSegment.duration_seconds)).where(
                CaptureSegment.job_id == job.id)) or 0.0,
        highlight_selection=job.settings.get("highlight_selection"),
        editorial_review=job.settings.get("editorial_review"),
        failure_phase=job.settings.get("failure_phase"),
        source_retention_days=job.settings.get("source_retention_days", get_settings().source_retention_days),
    )


def candidate_response(item: ClipCandidate) -> CandidateResponse:
    return CandidateResponse(id=item.id, job_id=item.job_id, start_seconds=item.start_seconds, end_seconds=item.end_seconds,
                             category=item.category, score=item.score, reasons=item.reasons,
                             score_breakdown=item.score_breakdown, evidence_event_ids=item.evidence_event_ids,
                             status=item.status)


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging(get_settings().log_level)
    app.state.engine = make_engine()
    app.state.sessions = make_session_factory(app.state.engine)
    logging.getLogger(__name__).info("ClipForge API started")
    try:
        yield
    finally:
        app.state.engine.dispose()
        logging.getLogger(__name__).info("ClipForge API stopped")


app = FastAPI(title="ClipForge Studio", version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def local_browser_guard(request: Request, call_next):
    host = urlsplit(f"http://{request.headers.get('host', '')}").hostname
    if host not in {"127.0.0.1", "localhost", "::1"}:
        return JSONResponse(status_code=403, content={"detail": "Loopback host required"})
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        if origin and origin not in {
            "http://127.0.0.1:5173", "http://localhost:5173",
            f"http://127.0.0.1:{get_settings().api_port}",
            f"http://localhost:{get_settings().api_port}",
        }:
            return JSONResponse(status_code=403, content={"detail": "Untrusted browser origin"})
        if request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse(status_code=403, content={"detail": "Cross-site request blocked"})
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT"],
    allow_headers=["Content-Type"],
)
app.include_router(youtube_router)
app.include_router(system_router)


@app.get("/api/health", response_model=HealthResponse)
def health() -> HealthResponse:
    try:
        with app.state.engine.connect() as connection:
            revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    except SQLAlchemyError as exc:
        logging.getLogger(__name__).exception("Database health check failed")
        raise HTTPException(status_code=503, detail="Database unavailable or migration required") from exc
    if revision != _schema_head():
        raise HTTPException(status_code=503, detail="Database schema migration required; run scripts/start_backend.ps1")
    return HealthResponse(status="ok", version=app.version, database=f"ready ({revision})")


@lru_cache(maxsize=1)
def _schema_head() -> str:
    return ScriptDirectory(str(Path(__file__).resolve().parent / "database" / "migrations")).get_current_head()


@app.get("/api/capabilities", response_model=CapabilitiesResponse)
def capabilities() -> CapabilitiesResponse:
    return CapabilitiesResponse(
        phase=7,
        available=["Local API", "Persistent jobs", "Local file capture", "Local HLS capture", "Restricted direct HTTPS HLS", "Public YouTube playback adapter", "Segment index", "Independent stream worker", "Local segment analysis", "Optional Ollama or Gemini game-event classification", "Evidence-based candidates", "Facecam calibration and tracking", "Versioned edit plans", "Editable caption corrections", "Motion-guided portrait crop with safe fallback", "Batched automatic final renders", "Vertical render and technical QC", "Measured framing and pacing checks", "Basic crossfade and audio adjustment", "Optional NVIDIA NVENC render encoding", "Local MCP control", "Authorized YouTube publishing", "Reviewable local vision metadata drafts", "Audience timing windows", "Approved public scheduling", "System metrics and temporary cleanup"],
        planned=["Model-assisted gaming evaluation against labelled footage", "Human-reviewed editorial quality evaluation", "Long-run reliability and performance validation"],
    )


@app.post("/api/jobs", response_model=JobResponse, status_code=201)
def create_stream_job(request: CreateJobRequest) -> JobResponse:
    try:
        with app.state.sessions.begin() as session:
            job = create_job(session, request.source_uri, request.rights_confirmed,
                             request.candidate_min_seconds, request.candidate_max_seconds)
            return job_response(session, job)
    except (JobError, SourceError, RemoteSourceError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/jobs", response_model=list[JobResponse])
def get_stream_jobs(offset: Annotated[int, Query(ge=0)] = 0,
                    limit: Annotated[int, Query(ge=1, le=500)] = 200) -> list[JobResponse]:
    with app.state.sessions() as session:
        return [job_response(session, job) for job in list_jobs(session, offset, limit)]


@app.get("/api/jobs/{job_id}", response_model=JobResponse)
def get_stream_job(job_id: str) -> JobResponse:
    with app.state.sessions() as session:
        try:
            return job_response(session, get_job(session, job_id))
        except JobError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.patch("/api/jobs/{job_id}/settings", response_model=JobResponse)
def update_stream_job_settings(job_id: str, request: UpdateJobSettingsRequest) -> JobResponse:
    with app.state.sessions.begin() as session:
        try:
            job = get_job(session, job_id)
        except JobError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if job.state in {"FINALISING", "COMPLETED", "STOPPED", "FAILED"}:
            raise HTTPException(status_code=409, detail="Job settings cannot change after finalisation or failure")
        updated = dict(job.settings or {})
        for key in ("candidate_min_seconds", "candidate_max_seconds", "auto_render_limit",
                    "auto_highlight_limit",
                    "source_retention_days"):
            value = getattr(request, key)
            if value is not None:
                updated[key] = value
        if updated.get("candidate_min_seconds", 25) > updated.get("candidate_max_seconds", 60):
            raise HTTPException(status_code=422, detail="Candidate minimum duration exceeds maximum")
        job.settings = updated
        session.add(AuditLog(actor="local_user", action="update_stream_settings",
                             entity_type="stream_job", entity_id=job_id,
                             details={key: getattr(request, key) for key in request.model_fields_set}))
        session.flush()
        return job_response(session, job)


@app.post("/api/jobs/{job_id}/retry-processing", response_model=JobResponse)
def retry_stream_processing(job_id: str) -> JobResponse:
    with app.state.sessions.begin() as session:
        try:
            job = get_job(session, job_id)
        except JobError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        try:
            retry_failed_work(session, job)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        session.flush()
        return job_response(session, job)


class PruneSourcesRequest(BaseModel):
    confirm: bool = False


@app.post("/api/jobs/{job_id}/prune-sources")
def prune_stream_sources(job_id: str, request: PruneSourcesRequest) -> dict:
    with app.state.sessions.begin() as session:
        try:
            job = get_job(session, job_id)
        except JobError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        try:
            result = prune_source_segments(session, get_settings().storage_dir, job, request.confirm)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if request.confirm:
            from app.monitoring.system import _storage_cache
            _storage_cache.pop(str(get_settings().storage_dir.resolve()), None)
        return result


@app.get("/api/jobs/{job_id}/segments", response_model=list[SegmentResponse])
def get_stream_segments(job_id: str, offset: Annotated[int, Query(ge=0)] = 0,
                        limit: Annotated[int, Query(ge=1, le=500)] = 200,
                        order: Literal["asc", "desc"] = "asc") -> list[SegmentResponse]:
    with app.state.sessions() as session:
        try:
            get_job(session, job_id)
        except JobError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        segments = session.scalars(
            select(CaptureSegment).where(CaptureSegment.job_id == job_id)
            .order_by(CaptureSegment.sequence.desc() if order == "desc" else CaptureSegment.sequence)
            .offset(offset).limit(limit)
        ).all()
        return [SegmentResponse(
            sequence=item.sequence, relative_path=item.relative_path,
            source_start_seconds=item.source_start_seconds, duration_seconds=item.duration_seconds,
            checksum_sha256=item.checksum_sha256, analysis_state=item.analysis_state,
            analysis_error=item.analysis_error,
        ) for item in segments]


@app.get("/api/jobs/{job_id}/analysis-summary", response_model=AnalysisSummaryResponse)
def get_analysis_summary(job_id: str) -> AnalysisSummaryResponse:
    with app.state.sessions() as session:
        try:
            get_job(session, job_id)
        except JobError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        counts = dict(session.execute(select(CaptureSegment.analysis_state, func.count())
                                      .where(CaptureSegment.job_id == job_id)
                                      .group_by(CaptureSegment.analysis_state)).all())
        return AnalysisSummaryResponse(total_segments=sum(counts.values()),
                                       completed=counts.get("COMPLETED", 0),
                                       failed=counts.get("FAILED", 0),
                                       pending=counts.get("PENDING", 0),
                                       running=counts.get("RUNNING", 0))


@app.get("/api/jobs/{job_id}/events", response_model=list[EventResponse])
def get_stream_events(job_id: str, category: str | None = None,
                      offset: Annotated[int, Query(ge=0)] = 0,
                      limit: Annotated[int, Query(ge=1, le=500)] = 200,
                      start: Annotated[float | None, Query(ge=0)] = None,
                      end: Annotated[float | None, Query(ge=0)] = None,
                      order: Literal["asc", "desc"] = "asc") -> list[EventResponse]:
    with app.state.sessions() as session:
        try:
            get_job(session, job_id)
        except JobError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        query = select(StreamEvent).where(StreamEvent.job_id == job_id)
        if category:
            query = query.where(StreamEvent.category == category)
        if start is not None:
            query = query.where(StreamEvent.end_seconds > start)
        if end is not None:
            query = query.where(StreamEvent.start_seconds < end)
        return [EventResponse(start_seconds=item.start_seconds, end_seconds=item.end_seconds,
                              category=item.category, evidence=item.evidence)
                for item in session.scalars(query.order_by(StreamEvent.start_seconds.desc() if order == "desc" else StreamEvent.start_seconds)
                                            .offset(offset).limit(limit))]


@app.get("/api/jobs/{job_id}/transcript", response_model=list[TranscriptResponse])
def get_stream_transcript(job_id: str, q: str | None = None,
                          offset: Annotated[int, Query(ge=0)] = 0,
                          limit: Annotated[int, Query(ge=1, le=500)] = 200,
                          start: Annotated[float | None, Query(ge=0)] = None,
                          end: Annotated[float | None, Query(ge=0)] = None,
                          order: Literal["asc", "desc"] = "asc") -> list[TranscriptResponse]:
    with app.state.sessions() as session:
        try:
            get_job(session, job_id)
        except JobError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        query = select(TranscriptSegment).where(TranscriptSegment.job_id == job_id)
        if q:
            escaped = q[:100].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            query = query.where(TranscriptSegment.text.ilike(f"%{escaped}%", escape="\\"))
        if start is not None:
            query = query.where(TranscriptSegment.end_seconds > start)
        if end is not None:
            query = query.where(TranscriptSegment.start_seconds < end)
        return [TranscriptResponse(id=item.id, start_seconds=item.start_seconds, end_seconds=item.end_seconds,
                                   text=item.text, language=item.language, confidence=item.confidence,
                                   words=item.words)
                for item in session.scalars(query.order_by(TranscriptSegment.start_seconds.desc() if order == "desc" else TranscriptSegment.start_seconds)
                                            .offset(offset).limit(limit))]


def _layout_sample_path(job_id: str) -> Path:
    storage = get_settings().storage_dir.resolve()
    path = (storage / "streams" / job_id / "analysis" / "layout_sample.jpg").resolve()
    if not path.is_relative_to(storage):
        raise HTTPException(status_code=400, detail="Invalid job path")
    return path


def _layout_response(profile: LayoutProfile | None, job_id: str) -> LayoutResponse:
    regions = profile.regions if profile else {}
    return LayoutResponse(
        profile_id=profile.id if profile else None,
        facecam_region=regions.get("facecam_region"),
        gameplay_region=regions.get("gameplay_region", {"x": 0, "y": 0, "width": 1, "height": 1}),
        protected_regions=regions.get("protected_regions", []),
        confidence=profile.confidence if profile else None,
        user_confirmed=profile.user_confirmed if profile else False,
        method=regions.get("method"), sample_available=_layout_sample_path(job_id).is_file(),
        facecam_layout=regions.get("facecam_layout", "adaptive"),
    )


@app.get("/api/jobs/{job_id}/layout", response_model=LayoutResponse)
def get_layout(job_id: str) -> LayoutResponse:
    with app.state.sessions() as session:
        try:
            job = get_job(session, job_id)
        except JobError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        profile = session.scalar(select(LayoutProfile).where(LayoutProfile.source_id == job.source_id))
        return _layout_response(profile, job_id)


@app.get("/api/jobs/{job_id}/layout-sample")
def get_layout_sample(job_id: str) -> FileResponse:
    with app.state.sessions() as session:
        try:
            get_job(session, job_id)
        except JobError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    path = _layout_sample_path(job_id)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Layout sample is not ready")
    return FileResponse(path, media_type="image/jpeg")


@app.put("/api/jobs/{job_id}/layout", response_model=LayoutResponse)
def calibrate_layout(job_id: str, request: LayoutRequest) -> LayoutResponse:
    with app.state.sessions.begin() as session:
        try:
            job = get_job(session, job_id)
        except JobError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        profile = session.scalar(select(LayoutProfile).where(LayoutProfile.source_id == job.source_id))
        regions = {"facecam_region": request.facecam_region.model_dump() if request.facecam_region else None,
                   "gameplay_region": request.gameplay_region.model_dump(),
                   "protected_regions": [item.model_dump() for item in request.protected_regions],
                   "facecam_layout": request.facecam_layout,
                   "method": "manual_calibration"}
        if profile is None:
            profile = LayoutProfile(source_id=job.source_id, regions=regions, confidence=None, user_confirmed=True)
            session.add(profile)
        else:
            profile.regions = regions
            profile.confidence = None
            profile.user_confirmed = True
        session.add(AuditLog(actor="local_user", action="calibrate_layout", entity_type="stream_source",
                             entity_id=job.source_id, details={"regions": regions}))
        for candidate in session.scalars(select(ClipCandidate).where(ClipCandidate.job_id == job_id)):
            ensure_edit_plan(session, candidate, reason="Automatic plan after layout calibration")
        session.flush()
        return _layout_response(profile, job_id)


@app.post("/api/jobs/{job_id}/retry-analysis", response_model=list[SegmentResponse])
def retry_failed_analysis(job_id: str) -> list[SegmentResponse]:
    with app.state.sessions.begin() as session:
        try:
            get_job(session, job_id)
        except JobError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        for segment in session.scalars(select(CaptureSegment).where(CaptureSegment.job_id == job_id, CaptureSegment.analysis_state == "FAILED")):
            segment.analysis_state = "PENDING"
            segment.analysis_error = None
        session.flush()
    return get_stream_segments(job_id)


@app.get("/api/jobs/{job_id}/candidates", response_model=list[CandidateResponse])
def get_clip_candidates(job_id: str, offset: Annotated[int, Query(ge=0)] = 0,
                        limit: Annotated[int, Query(ge=1, le=500)] = 200) -> list[CandidateResponse]:
    with app.state.sessions() as session:
        try:
            get_job(session, job_id)
        except JobError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        candidates = session.scalars(
            select(ClipCandidate).where(ClipCandidate.job_id == job_id)
            .order_by(ClipCandidate.score.desc(), ClipCandidate.start_seconds)
            .offset(offset).limit(limit)
        )
        return [candidate_response(item) for item in candidates]


@app.post("/api/jobs/{job_id}/generate-candidates", response_model=list[CandidateResponse])
def regenerate_clip_candidates(job_id: str) -> list[CandidateResponse]:
    with app.state.sessions.begin() as session:
        try:
            get_job(session, job_id)
        except JobError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        for candidate in generate_candidates(session, job_id):
            ensure_edit_plan(session, candidate)
    return get_clip_candidates(job_id)


@app.get("/api/candidates/{candidate_id}", response_model=CandidateResponse)
def get_clip_candidate(candidate_id: str) -> CandidateResponse:
    with app.state.sessions() as session:
        candidate = session.get(ClipCandidate, candidate_id)
        if candidate is None:
            raise HTTPException(status_code=404, detail="Candidate not found")
        return candidate_response(candidate)


@app.get("/api/candidates/{candidate_id}/project", response_model=ProjectResponse)
def get_candidate_project(candidate_id: str) -> ProjectResponse:
    with app.state.sessions() as session:
        project = session.scalar(select(ClipProject).where(ClipProject.candidate_id == candidate_id))
        if project is None:
            raise HTTPException(status_code=404, detail="Candidate project not found")
        versions = session.scalars(select(EditVersion).where(EditVersion.project_id == project.id)
                                   .order_by(EditVersion.version_number)).all()
        return ProjectResponse(id=project.id, candidate_id=project.candidate_id, title=project.title,
                               versions=[EditVersionResponse(id=item.id, version_number=item.version_number,
                                                             change_reason=item.change_reason,
                                                             timeline=EditPlan.model_validate(item.edl.timeline))
                                         for item in versions])


@app.post("/api/projects/{project_id}/versions", response_model=EditVersionResponse, status_code=201)
def create_edit_version(project_id: str, request: CreateVersionRequest) -> EditVersionResponse:
    with app.state.sessions.begin() as session:
        project = session.get(ClipProject, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found")
        candidate = project.candidate
        plan = request.timeline
        if plan.candidate_id != candidate.id or plan.source_range.start < candidate.start_seconds - 0.002 or plan.source_range.end > candidate.end_seconds + 0.002:
            raise HTTPException(status_code=422, detail="Edit range must remain within its candidate source footage")
        correction_ids = [item.segment_id for item in plan.caption_overrides]
        if correction_ids:
            speech = session.scalars(select(TranscriptSegment).where(TranscriptSegment.id.in_(correction_ids))).all()
            if (len(speech) != len(correction_ids)
                    or any(item.job_id != candidate.job_id
                           or item.start_seconds < plan.source_range.start - 0.002
                           or item.end_seconds > plan.source_range.end + 0.002 for item in speech)):
                raise HTTPException(status_code=422, detail="Caption corrections must refer to speech fully inside this edit")
        previous = session.scalar(select(EditVersion).where(EditVersion.project_id == project_id)
                                  .order_by(EditVersion.version_number.desc()).limit(1))
        latest_version = previous.version_number if previous else 0
        if request.expected_version != latest_version:
            raise HTTPException(status_code=409, detail={"message": "Edit version is stale", "latest_version": latest_version})
        if previous and previous.edl.timeline == plan.model_dump(mode="json"):
            raise HTTPException(status_code=409, detail="Edit plan is identical to the latest version")
        edl = EditDecisionList(schema_version=1, timeline=plan.model_dump(mode="json"))
        version = EditVersion(project_id=project_id, edl=edl,
                              version_number=1 if previous is None else previous.version_number + 1,
                              change_reason=request.change_reason)
        session.add(version)
        session.add(AuditLog(actor="local_user", action="revise_edit_plan", entity_type="clip_project",
                             entity_id=project_id, details={"reason": request.change_reason}))
        session.flush()
        return EditVersionResponse(id=version.id, version_number=version.version_number,
                                   change_reason=version.change_reason, timeline=plan)


@app.post("/api/projects/{project_id}/patch", response_model=EditVersionResponse, status_code=201)
def patch_edit_version(project_id: str, request: EditPatchRequest) -> EditVersionResponse:
    with app.state.sessions() as session:
        project = session.get(ClipProject, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found")
        previous = session.scalar(select(EditVersion).where(EditVersion.project_id == project_id)
                                  .order_by(EditVersion.version_number.desc()).limit(1))
        latest = previous.version_number if previous else 0
        if request.expected_version != latest:
            raise HTTPException(status_code=409, detail={"message": "Edit version is stale", "latest_version": latest})
        if previous is None:
            raise HTTPException(status_code=409, detail="Project has no edit plan")
        try:
            revised = apply_operations(EditPlan.model_validate(previous.edl.timeline), request.operations)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if any(isinstance(item, TrimSource) for item in request.operations):
            transcript = session.scalars(select(TranscriptSegment).where(
                TranscriptSegment.job_id == project.candidate.job_id,
                TranscriptSegment.start_seconds < revised.source_range.end,
                TranscriptSegment.end_seconds > revised.source_range.start)).all()
            errors = spoken_boundary_errors(revised, transcript)
            if errors:
                raise HTTPException(status_code=422, detail="; ".join(errors))
    return create_edit_version(project_id, CreateVersionRequest(
        expected_version=request.expected_version, timeline=revised,
        change_reason=request.reason))


def _render_response(session, item: RenderJob) -> RenderResponse:
    asset = session.scalar(select(RenderAsset).where(RenderAsset.render_job_id == item.id))
    quality = session.scalar(select(QualityReport).where(QualityReport.render_asset_id == asset.id)) if asset else None
    version = session.get(EditVersion, item.edit_version_id)
    return RenderResponse(id=item.id, edit_version_id=item.edit_version_id,
                          version_number=version.version_number, state=item.state, error=item.error,
                          asset_id=asset.id if asset else None,
                          quality_passed=quality.passed if quality else None,
                          quality_results=quality.results if quality else None)


@app.post("/api/projects/{project_id}/render", response_model=RenderResponse, status_code=202)
def queue_render(project_id: str) -> RenderResponse:
    with app.state.sessions.begin() as session:
        project = session.get(ClipProject, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found")
        version = session.scalar(select(EditVersion).where(EditVersion.project_id == project_id)
                                 .order_by(EditVersion.version_number.desc()).limit(1))
        if version is None:
            raise HTTPException(status_code=409, detail="Project has no edit plan")
        previous = session.scalar(select(RenderJob).where(RenderJob.edit_version_id == version.id,
                                                          RenderJob.state.in_(["QUEUED", "RUNNING", "COMPLETED"])))
        if previous:
            return _render_response(session, previous)
        if session.scalar(select(CaptureSegment.id).where(
                CaptureSegment.job_id == project.candidate.job_id,
                CaptureSegment.purged_at.is_not(None)).limit(1)):
            raise HTTPException(status_code=409, detail="Source footage was pruned; this project cannot be rendered again")
        item = RenderJob(edit_version_id=version.id, state="QUEUED")
        session.add(item)
        session.flush()
        session.add(AuditLog(actor="local_user", action="queue_render", entity_type="clip_project",
                             entity_id=project_id, details={"edit_version_id": version.id}))
        return _render_response(session, item)


@app.get("/api/projects/{project_id}/renders", response_model=list[RenderResponse])
def get_project_renders(project_id: str) -> list[RenderResponse]:
    with app.state.sessions() as session:
        project = session.get(ClipProject, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found")
        versions = session.scalars(select(EditVersion.id).where(EditVersion.project_id == project_id)).all()
        renders = session.scalars(select(RenderJob).where(RenderJob.edit_version_id.in_(versions))
                                  .order_by(RenderJob.created_at.desc())).all()
        return [_render_response(session, item) for item in renders]


def _render_asset_path(render_id: str) -> Path:
    with app.state.sessions() as session:
        render = session.get(RenderJob, render_id)
        asset = session.scalar(select(RenderAsset).where(RenderAsset.render_job_id == render_id)) if render else None
        if asset is None:
            raise HTTPException(status_code=404, detail="Rendered video not available")
        storage = get_settings().storage_dir.resolve()
        path = (storage / asset.relative_path).resolve()
        if not path.is_relative_to(storage) or not path.is_file():
            raise HTTPException(status_code=404, detail="Rendered video file missing")
        return path


@app.get("/api/renders/{render_id}/video")
def get_render_video(render_id: str) -> FileResponse:
    return FileResponse(_render_asset_path(render_id), media_type="video/mp4")


@app.get("/api/renders/{render_id}/contact-sheet")
def get_render_contact_sheet(render_id: str) -> FileResponse:
    video = _render_asset_path(render_id)
    sheet = video.parent / "contact_sheet.jpg"
    if not sheet.is_file():
        raise HTTPException(status_code=404, detail="Contact sheet unavailable")
    return FileResponse(sheet, media_type="image/jpeg")


@app.post("/api/jobs/{job_id}/{action}", response_model=JobResponse)
def command_stream_job(job_id: str, action: str) -> JobResponse:
    try:
        with app.state.sessions.begin() as session:
            job = control_job(session, job_id, action)
            return job_response(session, job)
    except JobError as exc:
        raise HTTPException(status_code=404 if str(exc) == "Job not found" else 409, detail=str(exc)) from exc
