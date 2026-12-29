"""Google desktop OAuth and fixed-host YouTube Data API requests."""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import secrets
from urllib.parse import urlencode, urlsplit

import httpx

from app.config import Settings
from app.publishing.credentials import read_secret, write_secret


AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
SCOPES = ("https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly",
          "https://www.googleapis.com/auth/youtube.force-ssl",
          "https://www.googleapis.com/auth/yt-analytics.readonly")


class YoutubeError(ValueError):
    pass


class RetryableYoutubeError(YoutubeError):
    pass


def _client_config(settings: Settings) -> tuple[str, str]:
    path = settings.youtube_client_secrets_file
    if path is None:
        raise YoutubeError("Set CLIPFORGE_YOUTUBE_CLIENT_SECRETS_FILE to a Google Desktop OAuth JSON file")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))["installed"]
        client_id, client_secret = data["client_id"], data["client_secret"]
        if not client_id or not client_secret:
            raise KeyError("client_id or client_secret")
        return client_id, client_secret
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise YoutubeError("Invalid Google Desktop OAuth client JSON") from exc


def _credential_path(settings: Settings, name: str) -> Path:
    return settings.storage_dir.resolve() / "credentials" / name


def _redirect_uri(settings: Settings) -> str:
    return f"http://127.0.0.1:{settings.api_port}/api/youtube/oauth/callback"


def begin_oauth(settings: Settings) -> str:
    client_id, _ = _client_config(settings)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(32)
    pending = {"state": state, "verifier": verifier,
               "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()}
    write_secret(_credential_path(settings, "youtube.pending.dpapi"), json.dumps(pending))
    query = urlencode({"client_id": client_id, "redirect_uri": _redirect_uri(settings),
                       "response_type": "code", "scope": " ".join(SCOPES), "access_type": "offline",
                       "prompt": "consent", "state": state, "code_challenge": challenge,
                       "code_challenge_method": "S256"})
    return f"{AUTH_URL}?{query}"


def _google_json(client: httpx.Client, method: str, url: str, **kwargs) -> dict:
    try:
        response = client.request(method, url, **kwargs)
    except httpx.RequestError as exc:
        raise RetryableYoutubeError(f"Google request failed: {type(exc).__name__}") from exc
    if response.status_code >= 500 or response.status_code == 429:
        raise RetryableYoutubeError(f"Google temporarily unavailable ({response.status_code})")
    if response.is_error:
        try:
            detail = response.json().get("error", {}).get("message", "Google rejected request")
        except (ValueError, AttributeError):
            detail = "Google rejected request"
        raise YoutubeError(f"Google API {response.status_code}: {detail}")
    try:
        return response.json()
    except ValueError as exc:
        raise YoutubeError("Google returned invalid JSON") from exc


def finish_oauth(settings: Settings, state: str, code: str, client: httpx.Client) -> tuple[str, str, str]:
    try:
        pending = json.loads(read_secret(_credential_path(settings, "youtube.pending.dpapi")))
        saved_state = pending["state"]
        expiry = datetime.fromisoformat(pending["expires_at"])
        verifier = pending["verifier"]
    except (ValueError, KeyError, TypeError) as exc:
        raise YoutubeError("OAuth connection request expired or missing") from exc
    if (len(state) > 256 or not state.isascii() or not secrets.compare_digest(state, saved_state)
            or expiry < datetime.now(timezone.utc)):
        raise YoutubeError("OAuth state mismatch or expired")
    client_id, client_secret = _client_config(settings)
    token = _google_json(client, "POST", TOKEN_URL, data={
        "code": code, "client_id": client_id, "client_secret": client_secret,
        "redirect_uri": _redirect_uri(settings), "grant_type": "authorization_code",
        "code_verifier": verifier,
    })
    if not token.get("refresh_token") or not token.get("access_token"):
        raise YoutubeError("Google did not grant offline access; reconnect with consent")
    channel = _google_json(client, "GET", CHANNELS_URL,
                           params={"part": "snippet", "mine": "true"},
                           headers={"Authorization": f"Bearer {token['access_token']}"})
    items = channel.get("items", [])
    if len(items) != 1 or not items[0].get("id"):
        raise YoutubeError("Expected exactly one connected YouTube channel")
    write_secret(_credential_path(settings, "youtube.refresh.dpapi"), token["refresh_token"])
    _credential_path(settings, "youtube.pending.dpapi").unlink(missing_ok=True)
    return items[0]["id"], items[0].get("snippet", {}).get("title", "YouTube channel"), "credentials/youtube.refresh.dpapi"


def access_token(settings: Settings, client: httpx.Client) -> str:
    client_id, client_secret = _client_config(settings)
    refresh = read_secret(_credential_path(settings, "youtube.refresh.dpapi"))
    token = _google_json(client, "POST", TOKEN_URL, data={
        "client_id": client_id, "client_secret": client_secret,
        "refresh_token": refresh, "grant_type": "refresh_token",
    })
    if not token.get("access_token"):
        raise YoutubeError("Google did not return an access token")
    return token["access_token"]


def check_upload_url(url: str) -> str:
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname != "www.googleapis.com" or parsed.port not in (None, 443)
            or parsed.username or parsed.password or parsed.path != "/upload/youtube/v3/videos" or parsed.fragment):
        raise YoutubeError("Google returned an invalid resumable upload URL")
    return url
