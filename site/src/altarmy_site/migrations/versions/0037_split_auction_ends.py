"""Split auction_ends_daily into auction_ends_hours and auction_ends_stacks

auction_ends_daily kept a row per house, day, item, stack size, hours up and outcome: nearly a row per
auction (1.2M a day, 2.8 GB on prod), though the merge only ever reads them by hours up (sold, unsold) and by
stack size (sold, expired), and never an ambiguous end. The two new tables keep just that, for
`prices.ENDS_DAYS` (8) days instead of 14. They start empty: carrying the last days over took over half an
hour on prod's instance, so time to sell and the stacks fill again over the merge's 7 days (sell-through
and the gates come from price_sales_daily, untouched); the archive's auctions hold everything.

Only the hourly feed and merge jobs read or write these tables, and a deploy defines the jobs with the new
image before it migrates, so the old table is dropped here: no instance of the previous release reads it.

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-10 14:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0037"
down_revision: str | None = "0036"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _house() -> sa.Column[int]:
    return sa.Column(
        "auction_house_id",
        sa.Integer(),
        sa.ForeignKey("auction_houses.id", ondelete="CASCADE"),
        nullable=False,
    )


def upgrade() -> None:
    op.create_table(
        "auction_ends_hours",
        _house(),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("age_h", sa.Integer(), nullable=False),
        sa.Column("sold", sa.Integer(), nullable=False),
        sa.Column("unsold", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("auction_house_id", "day", "item_id", "age_h"),
    )
    op.create_table(
        "auction_ends_stacks",
        _house(),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("stack", sa.Integer(), nullable=False),
        sa.Column("sold", sa.Integer(), nullable=False),
        sa.Column("expired", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("auction_house_id", "day", "item_id", "stack"),
    )
    op.drop_table("auction_ends_daily")


def downgrade() -> None:
    # The ends come back empty: the split counts can't be told apart again
    op.create_table(
        "auction_ends_daily",
        _house(),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("stack", sa.Integer(), nullable=False),
        sa.Column("age_h", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("auctions", sa.Integer(), nullable=False),
        sa.Column("units", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("auction_house_id", "item_id", "day", "stack", "age_h", "outcome"),
    )
    op.drop_table("auction_ends_stacks")
    op.drop_table("auction_ends_hours")
