"""Versioned edit-plan schema; all times within the output are relative seconds."""
import math
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.geometry import Region


LayoutMode = Literal["gameplay_full", "gameplay_with_facecam", "vertical_split", "facecam_reaction", "reaction_strip", "facecam_top"]


class Canvas(BaseModel):
    model_config = ConfigDict(extra="forbid")
    width: Literal[1080] = 1080
    height: Literal[1920] = 1920
    fps: Literal[30, 60] = 30


class SourceRange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: float = Field(ge=0)
    end: float = Field(gt=0)

    @model_validator(mode="after")
    def valid(self) -> "SourceRange":
        if not math.isfinite(self.start) or not math.isfinite(self.end) or self.end <= self.start:
            raise ValueError("Source range must have finite increasing times")
        return self


class GameplayFocus(BaseModel):
    """Horizontal source-frame centres for an eased portrait crop."""
    model_config = ConfigDict(extra="forbid")
    start_x: float = Field(ge=0, le=1)
    end_x: float = Field(ge=0, le=1)
    safe_margin: float = Field(default=0.03, ge=0, le=0.15)

    @model_validator(mode="after")
    def finite(self) -> "GameplayFocus":
        if not all(math.isfinite(value) for value in (self.start_x, self.end_x, self.safe_margin)):
            raise ValueError("Gameplay focus must be finite")
        return self


class LayoutCut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: float = Field(ge=0)
    end: float = Field(gt=0)
    mode: LayoutMode
    facecam_region: Region | None = None
    protected_regions: list[Region] = Field(default_factory=list, max_length=20)
    gameplay_focus: GameplayFocus | None = None
    reason: str = Field(min_length=1, max_length=255)

    @model_validator(mode="after")
    def valid(self) -> "LayoutCut":
        if not math.isfinite(self.start) or not math.isfinite(self.end) or self.end <= self.start:
            raise ValueError("Layout cut must have finite increasing times")
        if self.mode != "gameplay_full" and self.facecam_region is None:
            raise ValueError("Creator layout needs a calibrated facecam region")
        if self.gameplay_focus is not None and self.mode != "gameplay_full":
            raise ValueError("Gameplay focus requires a gameplay-only layout")
        return self


class CaptionStyle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    font_size: int = Field(default=56, ge=24, le=120)
    max_lines: int = Field(default=2, ge=1, le=3)
    position: Literal["lower_safe_area", "upper_safe_area"] = "lower_safe_area"


class CaptionOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")
    segment_id: str = Field(min_length=36, max_length=36)
    text: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def nonblank_text(self) -> "CaptionOverride":
        if not self.text.strip():
            raise ValueError("Caption correction cannot be blank")
        return self


class AudioPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["original"] = "original"
    normalise: bool = False
    gain_db: float = Field(default=0, ge=-12, le=12)

    @model_validator(mode="after")
    def finite_gain(self) -> "AudioPlan":
        if not math.isfinite(self.gain_db):
            raise ValueError("Audio gain must be finite")
        return self


class CrossfadeTransition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["crossfade"] = "crossfade"
    at: float = Field(gt=0)
    duration: float = Field(default=0.2, ge=0.1, le=0.5)


class EditPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    candidate_id: str
    canvas: Canvas = Field(default_factory=Canvas)
    source_range: SourceRange
    video_segments: list[LayoutCut] = Field(min_length=1, max_length=100)
    caption_style: CaptionStyle = Field(default_factory=CaptionStyle)
    caption_overrides: list[CaptionOverride] = Field(default_factory=list, max_length=100)
    audio: AudioPlan = Field(default_factory=AudioPlan)
    transitions: list[CrossfadeTransition] = Field(default_factory=list, max_length=99)
    effects: list[dict] = Field(default_factory=list, max_length=0)

    @model_validator(mode="after")
    def continuous_timeline(self) -> "EditPlan":
        if len({item.segment_id for item in self.caption_overrides}) != len(self.caption_overrides):
            raise ValueError("Caption corrections must name distinct transcript segments")
        duration = self.source_range.end - self.source_range.start
        if duration > 300:
            raise ValueError("Edit plan exceeds five minutes")
        current = 0.0
        for cut in self.video_segments:
            if abs(cut.start - current) > 0.002:
                raise ValueError("Layout cuts must cover the timeline without gaps or overlaps")
            current = cut.end
        if abs(current - duration) > 0.002:
            raise ValueError("Layout cuts must end at the source duration")
        boundaries = {round(cut.end, 3): index for index, cut in enumerate(self.video_segments[:-1])}
        fades: dict[int, float] = {}
        for transition in self.transitions:
            if not math.isfinite(transition.at) or not math.isfinite(transition.duration):
                raise ValueError("Transition times must be finite")
            index = boundaries.get(round(transition.at, 3))
            if index is None or abs(self.video_segments[index].end - transition.at) > 0.002:
                raise ValueError("Crossfade must sit on a layout cut boundary")
            if index in fades:
                raise ValueError("Only one transition is allowed at each cut")
            fades[index] = transition.duration
        for index, cut in enumerate(self.video_segments):
            overlap = (fades.get(index - 1, 0) + fades.get(index, 0)) / 2
            if cut.end - cut.start <= overlap + 0.1:
                raise ValueError("Layout cut is too short for the requested crossfade")
        return self
