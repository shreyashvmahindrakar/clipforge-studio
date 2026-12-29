"""Conservative portrait framing from time-stamped, localized motion evidence."""
import math
from statistics import median

from app.core.geometry import Region
from app.database.models import StreamEvent
from app.editing.edl import GameplayFocus


def _overlap_fraction(region: Region, excluded: Region) -> float:
    width = max(0.0, min(region.x + region.width, excluded.x + excluded.width)
                - max(region.x, excluded.x))
    height = max(0.0, min(region.y + region.height, excluded.y + excluded.height)
                 - max(region.y, excluded.y))
    return width * height / (region.width * region.height)


def plan_gameplay_focus(events: list[StreamEvent], start: float, end: float,
                        facecam: Region | None, protected: list[Region],
                        source_aspect: float = 16 / 9,
                        safe_margin: float = 0.03) -> GameplayFocus | None:
    """Return a smooth crop only when repeated evidence fits a safe portrait window."""
    if not math.isfinite(source_aspect) or source_aspect <= 9 / 16 or end <= start:
        return None
    if not 0 <= safe_margin <= 0.15:
        raise ValueError("Crop safe margin must be between 0 and 0.15")
    portrait_fraction = (9 / 16) / source_aspect
    points: list[tuple[float, float, Region]] = []
    excluded = [*protected, *([facecam] if facecam is not None else [])]
    for event in events:
        if (event.category not in {"high_motion", "motion_focus"}
                or event.end_seconds < start or event.start_seconds > end):
            continue
        evidence = event.evidence or {}
        if evidence.get("sample_count", 0) > len(evidence.get("samples", [])):
            return None
        for sample in evidence.get("samples", [evidence]):
            if not isinstance(sample, dict) or not sample.get("important_region"):
                continue
            try:
                at = float(sample.get("timestamp_seconds", (event.start_seconds + event.end_seconds) / 2))
                region = Region.model_validate(sample["important_region"])
            except (TypeError, ValueError):
                continue
            if not start <= at <= end or region.width > portrait_fraction * (1 - 2 * safe_margin):
                continue
            # Small changes at the screen edges are commonly HUD or stream overlays.
            if region.height < 0.3 and (region.y < 0.1 or region.y + region.height > 0.9):
                continue
            if any(_overlap_fraction(region, item) > 0.15 for item in excluded):
                continue
            points.append((at, region.x + region.width / 2, region))
    points.sort(key=lambda item: item[0])
    if len(points) < 2 or points[-1][0] - points[0][0] < 0.5:
        return None
    centres = [item[1] for item in points]
    if max(centres) - min(centres) > 0.24:
        return None
    window = max(1, len(points) // 3)
    first, last = float(median(centres[:window])), float(median(centres[-window:]))
    margin = portrait_fraction * safe_margin
    for centre in (first, last):
        left = max(0.0, min(1 - portrait_fraction, centre - portrait_fraction / 2))
        right = left + portrait_fraction
        if any(item.x < left + margin or item.x + item.width > right - margin
               for item in protected):
            return None
    for at, _, region in points:
        phase = (at - start) / (end - start)
        centre = first + (last - first) * (0.5 - 0.5 * math.cos(math.pi * phase))
        left = max(0.0, min(1 - portrait_fraction, centre - portrait_fraction / 2))
        if region.x < left + margin or region.x + region.width > left + portrait_fraction - margin:
            return None
    return GameplayFocus(start_x=round(first, 4), end_x=round(last, 4), safe_margin=safe_margin)
