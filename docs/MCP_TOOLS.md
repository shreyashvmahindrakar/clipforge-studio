# ClipForge MCP tools

The project `.codex/config.toml` registers the local STDIO server. Codex starts it
from the project virtual environment when this repository is trusted. Start the API
and workers separately with the Windows scripts; capture, analysis and rendering
continue when Codex closes. Restart or reopen the Codex project after setup to
discover the server. The MCP process itself does not need a separate terminal.

The server uses `CLIPFORGE_API_URL=http://127.0.0.1:8765`. It accepts only a plain
loopback HTTP origin, performs no arbitrary shell or filesystem operation, and
calls the ClipForge API with proxies and redirects disabled. A missing API returns
an explicit tool error. The API remains restricted to loopback.

## Available tools

| Task | Tools |
| --- | --- |
| Inspect system | `clipforge_health`, `clipforge_system_info`, `clipforge_system_metrics`, `clipforge_prune_render_temporaries` |
| Control capture | `clipforge_start_stream_job`, `clipforge_update_stream_settings`, `clipforge_pause_stream_job`, `clipforge_resume_stream_job`, `clipforge_stop_stream_job`, `clipforge_retry_failed_processing`, `clipforge_prune_source_segments`, `clipforge_get_stream_status`, `clipforge_list_stream_jobs` |
| Inspect evidence | `clipforge_get_live_events`, `clipforge_get_transcript`, `clipforge_get_candidate_clips`, `clipforge_get_candidate_details`, `clipforge_generate_candidates` |
| Review images and plans | `clipforge_get_clip_review_bundle`, `clipforge_get_clip_project`, `clipforge_get_layout`, `clipforge_get_layout_sample`, `clipforge_get_clip_contact_sheet` |
| Revise and render | `clipforge_calibrate_layout`, `clipforge_save_edit_plan`, `clipforge_apply_edit_patch`, `clipforge_render_clip_preview`, `clipforge_list_renders`, `clipforge_get_render_preview` |
| YouTube | `clipforge_get_youtube_account`, `clipforge_connect_youtube`, `clipforge_set_youtube_policy`, `clipforge_get_youtube_insights`, `clipforge_get_youtube_timing`, `clipforge_set_youtube_timing`, `clipforge_create_youtube_metadata_draft`, `clipforge_get_youtube_metadata_draft`, `clipforge_publish_clip`, `clipforge_list_publishing_jobs`, `clipforge_get_upload_status`, `clipforge_refresh_youtube_video`, `clipforge_schedule_public_video`, `clipforge_retry_upload` |

Listings have a maximum page size of 100. Read the candidate's review bundle and
source frame before changing composition. The layout sample and render contact
sheet are returned as MCP images. The MP4 preview tool returns a local URL for
playback; the full video is not embedded in a tool result.

`clipforge_save_edit_plan` requires the latest `expected_version` from
`clipforge_get_clip_project`. The API validates the full EDL, candidate bounds and
timeline coverage, writes a new immutable version, and rejects a stale version
with HTTP 409 and the current version number. Rendering the latest version is
idempotent while a queued, running or completed render exists. Inspect the render
list and QC results before using its output. Technical QC does not amount to a
human creative approval.

`clipforge_apply_edit_patch` accepts typed `set_layout`, `set_gameplay_focus`, `trim_source`,
`set_caption_style`, `set_caption_text`, `set_audio` and `set_transition` operations against the latest version. `set_gameplay_focus` names a time inside a gameplay-only cut and takes normalized `start_x` and `end_x` centres plus an optional `safe_margin` (0–0.15 of crop width); omit both centres to clear the crop. Protected HUD regions can make the renderer retain the full frame. `set_caption_text` names a transcript segment ID and corrected text; `text: null` removes the correction. The API requires that segment to belong to the clip's source job and fit entirely inside its edit range. It validates the
resulting complete timeline and spoken boundaries before saving a new version.
Audio edits support gain and single-pass loudness normalisation; transitions
support a short crossfade at a layout cut or a hard cut. Unsupported effect
fields are rejected by the edit-plan schema.

`clipforge_update_stream_settings` changes the clip duration range and automatic
render batch size while capture or analysis is active. Existing candidates
and edit versions remain intact; future candidate passes use the new range.
`clipforge_retry_failed_processing` resets failed segment analysis or queues a
new render from the latest edit version, while keeping captured media and good
renders. Source capture failures use `clipforge_resume_stream_job` instead.
`clipforge_prune_source_segments` previews indexed original footage by default.
Deletion requires `confirm=true`, a completed workflow, no active render and an
expired per-job retention period. It processes at most 1,000 files per call and
keeps finished clips and project metadata. A new render cannot use pruned source.

The project Codex configuration asks for approval on MCP writes. Capture requires
explicit source rights confirmation. A manual YouTube upload also requires
`approved_for_external_upload=true`, a connected channel, a QC-passed render,
an allowed privacy status and daily upload capacity. The default policy is
`PRIVATE_ONLY`. Automatic public publishing requires an explicitly acknowledged
`AUTO_PUBLIC` policy. See [YouTube setup](YOUTUBE_SETUP.md).

Metadata drafts run in the independent packaging worker. Review its sampled
frame count, event claim and warnings before adopting a title or description.
The optional Analytics read returns recent public video performance; if the
Google project has not enabled YouTube Analytics, it reports unavailable.
Timing suggestions require creator-supplied audience windows. Scheduling a
private upload to become public is a separate external write: the exact video,
time and `approved_for_publication=true` are required. The connected account
must allow public review and have the expanded management OAuth scope.

The Python entry point is `python -m mcp_server.server`. For another checkout
location, update the absolute `command` and `cwd` values in `.codex/config.toml`.

Codex MCP configuration fields follow the [official Codex MCP guide](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)
and [configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference).
