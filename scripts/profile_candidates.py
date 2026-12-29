"""Reproducible synthetic profile of incremental versus full candidate selection."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from sqlalchemy import select


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.database.models import Base, CaptureSegment, ClipCandidate, StreamEvent, StreamJob, StreamSource  # noqa: E402
from app.database.session import make_engine, make_session_factory  # noqa: E402
from app.intelligence.candidates import generate_candidates  # noqa: E402


def main() -> None:
    count = 1000
    with TemporaryDirectory(prefix="clipforge-profile-") as directory:
        engine = make_engine(f"sqlite:///{Path(directory) / 'profile.db'}")
        Base.metadata.create_all(engine)
        sessions = make_session_factory(engine)
        try:
            with sessions.begin() as session:
                job = StreamJob(source=StreamSource(source_uri="synthetic", platform="local_file",
                                                    capabilities={}), state="CAPTURING", settings={})
                session.add(job)
                session.flush()
                job_id = job.id
                now = datetime.now(timezone.utc)
                for index in range(count):
                    start = index * 30.0
                    session.add(CaptureSegment(job_id=job_id, sequence=index + 1,
                                               relative_path=f"synthetic/{index:06d}.ts",
                                               source_start_seconds=start, duration_seconds=30,
                                               capture_started_at=now, analysis_state="COMPLETED"))
                    session.add(StreamEvent(job_id=job_id, start_seconds=start + 12,
                                            end_seconds=start + 14, category="high_motion",
                                            evidence={"score": 0.3}))
                    session.add(StreamEvent(job_id=job_id, start_seconds=start + 12,
                                            end_seconds=start + 14, category="audio_peak",
                                            evidence={"rms": 0.4}))
            with sessions.begin() as session:
                recent_start = (count - 1) * 30.0
                begin = perf_counter()
                recent = generate_candidates(session, job_id, recent_start=recent_start)
                recent_seconds = perf_counter() - begin
            with sessions.begin() as session:
                begin = perf_counter()
                full = generate_candidates(session, job_id)
                full_seconds = perf_counter() - begin
                total_candidates = len(session.scalars(select(ClipCandidate.id).where(ClipCandidate.job_id == job_id)).all())
            print(json.dumps({"segments": count, "events": count * 2,
                              "recent_seconds": round(recent_seconds, 3),
                              "full_seconds": round(full_seconds, 3),
                              "recent_candidates_changed": len(recent),
                              "full_candidates_changed": len(full),
                              "total_candidates": total_candidates}, indent=2))
        finally:
            engine.dispose()


if __name__ == "__main__":
    main()
