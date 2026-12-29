from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import os
import shutil
import socket
import subprocess
import threading
import time
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database.models import Base, CaptureSegment, StreamJob
from app.database.session import make_engine, make_session_factory
from app.ingestion.hls_mirror import parse_media_playlist
from app.ingestion.jobs import create_job
from app.ingestion.media_tools import executables
from app.ingestion.safe_http import RemoteSourceError, _resolved_address, validate_hls_url
from app.workers.stream_worker import StreamWorker


def test_hls_manifest_and_url_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLIPFORGE_SOURCE_HOSTS", "video.example")
    get_settings.cache_clear()
    try:
        assert validate_hls_url("https://video.example/live.m3u8")[0] == "video.example"
        with pytest.raises(RemoteSourceError):
            validate_hls_url("https://127.0.0.1/live.m3u8")
        with pytest.raises(RemoteSourceError):
            validate_hls_url("http://video.example/live.m3u8")
        monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))])
        with pytest.raises(RemoteSourceError):
            _resolved_address("video.example", 443)
        with pytest.raises(RemoteSourceError):
            parse_media_playlist("#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"key\"", "https://video.example/live.m3u8")
        with pytest.raises(RemoteSourceError):
            parse_media_playlist("#EXTM3U\n#EXT-X-DISCONTINUITY\n", "https://video.example/live.m3u8")
    finally:
        get_settings.cache_clear()


@pytest.mark.skipif(os.environ.get("CLIPFORGE_RUN_NETWORK_TESTS") != "1", reason="Requires loopback socket permission")
def test_direct_hls_http_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = Path(__file__).resolve().parents[2]
    test_root = (repo / "storage" / "test_sources").resolve()
    source_dir = test_root / uuid4().hex
    run_root = (repo / "storage" / "test_runs").resolve()
    storage_dir = run_root / uuid4().hex
    source_dir.mkdir(parents=True)
    storage_dir.mkdir(parents=True)
    server = None
    engine = None
    try:
        ffmpeg, _ = executables()
        playlist = source_dir / "recording.m3u8"
        result = subprocess.run([
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
            "-i", "testsrc2=size=160x90:rate=25", "-t", "4", "-c:v", "libx264", "-g", "25",
            "-f", "hls", "-hls_time", "1", "-hls_list_size", "0", str(playlist),
        ], capture_output=True, text=True, timeout=30, check=False)
        assert result.returncode == 0, result.stderr
        playlist.write_text(playlist.read_text().replace("#EXT-X-ENDLIST", ""))
        handler = partial(SimpleHTTPRequestHandler, directory=str(source_dir))
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/recording.m3u8"
        monkeypatch.setenv("CLIPFORGE_SOURCE_HOSTS", "127.0.0.1")
        monkeypatch.setenv("CLIPFORGE_ALLOW_PRIVATE_TEST_SOURCES", "true")
        monkeypatch.setenv("CLIPFORGE_STORAGE_DIR", str(storage_dir))
        monkeypatch.setenv("CLIPFORGE_SEGMENT_SECONDS", "2")
        monkeypatch.setenv("CLIPFORGE_MIN_FREE_GB", "0")
        get_settings.cache_clear()
        db = tmp_path / "hls.db"
        engine = make_engine(f"sqlite:///{db}")
        Base.metadata.create_all(engine)
        sessions = make_session_factory(engine)
        with sessions.begin() as session:
            job_id = create_job(session, url, True).id
        worker = StreamWorker(sessions, storage_dir)
        capture_thread = threading.Thread(target=worker.run_once, daemon=True)
        capture_thread.start()
        deadline = time.monotonic() + 15
        state = "CREATED"
        while time.monotonic() < deadline:
            with sessions() as session:
                state = session.get(StreamJob, job_id).state
            if state == "CAPTURING":
                break
            time.sleep(0.2)
        assert state == "CAPTURING"
        playlist.write_text(playlist.read_text() + "#EXT-X-ENDLIST\n")
        capture_thread.join(timeout=20)
        assert not capture_thread.is_alive()
        with sessions() as session:
            job = session.get(StreamJob, job_id)
            assert job.state == "DRAINING", job.last_error
            assert job.source.capabilities["platform"] == "direct_hls"
            assert job.source.capabilities["is_live"] is True
            assert len(session.scalars(select(CaptureSegment).where(CaptureSegment.job_id == job_id)).all()) >= 1
    finally:
        if server:
            server.shutdown()
            server.server_close()
        if engine:
            engine.dispose()
        get_settings.cache_clear()
        if source_dir.resolve().is_relative_to(test_root):
            shutil.rmtree(source_dir)
        if storage_dir.resolve().is_relative_to(run_root):
            shutil.rmtree(storage_dir)
