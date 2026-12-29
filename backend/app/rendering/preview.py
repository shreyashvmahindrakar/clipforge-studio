"""Compact visual contact sheet for human and MCP review."""
from pathlib import Path

import cv2
import numpy as np


def create_contact_sheet(video: Path, destination: Path) -> None:
    capture = cv2.VideoCapture(str(video))
    if not capture.isOpened():
        raise ValueError("Rendered video cannot be opened for contact sheet")
    try:
        fps = capture.get(cv2.CAP_PROP_FPS)
        duration = capture.get(cv2.CAP_PROP_FRAME_COUNT) / fps if fps > 0 else 0
        if duration <= 0:
            raise ValueError("Rendered video has no sampled duration")
        cards: list[np.ndarray] = []
        for ratio in (0.03, 0.22, 0.41, 0.60, 0.79, 0.97):
            at = max(0, min(duration - 0.05, duration * ratio))
            capture.set(cv2.CAP_PROP_POS_MSEC, at * 1000)
            okay, frame = capture.read()
            if not okay:
                raise ValueError(f"Cannot decode contact-sheet frame at {at:.2f}s")
            card = cv2.resize(frame, (240, 426), interpolation=cv2.INTER_AREA)
            cv2.rectangle(card, (0, 0), (90, 28), (0, 0, 0), -1)
            cv2.putText(card, f"{at:.1f}s", (8, 20), cv2.FONT_HERSHEY_SIMPLEX,
                        0.55, (255, 255, 255), 1, cv2.LINE_AA)
            cards.append(card)
        sheet = np.vstack([np.hstack(cards[:3]), np.hstack(cards[3:])])
        okay, encoded = cv2.imencode(".jpg", sheet, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not okay:
            raise ValueError("Could not encode contact sheet")
        pending = destination.with_suffix(".part.jpg")
        pending.write_bytes(encoded.tobytes())
        pending.replace(destination)
    finally:
        capture.release()
