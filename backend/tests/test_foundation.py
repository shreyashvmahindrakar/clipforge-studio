from pathlib import Path
import os
import subprocess
import sys

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import inspect, select

from app.config import Settings
from app.database.models import Base, StreamJob, StreamSource
from app.database.session import make_engine, make_session_factory
from app.main import app, capabilities, health


def test_config_rejects_external_bind_and_unsupported_database() -> None:
    with pytest.raises(ValidationError):
        Settings(api_host="0.0.0.0")
    with pytest.raises(ValidationError):
        Settings(database_url="mysql://localhost/clipforge")


def test_initial_migration_and_relationships(tmp_path: Path) -> None:
    db_path = tmp_path / "clipforge.db"
    env = dict(os.environ, CLIPFORGE_DATABASE_URL=f"sqlite:///{db_path}")
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    engine = make_engine(f"sqlite:///{db_path}")
    try:
        assert set(Base.metadata.tables).issubset(set(inspect(engine).get_table_names()))
        Session = make_session_factory(engine)
        with Session.begin() as session:
            source = StreamSource(source_uri="file:///sample.mp4", platform="local", capabilities={})
            session.add(source)
            session.flush()
            session.add(StreamJob(source_id=source.id, state="CREATED", settings={}))
        with Session() as session:
            assert session.scalar(select(StreamJob)).source.platform == "local"
    finally:
        engine.dispose()


def test_api_health_reads_migrated_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "api.db"
    env = dict(os.environ, CLIPFORGE_DATABASE_URL=f"sqlite:///{db_path}")
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parents[2], env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    monkeypatch.setattr(app.state, "engine", make_engine(f"sqlite:///{db_path}"), raising=False)
    try:
        assert health().status == "ok"
        assert capabilities().phase == 7
    finally:
        app.state.engine.dispose()


def test_api_health_rejects_stale_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'stale.db'}")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        connection.exec_driver_sql("INSERT INTO alembic_version (version_num) VALUES ('e2933c198742')")
    monkeypatch.setattr(app.state, "engine", engine, raising=False)
    try:
        with pytest.raises(HTTPException) as error:
            health()
        assert error.value.status_code == 503
        assert "migration required" in error.value.detail
    finally:
        engine.dispose()

