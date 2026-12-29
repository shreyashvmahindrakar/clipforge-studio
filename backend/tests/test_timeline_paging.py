from pathlib import Path

from fastapi.testclient import TestClient

from app.database.models import Base, CaptureSegment, StreamEvent, StreamJob, StreamSource, TranscriptSegment, utc_now
from app.database.session import make_engine, make_session_factory
from app.main import app


def test_timeline_queries_page_and_filter_in_database(tmp_path: Path, monkeypatch) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'timeline.db'}")
    Base.metadata.create_all(engine)
    sessions = make_session_factory(engine)
    try:
        with sessions.begin() as session:
            source = StreamSource(source_uri="owned.mp4", platform="local_file", capabilities={})
            job = StreamJob(source=source, state="COMPLETED", settings={})
            session.add(job)
            session.flush()
            for index in range(5):
                session.add(StreamEvent(job_id=job.id, start_seconds=index, end_seconds=index + 0.5,
                                        category="motion", evidence={"index": index}))
                session.add(TranscriptSegment(job_id=job.id, start_seconds=index, end_seconds=index + 0.5,
                                              text=f"word {index}", words=[]))
                session.add(CaptureSegment(job_id=job.id, sequence=index + 1, relative_path=f"{index}.ts",
                                           capture_started_at=utc_now(), analysis_state="COMPLETED"))
            job_id = job.id
        monkeypatch.setattr(app.state, "sessions", sessions, raising=False)
        client = TestClient(app, base_url="http://127.0.0.1:8765")
        events = client.get(f"/api/jobs/{job_id}/events?offset=1&limit=2").json()
        assert [item["evidence"]["index"] for item in events] == [1, 2]
        recent = client.get(f"/api/jobs/{job_id}/events?order=desc&limit=2").json()
        assert [item["evidence"]["index"] for item in recent] == [4, 3]
        window = client.get(f"/api/jobs/{job_id}/events?start=2&end=4").json()
        assert [item["evidence"]["index"] for item in window] == [2, 3]
        speech = client.get(f"/api/jobs/{job_id}/transcript?q=word&offset=2&limit=2").json()
        assert [item["text"] for item in speech] == ["word 2", "word 3"]
        segments = client.get(f"/api/jobs/{job_id}/segments?order=desc&limit=2").json()
        assert [item["sequence"] for item in segments] == [5, 4]
        summary = client.get(f"/api/jobs/{job_id}/analysis-summary").json()
        assert summary == {"total_segments": 5, "completed": 5, "failed": 0, "pending": 0, "running": 0}
        assert client.get(f"/api/jobs/{job_id}/events?limit=501").status_code == 422
    finally:
        engine.dispose()
