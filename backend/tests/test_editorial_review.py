"""QC must expose visible-action and pacing risks without claiming story quality."""
from app.core.geometry import Region
from app.database.models import StreamEvent, TranscriptSegment
from app.editing.edl import EditPlan, GameplayFocus, LayoutCut, SourceRange
from app.quality.editorial import review_editorial


def test_review_flags_hidden_action_and_unnecessarily_long_ending() -> None:
    face = Region(x=0.75, y=0.05, width=0.2, height=0.25)
    plan = EditPlan(candidate_id="candidate", source_range=SourceRange(start=0, end=25),
                    video_segments=[LayoutCut(start=0, end=5, mode="gameplay_full", reason="Opening"),
                                    LayoutCut(start=5, end=25, mode="facecam_reaction",
                                              facecam_region=face, reason="Reaction")])
    events = [StreamEvent(job_id="job", start_seconds=8, end_seconds=11,
                          category="high_motion", evidence={"score": 0.2})]
    report = review_editorial(plan, events, [])
    assert report["visual_score"] < 100
    assert report["editorial_score"] < 100
    assert any("hidden" in warning for warning in report["warnings"])
    assert any("Ending continues" in warning for warning in report["warnings"])
    assert report["human_review_required"]


def test_review_checks_sampled_action_against_crop_and_preserves_unknown() -> None:
    plan = EditPlan(candidate_id="candidate", source_range=SourceRange(start=0, end=5),
                    video_segments=[LayoutCut(start=0, end=5, mode="gameplay_full",
                                              gameplay_focus=GameplayFocus(start_x=0.5, end_x=0.5),
                                              reason="Action")])
    event = StreamEvent(job_id="job", start_seconds=1, end_seconds=2, category="motion_focus",
                        evidence={"timestamp_seconds": 1.5,
                                  "important_region": {"x": 0.05, "y": 0.4,
                                                       "width": 0.1, "height": 0.2}})
    report = review_editorial(plan, [event], [])
    assert report["visual_score"] < 100
    assert report["visual_checks"][1]["outside"] == 1
    empty = review_editorial(plan, [], [])
    assert empty["visual_score"] is None and empty["editorial_score"] is None


def test_review_uses_full_transcript_for_dialogue_boundary() -> None:
    plan = EditPlan(candidate_id="candidate", source_range=SourceRange(start=1, end=5),
                    video_segments=[LayoutCut(start=0, end=4, mode="gameplay_full", reason="Game")])
    uncertain = TranscriptSegment(job_id="job", start_seconds=0.5, end_seconds=1.5,
                                  text="An uncertain line", confidence=0.1, words=[])
    report = review_editorial(plan, [], [uncertain])
    assert report["editorial_score"] == 75
    assert report["editorial_checks"][-1]["status"] == "warning"
