from pathlib import Path

import pytest

from app.config import get_settings
from app.database.models import Base
from app.database.session import make_engine, make_session_factory
from app.ingestion.jobs import create_job
from app.ingestion.sources import SourceError
from app.ingestion.youtube import YouTubeSourceAdapter, canonical_youtube_url
from app.ingestion import youtube as youtube_module


VIDEO = "https://r1---sn.googlevideo.com/videoplayback?itag=299&expire=123"
AUDIO = "https://r1---sn.googlevideo.com/videoplayback?itag=140&expire=123"


def test_youtube_url_is_canonical_and_rejects_other_pages() -> None:
    assert canonical_youtube_url("https://www.youtube.com/live/irNhWMG560k?si=tracking") == (
        "https://www.youtube.com/watch?v=irNhWMG560k")
    assert canonical_youtube_url("https://youtu.be/irNhWMG560k") == (
        "https://www.youtube.com/watch?v=irNhWMG560k")
    for source in ("http://www.youtube.com/watch?v=irNhWMG560k",
                   "https://www.youtube.com.evil.test/watch?v=irNhWMG560k",
                   "https://www.youtube.com/channel/something",
                   "https://www.youtube.com/watch?v=bad"):
        with pytest.raises(SourceError):
            canonical_youtube_url(source)


def test_youtube_probe_keeps_signed_playback_urls_out_of_job_record(tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    info = {"id": "irNhWMG560k", "availability": "public", "live_status": "was_live",
            "duration": 120, "formats": [
                {"url": VIDEO, "protocol": "https", "format_id": "299", "vcodec": "avc1.64002A",
                 "acodec": "none", "height": 1080, "fps": 60},
                {"url": AUDIO, "protocol": "https", "format_id": "140", "vcodec": "none",
                 "acodec": "mp4a.40.2", "tbr": 128},
            ]}
    monkeypatch.setattr(YouTubeSourceAdapter, "_extract", staticmethod(lambda _source: info))
    adapter = YouTubeSourceAdapter()
    source = "https://www.youtube.com/live/irNhWMG560k?si=tracking"
    probe = adapter.probe(source)
    assert probe.platform == "youtube_vod" and probe.duration_seconds == 120
    assert probe.supports_start_from_beginning and not probe.is_live
    args = adapter.capture_input(source, start_seconds=30)
    assert args == ["-ss", "30.000", "-i", VIDEO, "-ss", "30.000", "-i", AUDIO]
    assert adapter.audio_map == "1:a:0"

    monkeypatch.setenv("CLIPFORGE_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("CLIPFORGE_MIN_FREE_GB", "0")
    get_settings.cache_clear()
    engine = make_engine(f"sqlite:///{tmp_path / 'youtube.db'}")
    Base.metadata.create_all(engine)
    try:
        with make_session_factory(engine).begin() as session:
            job = create_job(session, source, rights_confirmed=True)
            assert job.source.source_uri == "https://www.youtube.com/watch?v=irNhWMG560k"
            assert job.source.platform == "youtube"
            assert "expire=" not in job.source.source_uri
    finally:
        engine.dispose()
        get_settings.cache_clear()


def test_youtube_probe_rejects_untrusted_media_and_unplayable_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    info = {"id": "irNhWMG560k", "availability": "public", "live_status": "was_live",
            "formats": [{"url": "https://127.0.0.1/video", "protocol": "https", "format_id": "96",
                         "vcodec": "avc1.640020", "acodec": "mp4a.40.2", "height": 720}]}
    monkeypatch.setattr(YouTubeSourceAdapter, "_extract", staticmethod(lambda _source: info))
    with pytest.raises(SourceError, match="playback origin"):
        YouTubeSourceAdapter().probe("https://www.youtube.com/watch?v=irNhWMG560k")
    info["live_status"] = "is_upcoming"
    with pytest.raises(SourceError, match="not playable yet"):
        YouTubeSourceAdapter().probe("https://www.youtube.com/watch?v=irNhWMG560k")


def test_youtube_live_probe_requires_aligned_hls_audio(monkeypatch: pytest.MonkeyPatch) -> None:
    info = {"id": "irNhWMG560k", "availability": "public", "live_status": "is_live",
            "formats": [
                {"url": VIDEO, "protocol": "m3u8_native", "format_id": "96",
                 "vcodec": "avc1.640020", "acodec": "none", "height": 720},
                {"url": AUDIO, "protocol": "https", "format_id": "140", "vcodec": "none",
                 "acodec": "mp4a.40.2"},
            ]}
    monkeypatch.setattr(YouTubeSourceAdapter, "_extract", staticmethod(lambda _source: info))
    with pytest.raises(SourceError, match="aligned HLS audio"):
        YouTubeSourceAdapter().probe("https://www.youtube.com/watch?v=irNhWMG560k")
    info["formats"][1]["protocol"] = "m3u8_native"
    adapter = YouTubeSourceAdapter()
    probe = adapter.probe("https://www.youtube.com/watch?v=irNhWMG560k")
    assert probe.is_live and probe.platform == "youtube_live"
    assert not probe.supports_start_from_beginning
    assert adapter.capture_input("https://www.youtube.com/watch?v=irNhWMG560k", 30) == (
        ["-i", VIDEO, "-i", AUDIO])


def test_youtube_live_probe_checks_hls_audio_when_codec_metadata_is_missing(
        monkeypatch: pytest.MonkeyPatch) -> None:
    info = {"id": "irNhWMG560k", "availability": "public", "live_status": "is_live",
            "formats": [
                {"url": VIDEO, "protocol": "m3u8_native", "format_id": "312",
                 "vcodec": "avc1.4D402A", "acodec": "none", "height": 1080},
                {"url": AUDIO, "protocol": "m3u8_native", "format_id": "234",
                 "vcodec": "none", "acodec": None, "format_note": "Default, high"},
            ]}
    monkeypatch.setattr(YouTubeSourceAdapter, "_extract", staticmethod(lambda _source: info))
    inspected = []
    monkeypatch.setattr(youtube_module, "_probe_hls_audio_codec",
                        lambda url: inspected.append(url) or True)
    adapter = YouTubeSourceAdapter()
    assert adapter.probe("https://www.youtube.com/watch?v=irNhWMG560k").is_live
    assert adapter.audio_map == "1:a:0" and inspected == [AUDIO]
    monkeypatch.setattr(youtube_module, "_probe_hls_audio_codec", lambda _url: False)
    with pytest.raises(SourceError, match="no supported AAC"):
        YouTubeSourceAdapter().probe("https://www.youtube.com/watch?v=irNhWMG560k")
