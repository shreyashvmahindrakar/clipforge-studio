"""Persistent local packaging drafts.

Revision ID: a93b18f4c207
Revises: e2933c198742
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a93b18f4c207"
down_revision: Union[str, None] = "e2933c198742"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("published_videos", sa.Column("scheduled_publish_at", sa.DateTime(timezone=True)))
    op.create_table(
        "packaging_jobs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("render_job_id", sa.String(length=36), sa.ForeignKey("render_jobs.id"), nullable=False, unique=True),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("context_json", sa.JSON(), nullable=False),
        sa.Column("result_json", sa.JSON()),
        sa.Column("model_name", sa.String(length=128)),
        sa.Column("error", sa.Text()),
        sa.Column("worker_id", sa.String(length=128)),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.Column("attempt", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("packaging_jobs")
    op.drop_column("published_videos", "scheduled_publish_at")
