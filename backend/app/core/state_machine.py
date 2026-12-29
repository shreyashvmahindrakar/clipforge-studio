"""Validated persistent stream job transitions."""
from enum import StrEnum

from app.database.models import StreamJob, utc_now


class JobState(StrEnum):
    CREATED = "CREATED"
    PROBING = "PROBING"
    WAITING_FOR_STREAM = "WAITING_FOR_STREAM"
    CONNECTING = "CONNECTING"
    CAPTURING = "CAPTURING"
    ANALYSING = "ANALYSING"
    DRAINING = "DRAINING"
    FINALISING = "FINALISING"
    COMPLETED = "COMPLETED"
    PAUSED = "PAUSED"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    FAILED = "FAILED"
    RECOVERING = "RECOVERING"


ALLOWED: dict[JobState, set[JobState]] = {
    JobState.CREATED: {JobState.PROBING, JobState.STOPPED},
    JobState.PROBING: {JobState.WAITING_FOR_STREAM, JobState.CONNECTING, JobState.RECOVERING, JobState.FAILED, JobState.PAUSED, JobState.STOPPING},
    JobState.WAITING_FOR_STREAM: {JobState.PROBING, JobState.PAUSED, JobState.STOPPING, JobState.STOPPED, JobState.DRAINING, JobState.FAILED},
    JobState.CONNECTING: {JobState.CAPTURING, JobState.RECOVERING, JobState.PAUSED, JobState.STOPPING, JobState.FAILED},
    JobState.CAPTURING: {JobState.ANALYSING, JobState.DRAINING, JobState.WAITING_FOR_STREAM, JobState.RECOVERING, JobState.PAUSED, JobState.STOPPING, JobState.FAILED},
    JobState.ANALYSING: {JobState.DRAINING, JobState.FAILED},
    JobState.DRAINING: {JobState.RECOVERING, JobState.FINALISING, JobState.FAILED},
    JobState.FINALISING: {JobState.COMPLETED, JobState.FAILED},
    JobState.COMPLETED: set(),
    JobState.PAUSED: {JobState.RECOVERING, JobState.STOPPING, JobState.STOPPED, JobState.DRAINING},
    JobState.STOPPING: {JobState.STOPPED, JobState.DRAINING, JobState.FAILED},
    JobState.STOPPED: set(),
    JobState.FAILED: {JobState.RECOVERING, JobState.DRAINING, JobState.FINALISING},
    JobState.RECOVERING: {JobState.PROBING, JobState.FAILED, JobState.STOPPING, JobState.STOPPED, JobState.DRAINING},
}


def transition(job: StreamJob, target: JobState) -> None:
    current = JobState(job.state)
    if target not in ALLOWED[current]:
        raise ValueError(f"Invalid job transition: {current} -> {target}")
    job.state = target.value
    job.updated_at = utc_now()
