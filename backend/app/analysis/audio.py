"""Local audio energy and silence measurements."""
from pathlib import Path
import subprocess

import numpy as np

from app.analysis.vision import Observation
from app.ingestion.media_tools import MediaToolError, executables


def audio_observations(path: Path) -> list[Observation]:
    ffmpeg, _ = executables()
    result = subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(path),
        "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-f", "f32le", "-",
    ], capture_output=True, timeout=60, check=False)
    if result.returncode != 0:
        raise MediaToolError(f"Audio decode failed: {result.stderr.decode(errors='replace')[-500:]}")
    samples = np.frombuffer(result.stdout, dtype="<f4")
    window = 8000  # 0.5 seconds at 16 kHz
    if len(samples) < window:
        return []
    rms = np.array([float(np.sqrt(np.mean(chunk * chunk))) for chunk in np.array_split(samples[: len(samples) // window * window], len(samples) // window)])
    baseline = float(np.median(rms))
    peak_threshold = max(0.08, baseline * 2.5)
    observations: list[Observation] = []
    for index, value in enumerate(rms):
        start = index * 0.5
        if value >= peak_threshold:
            observations.append(Observation(start, start + 0.5, "audio_peak",
                                            {"method": "rms", "rms": round(float(value), 4), "baseline": round(baseline, 4)}))
        elif value < 0.003:
            observations.append(Observation(start, start + 0.5, "silence",
                                            {"method": "rms", "rms": round(float(value), 4)}))
    return observations
