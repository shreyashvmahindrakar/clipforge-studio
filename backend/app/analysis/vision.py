"""Measured scene and motion evidence, without inferred game semantics."""
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import cv2
import numpy as np
from scenedetect import ContentDetector, detect


@dataclass(frozen=True)
class Observation:
    start: float
    end: float
    category: str
    evidence: dict


class VisionProvider(Protocol):
    def observe(self, path: Path) -> list[Observation]: ...


def perceptual_hash(gray: np.ndarray) -> str | None:
    """A compact DCT hash for textured frames; flat frames are not distinctive."""
    if float(gray.std()) < 12:
        return None
    resized = cv2.resize(gray, (32, 32)).astype(np.float32)
    low = cv2.dct(resized)[:8, :8]
    threshold = float(np.median(low.flat[1:]))
    bits = (low > threshold).flatten()
    bits[0] = False
    value = sum(int(bit) << index for index, bit in enumerate(bits))
    return f"{value:016x}"


def localized_motion_region(current: np.ndarray, previous: np.ndarray) -> dict[str, float] | None:
    """Locate a compact changed area; camera pans and screen-wide effects stay unknown."""
    difference = cv2.absdiff(current, previous)
    changed = difference >= 35
    fraction = float(changed.mean())
    if fraction < 0.008 or fraction > 0.28:
        return None
    ys, xs = np.nonzero(changed)
    if len(xs) < 100:
        return None
    x1, x2 = np.percentile(xs, [5, 95])
    y1, y2 = np.percentile(ys, [5, 95])
    width = (x2 - x1) / current.shape[1]
    height = (y2 - y1) / current.shape[0]
    if width > 0.23 or height > 0.72:
        return None
    pad_x, pad_y = 0.025, 0.035
    left = max(0.0, float(x1 / current.shape[1]) - pad_x)
    top = max(0.0, float(y1 / current.shape[0]) - pad_y)
    right = min(1.0, float(x2 / current.shape[1]) + pad_x)
    bottom = min(1.0, float(y2 / current.shape[0]) + pad_y)
    return {"x": round(left, 4), "y": round(top, 4),
            "width": round(right - left, 4), "height": round(bottom - top, 4)}


class OpenCvEvidenceProvider:
    def __init__(self, sample_interval: float = 1.0, motion_threshold: float = 0.09):
        self.sample_interval = sample_interval
        self.motion_threshold = motion_threshold

    def observe(self, path: Path) -> list[Observation]:
        capture = cv2.VideoCapture(str(path))
        if not capture.isOpened():
            raise ValueError(f"Cannot decode video: {path.name}")
        observations: list[Observation] = []
        try:
            fps = capture.get(cv2.CAP_PROP_FPS)
            if fps <= 0:
                raise ValueError("Video frame rate is unavailable")
            step = max(1, round(fps * self.sample_interval))
            previous: np.ndarray | None = None
            frame_index = 0
            while True:
                okay, frame = capture.read()
                if not okay:
                    break
                if frame_index % step:
                    frame_index += 1
                    continue
                resized = cv2.resize(frame, (160, 90))
                gray = cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY)
                if previous is not None:
                    motion = float(cv2.absdiff(gray, previous).mean() / 255.0)
                    at = frame_index / fps
                    region = localized_motion_region(gray, previous)
                    if motion >= self.motion_threshold:
                        evidence = {"method": "frame_difference", "score": round(motion, 4),
                                    "frame_hash": perceptual_hash(gray), "timestamp_seconds": round(at, 3)}
                        if region is not None:
                            evidence["important_region"] = region
                        observations.append(Observation(max(0.0, at - self.sample_interval), at,
                                                        "high_motion", evidence))
                    elif region is not None and motion >= 0.015:
                        observations.append(Observation(max(0.0, at - self.sample_interval), at,
                                                        "motion_focus", {"method": "localized_frame_difference",
                                                                         "score": round(motion, 4),
                                                                         "timestamp_seconds": round(at, 3),
                                                                         "important_region": region}))
                previous = gray
                frame_index += 1
        finally:
            capture.release()
        # Scene detector operates on decoded frames and returns actual cut times.
        scenes = detect(str(path), ContentDetector(threshold=27.0), show_progress=False)
        for _, end in scenes[:-1]:
            at = end.seconds
            observations.append(Observation(at, at, "scene_change", {"method": "content_detector", "threshold": 27.0}))
        return sorted(observations, key=lambda item: item.start)
