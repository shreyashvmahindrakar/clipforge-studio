"""render worker claim state

Revision ID: d97131ab542d
Revises: b2d8c7e4f109
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d97131ab542d"
down_revision: Union[str, None] = "b2d8c7e4f109"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("render_jobs", sa.Column("worker_id", sa.String(length=128), nullable=True))
    op.add_column("render_jobs", sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("render_jobs", sa.Column("attempt", sa.Integer(), server_default="0", nullable=False))


def downgrade() -> None:
    op.drop_column("render_jobs", "attempt")
    op.drop_column("render_jobs", "claimed_at")
    op.drop_column("render_jobs", "worker_id")
