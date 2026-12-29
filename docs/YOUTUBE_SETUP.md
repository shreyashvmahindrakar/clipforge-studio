# YouTube connection and publishing

1. In Google Cloud, enable the YouTube Data API v3, configure an OAuth consent
   screen, create a **Desktop app** OAuth client, and download its JSON file.
2. Keep the JSON outside the repository. In the PowerShell terminals used to
   start both the API and publish worker, set
   `$env:CLIPFORGE_YOUTUBE_CLIENT_SECRETS_FILE='C:\path\to\client_secret.json'`.
3. Start the API, render worker, publish worker and frontend. Click **Connect
   channel** and open the Google consent link in the dashboard. Complete consent, then
   click **Refresh** in the dashboard to see the connected channel.
4. The channel starts in `PRIVATE_ONLY` mode with a limit of three upload jobs
   per UTC day. Preview a completed, QC-passed render, enter its title and
   metadata, confirm approval, and queue a private upload. Follow the state in
   Recent uploads or through MCP.

The Google OAuth scopes are `youtube.upload`, `youtube.readonly`,
`youtube.force-ssl` (metadata and scheduling), and `yt-analytics.readonly`
(channel performance). Existing connections must be reconnected to grant new
scopes. Enable the **YouTube Analytics API** in the same Google Cloud project
for the Insights panel; until then it reports unavailable without blocking
uploads. ClipForge
uses the desktop loopback redirect `http://127.0.0.1:8765/api/youtube/oauth/callback`
with PKCE and a one-time state. The refresh token and pending OAuth verifier
are encrypted with Windows user-scoped DPAPI under `storage/credentials`.
Run the API and publish worker under the same Windows account. Do not put the
client JSON, tokens or generated `storage` files in version control.

The Codex MCP tool `clipforge_set_youtube_policy` can set `REVIEW_REQUIRED`,
`AUTO_UNLISTED` or `AUTO_PUBLIC`. Setting `AUTO_PUBLIC` requires
`acknowledge_auto_public=true`. Only QC-passed renders are queued by automatic
policies. A manually queued upload always needs explicit approval. The daily
limit and duplicate guard apply to either path. `notify_subscribers` remains
false unless it is enabled in channel policy. Manual uploads must also request
notifications in the API; automatic policies use the channel setting.

The worker uses Google's resumable upload protocol, saves the session URL in
DPAPI-protected form, resumes from the server-confirmed byte offset after a
crash, and records the returned video ID. It checks processing status after
upload. If completion cannot be determined safely, the job enters
`NEEDS_REVIEW`; inspect the connected channel before retrying so the same video
is not uploaded twice. The dashboard and MCP expose a manual retry that requires
confirmation that no duplicate is present. A failed job with a known remote
video ID cannot be uploaded again.

## Title and description drafts

Start `scripts/start_packaging.ps1` alongside the other workers. Set
`CLIPFORGE_VISION_PROVIDER=gemini`, `CLIPFORGE_GEMINI_MODEL=gemini-3.6-flash`
and `CLIPFORGE_GEMINI_API_KEY_FILE` to a private text file outside the repository
for Gemini drafts. The file can contain up to 16 keys. The analysis worker uses
the same provider setting. Put the three settings in the ignored
`scripts/vision_provider.local.ps1` to apply them to both launch scripts.
Google applies rate limits per project, so a quota response pauses the worker
even if the file has more keys. Local Ollama remains an option: install it,
pull `qwen2.5vl:3b`, and set `CLIPFORGE_PACKAGING_MODEL` if using another
installed image-capable model.
The worker samples three frames of a QC-passed render and gives the model
reliable or creator-corrected transcript, measured events, optional creator
notes, and recent public channel examples when Analytics access works. The
result is a reviewable draft, never an automatic metadata change or upload.
If the selected provider is unavailable, the worker returns a clearly labelled generic draft.
The model can misinterpret frames, and no title or description guarantees reach.

The Insights panel reads public-video performance for the last 90 days. It
filters private videos and does not infer that a title caused those views.
YouTube's Analytics API provides daily time dimensions but not the hourly
"When your viewers are on YouTube" heatmap. Enter a few strong weekday/hour
windows from YouTube Studio → Analytics → Audience in the dashboard. ClipForge
suggests the next strong window with a one-hour lead time and shows its basis.
Without those windows it makes no best-hour claim.

To schedule an uploaded private video to become public, set policy to
`REVIEW_REQUIRED` or `AUTO_PUBLIC`, reconnect for `youtube.force-ssl`, review
the exact video and metadata, enter a future time and approve that schedule
separately. ClipForge checks that the remote video belongs to the connected
channel, is private and has no conflicting schedule; it preserves other status
fields in Google's update call. The user-approved private test video was not
scheduled for public release.

An OAuth consent screen in Google's Testing state can issue refresh tokens that
expire after seven days, so reconnect if the worker reports an expired grant.
The integration tests use mocked Google responses. On 2026-11-20, an authorised
private test upload reached ClipForge `COMPLETED`; the YouTube Data API reported
`privacyStatus=private`, `uploadStatus=processed`, and
`processingStatus=succeeded` for video `eq1eGHKkDK4`. Each installation still
needs its own OAuth client and channel connection. See Google's
[desktop OAuth instructions](https://developers.google.com/identity/protocols/oauth2/native-app)
and [YouTube resumable upload guide](https://developers.google.com/youtube/data/guides/using_resumable_upload_protocol).
