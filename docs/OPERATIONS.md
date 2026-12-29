# Local operations

`GET /api/system/metrics` and the dashboard show CPU, memory, disk free space,
project storage usage, detected worker processes and capture/analysis/render/upload
state counts. Project storage scanning stops after 50,000 files and reports when
the figure is partial. The dashboard refreshes every ten seconds.

`POST /api/system/prune-render-temporaries` previews old `source.part.mp4` and
`render.part.mp4` files by default. Pass `confirm=true` to remove only those
regenerable files if they are at least 24 hours old and do not belong to an active
or queued render. Original captures, final MP4s, captions, contact sheets and
credentials are never selected. The dashboard offers the same preview and removal.

Run `scripts/install_autostart.ps1` to register current-user sign-in tasks for
the API and stream, analysis, render, packaging and publishing workers. They use the same
Windows account so DPAPI tokens remain readable. The tasks restart a failed
process up to three times. Run `scripts/remove_autostart.ps1` to unregister only
those five named tasks. These scripts are optional and are never run during setup.
For a checkout moved to a new folder, rerun the installer with `-ReplaceExisting`
after reviewing the registered task names.

The tasks inherit persistent user environment variables at the next sign-in.
For example, set the Google client JSON location with
`[Environment]::SetEnvironmentVariable('CLIPFORGE_YOUTUBE_CLIENT_SECRETS_FILE', 'C:\path\to\client_secret.json', 'User')`
in PowerShell, then sign out and back in before relying on the task. Set any
`CLIPFORGE_SOURCE_HOSTS` allowlist the same way for both API and capture worker.
Keep the credentials file outside the repository.

Operational recovery is state-based. Capture reconciles completed segments;
analysis and rendering reclaim stale work; publishing probes a protected
resumable upload session before sending more bytes. Failed Google requests retry
with a bounded delay. An upload with an uncertain remote result enters
`NEEDS_REVIEW` and requires a channel check before manual retry. Inspect worker
JSON logs and the dashboard error state when a job stops.

After a source ends or capture is stopped, the stream job stays `DRAINING` while
analysis catches up. It enters `FINALISING` while automatic renders finish in
batches, then `COMPLETED` after every pending candidate has passed QC. A failed
analysis or render leaves the job `FAILED` with a reason. Set
`CLIPFORGE_AUTO_RENDER_LIMIT=0` to disable final automatic renders, or adjust
the batch size for an active job in the dashboard or MCP.
Queued uploads run independently and can finish after the stream job completes.
Use Retry processing for a failed segment analysis or final render; this keeps
captured footage and successful renders. Resume capture is for a source failure.

`CLIPFORGE_SOURCE_RETENTION_DAYS` defaults to 30 and is stored with each new
job. Change it while the job is active through Clip settings or MCP. After the
workflow completes and this period elapses, Preview source cleanup lists up to
1,000 indexed capture segments. Explicitly confirming deletion removes only
those original segment files and records their `purged_at` timestamps. This is
never automatic. New renders that need deleted source footage are unavailable;
existing clips and project files remain. Unindexed incomplete capture files
are outside this control. Older jobs without a verified workflow completion
timestamp cannot use this cleanup action.
