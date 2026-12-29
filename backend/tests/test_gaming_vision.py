"""Sparse local model judgments become event labels only above the evidence gate."""
import json
from pathlib import Path
import subprocess

import httpx
import pytest

import app.analysis.gaming as gaming
from app.analysis.gaming import GeminiGamingVision, LocalGamingVision
from app.analysis.vision import Observation
from app.ingestion.media_tools import executables


@pytest.mark.parametrize("label,confidence,expected", [
    ("vehicle_collision", 0.91, "vehicle_collision"),
    ("vehicle_collision", 0.59, "game_event_unknown"),
    ("space_battle", 0.99, "game_event_unknown"),
])
def test_local_model_labels_only_supported_taxonomy_events(tmp_path: Path, label: str,
                                                           confidence: float, expected: str) -> None:
    ffmpeg, _ = executables()
    video = tmp_path / "sample.mp4"
    made = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                           "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10:d=2",
                           "-c:v", "libx264", str(video)], capture_output=True, text=True, timeout=30)
    assert made.returncode == 0, made.stderr
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5vl:3b", "digest": "sha256:test"}]})
        payload = json.loads(request.content)
        assert len(payload["messages"][0]["images"]) == 3
        return httpx.Response(200, json={"message": {"content": json.dumps({
            "observed_event": label, "visual_evidence": "Two vehicles contact in view",
            "confidence": confidence, "important_region": None,
        })}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = LocalGamingVision("qwen2.5vl:3b", client)
        observed = provider.observe(video, [Observation(0.5, 1.5, "high_motion",
                                                         {"score": 0.2, "timestamp_seconds": 1.0})])
    assert len(observed) == 1
    assert observed[0].category == expected
    assert observed[0].evidence["human_review_required"]
    assert observed[0].evidence["model_digest"] == "sha256:test"
    assert provider.digest == "sha256:test"
    assert requests == ["/api/tags", "/api/chat"]


def test_missing_local_model_does_not_invent_gaming_events(tmp_path: Path) -> None:
    with httpx.Client(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"models": []}))) as client:
        provider = LocalGamingVision("qwen2.5vl:3b", client)
        assert provider.observe(tmp_path / "unused.mp4",
                                [Observation(0, 1, "high_motion", {"score": 0.2})]) == []


def test_gemini_uses_one_key_and_keeps_the_same_evidence_gate(tmp_path: Path) -> None:
    ffmpeg, _ = executables()
    video = tmp_path / "sample.mp4"
    made = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                           "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10:d=2",
                           "-c:v", "libx264", str(video)], capture_output=True, text=True, timeout=30)
    assert made.returncode == 0, made.stderr
    first_key, second_key = "AIza" + "A" * 35, "AIza" + "B" * 35
    key_file = tmp_path / "keys.txt"
    key_file.write_text(f"First: {first_key}\nSecond: {second_key}\n", encoding="utf-8")
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.url.host == "generativelanguage.googleapis.com"
        assert request.headers["x-goog-api-key"] == first_key
        payload = json.loads(request.content)
        assert len(payload["contents"][0]["parts"]) == 4
        assert payload["generationConfig"]["responseMimeType"] == "application/json"
        assert payload["generationConfig"]["responseJsonSchema"]["type"] == "object"
        assert payload["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "MINIMAL"
        assert payload["generationConfig"]["maxOutputTokens"] == 1024
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps({
            "observed_event": "vehicle_collision", "visual_evidence": "Two cars touch in view",
            "confidence": 0.91, "important_region": None,
        })}]}}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = GeminiGamingVision("gemini-3.6-flash", key_file, client)
        observed = provider.observe(video, [Observation(0.5, 1.5, "high_motion",
                                                       {"score": 0.2, "timestamp_seconds": 1.0})])
    assert len(calls) == 1
    assert observed[0].category == "vehicle_collision"
    assert observed[0].evidence["method"] == "gemini_vision_language_model"
    assert observed[0].evidence["human_review_required"]
    assert first_key not in json.dumps(observed[0].evidence)


def test_gemini_missing_key_or_failed_request_keeps_measured_only(tmp_path: Path) -> None:
    def unavailable(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"status": "UNAVAILABLE"}})

    anchor = Observation(0.5, 1.5, "high_motion", {"score": 0.2, "timestamp_seconds": 1.0})
    with httpx.Client(transport=httpx.MockTransport(unavailable)) as client:
        provider = GeminiGamingVision("gemini-3.6-flash", tmp_path / "absent.txt", client)
        assert provider.observe(tmp_path / "unused.mp4", [anchor]) == []


def test_gemini_moves_to_next_key_after_a_failed_request(tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    first_key, second_key = "AIza" + "A" * 35, "AIza" + "B" * 35
    key_file = tmp_path / "keys.txt"
    key_file.write_text(f"{first_key}\n{second_key}\n", encoding="utf-8")
    monkeypatch.setattr(gaming, "_sample_frames", lambda path, at, *_: (["one", "two", "three"], 2.0))
    used = []

    def respond(request: httpx.Request) -> httpx.Response:
        used.append(request.headers["x-goog-api-key"])
        if used[-1] == first_key:
            return httpx.Response(503, json={"error": {"status": "UNAVAILABLE"}})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps({
            "observed_event": "vehicle_collision", "visual_evidence": "Two cars touch in view",
            "confidence": 0.91, "important_region": None,
        })}]}}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = GeminiGamingVision("gemini-3.6-flash", key_file, client)
        anchor = Observation(0.5, 1.5, "high_motion", {"score": 0.2, "timestamp_seconds": 1.0})
        assert provider.observe(tmp_path / "unused.mp4", [anchor])[0].category == "vehicle_collision"
        assert provider.observe(tmp_path / "unused.mp4", [anchor])[0].category == "vehicle_collision"
    assert used == [first_key, second_key, second_key]


def test_gemini_shared_quota_pauses_without_rotating_keys(tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    first_key, second_key = "AIza" + "A" * 35, "AIza" + "B" * 35
    key_file = tmp_path / "keys.txt"
    key_file.write_text(f"{first_key}\n{second_key}\n", encoding="utf-8")
    monkeypatch.setattr(gaming, "_sample_frames", lambda path, at, *_: (["one", "two", "three"], 2.0))
    used = []

    def respond(request: httpx.Request) -> httpx.Response:
        used.append(request.headers["x-goog-api-key"])
        return httpx.Response(429, json={"error": {"status": "RESOURCE_EXHAUSTED"}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = GeminiGamingVision("gemini-3.6-flash", key_file, client)
        anchor = Observation(0.5, 1.5, "high_motion", {"score": 0.2, "timestamp_seconds": 1.0})
        assert provider.observe(tmp_path / "unused.mp4", [anchor]) == []
        assert provider.observe(tmp_path / "unused.mp4", [anchor]) == []
        assert provider.gateway.last_error == "shared_quota"
    assert used == [first_key]


def test_gemini_can_fail_over_beyond_four_keys(tmp_path: Path,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    keys = ["AIza" + letter * 35 for letter in "ABCDE"]
    key_file = tmp_path / "keys.txt"
    key_file.write_text("\n".join(keys), encoding="utf-8")
    monkeypatch.setattr(gaming, "_sample_frames", lambda path, at, *_: (["one", "two", "three"], 2.0))
    used = []

    def respond(request: httpx.Request) -> httpx.Response:
        used.append(request.headers["x-goog-api-key"])
        if len(used) < 5:
            return httpx.Response(503, json={"error": {"status": "UNAVAILABLE"}})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps({
            "observed_event": "vehicle_collision", "visual_evidence": "Two cars touch in view",
            "confidence": 0.91, "important_region": None,
        })}]}}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = GeminiGamingVision("gemini-3.6-flash", key_file, client)
        anchor = Observation(0.5, 1.5, "high_motion", {"score": 0.2, "timestamp_seconds": 1.0})
        assert provider.observe(tmp_path / "unused.mp4", [anchor])[0].category == "vehicle_collision"
    assert used == keys
