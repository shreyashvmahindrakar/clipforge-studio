"""Small, validated operations applied to an immutable edit-plan version."""
import math
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from app.core.geometry import Region
from app.editing.edl import (AudioPlan, CaptionOverride, CaptionStyle, CrossfadeTransition, EditPlan,
                             GameplayFocus, LayoutCut, LayoutMode, SourceRange)


class SetLayout(BaseModel):
    operation: Literal["set_layout"]
    start: float = Field(ge=0)
    end: float = Field(gt=0)
    mode: LayoutMode
    facecam_region: Region | None = None
    reason: str = Field(min_length=3, max_length=255)

    @model_validator(mode="after")
    def validate_range(self) -> "SetLayout":
        if not math.isfinite(self.start) or not math.isfinite(self.end) or self.end <= self.start:
            raise ValueError("Layout range must be finite and increasing")
        return self


class TrimSource(BaseModel):
    operation: Literal["trim_source"]
    start: float = Field(ge=0)
    end: float = Field(gt=0)

    @model_validator(mode="after")
    def validate_range(self) -> "TrimSource":
        if not math.isfinite(self.start) or not math.isfinite(self.end) or self.end <= self.start:
            raise ValueError("Source trim must be finite and increasing")
        return self


class SetCaptionStyle(BaseModel):
    operation: Literal["set_caption_style"]
    font_size: int | None = Field(default=None, ge=24, le=120)
    max_lines: int | None = Field(default=None, ge=1, le=3)
    position: Literal["lower_safe_area", "upper_safe_area"] | None = None

    @model_validator(mode="after")
    def has_change(self) -> "SetCaptionStyle":
        if self.font_size is None and self.max_lines is None and self.position is None:
            raise ValueError("Caption style patch needs a changed field")
        return self


class SetCaptionText(BaseModel):
    operation: Literal["set_caption_text"]
    segment_id: str = Field(min_length=36, max_length=36)
    text: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def nonblank_text(self) -> "SetCaptionText":
        if self.text is not None and not self.text.strip():
            raise ValueError("Caption correction cannot be blank")
        return self


class SetAudio(BaseModel):
    operation: Literal["set_audio"]
    normalise: bool | None = None
    gain_db: float | None = Field(default=None, ge=-12, le=12)

    @model_validator(mode="after")
    def has_change(self) -> "SetAudio":
        if self.normalise is None and self.gain_db is None:
            raise ValueError("Audio patch needs a changed field")
        if self.gain_db is not None and not math.isfinite(self.gain_db):
            raise ValueError("Audio gain must be finite")
        return self


class SetTransition(BaseModel):
    operation: Literal["set_transition"]
    at: float = Field(gt=0)
    kind: Literal["cut", "crossfade"]
    duration: float = Field(default=0.2, ge=0.1, le=0.5)


class SetGameplayFocus(BaseModel):
    operation: Literal["set_gameplay_focus"]
    at: float = Field(ge=0)
    start_x: float | None = Field(default=None, ge=0, le=1)
    end_x: float | None = Field(default=None, ge=0, le=1)
    safe_margin: float = Field(default=0.03, ge=0, le=0.15)

    @model_validator(mode="after")
    def both_or_neither(self) -> "SetGameplayFocus":
        if not math.isfinite(self.at) or not math.isfinite(self.safe_margin) or (self.start_x is None) != (self.end_x is None):
            raise ValueError("Gameplay focus needs a finite time and both crop centres, or neither to clear")
        return self


EditOperation = Annotated[SetLayout | TrimSource | SetCaptionStyle | SetCaptionText | SetAudio | SetTransition | SetGameplayFocus,
                          Field(discriminator="operation")]


def _merge_cuts(cuts: list[LayoutCut]) -> list[LayoutCut]:
    merged: list[LayoutCut] = []
    for cut in cuts:
        if cut.end - cut.start < 0.002:
            continue
        if merged and abs(merged[-1].end - cut.start) < 0.002 and all((
            merged[-1].mode == cut.mode,
            merged[-1].facecam_region == cut.facecam_region,
            merged[-1].protected_regions == cut.protected_regions,
            merged[-1].gameplay_focus is None and cut.gameplay_focus is None,
            merged[-1].reason == cut.reason,
        )):
            merged[-1] = merged[-1].model_copy(update={"end": cut.end})
        else:
            merged.append(cut)
    return merged


def apply_operations(plan: EditPlan, operations: list[EditOperation]) -> EditPlan:
    current = plan.model_copy(deep=True)
    for operation in operations:
        if isinstance(operation, SetGameplayFocus):
            index = next((index for index, cut in enumerate(current.video_segments)
                          if cut.start <= operation.at < cut.end or
                          (index == len(current.video_segments) - 1 and abs(operation.at - cut.end) < 0.002)), None)
            if index is None:
                raise ValueError("Crop time is outside the edited clip")
            cut = current.video_segments[index]
            if cut.mode != "gameplay_full":
                raise ValueError("Crop can only be set on a gameplay-only layout")
            focus = (GameplayFocus(start_x=operation.start_x, end_x=operation.end_x,
                                   safe_margin=operation.safe_margin)
                     if operation.start_x is not None else None)
            current.video_segments[index] = cut.model_copy(update={"gameplay_focus": focus})
            continue
        if isinstance(operation, SetCaptionStyle):
            changes = operation.model_dump(exclude_none=True, exclude={"operation"})
            current.caption_style = CaptionStyle.model_validate({**current.caption_style.model_dump(), **changes})
            continue
        if isinstance(operation, SetCaptionText):
            current.caption_overrides = [item for item in current.caption_overrides
                                         if item.segment_id != operation.segment_id]
            if operation.text is not None:
                current.caption_overrides.append(CaptionOverride(segment_id=operation.segment_id,
                                                                 text=operation.text.strip()))
            continue
        if isinstance(operation, SetAudio):
            changes = operation.model_dump(exclude_none=True, exclude={"operation"})
            current.audio = AudioPlan.model_validate({**current.audio.model_dump(), **changes})
            continue
        if isinstance(operation, SetTransition):
            current.transitions = [item for item in current.transitions if abs(item.at - operation.at) > 0.002]
            if operation.kind == "crossfade":
                current.transitions.append(CrossfadeTransition(at=operation.at, duration=operation.duration))
                current.transitions.sort(key=lambda item: item.at)
            continue
        if isinstance(operation, TrimSource):
            old_start, old_end = current.source_range.start, current.source_range.end
            if operation.start < old_start - 0.002 or operation.end > old_end + 0.002:
                raise ValueError("Trim must remain within the current source range")
            left, right = operation.start - old_start, operation.end - old_start
            cuts = []
            for cut in current.video_segments:
                start, end = max(cut.start, left), min(cut.end, right)
                if end - start >= 0.002:
                    focus = cut.gameplay_focus
                    if focus is not None and (start > cut.start or end < cut.end):
                        span = cut.end - cut.start
                        def position(at: float) -> float:
                            phase = (at - cut.start) / span
                            ease = (1 - math.cos(math.pi * phase)) / 2
                            return focus.start_x + (focus.end_x - focus.start_x) * ease
                        focus = GameplayFocus(start_x=position(start), end_x=position(end),
                                              safe_margin=focus.safe_margin)
                    cuts.append(cut.model_copy(update={"start": max(0.0, start - left),
                                                       "end": end - left, "gameplay_focus": focus}))
            current.source_range = SourceRange(start=operation.start, end=operation.end)
            current.video_segments = _merge_cuts(cuts)
            current.transitions = [item.model_copy(update={"at": item.at - left})
                                   for item in current.transitions if left < item.at < right]
            continue
        duration = current.source_range.end - current.source_range.start
        if operation.end > duration + 0.002:
            raise ValueError("Layout range exceeds the edited clip duration")
        region = operation.facecam_region
        if operation.mode != "gameplay_full" and region is None:
            region = next((cut.facecam_region for cut in current.video_segments
                           if cut.facecam_region is not None), None)
        if operation.mode != "gameplay_full" and region is None:
            raise ValueError("Creator layout needs a calibrated facecam region")
        revised: list[LayoutCut] = []
        for cut in current.video_segments:
            if cut.end <= operation.start or cut.start >= operation.end:
                revised.append(cut)
                continue
            overlap_start, overlap_end = max(cut.start, operation.start), min(cut.end, operation.end)
            if cut.start < overlap_start:
                revised.append(cut.model_copy(update={"end": overlap_start, "gameplay_focus": None}))
            revised.append(LayoutCut(start=overlap_start, end=overlap_end,
                                     mode=operation.mode,
                                     facecam_region=None if operation.mode == "gameplay_full" else region,
                                     protected_regions=cut.protected_regions,
                                     gameplay_focus=cut.gameplay_focus if operation.mode == "gameplay_full" and
                                     operation.mode == cut.mode and overlap_start == cut.start and overlap_end == cut.end else None,
                                     reason=operation.reason))
            if overlap_end < cut.end:
                revised.append(cut.model_copy(update={"start": overlap_end, "gameplay_focus": None}))
        current.video_segments = _merge_cuts(revised)
    return EditPlan.model_validate(current.model_dump(mode="json"))
