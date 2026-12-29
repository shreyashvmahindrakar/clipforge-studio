"""Schedule an already uploaded private video, preserving its other status fields."""
from datetime import datetime, timezone

import httpx

from app.publishing.youtube import VIDEOS_URL, YoutubeError


MUTABLE_STATUS = {"embeddable", "license", "publicStatsViewable",
                  "selfDeclaredMadeForKids", "containsSyntheticMedia"}


def _request(client: httpx.Client, method: str, token: str, **kwargs) -> dict:
    try:
        response = client.request(method, VIDEOS_URL,
                                  headers={"Authorization": f"Bearer {token}"}, **kwargs)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        raise YoutubeError(f"YouTube metadata request failed ({exc.response.status_code}); reconnect with management permission if access was denied") from exc
    except (httpx.RequestError, ValueError) as exc:
        raise YoutubeError("YouTube metadata request could not be completed") from exc


def get_owned_video(client: httpx.Client, token: str, video_id: str, channel_id: str) -> dict:
    data = _request(client, "GET", token, params={"part": "snippet,status", "id": video_id})
    items = data.get("items", [])
    if len(items) != 1 or items[0].get("id") != video_id:
        raise YoutubeError("Uploaded video is unavailable on the connected channel")
    item = items[0]
    if item.get("snippet", {}).get("channelId") != channel_id:
        raise YoutubeError("Uploaded video belongs to a different channel")
    return item


def parse_publish_at(status: dict) -> datetime | None:
    value = status.get("publishAt")
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (ValueError, AttributeError):
        return None


def schedule_public_video(client: httpx.Client, token: str, video_id: str,
                          channel_id: str, publish_at: datetime) -> dict:
    item = get_owned_video(client, token, video_id, channel_id)
    status = item.get("status", {})
    if status.get("privacyStatus") != "private":
        raise YoutubeError("Only a private, never-published video can be scheduled")
    existing = parse_publish_at(status)
    if existing is not None:
        if abs((existing - publish_at).total_seconds()) < 1:
            return item
        raise YoutubeError("Video already has a different public schedule; review it in YouTube Studio")
    update = {key: status[key] for key in MUTABLE_STATUS if key in status}
    update.update({"privacyStatus": "private", "publishAt": publish_at.astimezone(timezone.utc).isoformat()})
    result = _request(client, "PUT", token, params={"part": "status"},
                      json={"id": video_id, "status": update})
    if result.get("id") != video_id or result.get("status", {}).get("privacyStatus") != "private":
        raise YoutubeError("YouTube did not confirm the scheduled private state")
    confirmed = parse_publish_at(result.get("status", {}))
    if confirmed is None or abs((confirmed - publish_at).total_seconds()) >= 1:
        raise YoutubeError("YouTube did not confirm the requested publication time")
    return result
