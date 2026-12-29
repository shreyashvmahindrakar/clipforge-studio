"""Read recent channel performance for editorial context, never a reach guarantee."""
from datetime import date, timedelta

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.config import Settings
from app.publishing.youtube import VIDEOS_URL, access_token


ANALYTICS_URL = "https://youtubeanalytics.googleapis.com/v2/reports"


class ChannelExample(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(max_length=100)
    views_90_days: int = Field(ge=0)
    average_view_percentage: float = Field(ge=0)


class ChannelInsights(BaseModel):
    available: bool
    reason: str | None = None
    examples: list[ChannelExample] = Field(default_factory=list)
    note: str = ("Recent performance describes this channel's past viewers. "
                 "It does not prove that a title or publish hour will perform similarly.")


def fetch_channel_insights(settings: Settings, client: httpx.Client,
                           today: date | None = None) -> ChannelInsights:
    try:
        token = access_token(settings, client)
        end = (today or date.today()) - timedelta(days=2)
        start = end - timedelta(days=89)
        response = client.get(ANALYTICS_URL, params={
            "ids": "channel==MINE", "startDate": start.isoformat(), "endDate": end.isoformat(),
            "metrics": "views,averageViewPercentage", "dimensions": "video",
            "sort": "-views", "maxResults": 10,
        }, headers={"Authorization": f"Bearer {token}"})
        if response.status_code in {401, 403}:
            return ChannelInsights(available=False,
                reason="Enable YouTube Analytics API in Google Cloud and reconnect the channel with Analytics read access.")
        response.raise_for_status()
        rows = response.json().get("rows", [])
        if not rows:
            return ChannelInsights(available=True, reason="No recent channel performance data is available.")
        ids = [str(row[0]) for row in rows if row and isinstance(row[0], str)][:10]
        videos = client.get(VIDEOS_URL, params={"part": "snippet,status", "id": ",".join(ids)},
                            headers={"Authorization": f"Bearer {token}"})
        videos.raise_for_status()
        public = {item["id"]: item["snippet"].get("title", "")
                  for item in videos.json().get("items", [])
                  if item.get("status", {}).get("privacyStatus") == "public"}
        examples = [ChannelExample(title=public[row[0]][:100], views_90_days=int(row[1]),
                                   average_view_percentage=max(0, float(row[2])))
                    for row in rows if row[0] in public and len(row) >= 3]
        return ChannelInsights(available=True, examples=examples[:5])
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return ChannelInsights(available=False, reason="Channel insights are temporarily unavailable.")
