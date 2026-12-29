"""Conservative gameplay-first plans from measured events and source layout."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.geometry import Region
from app.database.models import (ClipCandidate, ClipProject, EditDecisionList, EditVersion,
                                 LayoutProfile, StreamEvent, TranscriptSegment)
from app.editing.edl import EditPlan, LayoutCut, SourceRange
from app.intelligence.candidates import load_policy
from app.director.crop_planner import plan_gameplay_focus


def _intersects(start: float, end: float, other_start: float, other_end: float) -> bool:
    return min(end, other_end) > max(start, other_start)


def plan_candidate(session: Session, candidate: ClipCandidate,
                   source_aspect: float = 16 / 9) -> EditPlan:
    taxonomy = load_policy()[0]
    reaction_phrases = taxonomy.reaction_phrases
    action_categories = {"high_motion", *taxonomy.semantic_groups.get("gaming_action", [])}
    job = candidate.job
    profile = session.scalar(select(LayoutProfile).where(LayoutProfile.source_id == job.source_id))
    facecam = (profile.regions or {}).get("facecam_region") if profile else None
    facecam_layout = (profile.regions or {}).get("facecam_layout", "adaptive") if profile else "adaptive"
    facecam_usable = bool(facecam and (profile.user_confirmed or (profile.confidence or 0) >= 0.6))
    region = Region.model_validate(facecam) if facecam_usable else None
    protected = ([Region.model_validate(item) for item in (profile.regions or {}).get("protected_regions", [])]
                 if profile else [])
    speech = list(session.scalars(select(TranscriptSegment).where(
        TranscriptSegment.job_id == job.id,
        TranscriptSegment.start_seconds < candidate.end_seconds,
        TranscriptSegment.end_seconds > candidate.start_seconds,
    )))
    events = list(session.scalars(select(StreamEvent).where(
        StreamEvent.job_id == job.id,
        StreamEvent.start_seconds < candidate.end_seconds,
        StreamEvent.end_seconds > candidate.start_seconds,
    )))
    duration = candidate.end_seconds - candidate.start_seconds
    if not facecam_usable:
        cuts = [LayoutCut(start=0, end=round(duration, 3), mode="gameplay_full",
                          reason="No confirmed creator region; preserve gameplay")]
    elif facecam_layout == "top":
        # CarryMinati-style source layouts already contain the gameplay feed and a
        # small embedded camera. Keep the source as the lower panel and repeat the
        # calibrated camera crop as a prominent, always-visible top panel.
        cuts = [LayoutCut(start=0, end=round(duration, 3), mode="facecam_top",
                          facecam_region=region, protected_regions=protected,
                          reason="Pinned creator facecam at top for source template")]
    else:
        boundaries = {candidate.start_seconds, candidate.end_seconds}
        for item in speech:
            boundaries.add(max(candidate.start_seconds, min(candidate.end_seconds, item.start_seconds)))
            boundaries.add(max(candidate.start_seconds, min(candidate.end_seconds, item.end_seconds)))
        for item in events:
            if item.category in action_categories:
                boundaries.add(max(candidate.start_seconds, min(candidate.end_seconds, item.start_seconds)))
                boundaries.add(max(candidate.start_seconds, min(candidate.end_seconds, item.end_seconds)))
        points = sorted(boundaries)
        cuts = []
        for left, right in zip(points, points[1:]):
            if right - left < 0.001:
                continue
            spoken = next((item for item in speech if _intersects(left, right, item.start_seconds, item.end_seconds)), None)
            action = any(item.category in action_categories and _intersects(left, right, item.start_seconds, item.end_seconds)
                         for item in events)
            visible = profile.user_confirmed or any(item.category == "face_visible"
                                                    and _intersects(left, right, item.start_seconds, item.end_seconds)
                                                    for item in events)
            speaking_likely = profile.user_confirmed or any(item.category == "creator_speaking_likely"
                                                            and _intersects(left, right, item.start_seconds, item.end_seconds)
                                                            for item in events)
            if action:
                mode, reason = "gameplay_full", "Measured gameplay motion takes visual priority"
            elif spoken and visible and speaking_likely and any(phrase in spoken.text.lower() for phrase in reaction_phrases):
                mode, reason = "facecam_reaction", "Spoken reaction after the gameplay action"
            elif spoken and visible:
                mode, reason = "gameplay_with_facecam", "Creator is visible during speech"
            else:
                mode, reason = "gameplay_full", "Preserve gameplay context"
            start = round(left - candidate.start_seconds, 3)
            end = round(right - candidate.start_seconds, 3)
            if cuts and cuts[-1].mode == mode:
                explanation = reason if reason.startswith("Measured gameplay") else cuts[-1].reason
                cuts[-1] = cuts[-1].model_copy(update={"end": end, "reason": explanation})
            else:
                cuts.append(LayoutCut(start=start, end=end, mode=mode,
                                      facecam_region=region if mode != "gameplay_full" else None,
                                      protected_regions=protected, reason=reason))
        # One-frame changes feel accidental. Keep a stable shot for at least one second.
        index = 0
        while index < len(cuts):
            if len(cuts) > 1 and cuts[index].end - cuts[index].start < 1.0:
                if index > 0:
                    cuts[index - 1] = cuts[index - 1].model_copy(update={"end": cuts[index].end})
                    cuts.pop(index)
                    index = max(0, index - 1)
                else:
                    cuts[1] = cuts[1].model_copy(update={"start": 0.0})
                    cuts.pop(0)
            else:
                index += 1
        merged: list[LayoutCut] = []
        for cut in cuts:
            if merged and merged[-1].mode == cut.mode and merged[-1].facecam_region == cut.facecam_region:
                merged[-1] = merged[-1].model_copy(update={"end": cut.end})
            else:
                merged.append(cut)
        cuts = merged
        if not cuts:
            cuts = [LayoutCut(start=0, end=round(duration, 3), mode="gameplay_full",
                              reason="Preserve gameplay context")]
    for index, cut in enumerate(cuts):
        if cut.mode != "gameplay_full":
            continue
        focus = plan_gameplay_focus(events, candidate.start_seconds + cut.start,
                                    candidate.start_seconds + cut.end, region, protected,
                                    source_aspect)
        cuts[index] = cut.model_copy(update={"protected_regions": protected,
                                             "gameplay_focus": focus})
    return EditPlan(candidate_id=candidate.id, source_range=SourceRange(
        start=candidate.start_seconds, end=candidate.end_seconds), video_segments=cuts)


def ensure_edit_plan(session: Session, candidate: ClipCandidate,
                     reason: str = "Automatic plan from measured evidence",
                     source_aspect: float = 16 / 9) -> EditVersion | None:
    plan = plan_candidate(session, candidate, source_aspect)
    project = session.scalar(select(ClipProject).where(ClipProject.candidate_id == candidate.id))
    if project is None:
        project = ClipProject(candidate_id=candidate.id,
                              title=f"Moment {candidate.start_seconds:.1f}–{candidate.end_seconds:.1f}s")
        session.add(project)
        session.flush()
    previous = session.scalar(select(EditVersion).where(EditVersion.project_id == project.id)
                              .order_by(EditVersion.version_number.desc()).limit(1))
    if previous and previous.edl.timeline == plan.model_dump(mode="json"):
        return None
    if previous and previous.change_reason and not previous.change_reason.startswith("Automatic"):
        return None
    edl = EditDecisionList(schema_version=1, timeline=plan.model_dump(mode="json"))
    version = EditVersion(project_id=project.id, edl=edl,
                          version_number=1 if previous is None else previous.version_number + 1,
                          change_reason=reason)
    session.add(version)
    session.flush()
    return version
