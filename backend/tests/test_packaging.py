from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess

import httpx
from fastapi import HTTPException, Request
import pytest
from sqlalchemy import select

from app.config import Settings
from app.analysis.gemini_client import GeminiJsonClient
from app.database.models import (Base, ClipCandidate, ClipProject, EditDecisionList, EditVersion,
                                 PackagingJob, QualityReport, RenderAsset, RenderJob, StreamJob, StreamSource)
from app.database.session import make_engine, make_session_factory
from app.ingestion.media_tools import executables
from app.main import app
from app.packaging.draft import ClipEvidence, MetadataDraft, generate_draft
from app.packaging.insights import fetch_channel_insights
from app.packaging.timing import AudienceWindow, TimingPreferences, recommend_time
from app.publishing import api as publish_api
from app.publishing.schedule import schedule_public_video


def test_timing_uses_only_supplied_audience_windows() -> None:
    empty = recommend_time(TimingPreferences(timezone="Asia/Kolkata"),
                           datetime(2026, 11, 20, 12, tzinfo=timezone.utc))
    assert empty.recommended_at_utc is None and empty.basis == "no_audience_windows"
    preferences = TimingPreferences(timezone="Asia/Kolkata", windows=[
        AudienceWindow(weekday=4, hour=20, strength=2),
        AudienceWindow(weekday=5, hour=20, strength=3),
    ])
    choice = recommend_time(preferences, datetime(2026, 11, 20, 12, tzinfo=timezone.utc))
    assert choice.recommended_at_utc == datetime(2026, 11, 21, 14, 30, tzinfo=timezone.utc)
    assert choice.basis == "creator_supplied_audience_window"
    with pytest.raises(ValueError, match="distinct"):
        TimingPreferences(timezone="UTC", windows=[
            AudienceWindow(weekday=0, hour=18), AudienceWindow(weekday=0, hour=18)])


def test_local_vision_packaging_sends_real_frames_and_validates_draft(tmp_path: Path) -> None:
    ffmpeg, _ = executables()
    video = tmp_path / "clip.mp4"
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "testsrc2=size=160x90:rate=10:d=2", "-c:v", "libx264", str(video)],
                   check=True, timeout=20)
    evidence = ClipEvidence(render_path=video, game_name="Example Game", creator_note="",
                            candidate_category="multimodal_moment", candidate_reasons=["Motion and speech"],
                            transcript=[{"at": 0.5, "text": "Watch this", "corrected": True}],
                            event_categories=["high_motion"], corrected_captions=1, omitted_speech=0)
    suggested = MetadataDraft(observed_event="unknown", confidence=0.2,
                              titles=["Example Game gameplay moment"],
                              description="A short moment in Example Game.", tags=["Example Game"])

    def responder(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://127.0.0.1:11434/api/chat"
        payload = json.loads(request.content)
        assert payload["stream"] is False and payload["model"] == "qwen2.5vl:3b"
        assert len(payload["messages"][0]["images"]) == 3
        assert "Watch this" in payload["messages"][0]["content"]
        return httpx.Response(200, json={"message": {"content": suggested.model_dump_json()}})

    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        result = generate_draft(evidence, "qwen2.5vl:3b", client)
    assert result.method == "local_vision_model"
    assert result.draft.titles == suggested.titles
    assert any("uncertain" in warning for warning in result.warnings)


def test_gemini_packaging_uses_failover_and_structured_clip_evidence(tmp_path: Path) -> None:
    ffmpeg, _ = executables()
    video = tmp_path / "clip.mp4"
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "testsrc2=size=160x90:rate=10:d=2", "-c:v", "libx264", str(video)],
                   check=True, capture_output=True, timeout=20)
    evidence = ClipEvidence(render_path=video, game_name="Example Game", creator_note="",
                            candidate_category="multimodal_moment", candidate_reasons=["Motion and speech"],
                            transcript=[{"at": 0.5, "text": "Watch this", "corrected": True}],
                            event_categories=["high_motion"], corrected_captions=1, omitted_speech=0)
    first_key, second_key = "AIza" + "A" * 35, "AIza" + "B" * 35
    key_file = tmp_path / "keys.txt"
    key_file.write_text(f"{first_key}\n{second_key}\n", encoding="utf-8")
    used = []

    def respond(request: httpx.Request) -> httpx.Response:
        used.append(request.headers["x-goog-api-key"])
        payload = json.loads(request.content)
        assert len(payload["contents"][0]["parts"]) == 4
        assert "Watch this" in payload["contents"][0]["parts"][0]["text"]
        assert payload["generationConfig"]["maxOutputTokens"] == 2048
        if len(used) == 1:
            return httpx.Response(503, json={"error": {"status": "UNAVAILABLE"}})
        return httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"text": MetadataDraft(observed_event="unknown", confidence=0.1,
                titles=["Example Game Game gameplay moment"], description="A moment in Example Game.",
                tags=["Example Game"]).model_dump_json()}]}}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        gemini = GeminiJsonClient("gemini-3.6-flash", key_file, client)
        result = generate_draft(evidence, "unused-local-model", gemini=gemini)
    assert used == [first_key, second_key]
    assert result.method == "gemini_vision_model"
    assert result.model == "gemini-3.6-flash"
    assert result.draft.titles == ["Example Game gameplay moment"]
    assert any("Repeated adjacent" in item for item in result.warnings)
    assert first_key not in result.model_dump_json()


def test_packaging_queue_requires_qc_and_is_idempotent(tmp_path: Path, monkeypatch) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / "render.mp4").write_bytes(b"render")
    engine = make_engine(f"sqlite:///{tmp_path / 'packaging.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            stream = StreamJob(source=StreamSource(source_uri="owned.mp4", platform="local_file", capabilities={}),
                               state="COMPLETED", settings={})
            candidate = ClipCandidate(job=stream, start_seconds=0, end_seconds=20, category="moment")
            version = EditVersion(project=ClipProject(candidate=candidate, title="Moment"), version_number=1,
                                  edl=EditDecisionList(schema_version=1, timeline={}))
            session.add(version)
            session.flush()
            render = RenderJob(edit_version_id=version.id, state="COMPLETED")
            session.add(render)
            session.flush()
            asset = RenderAsset(render_job_id=render.id, relative_path="render.mp4", profile={})
            session.add(asset)
            session.flush()
            quality = QualityReport(render_asset_id=asset.id, passed=False, results={})
            session.add(quality)
            render_id = render.id
        monkeypatch.setattr(app.state, "sessions", sessions, raising=False)
        monkeypatch.setattr(publish_api, "get_settings", lambda: Settings(storage_dir=storage))
        request = Request({"type": "http", "app": app})
        with pytest.raises(HTTPException) as blocked:
            publish_api.queue_packaging_draft(request, render_id, publish_api.PackagingRequest())
        assert blocked.value.status_code == 409
        with sessions.begin() as session:
            session.scalar(select(QualityReport)).passed = True
        first = publish_api.queue_packaging_draft(request, render_id,
            publish_api.PackagingRequest(game_name="Example Game"))
        second = publish_api.queue_packaging_draft(request, render_id,
            publish_api.PackagingRequest(game_name="Example Game"))
        assert first.id == second.id and first.state == "QUEUED"
        with sessions() as session:
            assert len(list(session.scalars(select(PackagingJob)))) == 1
    finally:
        engine.dispose()


def test_channel_insights_reads_only_public_examples(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("app.packaging.insights.access_token", lambda settings, client: "test-token")

    def responder(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer test-token"
        if request.url.host == "youtubeanalytics.googleapis.com":
            assert request.url.params["dimensions"] == "video"
            return httpx.Response(200, json={"rows": [["public00001", 100, 70.5],
                                                    ["private0001", 200, 90.0]]})
        return httpx.Response(200, json={"items": [
            {"id": "public00001", "snippet": {"title": "A public short"},
             "status": {"privacyStatus": "public"}},
            {"id": "private0001", "snippet": {"title": "A private test"},
             "status": {"privacyStatus": "private"}},
        ]})

    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        insights = fetch_channel_insights(Settings(storage_dir=tmp_path), client)
    assert insights.available and len(insights.examples) == 1
    assert insights.examples[0].title == "A public short"
    assert insights.examples[0].average_view_percentage == 70.5


def test_public_schedule_preserves_status_and_requires_matching_channel() -> None:
    publish_at = datetime(2026, 11, 23, 14, tzinfo=timezone.utc)
    seen = []

    def responder(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"items": [{
                "id": "abcdefghijk", "snippet": {"channelId": "owner"},
                "status": {"privacyStatus": "private", "license": "youtube", "embeddable": False},
            }]})
        body = json.loads(request.content)
        assert body["status"]["privacyStatus"] == "private"
        assert body["status"]["license"] == "youtube"
        assert body["status"]["embeddable"] is False
        assert body["status"]["publishAt"] == publish_at.isoformat()
        return httpx.Response(200, json={"id": "abcdefghijk", "status": body["status"]})

    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        item = schedule_public_video(client, "token", "abcdefghijk", "owner", publish_at)
        assert item["status"]["publishAt"] == publish_at.isoformat()
        with pytest.raises(ValueError, match="different channel"):
            schedule_public_video(client, "token", "abcdefghijk", "other", publish_at)
    assert len(seen) == 3  # The mismatched channel never reaches the update call.
