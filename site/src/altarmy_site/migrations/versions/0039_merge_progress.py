"""merge_progress: how far the merge has got with each auction house

The merge skips a house with nothing new since it last merged it that day, and recomputes only the days new
snapshots fall on. Additive: the previous release never reads it.

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-27 21:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0039"
down_revision: str | None = "0038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "merge_progress",
        sa.Column("auction_house_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("snapshot_id", sa.Integer(), nullable=False),
        sa.Column("merged_day", sa.Date(), nullable=False),
        sa.Column("merged_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["auction_house_id"],
            ["auction_houses.id"],
            name=op.f("fk_merge_progress_auction_house_id_auction_houses"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("auction_house_id", name=op.f("pk_merge_progress")),
    )


def downgrade() -> None:
    op.drop_table("merge_progress")
