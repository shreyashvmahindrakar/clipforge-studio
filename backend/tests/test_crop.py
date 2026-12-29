"""Real portrait render and safety checks for motion-guided gameplay crops."""
from pathlib import Path
import subprocess

import cv2
import numpy as np
import pytest
from pydantic import ValidationError

from app.analysis.vision import OpenCvEvidenceProvider, localized_motion_region
from app.core.geometry import Region
from app.database.models import StreamEvent
from app.director.crop_planner import plan_gameplay_focus
from app.editing.edl import EditPlan, GameplayFocus, LayoutCut, SourceRange
from app.editing.patch import SetGameplayFocus, TrimSource, apply_operations
from app.ingestion.media_tools import executables
from app.quality.technical import validate_render
from app.rendering.ffmpeg import _gameplay_crop, render_video


def _motion_event(at: float, x: float) -> StreamEvent:
    return StreamEvent(job_id="job", start_seconds=at - 0.5, end_seconds=at,
                       category="motion_focus", evidence={"timestamp_seconds": at,
                       "important_region": {"x": x, "y": 0.35, "width": 0.1, "height": 0.2}})


def test_local_motion_follows_subject_and_rejects_camera_pan() -> None:
    previous = np.zeros((90, 160), dtype=np.uint8)
    current = previous.copy()
    previous[35:55, 46:65] = 240
    current[35:55, 58:77] = 240
    region = localized_motion_region(current, previous)
    assert region is not None
    assert 0.25 < region["x"] < 0.5
    assert region["width"] < 0.25
    assert localized_motion_region(np.full_like(previous, 200), previous) is None


def test_video_analysis_emits_time_stamped_local_motion(tmp_path: Path) -> None:
    video = tmp_path / "moving-square.mp4"
    writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"), 10, (160, 90))
    assert writer.isOpened()
    for index in range(30):
        frame = np.full((90, 160, 3), 80, dtype=np.uint8)
        x = 40 + index
        frame[35:55, x:x + 20] = 245
        writer.write(frame)
    writer.release()
    observed = OpenCvEvidenceProvider(sample_interval=1).observe(video)
    focus = [item for item in observed if item.category == "motion_focus"]
    assert len(focus) >= 2
    assert all(item.evidence["important_region"] and "timestamp_seconds" in item.evidence
               for item in focus)


def test_crop_planner_uses_repeated_evidence_and_preserves_hud() -> None:
    events = [_motion_event(1, 0.42), _motion_event(2, 0.47), _motion_event(3, 0.5)]
    focus = plan_gameplay_focus(events, 0, 4, None, [])
    assert focus is not None and focus.start_x < focus.end_x
    assert plan_gameplay_focus(events, 0, 4, Region(x=0.4, y=0.3, width=0.2, height=0.3), []) is None
    assert plan_gameplay_focus(events, 0, 4, None,
                               [Region(x=0.01, y=0.8, width=0.15, height=0.15)]) is None
    assert plan_gameplay_focus([events[0]], 0, 4, None, []) is None
    assert plan_gameplay_focus([_motion_event(1, 0.25), _motion_event(2, 0.485)],
                               0, 4, None, []) is None
    overlay = [StreamEvent(job_id="job", start_seconds=at - 0.5, end_seconds=at,
                           category="motion_focus", evidence={"timestamp_seconds": at,
                           "important_region": {"x": 0.76, "y": 0.02,
                                                "width": 0.14, "height": 0.24}})
               for at in (1, 2)]
    assert plan_gameplay_focus(overlay, 0, 4, None, []) is None
    truncated = StreamEvent(job_id="job", start_seconds=1, end_seconds=2,
                            category="motion_focus", evidence={"sample_count": 25,
                            "samples": [events[0].evidence, events[1].evidence]})
    assert plan_gameplay_focus([truncated], 0, 4, None, []) is None


def test_crop_is_editable_and_validated() -> None:
    plan = EditPlan(candidate_id="candidate", source_range=SourceRange(start=0, end=4),
                    video_segments=[LayoutCut(start=0, end=4, mode="gameplay_full", reason="Gameplay")])
    focused = apply_operations(plan, [SetGameplayFocus(operation="set_gameplay_focus", at=1,
                                                       start_x=0.3, end_x=0.5)])
    assert focused.video_segments[0].gameplay_focus == GameplayFocus(start_x=0.3, end_x=0.5)
    trimmed = apply_operations(focused, [TrimSource(operation="trim_source", start=1, end=3)])
    assert 0.3 < trimmed.video_segments[0].gameplay_focus.start_x < 0.5
    with pytest.raises(ValidationError, match="gameplay-only"):
        LayoutCut(start=0, end=4, mode="facecam_reaction",
                  facecam_region=Region(x=0, y=0, width=0.2, height=0.2),
                  gameplay_focus=GameplayFocus(start_x=0.5, end_x=0.5), reason="Face")
    with pytest.raises(ValidationError):
        GameplayFocus(start_x=0.5, end_x=0.5, safe_margin=0.2)


def test_eased_crop_renders_a_valid_vertical_video(tmp_path: Path) -> None:
    ffmpeg, _ = executables()
    source = tmp_path / "source.mp4"
    result = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                             "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:d=2",
                             "-c:v", "libx264", str(source)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    cut = LayoutCut(start=0, end=2, mode="gameplay_full",
                    gameplay_focus=GameplayFocus(start_x=0.38, end_x=0.58), reason="Follow action")
    assert "cos(PI*t/2.000)" in _gameplay_crop(cut, 320, 180, 2)
    output = tmp_path / "portrait.mp4"
    plan = EditPlan(candidate_id="candidate", source_range=SourceRange(start=0, end=2),
                    video_segments=[cut])
    assert render_video(source, output, plan, False, False, preset="ultrafast", encoder_mode="cpu") == "libx264"
    assert validate_render(output, 2, 30, False, False, False).passed
    blocked = cut.model_copy(update={"protected_regions": [Region(x=0, y=0.8, width=0.2, height=0.2)]})
    assert _gameplay_crop(blocked, 320, 180, 2) is None
