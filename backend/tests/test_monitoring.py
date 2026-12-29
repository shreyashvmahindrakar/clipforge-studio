import os
from pathlib import Path
import time

from fastapi import Request

from app.config import Settings
from app.database.models import (Base, ClipCandidate, ClipProject, EditDecisionList, EditVersion,
                                 RenderJob, StreamJob, StreamSource)
from app.database.session import make_engine, make_session_factory
from app.main import app
from app.monitoring import system


def test_metrics_and_prune_only_stale_regenerable_render_files(tmp_path: Path, monkeypatch) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    engine = make_engine(f"sqlite:///{tmp_path / 'system.db'}")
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
            finished = RenderJob(edit_version_id=version.id, state="COMPLETED")
            active = RenderJob(edit_version_id=version.id, state="RUNNING")
            session.add_all([finished, active])
            session.flush()
            candidate_id = candidate.id
            stream_id = stream.id
            finished_id, active_id = finished.id, active.id
        stale = storage / "streams" / stream_id / "exports" / candidate_id / finished_id / "source.part.mp4"
        running = storage / "streams" / stream_id / "exports" / candidate_id / active_id / "render.part.mp4"
        unrelated = storage / "streams" / stream_id / "exports" / candidate_id / finished_id / "render.mp4"
        for path in (stale, running, unrelated):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"123456")
            os.utime(path, (time.time() - 90_000, time.time() - 90_000))
        monkeypatch.setattr(app.state, "sessions", sessions, raising=False)
        monkeypatch.setattr(system, "get_settings", lambda: Settings(storage_dir=storage))
        monkeypatch.setattr(system, "_workers", lambda: {"stream": 0, "analysis": 0,
                                                          "render": 1, "publish": 0})
        request = Request({"type": "http", "app": app})
        metrics = system.system_metrics(request)
        assert metrics["states"]["capture"]["COMPLETED"] == 1
        assert metrics["states"]["render"]["RUNNING"] == 1
        assert metrics["project_storage_bytes"] >= 18
        preview = system.prune_render_temporaries(request, system.PruneRequest())
        assert preview["file_count"] == 1 and stale.exists()
        removed = system.prune_render_temporaries(request, system.PruneRequest(confirm=True))
        assert removed["file_count"] == 1 and not stale.exists()
        assert running.exists() and unrelated.exists()
    finally:
        engine.dispose()
