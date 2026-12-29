"""Objective technical checks; editorial quality still requires review."""
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
import re
import subprocess

from app.ingestion.media_tools import MediaToolError, executables, probe_media


BLACK = re.compile(r"black_start:(?P<start>[0-9.]+) black_end:(?P<end>[0-9.]+)")
MAX_VOLUME = re.compile(r"max_volume:\s*(-?[0-9.]+) dB")
FREEZE_START = re.compile(r"freeze_start:\s*([0-9.]+)")
FREEZE_END = re.compile(r"freeze_end:\s*([0-9.]+)")


@dataclass(frozen=True)
class TechnicalQuality:
    passed: bool
    results: dict


def validate_render(path: Path, duration: float, fps: int, audio_expected: bool,
                    captions_expected: bool, captions_present: bool) -> TechnicalQuality:
    critical: list[str] = []
    warnings: list[str] = []
    if not path.is_file() or path.stat().st_size == 0:
        return TechnicalQuality(False, {"critical": ["Output file is missing or empty"], "warnings": []})
    metadata = probe_media(path)
    video = next((item for item in metadata.get("streams", []) if item.get("codec_type") == "video"), None)
    audio = next((item for item in metadata.get("streams", []) if item.get("codec_type") == "audio"), None)
    actual_duration = float(metadata.get("format", {}).get("duration", 0))
    actual_fps = float(Fraction(video.get("avg_frame_rate", "0/1"))) if video else 0.0
    if video is None:
        critical.append("Output has no video stream")
    elif (int(video.get("width", 0)), int(video.get("height", 0))) != (1080, 1920):
        critical.append("Output resolution is not 1080x1920")
    if abs(actual_fps - fps) > 0.1:
        critical.append("Output frame rate differs from edit plan")
    if abs(actual_duration - duration) > 0.35:
        critical.append("Output duration differs from edit plan")
    if audio_expected and audio is None:
        critical.append("Source audio was lost")
    if captions_expected and not captions_present:
        critical.append("Word-timed captions were not generated")
    ffmpeg, _ = executables()
    decode = subprocess.run([ffmpeg, "-hide_banner", "-i", str(path),
                             "-vf", "blackdetect=d=0.5:pix_th=0.08,freezedetect=n=-50dB:d=2",
                             "-an", "-f", "null", "-"],
                            capture_output=True, text=True, timeout=900)
    if decode.returncode != 0:
        critical.append(f"Output decode failed: {decode.stderr[-300:]}")
    black_intervals = [(float(match.group("start")), float(match.group("end")))
                       for match in BLACK.finditer(decode.stderr)]
    if any(end - start >= 0.5 for start, end in black_intervals):
        critical.append("Output contains a sustained black interval")
    starts = [float(item) for item in FREEZE_START.findall(decode.stderr)]
    ends = [float(item) for item in FREEZE_END.findall(decode.stderr)]
    frozen_intervals = [(start, ends[index] if index < len(ends) else actual_duration)
                        for index, start in enumerate(starts)]
    if any(end - start >= 2 for start, end in frozen_intervals):
        warnings.append("Output contains a possible frozen video interval")
    peak_db = None
    if audio is not None:
        volume = subprocess.run([ffmpeg, "-hide_banner", "-i", str(path), "-vn", "-af", "volumedetect",
                                 "-f", "null", "-"], capture_output=True, text=True, timeout=900)
        if volume.returncode != 0:
            critical.append("Output audio cannot be decoded")
        else:
            match = MAX_VOLUME.search(volume.stderr)
            if match:
                peak_db = float(match.group(1))
                if peak_db >= -0.1:
                    warnings.append("Output audio approaches digital clipping")
    if video and audio:
        video_start = float(video.get("start_time", 0) or 0)
        audio_start = float(audio.get("start_time", 0) or 0)
        if abs(video_start - audio_start) > 0.15:
            critical.append("Audio/video stream starts differ by more than 150 ms")
    results = {"critical": critical, "warnings": warnings,
               "technical_score": max(0, 100 - 25 * len(critical) - 5 * len(warnings)),
               "resolution": [video.get("width"), video.get("height")] if video else None,
               "frame_rate": round(actual_fps, 3), "duration_seconds": actual_duration,
               "audio_present": audio is not None, "audio_peak_db": peak_db,
               "black_intervals": black_intervals, "frozen_intervals": frozen_intervals,
               "captions_present": captions_present}
    return TechnicalQuality(not critical, results)
