"""Bounded Gemini JSON requests with secret-free diagnostics and key failover."""
import logging
from pathlib import Path
import re
import time

import httpx
from pydantic import BaseModel, ValidationError


log = logging.getLogger(__name__)
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
MODEL_NAME = re.compile(r"^gemini-[A-Za-z0-9._-]{1,80}$")
API_KEY = re.compile(r"(?<![A-Za-z0-9_-])AIza[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])")


class GeminiJsonClient:
    """Prefer a working key, rotate on key/service faults, and pause on shared quota."""

    def __init__(self, model: str, api_key_file: Path | None,
                 client: httpx.Client | None = None):
        if not MODEL_NAME.fullmatch(model):
            raise ValueError("Invalid Gemini model name")
        self.model = model
        self.api_key_file = api_key_file
        self.client = client
        self._next_key = 0
        self._cooldown_until = 0.0
        self.last_error: str | None = None

    def _keys(self) -> list[str]:
        if self.api_key_file is None:
            return []
        try:
            if self.api_key_file.stat().st_size > 65_536:
                return []
            raw = self.api_key_file.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return []
        return list(dict.fromkeys(API_KEY.findall(raw)))[:16]

    def ready(self) -> bool:
        if time.monotonic() < self._cooldown_until:
            return False
        if not self._keys():
            self.last_error = "missing_keys"
            log.warning("Gemini is configured without a readable API key file")
            return False
        return True

    def generate(self, parts: list[dict], schema: type[BaseModel],
                 max_output_tokens: int = 1024) -> BaseModel | None:
        if not self.ready():
            return None
        keys = self._keys()
        if self.client is None:
            with httpx.Client(timeout=httpx.Timeout(60, connect=5),
                              follow_redirects=False) as client:
                return self._request(parts, schema, max_output_tokens, keys, client)
        return self._request(parts, schema, max_output_tokens, keys, self.client)

    def _request(self, parts: list[dict], schema: type[BaseModel],
                 max_output_tokens: int, keys: list[str], client: httpx.Client) -> BaseModel | None:
        started = time.monotonic()
        attempts = 0
        failures: dict[str, int] = {}
        for offset in range(len(keys)):
            if time.monotonic() - started >= 90:
                break
            index = (self._next_key + offset) % len(keys)
            attempts += 1
            try:
                response = client.post(
                    f"{GEMINI_BASE}/models/{self.model}:generateContent",
                    headers={"x-goog-api-key": keys[index], "Content-Type": "application/json"},
                    json={"contents": [{"role": "user", "parts": parts}],
                          "generationConfig": {
                              "temperature": 0, "maxOutputTokens": max_output_tokens,
                              "thinkingConfig": {"thinkingLevel": "MINIMAL"},
                              "responseMimeType": "application/json",
                              "responseJsonSchema": schema.model_json_schema(),
                          }},
                )
            except httpx.HTTPError as exc:
                name = type(exc).__name__
                failures[name] = failures.get(name, 0) + 1
                continue
            status = response.status_code
            if status == 429:
                self.last_error = "shared_quota"
                self._cooldown_until = time.monotonic() + 60
                log.warning("Gemini quota response; pausing requests instead of rotating keys")
                return None
            invalid_key = status == 400 and "API key not valid" in response.text
            if status in {401, 403, 500, 502, 503, 504} or invalid_key:
                name = "invalid_key" if invalid_key else f"HTTP_{status}"
                failures[name] = failures.get(name, 0) + 1
                continue
            if status != 200:
                self.last_error = f"HTTP_{status}"
                self._cooldown_until = time.monotonic() + 60
                log.warning("Gemini returned HTTP %s; check model and request schema", status)
                return None
            try:
                body = response.json()
                candidate = body["candidates"][0]
                finish_reason = candidate.get("finishReason")
                if finish_reason not in {None, "STOP"}:
                    self.last_error = f"finish_{finish_reason}"
                    self._cooldown_until = time.monotonic() + 60
                    log.warning("Gemini result ended with %s", finish_reason)
                    return None
                content = candidate["content"]["parts"]
                result_text = next(item["text"] for item in content
                                   if isinstance(item.get("text"), str) and not item.get("thought"))
                result = schema.model_validate_json(result_text)
            except ValidationError as exc:
                issues = [(item["loc"], item["type"]) for item in exc.errors(include_input=False)]
                self.last_error = "invalid_json"
                self._cooldown_until = time.monotonic() + 60
                log.warning("Gemini JSON failed validation: %s", issues)
                return None
            except (KeyError, IndexError, StopIteration, TypeError, ValueError) as exc:
                self.last_error = "missing_result"
                self._cooldown_until = time.monotonic() + 60
                log.warning("Gemini result unavailable: %s", type(exc).__name__)
                return None
            self._next_key = index
            self.last_error = None
            return result
        self._next_key = (self._next_key + attempts) % len(keys)
        self.last_error = "key_or_service_unavailable"
        self._cooldown_until = time.monotonic() + 60
        log.warning("Gemini unavailable after %s key attempts: %s", attempts, failures)
        return None
