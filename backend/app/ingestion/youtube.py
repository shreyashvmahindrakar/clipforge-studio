"""Public YouTube playback adapter for sources the user is authorised to capture.

Only canonical video URLs and public, unencrypted H.264/AAC playback are accepted.
Temporary playback URLs stay in worker memory and are refreshed on a new attempt.
"""
from dataclasses import dataclass
import json
import re
import subprocess
from urllib.parse import parse_qs, urlsplit

from app.ingestion.media_tools import executables
from app.ingestion.sources import SourceError, SourceProbe, StreamSourceAdapter


VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


def canonical_youtube_url(source: str) -> str:
    try:
        parsed = urlsplit(source)
        valid_port = parsed.port in {None, 443}
    except ValueError as exc:
        raise SourceError("Malformed YouTube URL") from exc
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.fragment or not valid_port:
        raise SourceError("Use a public HTTPS YouTube video URL without credentials or fragments")
    host = (parsed.hostname or "").lower()
    if host in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
        if parsed.path == "/watch":
            ids = parse_qs(parsed.query).get("v", [])
            video_id = ids[0] if len(ids) == 1 else ""
        elif parsed.path.startswith("/live/"):
            video_id = parsed.path.removeprefix("/live/")
        else:
            video_id = ""
    elif host == "youtu.be":
        video_id = parsed.path.removeprefix("/")
    else:
        raise SourceError("Only YouTube video and live-page URLs are supported")
    if not VIDEO_ID.fullmatch(video_id):
        raise SourceError("YouTube URL must contain one valid video ID")
    return f"https://www.youtube.com/watch?v={video_id}"


def _playback_url(format_info: dict) -> str:
    url = format_info.get("url") or ""
    try:
        parsed = urlsplit(url)
        valid_port = parsed.port in {None, 443}
    except ValueError as exc:
        raise SourceError("YouTube returned a malformed playback URL") from exc
    host = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.fragment
            or not valid_port
            or not (host == "googlevideo.com" or host.endswith(".googlevideo.com"))):
        raise SourceError("YouTube returned an unsupported playback origin")
    return url


def _probe_hls_audio_codec(url: str) -> bool:
    """YouTube live HLS audio renditions can omit acodec in extractor metadata."""
    _, ffprobe = executables()
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", "-rw_timeout", "10000000", "-show_entries",
             "stream=codec_type,codec_name", "-of", "json", url],
            capture_output=True, text=True, timeout=20,
        )
        if result.returncode != 0:
            return False
        streams = json.loads(result.stdout).get("streams", [])
        return any(item.get("codec_type") == "audio" and item.get("codec_name") == "aac"
                   for item in streams)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False


@dataclass(frozen=True)
class YouTubePlayback:
    probe: SourceProbe
    video_url: str
    audio_url: str | None


class YouTubeSourceAdapter(StreamSourceAdapter):
    def __init__(self):
        self.playback: YouTubePlayback | None = None
        self.canonical_source: str | None = None

    @staticmethod
    def _extract(canonical_source: str) -> dict:
        try:
            import yt_dlp
        except ImportError as exc:
            raise SourceError("YouTube support is missing; install the youtube dependency group") from exc
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True,
                                   "cachedir": False, "socket_timeout": 15, "retries": 2,
                                   "extractor_retries": 2,
                                   "js_runtimes": {"deno": {}, "node": {}}}) as extractor:
                result = extractor.extract_info(canonical_source, download=False)
        except yt_dlp.utils.DownloadError as exc:
            message = re.sub(r"https?://\S+", "[URL]", str(exc))[:300]
            if any(token in message.lower() for token in ("will begin", "not started", "not live yet")):
                raise SourceError("YouTube stream is not playable yet") from exc
            raise SourceError(f"YouTube source could not be probed: {message}") from exc
        if not isinstance(result, dict):
            raise SourceError("YouTube returned no playable video metadata")
        return result

    def probe(self, source: str) -> SourceProbe:
        canonical = canonical_youtube_url(source)
        info = self._extract(canonical)
        if info.get("id") != canonical.rsplit("=", 1)[1]:
            raise SourceError("YouTube returned metadata for a different video")
        if info.get("availability") not in {None, "public", "unlisted"} or info.get("has_drm"):
            raise SourceError("YouTube source is restricted or DRM-protected")
        live_status = info.get("live_status")
        if live_status in {"is_upcoming", "post_live"}:
            raise SourceError("YouTube stream is not playable yet")
        is_live = live_status == "is_live" or info.get("is_live") is True
        formats = [item for item in info.get("formats", []) if item.get("url")
                   and item.get("protocol") in {"https", "m3u8_native"}
                   and not item.get("has_drm")]
        video = [item for item in formats if str(item.get("vcodec", "")).startswith("avc1")
                 and (item.get("acodec") in {None, "none"}
                      or str(item.get("acodec")).startswith("mp4a"))
                 and 0 < (item.get("height") or 0) <= 1080
                 and (not is_live or item.get("protocol") == "m3u8_native")]
        if not video:
            raise SourceError("YouTube source has no supported H.264 video format")
        preferred_protocol = "m3u8_native" if is_live else "https"
        video.sort(key=lambda item: (item.get("protocol") == preferred_protocol,
                                     is_live and item.get("acodec") not in {None, "none"},
                                     item.get("height") or 0, item.get("fps") or 0), reverse=True)
        selected_video = video[0]
        has_combined_audio = selected_video.get("acodec") not in {None, "none"}
        selected_audio = None
        if not has_combined_audio:
            audio = [item for item in formats if item.get("vcodec") == "none"
                     and (str(item.get("acodec", "")).startswith("mp4a")
                          or (is_live and item.get("protocol") == "m3u8_native"
                              and item.get("acodec") is None))
                     and not str(item.get("format_id", "")).endswith("-drc")]
            audio.sort(key=lambda item: (item.get("protocol") == selected_video.get("protocol"),
                                         item.get("protocol") == preferred_protocol,
                                         item.get("abr") or item.get("tbr") or 0), reverse=True)
            selected_audio = next((item for item in audio
                                   if str(item.get("acodec", "")).startswith("mp4a")
                                   or _probe_hls_audio_codec(_playback_url(item))), None)
            if selected_audio is None:
                raise SourceError("YouTube source has no supported AAC audio format")
            if is_live and selected_audio.get("protocol") != selected_video.get("protocol"):
                raise SourceError("YouTube live source lacks aligned HLS audio")
        duration = info.get("duration")
        known_duration = float(duration) if duration and not is_live else None
        probe = SourceProbe(platform="youtube_live" if is_live else "youtube_vod",
                            is_live=is_live, supports_start_from_beginning=not is_live,
                            supports_dvr=False, duration_known=known_duration is not None,
                            duration_seconds=known_duration, requires_authentication=False,
                            video_codec="h264", audio_codec="aac")
        self.playback = YouTubePlayback(probe, _playback_url(selected_video),
                                        _playback_url(selected_audio) if selected_audio else None)
        self.canonical_source = canonical
        return probe

    def capture_input(self, source: str, start_seconds: float = 0.0) -> list[str]:
        canonical = canonical_youtube_url(source)
        if self.playback is None or self.canonical_source != canonical:
            self.probe(canonical)
        assert self.playback is not None
        args: list[str] = []
        for url in (self.playback.video_url, self.playback.audio_url):
            if url is None:
                continue
            if start_seconds and not self.playback.probe.is_live:
                args.extend(["-ss", f"{start_seconds:.3f}"])
            args.extend(["-i", url])
        return args

    @property
    def audio_map(self) -> str:
        if self.playback is None:
            raise SourceError("Probe YouTube before building capture maps")
        return "1:a:0" if self.playback.audio_url else "0:a:0"
