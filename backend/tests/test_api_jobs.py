import os
from pathlib import Path
import subprocess
import sys

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.config import get_settings
from app.core.geometry import Region
from app.database.models import AuditLog, StreamJob
from app.database.session import make_engine, make_session_factory
from app.main import (CreateJobRequest, LayoutRequest, UpdateJobSettingsRequest, app, calibrate_layout,
                      command_stream_job, create_stream_job, get_clip_candidates, get_layout,
                      get_stream_jobs, get_stream_segments, update_stream_job_settings)


def test_job_api_requires_rights_and_persists_control(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "owned.mp4"
    source.write_bytes(b"source exists; worker will probe it later")
    db = tmp_path / "api.db"
    env = dict(os.environ, CLIPFORGE_DATABASE_URL=f"sqlite:///{db}")
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parents[2], env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    monkeypatch.setenv("CLIPFORGE_DATABASE_URL", f"sqlite:///{db}")
    monkeypatch.setenv("CLIPFORGE_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("CLIPFORGE_MIN_FREE_GB", "0")
    get_settings.cache_clear()

    engine = make_engine(f"sqlite:///{db}")
    monkeypatch.setattr(app.state, "sessions", make_session_factory(engine), raising=False)
    try:
        with pytest.raises(HTTPException) as denied:
            create_stream_job(CreateJobRequest(source_uri=str(source), rights_confirmed=False))
        assert denied.value.status_code == 422
        created = create_stream_job(CreateJobRequest(source_uri=str(source), rights_confirmed=True,
                                                     candidate_min_seconds=30, candidate_max_seconds=45))
        assert created.state == "CREATED"
        assert created.candidate_min_seconds == 30 and created.candidate_max_seconds == 45
        with pytest.raises(HTTPException) as invalid:
            update_stream_job_settings(created.id, UpdateJobSettingsRequest(candidate_min_seconds=50))
        assert invalid.value.status_code == 422
        adjusted = update_stream_job_settings(created.id, UpdateJobSettingsRequest(
            candidate_min_seconds=35, candidate_max_seconds=40, auto_render_limit=0,
            source_retention_days=60))
        assert (adjusted.candidate_min_seconds, adjusted.candidate_max_seconds, adjusted.auto_render_limit) == (35, 40, 0)
        assert adjusted.source_retention_days == 60
        assert len(get_stream_jobs()) == 1
        assert get_clip_candidates(created.id) == []
        assert get_layout(created.id).facecam_region is None
        region = Region(x=0.7, y=0.05, width=0.2, height=0.25)
        calibrated = calibrate_layout(created.id, LayoutRequest(facecam_region=region,
                                                                protected_regions=[Region(x=0, y=0.75, width=0.2, height=0.2)]))
        assert calibrated.user_confirmed and calibrated.facecam_region == region
        assert len(get_layout(created.id).protected_regions) == 1
        assert command_stream_job(created.id, "stop").state == "STOPPED"
        with pytest.raises(HTTPException) as finalised:
            update_stream_job_settings(created.id, UpdateJobSettingsRequest(auto_render_limit=5))
        assert finalised.value.status_code == 409
        assert get_stream_segments(created.id) == []
        with app.state.sessions() as session:
            assert session.scalar(select(StreamJob)).state == "STOPPED"
            assert {item.action for item in session.scalars(select(AuditLog))} >= {
                "calibrate_layout", "update_stream_settings"}
    finally:
        engine.dispose()
        get_settings.cache_clear()
