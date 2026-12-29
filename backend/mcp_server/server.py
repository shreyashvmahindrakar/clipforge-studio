"""Typed stdio MCP tools backed by the loopback ClipForge API.

The MCP process owns no capture or render work. Workers continue independently.
"""
import os
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver import Image
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from app.core.geometry import Region
from app.editing.edl import EditPlan
from app.editing.patch import EditOperation
from app.packaging.timing import AudienceWindow


INSTRUCTIONS = """ClipForge Studio controls a local, rights-confirmed video workflow. Start the API and
workers separately; this MCP server never keeps capture alive. Inspect jobs, events,
transcripts, candidate evidence, the current EDL and preview images before editing.
To revise an EDL, read its latest version and pass that version number to
clipforge_save_edit_plan; stale versions are rejected. Render requests are
idempotent for the latest EDL. Inspect quality results and contact-sheet images
before considering a clip finished. Evidence listings are capped at 100 items;
page with offset. Source capture requires explicit rights confirmation. Connect
YouTube through desktop OAuth and inspect channel policy before publishing.
clipforge_publish_clip requires explicit approval for each external upload;
the API also enforces QC, privacy policy, daily limits and duplicate prevention.
Metadata drafts require a separate local packaging worker and human review.
Publication scheduling requires separate explicit approval for the exact video and time.
Do not represent a technical QC pass as human creative approval.
"""

mcp = MCPServer("ClipForge Studio", instructions=INSTRUCTIONS, version="0.1.0")
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
CONTROL = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
PUBLISH = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
EXTERNAL_READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)


def _base_url() -> str:
    raw = os.environ.get("CLIPFORGE_API_URL", "http://127.0.0.1:8765")
    parsed = urlsplit(raw)
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
            or parsed.username or parsed.password or parsed.path not in {"", "/"}
            or parsed.query or parsed.fragment or not parsed.port):
        raise ValueError("CLIPFORGE_API_URL must be a plain loopback HTTP origin with a port")
    return raw.rstrip("/")


def _api(method: str, path: str, *, params: dict[str, Any] | None = None,
         payload: dict[str, Any] | None = None, image: bool = False) -> Any:
    try:
        with httpx.Client(base_url=_base_url(), timeout=15, trust_env=False,
                          follow_redirects=False) as client:
            response = client.request(method, path, params=params, json=payload)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    except httpx.RequestError as exc:
        raise ToolError(f"ClipForge API unavailable: {exc}") from exc
    if response.is_redirect:
        raise ToolError("ClipForge API returned an unexpected redirect")
    if response.is_error:
        try:
            detail = response.json().get("detail", response.text[:500])
        except ValueError:
            detail = response.text[:500]
        raise ToolError(f"ClipForge API {response.status_code}: {detail}")
    if image:
        if response.headers.get("content-type", "").split(";")[0] != "image/jpeg":
            raise ToolError("Expected a JPEG from ClipForge API")
        if len(response.content) > 10_000_000:
            raise ToolError("Preview image exceeds 10 MB")
        return Image(data=response.content, format="jpeg")
    return response.json()


def _page(items: list[dict[str, Any]], offset: int, limit: int) -> dict[str, Any]:
    return {"offset": offset, "has_more": len(items) > limit, "items": items[:limit]}


def _key(value: UUID) -> str:
    return str(value)


@mcp.tool(annotations=READ)
def clipforge_health() -> dict[str, Any]:
    """Check the local API and migrated database; report an error if the API is offline."""
    return _api("GET", "/api/health")


@mcp.tool(annotations=READ)
def clipforge_system_info() -> dict[str, Any]:
    """Show implemented and planned product capabilities without implying planned tools work."""
    return _api("GET", "/api/capabilities")


@mcp.tool(annotations=READ)
def clipforge_system_metrics() -> dict[str, Any]:
    """Inspect CPU, memory, disk, project storage, worker processes and job state counts."""
    return _api("GET", "/api/system/metrics")


@mcp.tool(annotations=WRITE)
def clipforge_prune_render_temporaries(min_age_hours: int = Field(default=24, ge=24, le=8760),
                                       confirm: bool = False) -> dict[str, Any]:
    """Preview or delete only stale regenerable .part.mp4 files; original media is untouched."""
    return _api("POST", "/api/system/prune-render-temporaries", payload={
        "min_age_hours": min_age_hours, "confirm": confirm,
    })


@mcp.tool(annotations=READ)
def clipforge_list_stream_jobs(offset: int = Field(default=0, ge=0),
                               limit: int = Field(default=20, ge=1, le=100)) -> dict[str, Any]:
    """List persistent capture jobs and worker state, paged."""
    return _page(_api("GET", "/api/jobs", params={"offset": offset, "limit": limit + 1}), offset, limit)


@mcp.tool(annotations=READ)
def clipforge_get_stream_status(job_id: UUID) -> dict[str, Any]:
    """Get the state, source, segment count, worker heartbeat and last error for a job."""
    return _api("GET", f"/api/jobs/{_key(job_id)}")


@mcp.tool(annotations=WRITE)
def clipforge_update_stream_settings(job_id: UUID,
                                     candidate_min_seconds: int | None = Field(default=None, ge=5, le=300),
                                     candidate_max_seconds: int | None = Field(default=None, ge=5, le=300),
                                     auto_render_limit: int | None = Field(default=None, ge=0, le=100),
                                     auto_highlight_limit: int | None = Field(default=None, ge=0, le=100),
                                     source_retention_days: int | None = Field(default=None, ge=1, le=3650)) -> dict[str, Any]:
    """Change clip duration, render batch, highlight cap or source retention for an active job."""
    return _api("PATCH", f"/api/jobs/{_key(job_id)}/settings", payload={
        "candidate_min_seconds": candidate_min_seconds,
        "candidate_max_seconds": candidate_max_seconds,
        "auto_render_limit": auto_render_limit,
        "auto_highlight_limit": auto_highlight_limit,
        "source_retention_days": source_retention_days,
    })


@mcp.tool(annotations=WRITE)
def clipforge_prune_source_segments(job_id: UUID, confirm: bool = False) -> dict[str, Any]:
    """Preview or explicitly delete indexed original footage after workflow completion and retention."""
    return _api("POST", f"/api/jobs/{_key(job_id)}/prune-sources", payload={"confirm": confirm})


@mcp.tool(annotations=WRITE)
def clipforge_retry_failed_processing(job_id: UUID) -> dict[str, Any]:
    """Retry failed segment analysis or final renders without recapturing the source."""
    return _api("POST", f"/api/jobs/{_key(job_id)}/retry-processing")


@mcp.tool(annotations=WRITE)
def clipforge_start_stream_job(source_uri: str = Field(min_length=1, max_length=4096),
                               rights_confirmed: bool = False,
                               candidate_min_seconds: int = Field(default=25, ge=5, le=300),
                               candidate_max_seconds: int = Field(default=60, ge=5, le=300)) -> dict[str, Any]:
    """Create a local file/HLS or allowlisted direct HTTPS HLS capture; rights confirmation is required."""
    if not rights_confirmed:
        raise ToolError("Confirm rights to capture this source explicitly")
    return _api("POST", "/api/jobs", payload={
        "source_uri": source_uri, "rights_confirmed": rights_confirmed,
        "candidate_min_seconds": candidate_min_seconds,
        "candidate_max_seconds": candidate_max_seconds,
    })


@mcp.tool(annotations=CONTROL)
def clipforge_pause_stream_job(job_id: UUID) -> dict[str, Any]:
    """Pause capture for a persistent stream job; already captured segments remain on disk."""
    return _api("POST", f"/api/jobs/{_key(job_id)}/pause")


@mcp.tool(annotations=WRITE)
def clipforge_resume_stream_job(job_id: UUID) -> dict[str, Any]:
    """Resume a paused capture job."""
    return _api("POST", f"/api/jobs/{_key(job_id)}/resume")


@mcp.tool(annotations=CONTROL)
def clipforge_stop_stream_job(job_id: UUID) -> dict[str, Any]:
    """Stop future capture for a job while retaining captured segments and analysis."""
    return _api("POST", f"/api/jobs/{_key(job_id)}/stop")


@mcp.tool(annotations=READ)
def clipforge_get_live_events(job_id: UUID, category: str | None = None,
                              offset: int = Field(default=0, ge=0),
                              limit: int = Field(default=30, ge=1, le=100)) -> dict[str, Any]:
    """Page through timestamped vision/audio/speech evidence for a capture job."""
    params = {"offset": offset, "limit": limit + 1}
    if category:
        params["category"] = category
    return _page(_api("GET", f"/api/jobs/{_key(job_id)}/events", params=params), offset, limit)


@mcp.tool(annotations=READ)
def clipforge_get_analysis_status(job_id: UUID) -> dict[str, Any]:
    """Get total, completed, failed, pending and running segment counts for one stream."""
    return _api("GET", f"/api/jobs/{_key(job_id)}/analysis-summary")


@mcp.tool(annotations=READ)
def clipforge_get_transcript(job_id: UUID, query: str | None = Field(default=None, max_length=100),
                             offset: int = Field(default=0, ge=0),
                             limit: int = Field(default=30, ge=1, le=100)) -> dict[str, Any]:
    """Search or page through word-timed transcript segments for a job."""
    params = {"offset": offset, "limit": limit + 1}
    if query:
        params["q"] = query
    return _page(_api("GET", f"/api/jobs/{_key(job_id)}/transcript", params=params), offset, limit)


@mcp.tool(annotations=READ)
def clipforge_get_candidate_clips(job_id: UUID, offset: int = Field(default=0, ge=0),
                                   limit: int = Field(default=20, ge=1, le=100)) -> dict[str, Any]:
    """List scored candidate ranges, reasons and evidence IDs for a job."""
    return _page(_api("GET", f"/api/jobs/{_key(job_id)}/candidates",
                      params={"offset": offset, "limit": limit + 1}), offset, limit)


@mcp.tool(annotations=READ)
def clipforge_get_candidate_details(candidate_id: UUID) -> dict[str, Any]:
    """Get one candidate's score, source range and linked evidence IDs."""
    return _api("GET", f"/api/candidates/{_key(candidate_id)}")


@mcp.tool(annotations=WRITE)
def clipforge_generate_candidates(job_id: UUID) -> dict[str, Any]:
    """Recompute candidate ranges from analysed footage after scoring settings change."""
    return {"candidates": _api("POST", f"/api/jobs/{_key(job_id)}/generate-candidates")}


@mcp.tool(annotations=READ)
def clipforge_get_clip_project(candidate_id: UUID) -> dict[str, Any]:
    """Get a candidate's project and complete versioned EDL history for review or editing."""
    return _api("GET", f"/api/candidates/{_key(candidate_id)}/project")


@mcp.tool(annotations=READ)
def clipforge_get_clip_review_bundle(candidate_id: UUID) -> dict[str, Any]:
    """Summarize candidate evidence, nearby transcript, layout, latest EDL and render QC."""
    candidate = clipforge_get_candidate_details(candidate_id)
    job_id = candidate["job_id"]
    start, end = candidate["start_seconds"], candidate["end_seconds"]
    events = _api("GET", f"/api/jobs/{job_id}/events",
                  params={"start": start, "end": end, "limit": 30})
    transcript = _api("GET", f"/api/jobs/{job_id}/transcript",
                      params={"start": start, "end": end, "limit": 30})
    project = clipforge_get_clip_project(candidate_id)
    renders = clipforge_list_renders(UUID(project["id"]))
    versions = project["versions"]
    return {
        "candidate": candidate,
        "events": events,
        "transcript": transcript,
        "layout": clipforge_get_layout(UUID(job_id)),
        "project_id": project["id"],
        "latest_edit_version": versions[-1] if versions else None,
        "render": renders[0] if renders else None,
        "image_review": "Call clipforge_get_layout_sample for a source frame or clipforge_get_clip_contact_sheet with a render ID",
    }


@mcp.tool(annotations=READ)
def clipforge_get_layout(job_id: UUID) -> dict[str, Any]:
    """Get normalized facecam, gameplay and protected HUD regions for a stream source."""
    return _api("GET", f"/api/jobs/{_key(job_id)}/layout")


@mcp.tool(annotations=WRITE)
def clipforge_calibrate_layout(job_id: UUID, facecam_region: Region | None = None,
                               gameplay_region: Region = Region(x=0, y=0, width=1, height=1),
                               protected_regions: list[Region] | None = None) -> dict[str, Any]:
    """Save manually checked facecam and protected HUD regions, then update automatic edit plans."""
    return _api("PUT", f"/api/jobs/{_key(job_id)}/layout", payload={
        "facecam_region": facecam_region.model_dump() if facecam_region else None,
        "gameplay_region": gameplay_region.model_dump(),
        "protected_regions": [region.model_dump() for region in (protected_regions or [])],
    })


@mcp.tool(annotations=READ)
def clipforge_get_layout_sample(job_id: UUID) -> Image:
    """View an actual source frame to inspect facecam and HUD placement before calibration."""
    return _api("GET", f"/api/jobs/{_key(job_id)}/layout-sample", image=True)


@mcp.tool(annotations=WRITE)
def clipforge_save_edit_plan(project_id: UUID, expected_version: int = Field(ge=0),
                             timeline: EditPlan = Field(description="Complete validated EDL timeline"),
                             reason: str = Field(min_length=3, max_length=1000)) -> dict[str, Any]:
    """Create a new EDL version; reject stale versions, invalid ranges and identical plans."""
    return _api("POST", f"/api/projects/{_key(project_id)}/versions", payload={
        "expected_version": expected_version, "timeline": timeline.model_dump(mode="json"),
        "change_reason": reason,
    })


@mcp.tool(annotations=WRITE)
def clipforge_apply_edit_patch(project_id: UUID, expected_version: int = Field(ge=1),
                               operations: list[EditOperation] = Field(min_length=1, max_length=20),
                               reason: str = Field(min_length=3, max_length=1000)) -> dict[str, Any]:
    """Apply validated layout, gameplay crop, source-trim, caption and audio changes as one EDL version."""
    return _api("POST", f"/api/projects/{_key(project_id)}/patch", payload={
        "expected_version": expected_version,
        "operations": [item.model_dump(mode="json") for item in operations],
        "reason": reason,
    })


@mcp.tool(annotations=WRITE)
def clipforge_render_clip_preview(project_id: UUID) -> dict[str, Any]:
    """Queue an idempotent render of the latest EDL; the independent render worker performs the job."""
    return _api("POST", f"/api/projects/{_key(project_id)}/render")


@mcp.tool(annotations=READ)
def clipforge_list_renders(project_id: UUID) -> list[dict[str, Any]]:
    """List renders and technical QC results for all EDL versions of a project."""
    return _api("GET", f"/api/projects/{_key(project_id)}/renders")


@mcp.tool(annotations=READ)
def clipforge_get_clip_contact_sheet(render_id: UUID) -> Image:
    """View JPEG contact sheet from a completed render to inspect its composition visually."""
    return _api("GET", f"/api/renders/{_key(render_id)}/contact-sheet", image=True)


@mcp.tool(annotations=READ)
def clipforge_get_render_preview(render_id: UUID) -> dict[str, Any]:
    """Return a loopback video URL for local playback; video bytes are not sent through MCP."""
    return {"video_url": f"{_base_url()}/api/renders/{_key(render_id)}/video",
            "contact_sheet_tool": "clipforge_get_clip_contact_sheet",
            "quality_note": "Inspect the project's render list for QC before use"}


@mcp.tool(annotations=READ)
def clipforge_get_youtube_account() -> dict[str, Any]:
    """Inspect the connected channel, privacy policy and upload limit without exposing credentials."""
    return _api("GET", "/api/youtube/account")


@mcp.tool(annotations=EXTERNAL_READ)
def clipforge_get_youtube_insights() -> dict[str, Any]:
    """Read recent public channel video performance when Analytics access is enabled."""
    return _api("GET", "/api/youtube/insights")


@mcp.tool(annotations=READ)
def clipforge_get_youtube_timing() -> dict[str, Any]:
    """Get creator-supplied audience windows and the next evidence-based time suggestion."""
    return _api("GET", "/api/youtube/timing")


@mcp.tool(annotations=WRITE)
def clipforge_set_youtube_timing(timezone: str = Field(min_length=1, max_length=64),
                                 windows: list[AudienceWindow] = Field(max_length=14)) -> dict[str, Any]:
    """Save audience activity windows copied from YouTube Studio; no hour is invented."""
    return _api("PUT", "/api/youtube/timing", payload={
        "timezone": timezone, "windows": [item.model_dump() for item in windows],
    })


@mcp.tool(annotations=WRITE)
def clipforge_create_youtube_metadata_draft(render_id: UUID,
                                            game_name: str = Field(default="", max_length=80),
                                            creator_note: str = Field(default="", max_length=500),
                                            regenerate: bool = False) -> dict[str, Any]:
    """Queue a local vision review of one QC-passed render for titles and description."""
    return _api("POST", f"/api/youtube/renders/{_key(render_id)}/packaging", payload={
        "game_name": game_name, "creator_note": creator_note, "regenerate": regenerate,
    })


@mcp.tool(annotations=READ)
def clipforge_get_youtube_metadata_draft(render_id: UUID) -> dict[str, Any]:
    """Inspect the evidence, warnings and proposed metadata; verify claims before upload."""
    return _api("GET", f"/api/youtube/renders/{_key(render_id)}/packaging")


@mcp.tool(annotations=WRITE)
def clipforge_connect_youtube() -> dict[str, Any]:
    """Begin desktop OAuth; return the Google consent URL for the user to open in a browser."""
    return _api("POST", "/api/youtube/connect")


@mcp.tool(annotations=WRITE)
def clipforge_set_youtube_policy(policy: Literal["PRIVATE_ONLY", "REVIEW_REQUIRED", "AUTO_UNLISTED", "AUTO_PUBLIC"],
                                 daily_limit: int = Field(default=3, ge=1, le=20),
                                 notify_subscribers: bool = False,
                                 acknowledge_auto_public: bool = False) -> dict[str, Any]:
    """Configure channel upload policy; AUTO_PUBLIC requires explicit acknowledgement."""
    return _api("PUT", "/api/youtube/policy", payload={
        "policy": policy, "daily_limit": daily_limit,
        "notify_subscribers": notify_subscribers,
        "acknowledge_auto_public": acknowledge_auto_public,
    })


@mcp.tool(annotations=PUBLISH)
def clipforge_publish_clip(render_id: UUID, title: str = Field(min_length=1, max_length=100),
                           description: str = Field(default="", max_length=5000),
                           tags: list[str] | None = None,
                           privacy_status: Literal["private", "unlisted", "public"] = "private",
                           notify_subscribers: bool = False,
                           approved_for_external_upload: bool = False,
                           allow_additional_version: bool = False) -> dict[str, Any]:
    """Queue one QC-passed render for YouTube; explicit upload approval and channel policy are enforced."""
    return _api("POST", f"/api/youtube/renders/{_key(render_id)}/publish", payload={
        "title": title, "description": description, "tags": tags or [],
        "privacy_status": privacy_status, "notify_subscribers": notify_subscribers,
        "approved_for_external_upload": approved_for_external_upload,
        "allow_additional_version": allow_additional_version,
    })


@mcp.tool(annotations=READ)
def clipforge_list_publishing_jobs() -> list[dict[str, Any]]:
    """List recent YouTube uploads, including remote video IDs and processing status."""
    return _api("GET", "/api/youtube/publishing-jobs")


@mcp.tool(annotations=READ)
def clipforge_get_upload_status(job_id: UUID) -> dict[str, Any]:
    """Inspect a YouTube upload job's local state and remote processing status."""
    return _api("GET", f"/api/youtube/publishing-jobs/{_key(job_id)}")


@mcp.tool(annotations=EXTERNAL_READ)
def clipforge_refresh_youtube_video(job_id: UUID) -> dict[str, Any]:
    """Refresh privacy and scheduled time from YouTube for a known uploaded video."""
    return _api("POST", f"/api/youtube/publishing-jobs/{_key(job_id)}/refresh-remote")


@mcp.tool(annotations=PUBLISH)
def clipforge_schedule_public_video(job_id: UUID, publish_at_utc: datetime,
                                    approved_for_publication: bool = False) -> dict[str, Any]:
    """Schedule a private uploaded video to become public; exact video/time approval is required."""
    return _api("POST", f"/api/youtube/publishing-jobs/{_key(job_id)}/schedule-public", payload={
        "publish_at_utc": publish_at_utc.isoformat(),
        "approved_for_publication": approved_for_publication,
    })


@mcp.tool(annotations=PUBLISH)
def clipforge_retry_upload(job_id: UUID, confirmed_no_remote_duplicate: bool = False) -> dict[str, Any]:
    """Retry a failed upload; uncertain results require checking the channel for duplicates first."""
    return _api("POST", f"/api/youtube/publishing-jobs/{_key(job_id)}/retry",
                payload={"confirmed_no_remote_duplicate": confirmed_no_remote_duplicate})


if __name__ == "__main__":
    mcp.run()
