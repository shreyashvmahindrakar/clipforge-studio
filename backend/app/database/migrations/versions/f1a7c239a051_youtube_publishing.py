"""YouTube account policy and resumable publishing state.

Revision ID: f1a7c239a051
Revises: d97131ab542d
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f1a7c239a051"
down_revision: Union[str, None] = "d97131ab542d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("connected_accounts", sa.Column("external_id", sa.String(length=255)))
    op.add_column("connected_accounts", sa.Column("policy", sa.String(length=32), server_default="PRIVATE_ONLY", nullable=False))
    op.add_column("connected_accounts", sa.Column("daily_limit", sa.Integer(), server_default="3", nullable=False))
    op.add_column("connected_accounts", sa.Column("notify_subscribers", sa.Boolean(), server_default="0", nullable=False))
    op.add_column("connected_accounts", sa.Column("last_verified_at", sa.DateTime(timezone=True)))
    op.add_column("publishing_jobs", sa.Column("metadata_json", sa.JSON(), server_default="{}", nullable=False))
    op.add_column("publishing_jobs", sa.Column("privacy_status", sa.String(length=32), server_default="private", nullable=False))
    op.add_column("publishing_jobs", sa.Column("notify_subscribers", sa.Boolean(), server_default="0", nullable=False))
    op.add_column("publishing_jobs", sa.Column("error", sa.Text()))
    op.add_column("publishing_jobs", sa.Column("worker_id", sa.String(length=128)))
    op.add_column("publishing_jobs", sa.Column("claimed_at", sa.DateTime(timezone=True)))
    op.add_column("publishing_jobs", sa.Column("next_attempt_at", sa.DateTime(timezone=True)))
    op.add_column("publishing_jobs", sa.Column("attempt", sa.Integer(), server_default="0", nullable=False))
    op.add_column("publishing_jobs", sa.Column("bytes_uploaded", sa.BigInteger(), server_default="0", nullable=False))
    op.add_column("publishing_jobs", sa.Column("upload_session_blob", sa.Text()))
    op.add_column("published_videos", sa.Column("processing_status", sa.String(length=32)))


def downgrade() -> None:
    op.drop_column("published_videos", "processing_status")
    for column in ("upload_session_blob", "bytes_uploaded", "attempt", "next_attempt_at", "claimed_at",
                   "worker_id", "error", "notify_subscribers", "privacy_status", "metadata_json"):
        op.drop_column("publishing_jobs", column)
    for column in ("last_verified_at", "notify_subscribers", "daily_limit", "policy", "external_id"):
        op.drop_column("connected_accounts", column)
