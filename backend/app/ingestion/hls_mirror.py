"""Restricted HTTPS HLS media-playlist mirror.

Only same-origin MPEG-TS segments are supported. FFmpeg reads the validated local mirror.
"""
from dataclasses import dataclass
import math
from pathlib import Path
import threading
import time
from urllib.parse import urljoin, urlsplit

from app.ingestion.media_tools import probe_media
from app.ingestion.safe_http import RemoteSourceError, SafeHttpClient
from app.ingestion.sources import SourceProbe


@dataclass(frozen=True)
class HlsSegment:
    sequence: int
    duration: float
    url: str


@dataclass(frozen=True)
class HlsPlaylist:
    segments: tuple[HlsSegment, ...]
    target_duration: float
    ended: bool
    event: bool


def parse_media_playlist(text: str, url: str) -> HlsPlaylist:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or lines[0] != "#EXTM3U":
        raise RemoteSourceError("Invalid HLS playlist")
    if any(line.startswith(("#EXT-X-STREAM-INF", "#EXT-X-I-FRAME-STREAM-INF", "#EXT-X-KEY", "#EXT-X-MAP", "#EXT-X-BYTERANGE", "#EXT-X-DISCONTINUITY")) for line in lines):
        raise RemoteSourceError("Variant, encrypted, discontinuous, byte-range and fMP4 HLS are not supported")
    sequence = 0
    target_duration = 2.0
    duration: float | None = None
    segments: list[HlsSegment] = []
    for line in lines[1:]:
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            sequence = int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            target_duration = float(line.split(":", 1)[1])
        elif line.startswith("#EXTINF:"):
            duration = float(line.split(":", 1)[1].split(",", 1)[0])
        elif not line.startswith("#"):
            if duration is None or duration <= 0:
                raise RemoteSourceError("HLS segment is missing a valid EXTINF duration")
            segment_url = urljoin(url, line)
            if urlsplit(segment_url).path.lower().endswith(".ts") is False:
                raise RemoteSourceError("Only MPEG-TS HLS segments are supported")
            segments.append(HlsSegment(sequence + len(segments), duration, segment_url))
            duration = None
    if len(segments) > 500:
        raise RemoteSourceError("HLS playlist exceeds the 500-segment safety limit")
    if target_duration <= 0:
        raise RemoteSourceError("Invalid HLS target duration")
    return HlsPlaylist(tuple(segments), target_duration, "#EXT-X-ENDLIST" in lines,
                       "#EXT-X-PLAYLIST-TYPE:EVENT" in lines)


class RemoteHlsMirror:
    def __init__(self, source_url: str, directory: Path, client: SafeHttpClient | None = None):
        self.source_url = source_url
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.client = client or SafeHttpClient(source_url)
        self.playlist_path = self.directory / "mirror.m3u8"
        self.segments: dict[int, HlsSegment] = {}
        self.target_duration = 2.0
        self.event = False
        self.ended = False
        self.error: str | None = None
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    def sync_once(self) -> None:
        raw = self.client.get(self.source_url, 1024 * 1024)
        playlist = parse_media_playlist(raw.decode("utf-8-sig"), self.source_url)
        if not playlist.segments and not self.segments:
            raise RemoteSourceError("HLS stream has no segments yet")
        self.target_duration = playlist.target_duration
        self.event = playlist.event
        if self.segments and playlist.segments and playlist.segments[0].sequence > max(self.segments) + 1:
            raise RemoteSourceError("HLS source skipped segments; capture gap requires a new attempt")
        for segment in playlist.segments:
            if segment.sequence in self.segments:
                continue
            if self.segments and segment.sequence != max(self.segments) + 1:
                raise RemoteSourceError("HLS segment sequence is discontinuous")
            payload = self.client.get(segment.url, 128 * 1024 * 1024)
            target = self.directory / f"remote_{segment.sequence:09d}.ts"
            partial = target.with_suffix(".part.ts")
            if target.exists():
                raise RemoteSourceError("Refusing to overwrite mirrored HLS segment")
            partial.write_bytes(payload)
            partial.replace(target)
            self.segments[segment.sequence] = segment
        self.ended = playlist.ended
        self._write_playlist()

    def probe(self) -> SourceProbe:
        self.sync_once()
        first = self.segments[min(self.segments)]
        data = probe_media(self.directory / f"remote_{first.sequence:09d}.ts")
        streams = data.get("streams", [])
        video = next((item for item in streams if item.get("codec_type") == "video"), None)
        if video is None:
            raise RemoteSourceError("HLS source has no video stream")
        audio = next((item for item in streams if item.get("codec_type") == "audio"), None)
        return SourceProbe(
            platform="direct_hls", is_live=not self.ended,
            supports_start_from_beginning=self.ended or self.event, supports_dvr=self.event,
            duration_known=self.ended, duration_seconds=sum(item.duration for item in self.segments.values()) if self.ended else None,
            requires_authentication=False, video_codec=video.get("codec_name"),
            audio_codec=audio.get("codec_name") if audio else None,
        )

    def start(self) -> None:
        if self.ended:
            return
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=12)

    def _run(self) -> None:
        while not self.stop_event.wait(max(1.0, min(5.0, self.target_duration / 2))):
            try:
                self.sync_once()
                if self.ended:
                    return
            except (RemoteSourceError, OSError, UnicodeError, ValueError) as exc:
                self.error = str(exc)
                return

    def _write_playlist(self) -> None:
        first_sequence = min(self.segments)
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{math.ceil(self.target_duration)}",
                 f"#EXT-X-MEDIA-SEQUENCE:{first_sequence}", "#EXT-X-PLAYLIST-TYPE:EVENT"]
        for sequence in sorted(self.segments):
            segment = self.segments[sequence]
            lines.extend([f"#EXTINF:{segment.duration:.3f},", f"remote_{sequence:09d}.ts"])
        if self.ended:
            lines.append("#EXT-X-ENDLIST")
        content = "\n".join(lines) + "\n"
        temporary = self.playlist_path.with_suffix(".tmp")
        temporary.write_text(content, encoding="utf-8")
        for attempt in range(40):
            try:
                temporary.replace(self.playlist_path)
                break
            except PermissionError:
                # Windows may deny replacing a playlist while FFmpeg briefly has it open.
                try:
                    self.playlist_path.write_text(content, encoding="utf-8")
                    temporary.unlink(missing_ok=True)
                    break
                except PermissionError:
                    if attempt == 39:
                        raise
                    time.sleep(0.25)
