"""Measured framing and pacing checks; semantic quality still needs review."""
import math

from app.core.geometry import Region
from app.database.models import StreamEvent, TranscriptSegment
from app.editing.edl import EditPlan


def spoken_boundary_errors(plan: EditPlan, transcript: list[TranscriptSegment]) -> list[str]:
    start, end = plan.source_range.start, plan.source_range.end
    errors: list[str] = []
    if any(item.start_seconds < start - 0.05 < item.end_seconds for item in transcript):
        errors.append("Edit starts in the middle of a spoken segment")
    if any(item.start_seconds < end + 0.05 < item.end_seconds for item in transcript):
        errors.append("Edit ends in the middle of a spoken segment")
    return errors


def _overlap(start: float, end: float, left: float, right: float) -> float:
    return max(0.0, min(end, right) - max(start, left))


def _visible_in_crop(region: Region, cut_start: float, cut_end: float,
                     at: float, first: float, last: float, source_aspect: float,
                     safe_margin: float) -> bool:
    fraction = (9 / 16) / source_aspect
    phase = max(0.0, min(1.0, (at - cut_start) / (cut_end - cut_start)))
    centre = first + (last - first) * (0.5 - 0.5 * math.cos(math.pi * phase))
    left = max(0.0, min(1 - fraction, centre - fraction / 2))
    margin = fraction * safe_margin
    return region.x >= left + margin and region.x + region.width <= left + fraction - margin


def _protected_fits(focus_start: float, focus_end: float,
                    protected: list[Region], fraction: float,
                    safe_margin: float) -> bool:
    for centre in (focus_start, focus_end):
        left = max(0.0, min(1 - fraction, centre - fraction / 2))
        if any(item.x < left + fraction * safe_margin or
               item.x + item.width > left + fraction * (1 - safe_margin) for item in protected):
            return False
    return True


def review_editorial(plan: EditPlan, events: list[StreamEvent],
                     transcript: list[TranscriptSegment],
                     source_aspect: float = 16 / 9) -> dict:
    """Score only observable layout/pacing issues, never infer a joke or payoff."""
    warnings: list[str] = []
    visual_checks: list[dict] = []
    editorial_checks: list[dict] = []
    start, end = plan.source_range.start, plan.source_range.end
    action = [item for item in events if item.category == "high_motion"
              and _overlap(start, end, item.start_seconds, item.end_seconds) >= 0.5]
    visual_penalty = 0
    editorial_penalty = 0
    hidden = 0
    for event in action:
        overlap = sum(_overlap(event.start_seconds, event.end_seconds,
                               start + cut.start, start + cut.end)
                      for cut in plan.video_segments if cut.mode == "facecam_reaction")
        if overlap > 0.5 * _overlap(start, end, event.start_seconds, event.end_seconds):
            hidden += 1
    if hidden:
        warnings.append(f"{hidden} measured action interval(s) are mostly hidden by a creator close-up")
        visual_penalty += 25
    visual_checks.append({"check": "measured_action_layout", "status": "warning" if hidden else
                          "passed" if action else "unknown", "intervals": len(action), "hidden": hidden})

    cropped_out = 0
    spatial_samples = 0
    for cut in plan.video_segments:
        focus = cut.gameplay_focus
        if focus is None or source_aspect <= 9 / 16:
            continue
        fraction = (9 / 16) / source_aspect
        if not _protected_fits(focus.start_x, focus.end_x, cut.protected_regions, fraction,
                               focus.safe_margin):
            continue
        for event in events:
            if event.category not in {"high_motion", "motion_focus"}:
                continue
            evidence = event.evidence or {}
            for sample in evidence.get("samples", [evidence]):
                if not isinstance(sample, dict) or not sample.get("important_region"):
                    continue
                try:
                    at = float(sample["timestamp_seconds"])
                    region = Region.model_validate(sample["important_region"])
                except (KeyError, TypeError, ValueError):
                    continue
                if not start + cut.start <= at <= start + cut.end:
                    continue
                spatial_samples += 1
                if not _visible_in_crop(region, start + cut.start, start + cut.end, at,
                                        focus.start_x, focus.end_x, source_aspect, focus.safe_margin):
                    cropped_out += 1
    if cropped_out:
        warnings.append(f"{cropped_out} measured action region(s) may fall outside the portrait crop")
        visual_penalty += 20
    visual_checks.append({"check": "localized_action_in_crop", "status": "warning" if cropped_out else
                          "passed" if spatial_samples else "unknown",
                          "samples": spatial_samples, "outside": cropped_out})

    visible_faces = [item for item in events if item.category == "face_visible"]
    missing_face = 0
    if visible_faces:
        for cut in plan.video_segments:
            if cut.mode == "gameplay_full" or cut.end - cut.start < 2:
                continue
            if not any(_overlap(start + cut.start, start + cut.end,
                                item.start_seconds, item.end_seconds) > 0.25 for item in visible_faces):
                missing_face += 1
    if missing_face:
        warnings.append(f"Creator face was not detected during {missing_face} creator layout(s)")
        visual_penalty += 15
    visual_checks.append({"check": "creator_visible_in_creator_layout", "status": "warning" if missing_face else
                          "passed" if visible_faces else "unknown", "missing_layouts": missing_face})

    anchors = [item for item in events if item.category in {"high_motion", "audio_peak", "speech"}
               and _overlap(start, end, item.start_seconds, item.end_seconds) > 0]
    if anchors:
        first = min(max(start, item.start_seconds) for item in anchors)
        last = max(min(end, item.end_seconds) for item in anchors)
        slow_open = first - start > 8
        long_tail = end - last > 8
        if slow_open:
            warnings.append("Opening has over 8 seconds before the first measured speech, audio peak or motion event")
            editorial_penalty += 15
        if long_tail:
            warnings.append("Ending continues over 8 seconds after the last measured speech, audio peak or motion event")
            editorial_penalty += 15
        editorial_checks.append({"check": "measured_opening_pace", "status": "warning" if slow_open else "passed",
                                 "seconds_to_first_signal": round(first - start, 2)})
        editorial_checks.append({"check": "measured_ending_pace", "status": "warning" if long_tail else "passed",
                                 "seconds_after_last_signal": round(end - last, 2)})
    else:
        editorial_checks.append({"check": "measured_opening_and_ending_pace", "status": "unknown"})
    dialogue = spoken_boundary_errors(plan, transcript)
    editorial_penalty += 25 * len(dialogue)
    editorial_checks.append({"check": "spoken_boundaries", "status": "warning" if dialogue else "passed",
                             "findings": dialogue})
    return {"visual_score": max(0, 100 - visual_penalty) if action or visible_faces or spatial_samples else None,
            "editorial_score": max(0, 100 - editorial_penalty) if anchors or transcript else None,
            "score_scope": "measured framing and pacing checks only; content quality is unverified",
            "human_review_required": True, "visual_checks": visual_checks,
            "editorial_checks": editorial_checks, "warnings": warnings}
