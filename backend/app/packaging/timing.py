"""Honest publish-time suggestions from creator-supplied audience activity windows."""
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class AudienceWindow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    weekday: int = Field(ge=0, le=6)  # Monday=0
    hour: int = Field(ge=0, le=23)
    strength: int = Field(default=3, ge=1, le=3)


class TimingPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    windows: list[AudienceWindow] = Field(default_factory=list, max_length=14)

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("Use an IANA time zone such as Asia/Kolkata") from exc
        return value

    @model_validator(mode="after")
    def distinct_windows(self) -> "TimingPreferences":
        if len({(item.weekday, item.hour) for item in self.windows}) != len(self.windows):
            raise ValueError("Audience windows must be distinct")
        return self


class TimingRecommendation(BaseModel):
    recommended_at_utc: datetime | None = None
    local_label: str | None = None
    basis: str
    note: str


def recommend_time(preferences: TimingPreferences,
                   now: datetime | None = None) -> TimingRecommendation:
    if not preferences.windows:
        return TimingRecommendation(
            basis="no_audience_windows",
            note="No audience activity windows are saved. Check YouTube Studio's Audience report; no best hour can be inferred from the Data API.",
        )
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    local = current.astimezone(ZoneInfo(preferences.timezone))
    candidates: list[tuple[int, datetime]] = []
    for offset in range(8):
        day = local.date() + timedelta(days=offset)
        for window in preferences.windows:
            if day.weekday() != window.weekday:
                continue
            at = datetime.combine(day, time(window.hour), tzinfo=ZoneInfo(preferences.timezone))
            utc_at = at.astimezone(timezone.utc)
            # Skip nonexistent local wall times during daylight-saving transitions.
            if utc_at.astimezone(ZoneInfo(preferences.timezone)).hour != window.hour:
                continue
            if utc_at >= current + timedelta(hours=1):
                candidates.append((window.strength, utc_at))
    if not candidates:
        return TimingRecommendation(basis="no_upcoming_window",
                                    note="No audience window is available in the next week.")
    strength, chosen = sorted(candidates, key=lambda item: (-item[0], item[1]))[0]
    chosen_local = chosen.astimezone(ZoneInfo(preferences.timezone))
    return TimingRecommendation(
        recommended_at_utc=chosen,
        local_label=chosen_local.strftime("%a %d %b %Y, %I:%M %p %Z"),
        basis="creator_supplied_audience_window",
        note=(f"Uses a strength {strength}/3 audience window you entered from YouTube Studio. "
              "It may help early viewers but does not predict long-term reach."),
    )
