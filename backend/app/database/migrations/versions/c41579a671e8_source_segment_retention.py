"""Record explicit source-segment pruning.

Revision ID: c41579a671e8
Revises: a761429f7c60
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c41579a671e8"
down_revision: Union[str, None] = "a761429f7c60"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("capture_segments", sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("capture_segments", "purged_at")
