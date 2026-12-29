"""candidate evidence and idempotent anchor

Revision ID: b2d8c7e4f109
Revises: c88c1aeb0c25
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b2d8c7e4f109"
down_revision: Union[str, None] = "c88c1aeb0c25"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("clip_candidates", sa.Column("score_breakdown", sa.JSON(), server_default="{}", nullable=False))
    op.add_column("clip_candidates", sa.Column("evidence_event_ids", sa.JSON(), server_default="[]", nullable=False))
    op.add_column("clip_candidates", sa.Column("anchor_event_id", sa.String(length=36), nullable=True))
    with op.batch_alter_table("clip_candidates") as batch_op:
        batch_op.create_unique_constraint("uq_candidate_job_anchor", ["job_id", "anchor_event_id"])


def downgrade() -> None:
    with op.batch_alter_table("clip_candidates") as batch_op:
        batch_op.drop_constraint("uq_candidate_job_anchor", type_="unique")
    op.drop_column("clip_candidates", "anchor_event_id")
    op.drop_column("clip_candidates", "evidence_event_ids")
    op.drop_column("clip_candidates", "score_breakdown")
