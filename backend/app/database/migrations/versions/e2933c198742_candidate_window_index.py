"""Index segment source times for incremental candidate passes.

Revision ID: e2933c198742
Revises: c41579a671e8
"""
from typing import Sequence, Union

from alembic import op


revision: str = "e2933c198742"
down_revision: Union[str, None] = "c41579a671e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index("ix_capture_segments_job_start", "capture_segments", ["job_id", "source_start_seconds"])


def downgrade() -> None:
    op.drop_index("ix_capture_segments_job_start", table_name="capture_segments")
