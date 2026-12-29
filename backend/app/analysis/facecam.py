"""Conservative source-layout detection and local face tracking."""
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import cv2

from app.analysis.vision import Observation
from app.analysis.transcription import Speech
from app.core.geometry import Region


@dataclass(frozen=True)
class LayoutDetection:
    region: Region | None
    confidence: float
    sampled_frames: int
    matched_frames: int


def save_layout_sample(path: Path, destination: Path) -> None:
    if destination.exists():
        return
    capture = cv2.VideoCapture(str(path))
    if not capture.isOpened():
        raise ValueError(f"Cannot decode layout sample: {path.name}")
    try:
        capture.set(cv2.CAP_PROP_POS_MSEC, 1000)
        okay, frame = capture.read()
        if not okay:
            capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
            okay, frame = capture.read()
        if not okay:
            raise ValueError(f"No frame available for layout sample: {path.name}")
        encoded, image = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not encoded:
            raise ValueError("Could not encode layout sample")
        destination.parent.mkdir(parents=True, exist_ok=True)
        pending = destination.with_suffix(".part.jpg")
        pending.write_bytes(image.tobytes())
        pending.replace(destination)
    finally:
        capture.release()


def correlate_visible_speech(face_observations: list[Observation], speech: list[Speech]) -> list[Observation]:
    """Flag sustained mouth activity aligned with speech, without identifying a person."""
    likely: list[Observation] = []
    for utterance in speech:
        frames = [item for item in face_observations
                  if min(item.end, utterance.end) > max(item.start, utterance.start)]
        jaws = [float(item.evidence.get("jaw_open", 0.0)) for item in frames]
        if len(frames) < 3 or max(jaws) < 0.15 or max(jaws) - min(jaws) < 0.08:
            continue
        likely.append(Observation(max(utterance.start, frames[0].start),
                                  min(utterance.end, frames[-1].end), "creator_speaking_likely",
                                  {"method": "mouth_motion_plus_speech", "sampled_frames": len(frames),
                                   "jaw_open_range": round(max(jaws) - min(jaws), 3)}))
    return likely


def _clamp_region(cx: float, cy: float, width: float, height: float) -> Region:
    width, height = min(1.0, width), min(1.0, height)
    x = max(0.0, min(1.0 - width, cx - width / 2))
    y = max(0.0, min(1.0 - height, cy - height / 2))
    return Region(x=round(x, 5), y=round(y, 5), width=round(width, 5), height=round(height, 5))


class MediaPipeFaceProvider:
    def __init__(self, model_path: Path):
        if not model_path.is_file():
            raise FileNotFoundError(f"Face Landmarker model missing: {model_path}")
        self.model_path = model_path

    @staticmethod
    def _sampled_frames(path: Path, interval: float, max_frames: int) -> Iterator[tuple[float, object]]:
        capture = cv2.VideoCapture(str(path))
        if not capture.isOpened():
            raise ValueError(f"Cannot decode video for face tracking: {path.name}")
        try:
            fps = capture.get(cv2.CAP_PROP_FPS)
            if fps <= 0:
                raise ValueError("Video frame rate unavailable")
            step = max(1, round(fps * interval))
            index = 0
            sampled = 0
            while sampled < max_frames:
                okay, frame = capture.read()
                if not okay:
                    break
                if index % step == 0:
                    yield index / fps, frame
                    sampled += 1
                index += 1
        finally:
            capture.release()

    def _landmarker(self, num_faces: int = 1, image_mode: bool = False):
        import mediapipe as mp
        import time

        options = mp.tasks.vision.FaceLandmarkerOptions(
            base_options=mp.tasks.BaseOptions(model_asset_path=str(self.model_path)),
            running_mode=mp.tasks.vision.RunningMode.IMAGE if image_mode else mp.tasks.vision.RunningMode.VIDEO,
            num_faces=num_faces,
            output_face_blendshapes=True,
            min_face_detection_confidence=0.55,
            min_face_presence_confidence=0.55,
            min_tracking_confidence=0.55,
        )
        for attempt in range(3):
            try:
                return mp.tasks.vision.FaceLandmarker.create_from_options(options)
            except OSError as exc:
                if getattr(exc, "winerror", None) != -1073741816 or attempt == 2:
                    raise
                # A recently released native graph can briefly leave an invalid
                # handle on Windows. Retry before failing the segment analysis.
                time.sleep(0.1 * (attempt + 1))
        raise RuntimeError("Face Landmarker could not be initialised")

    @staticmethod
    def _image(frame):
        import mediapipe as mp
        return mp.Image(image_format=mp.ImageFormat.SRGB,
                        data=cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))

    @staticmethod
    def _bounds(landmarks) -> tuple[float, float, float, float]:
        xs = [point.x for point in landmarks]
        ys = [point.y for point in landmarks]
        left, top = max(0.0, min(xs)), max(0.0, min(ys))
        right, bottom = min(1.0, max(xs)), min(1.0, max(ys))
        return left, top, right - left, bottom - top

    @staticmethod
    def _layout_from_samples(samples: list[tuple[float, float, float, float, int]],
                             sampled: int, small_face: bool = False) -> LayoutDetection:
        if sampled < 3 or not samples:
            return LayoutDetection(None, 0.0, sampled, 0)
        clusters: list[list[tuple[float, float, float, float, int]]] = []
        for sample in samples:
            matched = next((cluster for cluster in clusters
                            if abs(sample[0] - sum(item[0] for item in cluster) / len(cluster)) < 0.07
                            and abs(sample[1] - sum(item[1] for item in cluster) / len(cluster)) < 0.07), None)
            if matched is None:
                clusters.append([sample])
            else:
                matched.append(sample)
        best = max(clusters, key=lambda group: len({item[4] for item in group}))
        matched_frames = len({item[4] for item in best})
        # Repeated sightings at one fixed position are stronger evidence of an
        # embedded camera than the fraction of frames where a turned face was detected.
        confidence = min(1.0, matched_frames / min(6, sampled))
        if matched_frames < 3 or confidence < 0.6:
            return LayoutDetection(None, round(confidence, 3), sampled, matched_frames)
        cx = sum(item[0] for item in best) / len(best)
        cy = sum(item[1] for item in best) / len(best)
        width = max(0.22 if small_face else 0.16,
                    min(0.45, (4.0 if small_face else 2.3) * sum(item[2] for item in best) / len(best)))
        height = max(0.24 if small_face else 0.16,
                     min(0.45, (3.5 if small_face else 2.3) * sum(item[3] for item in best) / len(best)))
        return LayoutDetection(_clamp_region(cx, cy, width, height), round(confidence, 3),
                               sampled, matched_frames)

    def detect_layout(self, path: Path) -> LayoutDetection:
        """Find a stable peripheral face, including small faces in embedded camera windows."""
        frames = list(self._sampled_frames(path, interval=1.0, max_frames=30))
        samples: list[tuple[float, float, float, float, int]] = []
        with self._landmarker(num_faces=3) as landmarker:
            for index, (at, frame) in enumerate(frames):
                result = landmarker.detect_for_video(self._image(frame), round(at * 1000))
                for landmarks in result.face_landmarks:
                    x, y, width, height = self._bounds(landmarks)
                    cx, cy = x + width / 2, y + height / 2
                    peripheral = cx < 0.35 or cx > 0.65 or cy < 0.25 or cy > 0.75
                    if peripheral and 0.025 <= width <= 0.35 and 0.025 <= height <= 0.35:
                        samples.append((cx, cy, width, height, index))
        detection = self._layout_from_samples(samples, len(frames))
        if detection.region is not None or len(frames) < 3:
            return detection
        # A 40-pixel creator face is often too small for a full 720p frame.
        # Scan overlapping edge tiles at their native resolution, then map
        # landmarks back to the source frame and require repeat sightings.
        tiles = [
            (0.0, 0.0, 0.32, 0.45), (0.0, 0.25, 0.32, 0.75), (0.0, 0.55, 0.32, 1.0),
            (0.68, 0.0, 1.0, 0.45), (0.68, 0.25, 1.0, 0.75), (0.68, 0.55, 1.0, 1.0),
            (0.34, 0.0, 0.66, 0.45), (0.34, 0.55, 0.66, 1.0),
        ]
        samples = []
        with self._landmarker(num_faces=3, image_mode=True) as landmarker:
            for index, (_, frame) in enumerate(frames):
                frame_height, frame_width = frame.shape[:2]
                for left, top, right, bottom in tiles:
                    crop = frame[round(top * frame_height):round(bottom * frame_height),
                                 round(left * frame_width):round(right * frame_width)]
                    result = landmarker.detect(self._image(crop))
                    for landmarks in result.face_landmarks:
                        x, y, raw_width, raw_height = self._bounds(landmarks)
                        width = raw_width * (right - left)
                        height = raw_height * (bottom - top)
                        cx = left + (x + raw_width / 2) * (right - left)
                        cy = top + (y + raw_height / 2) * (bottom - top)
                        peripheral = cx < 0.35 or cx > 0.65 or cy < 0.25 or cy > 0.75
                        if peripheral and 0.02 <= width <= 0.35 and 0.02 <= height <= 0.35:
                            samples.append((cx, cy, width, height, index))
        return self._layout_from_samples(samples, len(frames), small_face=True)

    def track(self, path: Path, region: Region) -> list[Observation]:
        observations: list[Observation] = []
        with self._landmarker() as landmarker:
            for at, frame in self._sampled_frames(path, interval=0.5, max_frames=600):
                height, width = frame.shape[:2]
                x1, y1 = round(region.x * width), round(region.y * height)
                x2, y2 = round((region.x + region.width) * width), round((region.y + region.height) * height)
                crop = frame[y1:y2, x1:x2]
                if crop.size == 0:
                    continue
                result = landmarker.detect_for_video(self._image(crop), round(at * 1000))
                if not result.face_landmarks:
                    continue
                x, y, face_width, face_height = self._bounds(result.face_landmarks[0])
                jaw = 0.0
                if result.face_blendshapes:
                    jaw = next((item.score for item in result.face_blendshapes[0]
                                if item.category_name == "jawOpen"), 0.0)
                bounds = {
                    "x": round(region.x + x * region.width, 4),
                    "y": round(region.y + y * region.height, 4),
                    "width": round(face_width * region.width, 4),
                    "height": round(face_height * region.height, 4),
                }
                observations.append(Observation(at, at + 0.5, "face_visible",
                                                {"method": "mediapipe_face_landmarker", "region": bounds,
                                                 "jaw_open": round(float(jaw), 3)}))
        return observations
