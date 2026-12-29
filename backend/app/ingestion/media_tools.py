"""Safe FFmpeg/FFprobe invocation and metadata extraction."""
import json
import shutil
import subprocess
from pathlib import Path

from app.config import get_settings


class MediaToolError(RuntimeError):
    pass


def executables() -> tuple[str, str]:
    settings = get_settings()
    if settings.ffmpeg_path and settings.ffprobe_path:
        return settings.ffmpeg_path, settings.ffprobe_path
    system_ffmpeg, system_ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if system_ffmpeg and system_ffprobe:
        return system_ffmpeg, system_ffprobe
    try:
        from portable_ffmpeg import get_ffmpeg
        ffmpeg, ffprobe = get_ffmpeg()
        return str(ffmpeg), str(ffprobe)
    except (ImportError, OSError, RuntimeError) as exc:
        raise MediaToolError("FFmpeg and FFprobe are required; run Windows setup or configure their paths") from exc


def probe_media(path: Path, timeout: int = 20) -> dict:
    _, ffprobe = executables()
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MediaToolError(f"Could not probe {path.name}: {exc}") from exc
    if result.returncode != 0:
        raise MediaToolError(f"Could not probe {path.name}: {result.stderr.strip()[-500:]}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise MediaToolError(f"Invalid FFprobe output for {path.name}") from exc


def media_timing(path: Path) -> tuple[float | None, float]:
    data = probe_media(path)
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    if video is None:
        raise MediaToolError(f"No video stream in {path.name}")
    duration = data.get("format", {}).get("duration") or video.get("duration")
    if duration is None or float(duration) <= 0:
        raise MediaToolError(f"No valid duration in {path.name}")
    start = video.get("start_time") or data.get("format", {}).get("start_time")
    return (float(start) if start is not None else None, float(duration))
