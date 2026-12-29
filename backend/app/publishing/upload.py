"""Resumable YouTube upload protocol with offset recovery and fixed-host sessions."""
from pathlib import Path
import re
from typing import Callable

import httpx

from app.publishing.youtube import UPLOAD_URL, VIDEOS_URL, YoutubeError, check_upload_url


CHUNK_BYTES = 8 * 1024 * 1024


class RetryableUploadError(YoutubeError):
    pass


class UncertainUploadError(YoutubeError):
    """The remote result is unknown, so starting a new session could duplicate a video."""


def _request(client: httpx.Client, method: str, url: str, **kwargs) -> httpx.Response:
    try:
        response = client.request(method, url, **kwargs)
    except httpx.RequestError as exc:
        raise RetryableUploadError(f"YouTube upload request failed: {type(exc).__name__}") from exc
    if response.status_code >= 500 or response.status_code == 429:
        raise RetryableUploadError(f"YouTube upload temporarily unavailable ({response.status_code})")
    return response


def _video_id(response: httpx.Response) -> str:
    try:
        video_id = response.json()["id"]
    except (ValueError, KeyError, TypeError) as exc:
        raise UncertainUploadError("Upload completed but YouTube did not return a video ID") from exc
    if not isinstance(video_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", video_id):
        raise UncertainUploadError("YouTube returned an invalid video ID")
    return video_id


def _offset(response: httpx.Response, total: int) -> int:
    if response.status_code != 308:
        raise YoutubeError(f"YouTube rejected resumable upload ({response.status_code})")
    value = response.headers.get("Range")
    if not value:
        return 0
    match = re.fullmatch(r"bytes=0-(\d+)", value)
    if not match:
        raise YoutubeError("YouTube returned an invalid upload range")
    offset = int(match.group(1)) + 1
    if offset > total:
        raise YoutubeError("YouTube upload range exceeds the video size")
    return offset


def upload_video(client: httpx.Client, access_token: str, path: Path, metadata: dict,
                 privacy_status: str, notify_subscribers: bool, session_url: str | None,
                 save_session: Callable[[str], None], save_progress: Callable[[int], None]) -> str:
    size = path.stat().st_size
    if size <= 0:
        raise YoutubeError("Rendered video is empty")
    headers = {"Authorization": f"Bearer {access_token}"}
    if session_url is None:
        body = {"snippet": {"title": metadata["title"], "description": metadata.get("description", ""),
                            "tags": metadata.get("tags", [])},
                "status": {"privacyStatus": privacy_status}}
        response = _request(client, "POST", UPLOAD_URL,
                            params={"uploadType": "resumable", "part": "snippet,status",
                                    "notifySubscribers": str(notify_subscribers).lower()},
                            headers={**headers, "X-Upload-Content-Length": str(size),
                                     "X-Upload-Content-Type": "video/mp4"}, json=body)
        if response.status_code not in (200, 201):
            raise YoutubeError(f"YouTube rejected the upload session ({response.status_code})")
        session_url = check_upload_url(response.headers.get("Location", ""))
        save_session(session_url)
    else:
        check_upload_url(session_url)

    response = _request(client, "PUT", session_url,
                        headers={**headers, "Content-Range": f"bytes */{size}", "Content-Length": "0"},
                        content=b"")
    if response.status_code in (200, 201):
        save_progress(size)
        return _video_id(response)
    if response.status_code == 404:
        raise UncertainUploadError("Upload session expired; inspect the channel before retrying to avoid a duplicate")
    offset = _offset(response, size)
    save_progress(offset)

    with path.open("rb") as media:
        media.seek(offset)
        while offset < size:
            chunk = media.read(min(CHUNK_BYTES, size - offset))
            if not chunk:
                raise YoutubeError("Rendered video changed while uploading")
            end = offset + len(chunk) - 1
            response = _request(client, "PUT", session_url,
                                headers={**headers, "Content-Type": "video/mp4",
                                         "Content-Range": f"bytes {offset}-{end}/{size}"},
                                content=chunk)
            if response.status_code in (200, 201):
                save_progress(size)
                return _video_id(response)
            next_offset = _offset(response, size)
            if next_offset <= offset:
                raise RetryableUploadError("YouTube did not advance the upload offset")
            offset = next_offset
            media.seek(offset)
            save_progress(offset)
    raise UncertainUploadError("YouTube received all bytes but did not return a video ID")


def get_processing_status(client: httpx.Client, access_token: str, video_id: str) -> str:
    response = _request(client, "GET", VIDEOS_URL,
                        params={"part": "status,processingDetails", "id": video_id},
                        headers={"Authorization": f"Bearer {access_token}"})
    if response.is_error:
        raise YoutubeError(f"YouTube status request failed ({response.status_code})")
    try:
        item = response.json()["items"][0]
        upload_status = item["status"]["uploadStatus"]
        processing = item.get("processingDetails", {}).get("processingStatus")
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise RetryableUploadError("YouTube processing status is not yet available") from exc
    if upload_status in {"failed", "rejected", "deleted"} or processing == "failed":
        return "FAILED"
    if upload_status == "processed" or processing == "succeeded":
        return "COMPLETED"
    return "PROCESSING"
