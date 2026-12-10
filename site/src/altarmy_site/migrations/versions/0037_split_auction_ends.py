"""Split auction_ends_daily into auction_ends_hours and auction_ends_stacks

auction_ends_daily kept a row per house, day, item, stack size, hours up and outcome: nearly a row per
auction (1.2M a day, 2.8 GB on prod), though the merge only ever reads them by hours up (sold, unsold) and by
stack size (sold, expired), and never an ambiguous end. The two new tables keep just that, for
`prices.ENDS_DAYS` (8) days instead of 14. The last ENDS_DAYS days are carried over; the rest the merge no
longer reads (the archive's auctions hold everything).

Only the hourly feed and merge jobs read or write these tables, and a deploy defines the jobs with the new
image before it migrates, so the old table is dropped here: no instance of the previous release reads it.

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-10 14:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from alembic import op

revision: str = "0037"
down_revision: str | None = "0036"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ENDS_DAYS = 8  # prices.ENDS_DAYS when written
SOLD = "outcome IN ('sold', 'bid_won')"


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
    since = (datetime.now(UTC).date() - timedelta(days=ENDS_DAYS)).isoformat()
    sold = f"SUM(CASE WHEN {SOLD} THEN auctions ELSE 0 END)"
    op.execute(
        "INSERT INTO auction_ends_hours (auction_house_id, day, item_id, age_h, sold, unsold) "
        f"SELECT auction_house_id, day, item_id, age_h, {sold}, "
        "SUM(CASE WHEN outcome IN ('expired', 'pulled', 'relisted') THEN auctions ELSE 0 END) "
        f"FROM auction_ends_daily WHERE day >= '{since}' AND outcome <> 'ambiguous' "
        "GROUP BY auction_house_id, day, item_id, age_h"
    )
    op.execute(
        "INSERT INTO auction_ends_stacks (auction_house_id, day, item_id, stack, sold, expired) "
        f"SELECT auction_house_id, day, item_id, stack, {sold}, "
        "SUM(CASE WHEN outcome = 'expired' THEN auctions ELSE 0 END) "
        f"FROM auction_ends_daily WHERE day >= '{since}' AND ({SOLD} OR outcome = 'expired') "
        "GROUP BY auction_house_id, day, item_id, stack"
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
