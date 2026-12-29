"""Select a small, varied set of evidenced moments from an analysed source.

Candidate scores measure activity. They are not evidence that a Short tells a
story. Automatic rendering therefore requires a concrete event and complete
source coverage for a known-duration recording.
"""
from dataclasses import dataclass
from collections import Counter

from app.database.models import CaptureSegment, ClipCandidate, StreamEvent, TranscriptSegment


EVENT_VALUE = {
    "vehicle_collision": 100, "unexpected_escape": 100, "unexpected_reveal": 98,
    "explosion": 98, "unexpected_physics": 96, "mission_completion": 95,
    "funny_mistake": 94, "accidental_failure": 93, "rare_event": 93,
    "successful_challenge": 92, "victory": 92, "police_chase": 90,
    "combat": 88, "strange_character_behaviour": 87, "new_discovery": 86,
    "high_speed_driving": 68, "quest_development": 65,
    "interesting_conversation": 65,
}
REJECTION_LABELS = {"menu_navigation", "loading_screen", "idle_gameplay"}
REACTION_LABELS = {"creator_laughter", "surprise", "excitement", "frustration", "verbal_reaction"}
REVIEW_VALUE = {"action": 102, "reveal": 102, "humor": 100,
                "achievement": 100, "dialogue": 94}


@dataclass(frozen=True)
class HighlightSelection:
    selected_ids: list[str]
    ranked_ids: list[str]
    rejected: dict[str, str]
    captured_seconds: float
    source_seconds: float | None
    coverage_fraction: float | None
    reason: str | None

    def report(self) -> dict:
        return {
            "method": "evidenced_story_selection_v1",
            "selected_candidate_ids": self.selected_ids,
            "eligible_count": len(self.ranked_ids),
            "rejected_count": len(self.rejected),
            "captured_seconds": round(self.captured_seconds, 2),
            "source_seconds": self.source_seconds,
            "coverage_fraction": (round(self.coverage_fraction, 4)
                                  if self.coverage_fraction is not None else None),
            "reason": self.reason,
            "human_review_required": True,
        }


def _intersects(candidate: ClipCandidate, event: StreamEvent) -> bool:
    if event.start_seconds == event.end_seconds:
        return candidate.start_seconds <= event.start_seconds <= candidate.end_seconds
    return min(candidate.end_seconds, event.end_seconds) > max(candidate.start_seconds, event.start_seconds)


def _supported(event: StreamEvent) -> bool:
    evidence = event.evidence or {}
    return (float(evidence.get("confidence") or 0) >= 0.8
            and bool(str(evidence.get("visual_evidence") or "").strip()))


def _covered_seconds(segments: list[CaptureSegment]) -> float:
    ranges = sorted((item.source_start_seconds, item.source_start_seconds + item.duration_seconds)
                    for item in segments if item.analysis_state == "COMPLETED"
                    and item.source_start_seconds is not None and item.duration_seconds is not None
                    and item.duration_seconds > 0)
    total = 0.0
    left = right = None
    for start, end in ranges:
        if right is not None and start <= right + 1:
            right = max(right, end)
            continue
        if right is not None:
            total += right - left
        left, right = start, end
    if right is not None:
        total += right - left
    return total


def _clear_dialogue(candidate: ClipCandidate, transcript: list[TranscriptSegment]) -> bool:
    lines = [item for item in transcript if item.start_seconds < candidate.end_seconds
             and item.end_seconds > candidate.start_seconds
             and (item.confidence or 0) >= 0.65 and len(item.text.strip()) >= 12]
    return len(lines) >= 2


def select_highlights(candidates: list[ClipCandidate], events: list[StreamEvent],
                      transcript: list[TranscriptSegment], segments: list[CaptureSegment],
                      source_seconds: float | None, limit: int = 10) -> HighlightSelection:
    """Rank events, then enforce source, scene and category diversity.

    Generic motion, a scene cut, an audio peak, or a three-frame event label never
    independently qualifies a clip for automatic rendering.
    """
    captured = _covered_seconds(segments)
    fraction = captured / source_seconds if source_seconds and source_seconds > 0 else None
    if captured <= 0:
        return HighlightSelection([], [], {item.id: "no_analysed_source" for item in candidates},
                                  captured, source_seconds, fraction, "no_analysed_source")
    if fraction is not None and fraction < 0.98:
        return HighlightSelection([], [], {item.id: "source_incomplete" for item in candidates},
                                  captured, source_seconds, fraction, "source_incomplete")
    rejected: dict[str, str] = {}
    ranked: list[tuple[float, ClipCandidate, str]] = []
    for candidate in candidates:
        window_events = [event for event in events if _intersects(candidate, event)]
        review = (candidate.score_breakdown or {}).get("editorial_review") or {}
        reviewed = review.get("state") == "COMPLETED"
        if reviewed and (review.get("menu_or_idle") or review.get("event_type") not in REVIEW_VALUE
                         or (review.get("event_type") == "dialogue" and not review.get("audio_available"))
                         or (review.get("event_type") == "dialogue" and
                             (not review.get("dialogue_clear") or
                              len(str(review.get("key_line") or "").strip()) < 8))
                         or not review.get("setup_clear") or not review.get("payoff_clear")
                         or float(review.get("confidence") or 0) < 0.8
                         or len(str(review.get("concrete_evidence") or "").strip()) < 12):
            rejected[candidate.id] = "editorial_review_found_no_complete_event"
            continue
        if any(event.category in REJECTION_LABELS and _supported(event) for event in window_events):
            rejected[candidate.id] = "menu_loading_or_idle"
            continue
        substantive = [event for event in window_events if event.category in EVENT_VALUE and _supported(event)]
        if not reviewed:
            rejected[candidate.id] = "whole_moment_review_required"
            continue
        best = max(substantive, key=lambda item: EVENT_VALUE[item.category]) if substantive else None
        clear_dialogue = _clear_dialogue(candidate, transcript)
        reaction = any(event.category in REACTION_LABELS and _supported(event)
                       for event in window_events)
        category = f"review_{review['event_type']}"
        score = REVIEW_VALUE[review["event_type"]]
        score += min(20, (candidate.score or 0) / 5)
        score += min(8, EVENT_VALUE[best.category] / 12) if best else 0
        score += 8 if reaction else 0
        score += 8 if reviewed and review.get("creator_reacts") else 0
        score += 5 if clear_dialogue else 0
        ranked.append((score, candidate, category))
    ranked.sort(key=lambda item: (-item[0], item[1].start_seconds, item[1].id))
    selected: list[tuple[ClipCandidate, str]] = []
    categories: Counter[str] = Counter()
    chapters: Counter[int] = Counter()
    for _, candidate, category in ranked:
        if len(selected) >= limit:
            break
        midpoint = (candidate.start_seconds + candidate.end_seconds) / 2
        chapter = int(midpoint // 600)
        if categories[category] >= 2 or chapters[chapter] >= 2:
            rejected[candidate.id] = "scene_or_category_repetition"
            continue
        if any(abs(midpoint - (other.start_seconds + other.end_seconds) / 2) < 180
               for other, _ in selected):
            rejected[candidate.id] = "nearby_selected_moment"
            continue
        selected.append((candidate, category))
        categories[category] += 1
        chapters[chapter] += 1
    return HighlightSelection([item.id for item, _ in selected],
                              [item.id for _, item, _ in ranked], rejected,
                              captured, source_seconds, fraction,
                              None if selected else "no_strong_highlights")
