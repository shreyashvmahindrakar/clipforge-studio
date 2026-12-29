"""Timeline pagination indexes.

Revision ID: a761429f7c60
Revises: f1a7c239a051
"""
from typing import Sequence, Union

from alembic import op


revision: str = "a761429f7c60"
down_revision: Union[str, None] = "f1a7c239a051"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index("ix_stream_events_job_start", "stream_events", ["job_id", "start_seconds"])
    op.create_index("ix_transcript_job_start", "transcript_segments", ["job_id", "start_seconds"])


def downgrade() -> None:
    op.drop_index("ix_transcript_job_start", table_name="transcript_segments")
    op.drop_index("ix_stream_events_job_start", table_name="stream_events")
