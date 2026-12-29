from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.database.models import (Base, ClipCandidate, ClipProject, ConnectedAccount,
                                 EditDecisionList, EditVersion, PublishingJob, QualityReport, RenderAsset,
                                 RenderJob, StreamJob, StreamSource)
from app.database.session import make_engine, make_session_factory
from app.main import app
from app.publishing import api as publish_api
from app.publishing.credentials import protect, read_secret
from app.publishing.upload import UncertainUploadError, upload_video
from app.publishing.youtube import YoutubeError, begin_oauth, finish_oauth
from app.publishing.jobs import queue_after_qc
from app.workers import publish_worker


def test_desktop_oauth_pkce_state_channel_and_dpapi(tmp_path: Path) -> None:
    config = tmp_path / "client.json"
    config.write_text('{"installed":{"client_id":"client-id","client_secret":"client-secret"}}', encoding="utf-8")
    settings = Settings(storage_dir=tmp_path, youtube_client_secrets_file=config)
    url = begin_oauth(settings)
    params = parse_qs(urlsplit(url).query)
    assert params["code_challenge_method"] == ["S256"]
    assert params["access_type"] == ["offline"]
    assert params["prompt"] == ["consent"]
    assert "youtube.upload" in params["scope"][0]
    requests = []

    def responder(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "access-secret", "refresh_token": "refresh-secret"})
        return httpx.Response(200, json={"items": [{"id": "channel123", "snippet": {"title": "My channel"}}]})

    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        with pytest.raises(YoutubeError, match="state mismatch"):
            finish_oauth(settings, "wrong", "code", client)
        assert requests == []
        channel_id, title, ref = finish_oauth(settings, params["state"][0], "code", client)
    assert (channel_id, title, ref) == ("channel123", "My channel", "credentials/youtube.refresh.dpapi")
    assert read_secret(tmp_path / ref) == "refresh-secret"
    assert b"refresh-secret" not in (tmp_path / ref).read_bytes()
    assert not (tmp_path / "credentials/youtube.pending.dpapi").exists()


def test_resumable_upload_starts_and_resumes_without_duplicate(tmp_path: Path) -> None:
    media = tmp_path / "render.mp4"
    media.write_bytes(b"abcdefghijkl")
    session_url = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=abc"
    calls = []

    def responder(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "POST":
            assert request.url.params["notifySubscribers"] == "false"
            assert b'"privacyStatus":"private"' in request.content
            return httpx.Response(200, headers={"Location": session_url})
        if request.headers.get("Content-Range") == "bytes */12":
            return httpx.Response(308, headers={"Range": "bytes=0-3"})
        assert request.headers["Content-Range"] == "bytes 4-11/12"
        assert request.content == b"efghijkl"
        return httpx.Response(201, json={"id": "abcdefghijk"})

    sessions, offsets = [], []
    with httpx.Client(transport=httpx.MockTransport(responder), follow_redirects=False) as client:
        result = upload_video(client, "access", media, {"title": "Title", "description": "", "tags": []},
                              "private", False, None, sessions.append, offsets.append)
    assert result == "abcdefghijk"
    assert sessions == [session_url]
    assert offsets == [4, 12]
    assert len(calls) == 3

    def expired(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(expired)) as client:
        with pytest.raises(UncertainUploadError, match="duplicate"):
            upload_video(client, "access", media, {"title": "Title"}, "private", False,
                         session_url, lambda _: None, lambda _: None)


def test_publish_queue_requires_qc_approval_and_enforces_policy(tmp_path: Path, monkeypatch) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / "render.mp4").write_bytes(b"render")
    engine = make_engine(f"sqlite:///{tmp_path / 'publish.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            source = StreamSource(source_uri="owned.mp4", platform="local_file", capabilities={})
            stream = StreamJob(source=source, state="COMPLETED", settings={})
            candidate = ClipCandidate(job=stream, start_seconds=0, end_seconds=20, category="moment")
            project = ClipProject(candidate=candidate, title="Moment")
            edl = EditDecisionList(schema_version=1, timeline={})
            version = EditVersion(project=project, version_number=1, edl=edl)
            session.add(version)
            session.flush()
            render = RenderJob(edit_version_id=version.id, state="COMPLETED")
            session.add(render)
            session.flush()
            asset = RenderAsset(render_job_id=render.id, relative_path="render.mp4", profile={})
            session.add(asset)
            session.flush()
            session.add(QualityReport(render_asset_id=asset.id, passed=True, results={}))
            session.add(ConnectedAccount(provider="youtube", account_label="My channel",
                                         external_id="channel123", enabled=True,
                                         policy="PRIVATE_ONLY", daily_limit=3))
            render_id = render.id
            project_id = project.id
        monkeypatch.setattr(app.state, "sessions", sessions, raising=False)
        monkeypatch.setattr(publish_api, "get_settings", lambda: Settings(storage_dir=storage))
        request = Request({"type": "http", "app": app})
        with pytest.raises(HTTPException) as approval:
            publish_api.queue_youtube_publish(request, render_id, publish_api.PublishRequest(title="Title"))
        assert approval.value.status_code == 422
        with pytest.raises(HTTPException) as policy:
            publish_api.queue_youtube_publish(request, render_id, publish_api.PublishRequest(
                title="Title", privacy_status="public", approved_for_external_upload=True))
        assert policy.value.status_code == 409
        payload = publish_api.PublishRequest(title="Title", approved_for_external_upload=True)
        first = publish_api.queue_youtube_publish(request, render_id, payload)
        second = publish_api.queue_youtube_publish(request, render_id, payload)
        assert first.id == second.id and first.state == "QUEUED"
        with sessions() as session:
            assert len(list(session.scalars(select(PublishingJob)))) == 1
        with pytest.raises(HTTPException) as public_policy:
            publish_api.update_youtube_policy(request, publish_api.PolicyRequest(policy="AUTO_PUBLIC"))
        assert public_policy.value.status_code == 422
        enabled = publish_api.update_youtube_policy(request, publish_api.PolicyRequest(
            policy="AUTO_PUBLIC", acknowledge_auto_public=True))
        assert enabled.policy == "AUTO_PUBLIC"
        with sessions.begin() as session:
            job = session.get(PublishingJob, first.id)
            job.state = "NEEDS_REVIEW"
            job.upload_session_blob = protect("https://www.googleapis.com/upload/youtube/v3/videos?upload_id=old")
        with pytest.raises(HTTPException) as uncertain:
            publish_api.retry_youtube_publishing_job(request, first.id, publish_api.RetryPublishRequest())
        assert uncertain.value.status_code == 422
        retried = publish_api.retry_youtube_publishing_job(request, first.id,
            publish_api.RetryPublishRequest(confirmed_no_remote_duplicate=True))
        assert retried.state == "QUEUED"
        with sessions() as session:
            assert session.get(PublishingJob, first.id).upload_session_blob is None
        with sessions.begin() as session:
            version2 = EditVersion(project_id=project_id, version_number=2,
                                   edl=EditDecisionList(schema_version=1, timeline={}))
            session.add(version2)
            session.flush()
            render2 = RenderJob(edit_version_id=version2.id, state="COMPLETED")
            session.add(render2)
            session.flush()
            asset2 = RenderAsset(render_job_id=render2.id, relative_path="render.mp4", profile={})
            session.add(asset2)
            session.flush()
            session.add(QualityReport(render_asset_id=asset2.id, passed=True, results={}))
            render2_id = render2.id
        with pytest.raises(HTTPException) as duplicate_version:
            publish_api.queue_youtube_publish(request, render2_id, payload)
        assert duplicate_version.value.status_code == 409
        another = publish_api.queue_youtube_publish(request, render2_id,
            publish_api.PublishRequest(title="New version", approved_for_external_upload=True,
                                       allow_additional_version=True))
        assert another.id != first.id
    finally:
        engine.dispose()


def test_local_api_rejects_cross_site_writes_and_rebound_hosts() -> None:
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    assert client.get("/api/capabilities").status_code == 200
    assert client.post("/api/youtube/connect", headers={"Origin": "https://attacker.example"}).status_code == 403
    assert client.get("/api/capabilities", headers={"Host": "attacker.example"}).status_code == 403


def test_auto_unlisted_policy_queues_once_after_qc(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'auto.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            source = StreamSource(source_uri="owned.mp4", platform="local_file", capabilities={})
            stream = StreamJob(source=source, state="COMPLETED", settings={})
            candidate = ClipCandidate(job=stream, start_seconds=0, end_seconds=20, category="moment")
            project = ClipProject(candidate=candidate, title="Moment")
            version = EditVersion(project=project, version_number=1,
                                  edl=EditDecisionList(schema_version=1, timeline={}))
            session.add(version)
            session.flush()
            render = RenderJob(edit_version_id=version.id, state="COMPLETED")
            session.add(render)
            session.flush()
            asset = RenderAsset(render_job_id=render.id, relative_path="render.mp4", profile={})
            session.add(asset)
            session.add(ConnectedAccount(provider="youtube", account_label="My channel",
                                         external_id="channel123", credential_ref="credentials/youtube.refresh.dpapi",
                                         enabled=True, policy="AUTO_UNLISTED", daily_limit=3))
            session.flush()
            first = queue_after_qc(session, render, asset)
            second = queue_after_qc(session, render, asset)
            assert first.id == second.id
            assert first.privacy_status == "unlisted"
            version2 = EditVersion(project_id=project.id, version_number=2,
                                   edl=EditDecisionList(schema_version=1, timeline={}))
            session.add(version2)
            session.flush()
            render2 = RenderJob(edit_version_id=version2.id, state="COMPLETED")
            session.add(render2)
            session.flush()
            asset2 = RenderAsset(render_job_id=render2.id, relative_path="render2.mp4", profile={})
            session.add(asset2)
            session.flush()
            assert queue_after_qc(session, render2, asset2) is None
        with sessions() as session:
            assert len(list(session.scalars(select(PublishingJob)))) == 1
    finally:
        engine.dispose()


def test_publish_worker_resumes_after_transient_failure(tmp_path: Path, monkeypatch) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / "render.mp4").write_bytes(b"abcdefghijkl")
    engine = make_engine(f"sqlite:///{tmp_path / 'worker.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    session_url = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=resume"
    try:
        with sessions.begin() as session:
            source = StreamSource(source_uri="owned.mp4", platform="local_file", capabilities={})
            stream = StreamJob(source=source, state="COMPLETED", settings={})
            candidate = ClipCandidate(job=stream, start_seconds=0, end_seconds=20, category="moment")
            project = ClipProject(candidate=candidate, title="Moment")
            version = EditVersion(project=project, version_number=1,
                                  edl=EditDecisionList(schema_version=1, timeline={}))
            session.add(version)
            session.flush()
            render = RenderJob(edit_version_id=version.id, state="COMPLETED")
            session.add(render)
            session.flush()
            asset = RenderAsset(render_job_id=render.id, relative_path="render.mp4", profile={})
            session.add(asset)
            session.flush()
            job = PublishingJob(render_asset_id=asset.id, destination="youtube", state="QUEUED",
                                idempotency_key="worker-test", metadata_json={"title": "Title"},
                                privacy_status="private")
            session.add(job)
            session.flush()
            job_id = job.id
        attempts = {"post": 0, "chunk": 0}

        def responder(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                attempts["post"] += 1
                return httpx.Response(200, headers={"Location": session_url})
            if request.method == "GET":
                return httpx.Response(200, json={"items": [{"status": {"uploadStatus": "processed"}}]})
            if request.headers.get("Content-Range") == "bytes */12":
                return httpx.Response(308)
            attempts["chunk"] += 1
            if attempts["chunk"] == 1:
                return httpx.Response(503)
            return httpx.Response(201, json={"id": "abcdefghijk"})

        original_client = httpx.Client
        monkeypatch.setattr(publish_worker.httpx, "Client",
                            lambda **kwargs: original_client(transport=httpx.MockTransport(responder), **kwargs))
        monkeypatch.setattr(publish_worker, "access_token", lambda settings, client: "access")
        monkeypatch.setattr(publish_worker, "get_settings", lambda: Settings(storage_dir=storage))
        worker = publish_worker.PublishWorker(sessions, storage)
        assert worker.run_once()
        with sessions.begin() as session:
            saved = session.get(PublishingJob, job_id)
            assert saved.state == "RETRY"
            assert saved.upload_session_blob and session_url not in saved.upload_session_blob
            saved.next_attempt_at = None
        assert worker.run_once()
        with sessions() as session:
            saved = session.get(PublishingJob, job_id)
            assert saved.state == "COMPLETED" and saved.bytes_uploaded == 12
            assert saved.upload_session_blob is None
            assert attempts == {"post": 1, "chunk": 2}
            assert session.scalar(select(publish_api.PublishedVideo)).remote_id == "abcdefghijk"
    finally:
        engine.dispose()
