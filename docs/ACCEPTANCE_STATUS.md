# Acceptance status

The initial product is **not yet complete** under the master brief's Tests A–I.
The user confirmed capture and republishing rights for YouTube video
`irNhWMG560k`. Its public page is an archived 9-hour, 47-minute stream, so it
supports recording-based tests but cannot demonstrate active live capture. With
the user's instruction to choose a moment, the recording test used source time
**01:56:20–01:58:40**. The source contact sheet shows a vehicle collision,
combat and later vehicle rollover. The local sample media, test databases and
render outputs are ignored by Git.

The user separately confirmed rights for the live YouTube source `hwSg39yIBGU`.
The live test job `b7573066-80d0-4100-806f-b498cce2ea04` is in
`storage/test_runs/youtube_live.db`. It captured 11 H.264/AAC segments across
two worker attempts, then drained and reached `COMPLETED` with two rendered
candidates. The reconnection boundary records a possible real-time gap while
the worker was stopped; the indexed source timeline has no overlap.

| Test | Current evidence | Remaining demonstration |
| --- | --- | --- |
| A — Stream input | The live YouTube page reported `is_live`. ClipForge created the rights-confirmed job, detected `youtube_live`, showed `CAPTURING` with a current heartbeat, and indexed continuing 10-second H.264/AAC segments. The adapter verified AAC through FFprobe because the live HLS metadata omitted its codec. | Repeat through the dashboard UI if UI-level sign-off is required. The worker and stored status were observed directly during this run. |
| B — Continuous operation | The live worker captured with no API server running; independent analysis and render worker processes completed the job. MCP STDIO protocol and loopback bridge tests pass. | Close and reopen Codex during a real running stream, then inspect the same job through MCP. Codex was kept open during this run. |
| C — Event recognition | The 140-second gameplay excerpt produced three scored, evidence-linked candidates: collision `0.43–34.71 s`, combat `61.09–93.54 s`, and rollover `103.98–141.08 s` relative to the excerpt. Their contact sheets show the relevant gameplay and embedded creator facecam. Gemini 3.6 Flash returned `game_event_unknown` with 0.2 confidence for a map-to-driving transition at source 73 s, then `unexpected_physics` with 0.9 confidence for an upside-down car at 105 s. The model's description of the barriers at 105 s included detail that is not clearly established by the three frames. Only labels with concrete evidence and confidence at least 0.8 enter the taxonomy, and every label requires human review. | Evaluate labelled gaming footage and review full videos for context and reaction timing. The existing candidate windows predate Gemini analysis and remain generic. The rollover window extends about one second past the probe duration of the downloaded MP4 and should be checked against the captured segment timeline. |
| D — Facecam layout | The replay facecam was detected at normalized `(0.016, 0.450, 0.220, 0.240)`, with 5/6 stable sightings. The live source's left-side facecam was detected at `(0.000, 0.384, 0.220, 0.299)`, with 10/10 sightings. Codex inspected the source sample, confirmed that facecam region and marked the lower-left minimap protected through the layout API. Two new EDL versions rendered and passed QC; their contact sheets show the face framed across multiple layouts. The new portrait crop is versioned, editable and rendered with eased movement; a real FFmpeg crop test passes. An isolated headless browser run loaded the dashboard sample frame, saved facecam and protected minimap calibration, then saved a new crop EDL version; the crop values round-tripped through the API without browser errors. | Inspect each full video at playback size for face framing throughout. On the replay, camera-wide motion supplied no trustworthy localized target, so the new automatic crop correctly retained the full frame. |
| E — Editing revision | Codex applied the requested facecam reaction, gameplay collision and smaller-caption changes to collision candidate `1d25a6f2…`. Immutable EDL version 2 rendered and passed QC; version 1 and its earlier render remain intact. | Inspect both full videos and verify the Hindi sentence and reaction timing with the creator. The revision was applied through the same typed API used by MCP, but an interactive MCP session has not been demonstrated against this sample. |
| F — Quality validation | A deliberately short, black video for render job `b8345c3b-1609-41a9-9ffe-b8ea4d83e6ed` produced `FAILED_QC`, with critical duration and sustained-black findings. A private publish request for it returned HTTP 409 (`A completed render is required`) and created no upload job. New reports include frozen-frame warnings and separate measured framing/pacing checks. Replay collision render `5bee1ccc-1c53-4237-9f01-f2e6bcb7df14` on a separate audit DB completed at 1080×1920/30 fps, technical score 100, no black/frozen intervals, and measured visual/pacing scores 100. It reports two omitted low-confidence speech segments and `human_review_required=true`. | Inspect the failed and new render in the dashboard if UI-level sign-off is required. A full-video review still needs to verify semantics, captions and reaction timing; mechanical scores do not establish those. |
| G — Stream termination | The user-authorised live job was stopped through ClipForge. It flushed 11 segments, both analysis workers finished, two candidates rendered with NVENC, both passed QC with technical score 100, and the job reached `COMPLETED`. The replay excerpt separately rendered three candidates; a bounded-batch regression test passes. | Longer unattended runs remain to be evaluated. |
| H — YouTube upload | The user connected the test channel `Mood Monarch Creations` and approved one specific 29-second QC-passed live render for a private test upload. Publishing job `9401805e-54ad-49e8-881e-21a4730c6c7e` reached `COMPLETED` with video ID [`eq1eGHKkDK4`](https://www.youtube.com/watch?v=eq1eGHKkDK4). A direct authenticated YouTube Data API `videos.list` call returned `privacyStatus=private`, `uploadStatus=processed`, `processingStatus=succeeded`. A fresh remote status check on 2026-11-20 still returned `private` with no public schedule. The resumable worker recovered from an initial network read error; it did not create a second video. Subscriber notifications were disabled. | Creator review of the private video and captions remains useful before any wider distribution. |
| I — Recovery | The live capture worker was interrupted after five indexed segments with a sixth partial file. Heartbeat expiry moved the job to `RECOVERING`; restart reconciled segment 6, opened attempt 2 at sequence 7, and continued. All 11 indexed files probe as H.264/AAC; sequence numbers are consecutive and mapped source ranges do not overlap. A `capture_reconnection` event records the real-time interruption. | Repeat a longer soak test; the exact amount of live content missed during the interruption is unknown. |

The three event renders and revised collision preview are 1080×1920 at 30 fps.
The revised preview's technical QC score is 100; two low-confidence speech
segments were omitted from its captions. An initial combat render had a 0 dB
audio peak warning. The corrected limiter produced a second combat render with
a measured peak of −1.5 dB and a technical score of 100 with no warning. Hindi
transcript and caption wording contain errors and need creator review; technical
QC does not establish editorial accuracy. The candidate windows and contact
sheets were inspected, but the four full videos have not undergone human
playback review.

The two live-source renders are also 1080×1920 at 30 fps, passed technical QC
with score 100, and measured audio peaks of −1.9 dB. One low-confidence speech
segment was omitted from captions in each. Their contact sheets show the
creator facecam and game action, but do not establish editorial relevance or
caption accuracy. The channel connection and publishing history are stored in
the ignored `storage/test_runs/youtube_live.db`; OAuth material remains outside
version control. The uploaded version used a calibrated facecam and protected
minimap region. Its automatic captions need creator review.

After the framing, gaming-vision, Gemini and quality-report changes, the full default
local regression passed **84 tests**, with five opt-in tests skipped: three require separately labelled
rights-cleared speech/face fixtures, and two require loopback networking. Both
loopback integration tests passed in a separate enabled run. The frontend
production build passed, and the live-test API restarted on migration
`a93b18f4c207` with the connected test channel intact. The MediaPipe native
library can emit a transient invalid-handle error on this
Python 3.14 machine; ClipForge retries that specific initialisation failure
three times.
The frontend production build passed again. A separate headless Chrome run used
the replay audit database and the local dashboard, displayed system metrics,
saved protected-HUD calibration and a portrait crop EDL version, and verified
the saved values through the API. It did not modify the live test database or
YouTube upload. The first audit run exposed an outdated database copy:
`packaging_jobs` was missing and its metrics request failed. Running the latest
Alembic migration restored metrics. The API health endpoint now returns 503
with a migration instruction if the database revision is behind the code.
The FFmpeg portrait crop was verified on synthetic moving footage. Re-analysis
of the authorised 140-second replay found 60 high-motion intervals and no
spatially compact targets at the production sampling rate; the full-frame fit
remains appropriate for that source. The Ollama gaming model is not installed.
The optional Gemini 3.6 Flash path sent three resized JPEG frames for each of
two replay moments and returned the observations recorded in Test C. All 16
user-supplied keys authenticated to Google's model-list endpoint; one key
completed a structured three-frame inference. The other 15 were not separately
inference-tested. A mock test verifies sequential key failover; a quota response
pauses requests because Google applies quota per project. The analysis and
packaging launch scripts load an ignored local configuration containing only
the key-file path. New visual and editorial scores cover measured checks only
and always require full-clip human review.

The Gemini metadata path also completed one private, local draft from three
frames of a QC-passed replay render. It returned three title options, a
description and tags without uploading or changing YouTube metadata. The
draft described the visible driving and facecam but its first title repeated
a word; the deterministic title cleanup now removes adjacent repeated words.
Only three frames were inspected, so the draft missed the full collision story
and still needs editorial review before use. The backend tests and frontend
production build passed after the provider integration; the default SQLite
database was migrated to the current Alembic head. The 14 focused gaming and
packaging tests passed after title cleanup. During that acceptance check, both
Gemini-configured analysis and packaging workers were running against the
connected live-test database; neither had pending work at startup. The API
health endpoint reported ready.
See [performance](PERFORMANCE.md) for the candidate-selection profile and its
limits. Do not describe this build as production-ready until the external
acceptance demonstrations and labelled-content quality evaluation are done.

## Story selection and replay recovery update — 2026-11-28

The current CarryMinati replay job `b5183270-f4b7-4dfe-9ec0-e358e165b377`
is still `DRAINING`. Its known source length is 35,159 seconds, while the
indexed capture ends at 5,630.9 seconds and only 4,080.6 seconds are fully
analysed. Earlier automatic selections were therefore drawn from a small early
portion of the replay. The new selection gate refuses automatic highlights from
this incomplete known-length recording.

Candidate generation now offers short windows around specific model-labelled
events and scouts consecutive confident speech segments even when the scene is
visually still. A generic motion window cannot suppress a specific event or
dialogue proposal merely because it overlaps. On a read-only scan of the
analysed replay portion, the dialogue scout found 124 possible windows across
five 15-minute sections. A temporary database copy accepted 31 dialogue
candidates and 49 new candidates total after deduplication; this did not alter
the live-test database.

After analysis of a complete source, Gemini can review up to 60 candidates
distributed across the captured timeline with six ordered source frames, the
original audio and unverified transcript context. Automatic rendering now
requires a positive whole-moment verdict with a clear setup and payoff; menus,
idle play, unsupported dialogue and repeated nearby picks remain for manual
review. A transient model failure retries with a cooldown, then leaves the
job reviewable without automatic renders if the service remains unavailable.
These gates have mocked and synthetic-media tests; they have not yet produced
an externally validated set of engaging Shorts from the full replay.

A known-length replay that exits FFmpeg early now returns to capture recovery
instead of draining. An incomplete replay already in `DRAINING` can be resumed
from the dashboard. The existing replay was not resumed or republished during
this development pass. The backend suite passed **102 tests**, with five
opt-in tests skipped; the frontend production build passed. Full replay
capture, analysis, editorial review and human playback evaluation remain the
next acceptance steps.
