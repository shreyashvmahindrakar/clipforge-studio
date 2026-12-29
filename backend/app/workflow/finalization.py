"""Advance a finished capture only after its independent workers finish their work."""
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.core.state_machine import JobState, transition
from app.database.models import (AuditLog, CaptureSegment, ClipCandidate, ClipProject, EditVersion,
                                 RenderJob, StreamEvent, StreamJob, TranscriptSegment, utc_now)
from app.director.edit_planner import ensure_edit_plan
from app.intelligence.highlights import _covered_seconds, select_highlights
from app.intelligence.editorial_review import review_pending_once


def _prepare_highlights(session: Session, job: StreamJob) -> None:
    """Review the complete captured timeline before any automatic render queue."""
    candidates = session.scalars(select(ClipCandidate).where(
        ClipCandidate.job_id == job.id, ClipCandidate.status == "PENDING")).all()
    events = session.scalars(select(StreamEvent).where(StreamEvent.job_id == job.id)).all()
    transcript = session.scalars(select(TranscriptSegment).where(TranscriptSegment.job_id == job.id)).all()
    segments = session.scalars(select(CaptureSegment).where(CaptureSegment.job_id == job.id)).all()
    capabilities = job.source.capabilities or {}
    duration = capabilities.get("duration_seconds") if capabilities.get("duration_known") else None
    selection = select_highlights(candidates, events, transcript, segments, duration,
                                  limit=max(0, min(100, int((job.settings or {}).get("auto_highlight_limit", 10)))))
    chosen = set(selection.selected_ids)
    for candidate in candidates:
        if candidate.id not in chosen:
            candidate.status = "REVIEW_ONLY"
        candidate.score_breakdown = {
            **(candidate.score_breakdown or {}),
            "highlight_selection": {
                "selected": candidate.id in chosen,
                "reason": ("confirmed_event" if candidate.id in chosen else
                           selection.rejected.get(candidate.id, "below_highlight_limit")),
                "rank": (selection.selected_ids.index(candidate.id) + 1
                         if candidate.id in chosen else None),
            },
        }
    job.settings = {**(job.settings or {}), "highlight_selection": selection.report()}
    session.add(AuditLog(actor="workflow", action="select_highlights", entity_type="stream_job",
                         entity_id=job.id, details=selection.report()))
    session.flush()


def _queue_next_batch(session: Session, job: StreamJob) -> int:
    """Queue one bounded batch and mark its candidates so later passes can continue."""
    limit = max(0, min(100, int((job.settings or {}).get("auto_render_limit", 10))))
    candidates = session.scalars(select(ClipCandidate).where(
        ClipCandidate.job_id == job.id, ClipCandidate.status == "PENDING")).all()
    candidates.sort(key=lambda item: ((item.score_breakdown or {}).get("highlight_selection") or {}).get("rank") or 1000)
    candidates = candidates[:limit]
    render_ids: list[str] = []
    for candidate in candidates:
        ensure_edit_plan(session, candidate)
        project = session.scalar(select(ClipProject).where(ClipProject.candidate_id == candidate.id))
        version = session.scalar(select(EditVersion).where(EditVersion.project_id == project.id)
                                 .order_by(EditVersion.version_number.desc()).limit(1))
        if version is None:
            raise RuntimeError(f"Candidate {candidate.id} has no edit plan")
        render = session.scalar(select(RenderJob).where(
            RenderJob.edit_version_id == version.id,
            RenderJob.state.in_(["QUEUED", "RUNNING", "COMPLETED"]))
            .order_by(RenderJob.created_at.desc()).limit(1))
        if render is None:
            render = RenderJob(edit_version_id=version.id, state="QUEUED")
            session.add(render)
            session.flush()
        candidate.status = "AUTO_QUEUED"
        render_ids.append(render.id)
    job.settings = {**(job.settings or {}), "final_render_ids": render_ids,
                    "final_render_count": (job.settings or {}).get("final_render_count", 0) + len(render_ids)}
    session.add(AuditLog(actor="workflow", action="queue_final_renders", entity_type="stream_job",
                         entity_id=job.id, details={"count": len(render_ids), "batch_size": limit,
                                                    "total_queued": job.settings["final_render_count"]}))
    return len(render_ids)


def queue_final_renders(sessions: sessionmaker[Session]) -> int:
    """Move analysed captures into a bounded render queue; safe to retry after a crash."""
    review_pending_once(sessions, get_settings().storage_dir)
    advanced = 0
    with sessions.begin() as session:
        unfinished_analysis = select(CaptureSegment.id).where(
            CaptureSegment.job_id == StreamJob.id,
            CaptureSegment.analysis_state.in_(["PENDING", "RUNNING"])).exists()
        job_ids = session.scalars(select(StreamJob.id).where(StreamJob.state == JobState.DRAINING.value,
                                                             ~unfinished_analysis)
                                  .order_by(StreamJob.created_at).limit(10)).all()
        for job_id in job_ids:
            counts = dict(session.execute(select(CaptureSegment.analysis_state, func.count())
                                          .where(CaptureSegment.job_id == job_id)
                                          .group_by(CaptureSegment.analysis_state)).all())
            if counts.get("PENDING", 0) or counts.get("RUNNING", 0):
                continue
            if not counts.get("FAILED", 0) and get_settings().vision_provider == "gemini":
                review_job = session.get(StreamJob, job_id)
                review_state = ((review_job.settings or {}).get("editorial_review") or {}).get("state")
                capabilities = review_job.source.capabilities or {}
                duration = capabilities.get("duration_seconds") if capabilities.get("duration_known") else None
                segments = session.scalars(select(CaptureSegment).where(CaptureSegment.job_id == job_id)).all()
                partial_source = bool(not segments or duration and _covered_seconds(segments) / duration < 0.98)
                if not partial_source and review_state not in {"DONE", "UNAVAILABLE"}:
                    continue
            claimed = session.execute(update(StreamJob).where(StreamJob.id == job_id,
                                                             StreamJob.state == JobState.DRAINING.value)
                                      .values(state=JobState.FINALISING.value))
            if claimed.rowcount != 1:
                continue
            job = session.get(StreamJob, job_id)
            if counts.get("FAILED", 0):
                # Do not render a partially analysed stream as though it were complete.
                transition(job, JobState.FAILED)
                job.last_error = f"{counts['FAILED']} captured segment(s) failed analysis; retry them before finalising"
                job.settings = {**(job.settings or {}), "failure_phase": "analysis"}
                advanced += 1
                continue
            _prepare_highlights(session, job)
            _queue_next_batch(session, job)
            advanced += 1
    return advanced


def finish_finalizing_jobs(sessions: sessionmaker[Session]) -> int:
    """Complete the capture workflow only after its selected renders reach terminal states."""
    advanced = 0
    with sessions.begin() as session:
        cursor = ""
        while advanced < 10:
            job_ids = session.scalars(select(StreamJob.id).where(
                StreamJob.state == JobState.FINALISING.value, StreamJob.id > cursor)
                .order_by(StreamJob.id).limit(100)).all()
            if not job_ids:
                break
            cursor = job_ids[-1]
            for job_id in job_ids:
                job = session.get(StreamJob, job_id)
                render_ids = (job.settings or {}).get("final_render_ids")
                if not isinstance(render_ids, list):
                    continue
                renders = [session.get(RenderJob, render_id) for render_id in render_ids]
                if any(render is not None and render.state in {"QUEUED", "RUNNING"} for render in renders):
                    continue
                failed = [render for render in renders if render is None or render.state != "COMPLETED"]
                if not failed and _queue_next_batch(session, job):
                    advanced += 1
                    if advanced >= 10:
                        break
                    continue
                target = JobState.FAILED if failed else JobState.COMPLETED
                message = (f"{len(failed)} of {len(renders)} final render(s) failed or did not pass QC"
                           if failed else job.last_error)
                settings = {**(job.settings or {})}
                if failed:
                    settings["failure_phase"] = "render"
                else:
                    settings.pop("failure_phase", None)
                    settings["completed_at"] = utc_now().isoformat()
                claimed = session.execute(update(StreamJob).where(StreamJob.id == job_id,
                                                                 StreamJob.state == JobState.FINALISING.value)
                                          .values(state=target.value, updated_at=utc_now(), last_error=message,
                                                  settings=settings))
                if claimed.rowcount != 1:
                    continue
                session.add(AuditLog(actor="workflow", action="finish_capture_workflow",
                                     entity_type="stream_job", entity_id=job_id,
                                     details={"render_count": settings.get("final_render_count", len(renders)),
                                              "failed": len(failed)}))
                advanced += 1
                if advanced >= 10:
                    break
    return advanced


def retry_failed_work(session: Session, job: StreamJob) -> None:
    """Retry only failed processing steps, preserving captured media and good renders."""
    if job.state != JobState.FAILED.value:
        raise ValueError("Job has no failed processing to retry")
    failure_phase = (job.settings or {}).get("failure_phase")
    if failure_phase == "analysis":
        failed_segments = session.scalars(select(CaptureSegment).where(
            CaptureSegment.job_id == job.id, CaptureSegment.analysis_state == "FAILED")).all()
        if not failed_segments:
            raise ValueError("No failed segment analysis remains")
        for segment in failed_segments:
            segment.analysis_state = "PENDING"
            segment.analysis_worker_id = None
            segment.analysis_claimed_at = None
            segment.analysis_error = None
        transition(job, JobState.DRAINING)
        count = len(failed_segments)
        phase = "analysis"
    elif failure_phase == "render":
        render_ids = (job.settings or {}).get("final_render_ids")
        if not isinstance(render_ids, list):
            raise ValueError("Capture failed; resume the source instead")
        replacement_ids: list[str] = []
        count = 0
        for render_id in render_ids:
            render = session.get(RenderJob, render_id)
            if render is None:
                raise ValueError("A final render record is missing; inspect the database before retrying")
            if render.state == "COMPLETED":
                replacement_ids.append(render.id)
                continue
            if render.state in {"QUEUED", "RUNNING"}:
                raise ValueError("Final rendering is still in progress")
            version = session.get(EditVersion, render.edit_version_id)
            latest = session.scalar(select(EditVersion).where(EditVersion.project_id == version.project_id)
                                    .order_by(EditVersion.version_number.desc()).limit(1))
            reusable = session.scalar(select(RenderJob).where(
                RenderJob.edit_version_id == latest.id,
                RenderJob.state.in_(["QUEUED", "RUNNING", "COMPLETED"])).limit(1))
            if reusable is None:
                reusable = RenderJob(edit_version_id=latest.id, state="QUEUED")
                session.add(reusable)
                session.flush()
            replacement_ids.append(reusable.id)
            count += 1
        if count == 0:
            raise ValueError("No failed final renders remain")
        job.settings = {**job.settings, "final_render_ids": replacement_ids}
        transition(job, JobState.FINALISING)
        phase = "render"
    else:
        raise ValueError("Capture failed; resume the source instead")
    job.settings = {key: value for key, value in job.settings.items() if key != "failure_phase"}
    job.last_error = None
    session.add(AuditLog(actor="local_user", action="retry_failed_work", entity_type="stream_job",
                         entity_id=job.id, details={"phase": phase, "count": count}))
