"""Merge measured evidence across adjacent capture segments, respecting gaps."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.analysis.vision import Observation
from app.database.models import StreamEvent


MERGEABLE = {"high_motion", "motion_focus", "audio_peak", "silence", "speech", "face_visible", "creator_speaking_likely"}


def _absolute_evidence(evidence: dict, base_time: float) -> dict:
    """Preserve sample times when observations are merged across source segments."""
    result = dict(evidence)
    if "timestamp_seconds" in result:
        result["timestamp_seconds"] = round(base_time + float(result["timestamp_seconds"]), 3)
    if "samples" in result:
        result["samples"] = [_absolute_evidence(item, base_time) for item in result["samples"]]
    return result


def persist_observation(session: Session, job_id: str, segment_id: str,
                        base_time: float, observation: Observation) -> StreamEvent:
    start = base_time + observation.start
    end = base_time + observation.end
    current_evidence = {**_absolute_evidence(observation.evidence, base_time),
                        "segment_id": segment_id, "source": "measured"}
    if observation.category in MERGEABLE:
        previous = session.scalar(
            select(StreamEvent)
            .where(StreamEvent.job_id == job_id, StreamEvent.category == observation.category,
                   StreamEvent.end_seconds <= start, StreamEvent.end_seconds >= start - 0.75)
            .order_by(StreamEvent.end_seconds.desc()).limit(1)
        )
        if previous and previous.evidence.get("source") == "measured":
            gap = session.scalar(
                select(StreamEvent.id).where(StreamEvent.job_id == job_id, StreamEvent.category == "capture_gap",
                                             StreamEvent.start_seconds >= previous.end_seconds,
                                             StreamEvent.start_seconds <= start).limit(1)
            )
            if gap is None:
                old_samples = previous.evidence.get("samples", [previous.evidence])
                new_samples = current_evidence.get("samples", [current_evidence])
                sample_count = previous.evidence.get("sample_count", len(old_samples)) + len(new_samples)
                samples = (old_samples + new_samples)[-20:]
                evidence = {"source": "measured", "samples": samples, "sample_count": sample_count,
                            "segment_ids": list(dict.fromkeys(previous.evidence.get("segment_ids", [previous.evidence.get("segment_id")]) + [segment_id]))}
                if observation.category == "speech":
                    evidence["text"] = " ".join(filter(None, [previous.evidence.get("text"), observation.evidence.get("text")]))
                previous.end_seconds = max(previous.end_seconds, end)
                previous.evidence = evidence
                return previous
    event = StreamEvent(job_id=job_id, start_seconds=start, end_seconds=end,
                        category=observation.category, evidence=current_evidence)
    session.add(event)
    session.flush()
    return event
