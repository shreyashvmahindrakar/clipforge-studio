"""Generate explainable ranges from fully analysed, continuous footage."""
from dataclasses import dataclass
import json
import math
from pathlib import Path

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import CaptureSegment, ClipCandidate, StreamEvent, StreamJob, TranscriptSegment


ROOT = Path(__file__).resolve().parents[3]


class Taxonomy(BaseModel):
    semantic_groups: dict[str, list[str]]
    visual_signals: list[str]
    non_highlight_labels: list[str] = Field(default_factory=list)
    reaction_phrases: list[str]

    @property
    def visual_categories(self) -> set[str]:
        # Spoken reaction labels alone are never a visual anchor.
        return set(self.visual_signals) | {item for name, values in self.semantic_groups.items()
                                           if name != "creator_reaction" for item in values}

    def category_for(self, events: list[StreamEvent]) -> str:
        for name, categories in self.semantic_groups.items():
            if name == "creator_reaction":
                continue
            if any(item.category in categories for item in events):
                return name
        return "multimodal_moment"


class ScoringPolicy(BaseModel):
    weights: dict[str, float]
    minimum_score: float = Field(ge=0, le=100)
    minimum_duration_seconds: float = Field(ge=5, le=300)
    maximum_duration_seconds: float = Field(ge=5, le=300)
    context_before_seconds: float = Field(ge=0, le=60)
    context_after_seconds: float = Field(ge=0, le=60)
    max_new_candidates_per_pass: int = Field(ge=1, le=100)
    max_candidates_per_job: int = Field(ge=1, le=10000)

    @model_validator(mode="after")
    def validate_ranges(self) -> "ScoringPolicy":
        names = {"visual", "speech", "narrative", "audio", "novelty", "reaction", "completeness"}
        if set(self.weights) != names or any(value < 0 for value in self.weights.values()) or not math.isclose(sum(self.weights.values()), 1.0, abs_tol=1e-6):
            raise ValueError("Candidate score weights must name all components, be nonnegative and total 1")
        if self.minimum_duration_seconds > self.maximum_duration_seconds:
            raise ValueError("Candidate minimum duration exceeds maximum")
        return self


@dataclass(frozen=True)
class Coverage:
    start: float
    end: float


@dataclass(frozen=True)
class Proposal:
    anchor_id: str
    start: float
    end: float
    category: str
    score: float
    reasons: list[str]
    breakdown: dict
    event_ids: list[str]


def load_policy() -> tuple[Taxonomy, ScoringPolicy]:
    taxonomy = Taxonomy.model_validate(json.loads((ROOT / "configs" / "gaming_taxonomy.json").read_text(encoding="utf-8")))
    scoring = ScoringPolicy.model_validate(json.loads((ROOT / "configs" / "scoring.json").read_text(encoding="utf-8")))
    return taxonomy, scoring


def _coverage(segments: list[CaptureSegment], events: list[StreamEvent]) -> list[Coverage]:
    ranges: list[Coverage] = []
    for segment in sorted(segments, key=lambda item: item.source_start_seconds or -1):
        start, duration = segment.source_start_seconds, segment.duration_seconds
        if start is None or duration is None or not math.isfinite(start) or not math.isfinite(duration) or duration <= 0:
            continue
        end = start + duration
        if ranges and start <= ranges[-1].end + 1.0:
            ranges[-1] = Coverage(ranges[-1].start, max(ranges[-1].end, end))
        else:
            ranges.append(Coverage(start, end))
    gaps = sorted(item.start_seconds for item in events if item.category in {"capture_gap", "capture_reconnection"})
    for gap in gaps:
        split: list[Coverage] = []
        for item in ranges:
            if item.start + 0.01 < gap < item.end - 0.01:
                split.extend([Coverage(item.start, gap), Coverage(gap, item.end)])
            else:
                split.append(item)
        ranges = split
    return ranges


def _event_strength(event: StreamEvent, key: str) -> float:
    evidence = event.evidence or {}
    samples = evidence.get("samples", [evidence])
    return max((float(sample.get(key, 0)) for sample in samples if isinstance(sample, dict)), default=0.0)


def _overlap(start: float, end: float, other_start: float, other_end: float) -> float:
    return max(0.0, min(end, other_end) - max(start, other_start))


def _is_duplicate(proposal: Proposal, candidate: ClipCandidate) -> bool:
    intersection = _overlap(proposal.start, proposal.end, candidate.start_seconds, candidate.end_seconds)
    shorter = min(proposal.end - proposal.start, candidate.end_seconds - candidate.start_seconds)
    if shorter <= 0:
        return False
    event_ids = set(proposal.event_ids)
    shared = len(event_ids.intersection(candidate.evidence_event_ids or []))
    if intersection / shorter >= 0.7 or (shared >= 2 and intersection / shorter >= 0.45):
        return True
    current_hashes = proposal.breakdown.get("frame_hashes", [])
    previous_hashes = (candidate.score_breakdown or {}).get("frame_hashes", [])
    matches = {current for current in current_hashes if any(
        (int(current, 16) ^ int(previous, 16)).bit_count() <= 6 for previous in previous_hashes)}
    return len(matches) >= 2


def _novelty_score(hashes: list[str], existing: list[ClipCandidate], anchor_id: str) -> tuple[float, str]:
    if not hashes:
        return 50.0, "unknown_without_textured_frame_hashes"
    prior = [value for candidate in existing if candidate.anchor_event_id != anchor_id
             for value in (candidate.score_breakdown or {}).get("frame_hashes", [])]
    if not prior:
        return 100.0, "no_matching_prior_candidate_hashes"
    similar = sum(any((int(current, 16) ^ int(previous, 16)).bit_count() <= 6
                      for previous in prior) for current in hashes)
    return round(100 * (1 - similar / len(hashes)), 2), "compared_with_prior_candidate_hashes"


def _make_window(group: list[StreamEvent], coverage: Coverage, policy: ScoringPolicy) -> tuple[float, float] | None:
    moment_start = min(item.start_seconds for item in group)
    moment_end = max(item.end_seconds for item in group)
    desired = max(policy.minimum_duration_seconds,
                  moment_end - moment_start + policy.context_before_seconds + policy.context_after_seconds)
    desired = min(desired, policy.maximum_duration_seconds)
    if desired > coverage.end - coverage.start + 1e-6 or moment_end - moment_start > desired:
        return None
    start = max(coverage.start, min(moment_start - policy.context_before_seconds, coverage.end - desired))
    end = start + desired
    if start > moment_start or end < moment_end:
        return None
    return round(start, 3), round(end, 3)


def _align_spoken_boundaries(start: float, end: float, transcript: list[TranscriptSegment],
                             coverage: Coverage, policy: ScoringPolicy) -> tuple[float, float] | None:
    """Expand a candidate to whole utterances before it reaches editorial QC."""
    while True:
        previous = (start, end)
        for item in transcript:
            if item.start_seconds < start - 0.05 < item.end_seconds:
                start = min(start, item.start_seconds)
            if item.start_seconds < end + 0.05 < item.end_seconds:
                end = max(end, item.end_seconds)
        if (start, end) == previous:
            break
    if (start < coverage.start - 0.01 or end > coverage.end + 0.01
            or end - start > policy.maximum_duration_seconds + 0.01):
        return None
    return round(start, 3), round(end, 3)


def _score(group: list[StreamEvent], nearby: list[StreamEvent], transcript: list[TranscriptSegment],
           start: float, end: float, taxonomy: Taxonomy, policy: ScoringPolicy,
           existing: list[ClipCandidate]) -> Proposal | None:
    visual = [item for item in nearby if item.category in taxonomy.visual_categories]
    audio = [item for item in nearby if item.category == "audio_peak"]
    speech = [item for item in transcript if _overlap(start, end, item.start_seconds, item.end_seconds) > 0]
    moment_start = min(item.start_seconds for item in group)
    moment_end = max(item.end_seconds for item in group)
    nearby_audio = [item for item in audio if _overlap(moment_start - 4, moment_end + 4, item.start_seconds, item.end_seconds) > 0]
    nearby_speech = [item for item in speech if _overlap(moment_start - 4, moment_end + 4, item.start_seconds, item.end_seconds) > 0]
    if not visual or not (nearby_audio or nearby_speech):
        return None
    phrase = next((item.text.strip() for item in speech if any(token in item.text.lower() for token in taxonomy.reaction_phrases)), None)
    visual_value = max((min(100.0, 35 + _event_strength(item, "score") * 200) if item.category == "high_motion"
                        else 45.0 if item.category == "scene_change"
                        else min(100.0, max(35.0, _event_strength(item, "confidence") * 100))
                        for item in visual), default=0.0)
    speech_value = min(100.0, 25.0 + len(speech) * 12.0) if speech else 0.0
    audio_value = min(100.0, 45.0 + max((_event_strength(item, "rms") * 100 for item in audio), default=0.0)) if audio else 0.0
    narrative_value = 30.0 + (20.0 if moment_start - start >= 3 else 0.0) + (20.0 if end - moment_end >= 3 else 0.0)
    narrative_value += 15.0 if speech and audio else 0.0
    completeness_value = 50 * min(1.0, (moment_start - start) / 3)
    completeness_value += 50 * min(1.0, (end - moment_end) / 3)
    frame_hashes = list(dict.fromkeys(sample["frame_hash"] for item in visual
                                      for sample in (item.evidence or {}).get("samples", [item.evidence or {}])
                                      if isinstance(sample, dict) and sample.get("frame_hash")))[:12]
    novelty_value, novelty_method = _novelty_score(frame_hashes, existing, group[0].id)
    components = {"visual": round(visual_value, 2), "speech": round(speech_value, 2),
                  "narrative": round(min(100.0, narrative_value), 2), "audio": round(audio_value, 2),
                  "novelty": novelty_value, "reaction": 75.0 if phrase else 0.0,
                  "completeness": round(completeness_value, 2)}
    silent = sum(_overlap(start, end, item.start_seconds, item.end_seconds)
                 for item in nearby if item.category == "silence")
    silence_fraction = min(1.0, silent / (end - start))
    penalties = []
    if silence_fraction > 0.25:
        penalties.append({"reason": "Excessive measured silence", "points": round(min(20.0, (silence_fraction - 0.25) * 40), 2)})
    semantic_anchor = group[0].category in {
        label for name, labels in taxonomy.semantic_groups.items()
        if name != "creator_reaction" for label in labels}
    score = round(max(0.0, min(100.0, sum(policy.weights[name] * value for name, value in components.items())
                                     + (12 if semantic_anchor else 0)
                                     - sum(item["points"] for item in penalties))), 2)
    if score < policy.minimum_score:
        return None
    semantic = [item for item in visual if item.category in {
        label for values in taxonomy.semantic_groups.values() for label in values}]
    reasons = ([f"Local vision model classified {semantic[0].category.replace('_', ' ')}; verify against the clip"]
               if semantic else ["Visual motion or scene change observed"])
    if audio:
        reasons.append("Audio energy rises during the moment")
    if speech:
        reasons.append("Speech overlaps the visual moment")
    if phrase:
        reasons.append(f"Transcript contains a reaction phrase: {phrase[:80]}")
    if len(group) > 1:
        reasons.append("Multiple visual observations form one sequence")
    if semantic_anchor:
        reasons.append("Window is centred on a model-labelled event; inspect the full moment")
    if penalties:
        reasons.append("Measured silence reduced the score")
    category = taxonomy.category_for(visual)
    return Proposal(anchor_id=group[0].id, start=start, end=end, category=category, score=score,
                    reasons=reasons, breakdown={"components": components, "weights": policy.weights,
                                                "penalties": penalties, "silence_fraction": round(silence_fraction, 3),
                                                "frame_hashes": frame_hashes,
                                                "semantic_anchor": semantic_anchor,
                                                "novelty_method": novelty_method,
                                                "method": "measured_multimodal_v1"},
                    event_ids=list(dict.fromkeys(item.id for item in nearby if item.category != "silence")))


def _dialogue_proposals(coverage: Coverage, transcript: list[TranscriptSegment],
                        events: list[StreamEvent], taxonomy: Taxonomy,
                        policy: ScoringPolicy, window_start: float) -> list[Proposal]:
    """Offer intelligible speech exchanges for whole-moment review, even in still scenes."""
    lines = sorted((item for item in transcript
                    if coverage.start <= item.start_seconds < item.end_seconds <= coverage.end
                    and (item.confidence or 0) >= 0.65 and len(item.text.strip()) >= 8),
                   key=lambda item: item.start_seconds)
    proposals: list[Proposal] = []
    for first, second in zip(lines, lines[1:]):
        if (first.start_seconds < window_start
                or second.start_seconds - first.end_seconds > 4
                or second.end_seconds - first.start_seconds < 3
                or len((first.text + " " + second.text).split()) < 8):
            continue
        span = second.end_seconds - first.start_seconds
        duration = max(policy.minimum_duration_seconds, span + 9)
        if duration > min(policy.maximum_duration_seconds, coverage.end - coverage.start):
            continue
        start = max(coverage.start, min(first.start_seconds - 3, coverage.end - duration))
        end = start + duration
        aligned = _align_spoken_boundaries(start, end, transcript, coverage, policy)
        if aligned is None:
            continue
        start, end = aligned
        nearby = [item for item in events if _overlap(start, end, item.start_seconds,
                                                       item.end_seconds) > 0]
        if any(item.category in taxonomy.non_highlight_labels
               and float((item.evidence or {}).get("confidence") or 0) >= 0.8
               for item in nearby):
            continue
        visual = [item for item in nearby if item.category in taxonomy.visual_categories]
        peaks = [item for item in nearby if item.category == "audio_peak"]
        speech = [item for item in transcript if _overlap(start, end, item.start_seconds,
                                                          item.end_seconds) > 0]
        phrase = next((item.text.strip() for item in speech
                       if any(token in item.text.lower() for token in taxonomy.reaction_phrases)), None)
        components = {
            "visual": max((min(100.0, 35 + _event_strength(item, "score") * 200)
                           if item.category == "high_motion" else 45.0 for item in visual), default=0.0),
            "speech": min(100.0, 55 + len(speech) * 10),
            "narrative": 70.0,
            "audio": (min(100.0, 45 + max(_event_strength(item, "rms") * 100
                                           for item in peaks)) if peaks else 0.0),
            "novelty": 50.0,
            "reaction": 75.0 if phrase else 0.0,
            "completeness": 50 * min(1.0, (first.start_seconds - start) / 3)
                            + 50 * min(1.0, (end - second.end_seconds) / 3),
        }
        score = round(min(100.0, sum(policy.weights[name] * value
                                     for name, value in components.items())), 2)
        if score < policy.minimum_score:
            continue
        reasons = ["Two reliable speech segments may form an exchange; verify the original audio",
                   "Dialogue scout requires a whole-moment story review before automatic rendering"]
        if phrase:
            reasons.append(f"Transcript contains a reaction phrase: {phrase[:80]}")
        proposals.append(Proposal(
            anchor_id=first.id, start=start, end=end, category="dialogue_scout",
            score=score, reasons=reasons,
            breakdown={"components": {key: round(value, 2) for key, value in components.items()},
                       "weights": policy.weights, "penalties": [], "frame_hashes": [],
                       "semantic_anchor": False, "dialogue_anchor": True,
                       "method": "dialogue_scout_v1"},
            event_ids=list(dict.fromkeys(item.id for item in nearby if item.category != "silence")),
        ))
    return proposals


def generate_candidates(session: Session, job_id: str,
                        recent_start: float | None = None) -> list[ClipCandidate]:
    """Upsert candidates; worker passes use a recent window, manual backfill scans all."""
    job = session.get(StreamJob, job_id)
    if job is None:
        raise ValueError("Job not found")
    taxonomy, policy = load_policy()
    overrides = job.settings or {}
    if "candidate_min_seconds" in overrides or "candidate_max_seconds" in overrides:
        policy = policy.model_copy(update={
            "minimum_duration_seconds": overrides.get("candidate_min_seconds", policy.minimum_duration_seconds),
            "maximum_duration_seconds": overrides.get("candidate_max_seconds", policy.maximum_duration_seconds),
        })
        policy = ScoringPolicy.model_validate(policy.model_dump())
    segment_query = select(CaptureSegment).where(CaptureSegment.job_id == job_id,
                                                 CaptureSegment.analysis_state == "COMPLETED")
    event_query = select(StreamEvent).where(StreamEvent.job_id == job_id)
    transcript_query = select(TranscriptSegment).where(TranscriptSegment.job_id == job_id)
    window_start = 0.0
    if recent_start is not None:
        if not math.isfinite(recent_start) or recent_start < 0:
            raise ValueError("Recent candidate window start must be finite and nonnegative")
        window_start = max(0.0, recent_start - policy.maximum_duration_seconds
                           - policy.context_before_seconds - policy.context_after_seconds)
        segment_query = segment_query.where(CaptureSegment.source_start_seconds >= window_start - 300)
        event_query = event_query.where(StreamEvent.start_seconds >= window_start - 30)
        transcript_query = transcript_query.where(TranscriptSegment.start_seconds >= window_start - 60)
    segments = list(session.scalars(segment_query))
    events = list(session.scalars(event_query.order_by(StreamEvent.start_seconds)))
    transcript = list(session.scalars(transcript_query))
    existing = list(session.scalars(select(ClipCandidate).where(ClipCandidate.job_id == job_id)))
    proposals: list[Proposal] = []
    for coverage in _coverage(segments, events):
        if coverage.end - coverage.start < policy.minimum_duration_seconds:
            continue
        anchors = [item for item in events if item.category in taxonomy.visual_categories
                   and window_start <= item.start_seconds
                   and coverage.start <= item.start_seconds <= item.end_seconds <= coverage.end]
        semantic_labels = {label for group, labels in taxonomy.semantic_groups.items()
                           if group != "creator_reaction" for label in labels}
        groups: list[list[StreamEvent]] = []
        for item in (anchor for anchor in anchors if anchor.category not in semantic_labels):
            if groups and item.start_seconds - groups[-1][-1].end_seconds <= 6 and item.end_seconds - groups[-1][0].start_seconds <= policy.maximum_duration_seconds - 10:
                groups[-1].append(item)
            else:
                groups.append([item])
        groups.extend([[item] for item in anchors if item.category in semantic_labels])
        for group in groups:
            lead_in = (3.0 if group[0].category in {
                "interesting_conversation", "quest_development", "unexpected_reveal", "memorable_scene"}
                       else 0.5)
            window_policy = (policy.model_copy(update={"context_before_seconds": lead_in,
                                                "context_after_seconds": 10.0})
                             if group[0].category in semantic_labels else policy)
            window = _make_window(group, coverage, window_policy)
            if window is None:
                continue
            aligned = _align_spoken_boundaries(*window, transcript, coverage, policy)
            if aligned is None:
                continue
            start, end = aligned
            nearby = [item for item in events if item.category not in {"capture_gap", "capture_reconnection"}
                      and (_overlap(start, end, item.start_seconds, item.end_seconds) > 0
                           or item.category == "scene_change" and start <= item.start_seconds <= end)]
            proposal = _score(group, nearby, transcript, start, end, taxonomy, policy, existing)
            if proposal:
                proposals.append(proposal)
        proposals.extend(_dialogue_proposals(coverage, transcript, events, taxonomy, policy,
                                             window_start))
    changed: list[ClipCandidate] = []
    new_count = 0
    new_limit = policy.max_new_candidates_per_pass if recent_start is not None else 100
    for proposal in sorted(proposals, key=lambda item: item.score, reverse=True):
        own = next((item for item in existing if item.anchor_event_id == proposal.anchor_id), None)
        if own and own.status != "PENDING":
            continue
        if any(item is not own and _is_duplicate(proposal, item)
               and not (proposal.breakdown.get("semantic_anchor")
                        and not (item.score_breakdown or {}).get("semantic_anchor"))
               and not (proposal.breakdown.get("dialogue_anchor")
                        and not (item.score_breakdown or {}).get("dialogue_anchor"))
               for item in existing):
            continue
        if own is None and (len(existing) >= policy.max_candidates_per_job or new_count >= new_limit):
            continue
        if own is None:
            own = ClipCandidate(job_id=job_id, anchor_event_id=proposal.anchor_id,
                                start_seconds=proposal.start, end_seconds=proposal.end, category=proposal.category)
            session.add(own)
            existing.append(own)
            new_count += 1
        own.start_seconds = proposal.start
        own.end_seconds = proposal.end
        own.category = proposal.category
        own.score = proposal.score
        own.reasons = proposal.reasons
        own.score_breakdown = proposal.breakdown
        own.evidence_event_ids = proposal.event_ids
        changed.append(own)
    session.flush()
    return changed
