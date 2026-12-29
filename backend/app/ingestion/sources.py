"""Local source adapter. Remote URLs are rejected until isolated fetching exists."""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

from app.ingestion.media_tools import MediaToolError, probe_media


SUPPORTED_FILES = {".mp4", ".mov", ".mkv", ".ts", ".m4v", ".webm", ".m3u8"}


class SourceError(ValueError):
    pass


@dataclass(frozen=True)
class SourceProbe:
    platform: str
    is_live: bool
    supports_start_from_beginning: bool
    supports_dvr: bool
    duration_known: bool
    duration_seconds: float | None
    requires_authentication: bool
    video_codec: str | None
    audio_codec: str | None

    def capabilities(self) -> dict:
        return self.__dict__.copy()


class StreamSourceAdapter(ABC):
    @abstractmethod
    def probe(self, source: str) -> SourceProbe: ...

    @abstractmethod
    def capture_input(self, source: str) -> list[str]: ...


def local_path(source: str) -> Path:
    parsed = urlsplit(source) if not Path(source).is_absolute() else None
    if parsed is None:
        path = Path(source)
        parsed_scheme = ""
    else:
        parsed_scheme = parsed.scheme.lower()
    if parsed_scheme and parsed_scheme != "file":
        raise SourceError("Network sources are not enabled in this capture slice")
    if parsed_scheme == "file":
        assert parsed is not None
        if parsed.netloc not in {"", "localhost"}:
            raise SourceError("Remote file hosts are not allowed")
        raw = unquote(parsed.path)
        if len(raw) >= 3 and raw[0] == "/" and raw[2] == ":":
            raw = raw[1:]
        path = Path(raw)
    elif parsed is not None:
        path = Path(source)
    if not path.is_absolute():
        raise SourceError("Use an absolute local media path")
    if path.suffix.lower() not in SUPPORTED_FILES:
        raise SourceError("Unsupported media extension")
    if not path.is_file():
        raise SourceError("Source file does not exist")
    return path.resolve(strict=True)


class LocalFileAdapter(StreamSourceAdapter):
    def probe(self, source: str) -> SourceProbe:
        path = local_path(source)
        is_playlist = path.suffix.lower() == ".m3u8"
        playlist = path.read_text(encoding="utf-8-sig", errors="replace") if is_playlist else ""
        if is_playlist:
            if not playlist.lstrip().startswith("#EXTM3U"):
                raise SourceError("Invalid HLS playlist")
            self._validate_playlist_paths(path, playlist)
            media_refs = [line.strip() for line in playlist.splitlines() if line.strip() and not line.startswith("#")]
            if not media_refs:
                raise SourceError("HLS playlist has no completed segments yet")
            if any(Path(ref).suffix.lower() != ".ts" for ref in media_refs):
                raise SourceError("This phase supports local MPEG-TS HLS segments only")
            probe_path = (path.parent / unquote(media_refs[0])).resolve()
        else:
            probe_path = path
        try:
            data = probe_media(probe_path)
        except MediaToolError as exc:
            raise SourceError(str(exc)) from exc
        streams = data.get("streams", [])
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        if video is None:
            raise SourceError("No video stream detected")
        audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
        raw_duration = data.get("format", {}).get("duration")
        duration = sum(float(value) for value in re.findall(r"#EXTINF:([0-9.]+)", playlist)) if is_playlist else (float(raw_duration) if raw_duration else None)
        is_live = is_playlist and "#EXT-X-ENDLIST" not in playlist
        event_playlist = "#EXT-X-PLAYLIST-TYPE:EVENT" in playlist
        return SourceProbe(
            platform="local_hls" if is_playlist else "local_file",
            is_live=is_live,
            supports_start_from_beginning=not is_live or event_playlist,
            supports_dvr=event_playlist,
            duration_known=duration is not None and not is_live,
            duration_seconds=duration if not is_live else None,
            requires_authentication=False,
            video_codec=video.get("codec_name"),
            audio_codec=audio.get("codec_name") if audio else None,
        )

    def capture_input(self, source: str) -> list[str]:
        path = local_path(source)
        if path.suffix.lower() == ".m3u8":
            playlist = path.read_text(encoding="utf-8-sig", errors="replace")
            self._validate_playlist_paths(path, playlist)
            start_args = ["-live_start_index", "0"] if "#EXT-X-PLAYLIST-TYPE:EVENT" in playlist else []
            return ["-protocol_whitelist", "file,crypto,data", "-analyzeduration", "1000000", "-probesize", "500000", *start_args, "-i", str(path)]
        return ["-i", str(path)]

    @staticmethod
    def _validate_playlist_paths(path: Path, playlist: str) -> None:
        root = path.parent.resolve()
        for line in playlist.splitlines():
            item = line.strip()
            if not item:
                continue
            refs = re.findall(r'URI="([^"]+)"', item) if item.startswith("#") else [item]
            for ref in refs:
                parsed = urlsplit(ref)
                if parsed.scheme or parsed.netloc:
                    raise SourceError("Local HLS playlists may reference local segments only")
                if parsed.path.lower().endswith(".m3u8"):
                    raise SourceError("Nested HLS playlists are not supported")
                segment = (root / unquote(parsed.path)).resolve()
                if not segment.is_relative_to(root):
                    raise SourceError("HLS segment path escapes playlist directory")


def adapter_for(source: str) -> StreamSourceAdapter:
    local_path(source)
    return LocalFileAdapter()
