# ClipForge Studio

Local-first video production system. The current build provides working slices for **capture**, **evidence analysis**, **candidate selection**, **creator-aware edit planning**, **vertical rendering**, **Codex MCP control**, and **authorized YouTube publishing**. Rights-confirmed local media, local MPEG-TS HLS, restricted direct HTTPS MPEG-TS HLS, and public unencrypted YouTube playback can be captured into persistent segments. A separate local analysis worker measures scene changes, motion, audio peaks and silence, uses faster-whisper with Silero VAD for word-timed speech, proposes scored clip ranges, and tracks a stable embedded facecam with MediaPipe when a model is installed. It can classify selected game events with optional Ollama or Gemini vision; neither provider has yet established validated game-action accuracy on labelled footage. The dashboard supports facecam and HUD calibration, versioned layout and crop edits, rendering, preview, quality results, and an upload queue. A private test upload to an authorised channel has completed; each other installation needs its own OAuth client and channel authorization.

## Windows setup

Requires Python 3.11+, Node.js 20.19+ (or 22.12+), npm and PowerShell. Windows setup installs a project-local FFmpeg/FFprobe bundle.

```powershell
cd 'C:\project income\clipforge-studio'
.\scripts\setup_windows.ps1
```

Download the speech and Face Landmarker models once. The default multilingual
speech model is `Systran/faster-whisper-small` (about 500 MB); set
`CLIPFORGE_WHISPER_MODEL_ID` before downloading to choose a different local model:

```powershell
.\scripts\download_models.ps1
```

Gemini is the default provider for game-event labels, whole-moment story review,
and title/description drafts. Set `CLIPFORGE_GEMINI_API_KEY_FILE` to an absolute
path outside the repository in the analysis and packaging workers. An
ignored `scripts/vision_provider.local.ps1` can set them when those launch
scripts run. The key file may contain one to 16 keys. Each worker prefers its
last successful key and tries another on authentication, network or service
failure, within a 90-second retry window. A quota response
pauses requests because Google applies limits per project, shared by its keys.
Gemini receives three JPEG frames for a sparse measured moment about every ten
minutes of capture. After analysis, story review receives six sampled frames
and a bounded MP3 of each selected candidate, up to 60 across the source; no
full video is sent. If Gemini is unavailable, automatic story selection yields
no clips and leaves candidates for manual review. Metadata uses a labelled
generic draft if its provider fails. Ollama remains an explicit local option
for preliminary labels and drafting; it does not satisfy the automatic story
review gate. Model output still needs human review against the full clip.

Then run these in separate terminals:

```powershell
.\scripts\start_backend.ps1
.\scripts\start_worker.ps1
.\scripts\start_frontend.ps1
.\scripts\start_analysis.ps1
.\scripts\start_render.ps1
.\scripts\start_publish.ps1
.\scripts\start_packaging.ps1
```

Open `http://127.0.0.1:5173`. The backend exposes `http://127.0.0.1:8765/api/health`, `http://127.0.0.1:8765/api/capabilities` and `/docs`.

Create a job in the dashboard using an absolute path to rights-cleared media, a local `.m3u8` playlist, a direct HTTPS HLS media-playlist URL, or a public YouTube video/live-page URL. Confirm capture and editing rights for the source. For HTTPS HLS, set `CLIPFORGE_SOURCE_HOSTS` to the exact permitted hostname in the environment of both the API and worker before starting them. Only same-origin `.ts` segments are accepted. Variant playlists, encryption, byte ranges, and discontinuities are reported as unsupported. The YouTube adapter probes the public page with yt-dlp, chooses unencrypted H.264/AAC playback, verifies live HLS audio with FFprobe when codec metadata is missing, and refreshes temporary media URLs on each capture attempt. Upcoming or restricted streams remain unavailable. A rights-confirmed public YouTube live stream was captured, interrupted, recovered, stopped and processed through two QC-passed renders; see [acceptance status](docs/ACCEPTANCE_STATUS.md). Twitch page URLs remain unsupported.

The stream and analysis workers are separate processes. They continue if the browser or API closes. The stream worker reconciles completed segment files when it restarts. A clean FFmpeg exit before 98% of a known-length replay is captured returns the job to recovery and seeks from the last indexed segment. A stopped, incomplete replay can also be resumed from the dashboard while it is draining. The analysis worker claims each segment persistently and records its results once. A paused or stopped job retains source segments. Run additional worker processes for concurrent streams. Download the configured Whisper model once before starting analysis of audio-bearing footage; inference thereafter runs locally.

Candidate generation runs after each segment is analysed. It proposes measured visual moments with nearby speech or audio peaks, and also scouts pairs of intelligible transcript lines when the scene is visually still. It uses fully analysed continuous footage, records score components and reasons, and excludes ranges spanning capture gaps. Specific event and dialogue proposals can survive overlap with a generic motion window so a broad early clip does not hide the actual moment. These candidates are reviewable ranges, not automatic Shorts. Gemini checks one measured moment about every ten minutes during capture, then a separate pass reviews up to 60 candidates spread across the captured timeline using six ordered frames, the candidate's original audio, and transcript lines as unverified context. The review asks for a concrete event or intelligible dialogue with setup and payoff, and can reject menus or idle play. Model claims remain evidence to review, not a promise of audience interest or virality.

On the first analysed segment, MediaPipe looks for a persistent peripheral facecam, scans closer edge tiles when a small face is missed, and stores the proposed source region. The dashboard shows a source frame where the facecam and protected HUD areas can be corrected. Tracking records face visibility and jaw motion; sustained jaw motion aligned with speech is marked as likely creator speech, not speaker identification. Automatic edit plans use gameplay during measured motion and creator views for supported speech moments. Every changed plan is a new EDL version. Calibration changes future tracking and automatic plans, but already analysed face observations are not backfilled.

The render worker runs independently after a render is queued from the dashboard or by the final workflow coordinator. After analysis finishes, final selection requires a positive whole-moment story review; an isolated three-frame event label cannot qualify on its own. It rejects menus, loading, idle play and ambiguous activity, limits repetition within a scene and category, and caps automatic highlights at `CLIPFORGE_AUTO_HIGHLIGHT_LIMIT` (10 by default). If Gemini review is unavailable, candidates remain for manual review and no automatic highlights are rendered. Known-duration recordings under 98% analysed coverage likewise produce no automatic highlights; the dashboard reports the captured span. `CLIPFORGE_AUTO_RENDER_LIMIT` sets the render batch size. The stream job reaches `COMPLETED` only after every selected render passes QC. The worker assembles only indexed, fully analysed footage and refuses to cross capture gaps. FFmpeg produces a 1080×1920 H.264/AAC MP4, applies the EDL layout cuts, preserves original audio, and burns word-timed ASS captions with a modest highlight. Caption placement follows each cut so split creator layouts use the upper safe area and facecam picture-in-picture shots use the lower area. Localized, repeated motion may produce a versioned portrait crop with eased movement. Uncertain or wide action, an overlapping facecam, or protected HUD causes the renderer to keep the full frame. The crop and its safe margin can be changed or cleared in the dashboard or through a typed MCP edit patch. Low-confidence speech is omitted unless a creator corrects its wording in the versioned edit plan; the dashboard and MCP patch tool can correct any transcript segment without changing the original ASR record. A validated short crossfade can join layout cuts, and the audio plan supports gain and single-pass loudness normalisation. It stores the EDL and source-part map beside the output. The default encoder probes NVIDIA NVENC and falls back to CPU encoding if unavailable or if the GPU render fails; `CLIPFORGE_RENDER_ENCODER=cpu` or `nvenc` forces a mode. Quality checks verify decode, dimensions, frame rate, duration, audio presence and sync, sustained black or frozen intervals, caption generation and spoken-sentence boundaries. Saved reports also flag measured action hidden by a creator close-up, action outside an active crop, and long quiet openings or endings. Full clip review is still required for story and caption accuracy. Failed technical QC retains a reviewable output but does not mark the render complete.

Codex can use the project-local STDIO MCP server after this checkout is trusted and the project is reopened. It exposes typed capture, evidence, image review, edit revision, render and publishing tools through the loopback API. The project configuration asks for approval on writes. See [MCP tools](docs/MCP_TOOLS.md).

YouTube publishing uses a Google Desktop OAuth client JSON supplied by the user, a loopback PKCE consent flow, Windows DPAPI-protected refresh tokens, and a separate resumable upload worker. The default policy permits only private uploads. Every manually queued upload requires explicit approval, a completed QC-passed render, a connected channel and room under the daily limit. Configured `AUTO_UNLISTED` and `AUTO_PUBLIC` policies queue only QC-passed renders; `AUTO_PUBLIC` needs explicit policy acknowledgement. Uploads with an uncertain remote result stop for manual review to avoid duplicate videos. Mocked integration tests and one authorised private upload have completed; the remote API confirmed private privacy and successful processing. See [YouTube setup](docs/YOUTUBE_SETUP.md).

For a QC-passed render, the separate packaging worker samples three rendered frames and uses the configured Ollama or Gemini vision provider with reliable transcript and candidate evidence to draft up to three titles, a description and tags. If the provider is unavailable, ClipForge gives a clearly labelled generic draft. The dashboard exposes evidence and warnings so the creator can edit the wording before upload. A connected channel can optionally supply recent public-video views and average percentage watched for style context, once the YouTube Analytics API is enabled and the channel reconnects with Analytics read access. This is descriptive channel data, not a reach forecast. YouTube Studio's audience activity report is not exposed as hourly data by the supported Analytics API, so the dashboard accepts manually entered high-activity weekday and hour windows. It suggests a future window without making a video public. Scheduling a private video to become public uses a separate approval, public-capable policy and expanded OAuth permission; no private test video was scheduled. See [YouTube setup](docs/YOUTUBE_SETUP.md).

For a manual title, description and publishing-time decision based on the full
clip and audience context, see [editorial guidance](docs/EDITORIAL_GUIDANCE.md).

The system panel reports CPU, memory, disk, project storage and worker state. It can preview and remove stale regenerable render temporary files without touching source footage or final clips. Optional current-user sign-in tasks start the backend and workers automatically. See [operations](docs/OPERATIONS.md).

Each new job stores a source retention period, 30 days by default. After the
capture workflow completes and that period expires, the dashboard and MCP can
preview indexed original segments and explicitly delete them in bounded batches.
Finished clips and project files remain; a new render cannot use deleted source.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest
cd frontend
npm run build
```

The loopback HLS integration test needs local socket access. Run it with `CLIPFORGE_RUN_NETWORK_TESTS=1` in the test environment.
The optional speech and full-analysis tests use rights-cleared local files supplied through `CLIPFORGE_TEST_SPEECH_WAV` and `CLIPFORGE_TEST_ANALYSIS_VIDEO`.

Run `scripts/smoke_backend.ps1` to launch the API briefly and check its HTTP health endpoint.

## Current architecture

- `backend/app/config.py`: environment-driven Pydantic configuration.
- `backend/app/database/models.py`: 21 relational entities for the planned workflow.
- `backend/app/database/migrations`: Alembic versioned schema.
- `backend/app/main.py`: localhost API and honest capability reporting.
- `backend/app/ingestion`: local source probes, restricted HLS mirroring and media tools.
- `backend/app/workers/stream_worker.py`: independent capture, segment indexing and recovery.
- `backend/app/analysis`: OpenCV/PySceneDetect evidence, audio measurements and local faster-whisper transcription.
- `backend/app/workers/analysis_worker.py`: persistent per-segment analysis claims.
- `backend/app/intelligence/candidates.py`: evidence-based narrative windows, scoring and duplicate checks.
- `backend/app/analysis/facecam.py`: MediaPipe source-layout sampling and face tracking.
- `backend/app/director` and `backend/app/editing`: gameplay-first planning and validated, versioned EDLs.
- `backend/app/rendering`, `backend/app/quality`, and `backend/app/workers/render_worker.py`: independent FFmpeg render and QC gate.
- `backend/mcp_server`: typed local STDIO tool server and Codex bridge.
- `backend/app/publishing` and `backend/app/workers/publish_worker.py`: Google OAuth, protected tokens, policy gate and resumable upload worker.
- `frontend`: React, TypeScript, Vite and Tailwind capture, timeline and candidate dashboard.
- `storage`: local runtime data, excluded from version control.

See [architecture](docs/ARCHITECTURE.md), [Windows setup](docs/WINDOWS_SETUP.md), and [dependency notes](docs/DEPENDENCIES.md).
The synthetic candidate benchmark and its limits are in [performance](docs/PERFORMANCE.md).
The original brief's A–I gates are tracked in [acceptance status](docs/ACCEPTANCE_STATUS.md).

## Incursion 2027 submission

The final presentation, narrated demo and captions are in
[`hackathon/incursion2027/submission`](hackathon/incursion2027/submission/).
The form answers are in
[`hackathon/incursion2027/submission_answers.txt`](hackathon/incursion2027/submission_answers.txt).
The demo shows the local workflow and identifies the Rings layer as a proposed
prototype. The channel's view count is independent of ClipForge.

The project-local Codex configuration in `.codex/config.toml` uses the Windows
checkout path from the original development machine. Update `command` and `cwd`
to match your checkout before using the MCP server on another machine.

