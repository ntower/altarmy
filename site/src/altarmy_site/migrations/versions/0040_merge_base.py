"""merge_base, and what nothing read dropped

The merge keeps what an item's earlier days add to its 7-day columns in `merge_base`, built by a house's
first merge of the day (`merge_progress.base_day`), so the hourly merges after it read only that day's rows.
Dropped, since nothing read them: `auction_ends_hours` and `auction_ends_stacks` (time to sell and the
stacks sold, worked out from the feed's ended auctions; the archived snapshots still hold every auction) and
`price_current`'s `ttl_hours`, `sell_through`, `stacks`, `resolved_days` and `avail_7d`. Not additive: the
previous release's instances reading `stacks` or writing the ends fail until the deploy replaces them.

Revision ID: 0040
Revises: 0039
Create Date: 2026-12-27 22:30:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0040"
down_revision: str | None = "0039"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DROPPED = ("ttl_hours", "sell_through", "stacks", "resolved_days", "avail_7d")


def _house() -> sa.Column[int]:
    return sa.Column(
        "auction_house_id",
        sa.Integer(),
        sa.ForeignKey("auction_houses.id", ondelete="CASCADE"),
        nullable=False,
    )


def upgrade() -> None:
    op.create_table(
        "merge_base",
        sa.Column("auction_house_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("item_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("medians", sa.Text(), nullable=False),
        sa.Column("sold", sa.Text(), nullable=False),
        sa.Column("pairs", sa.Integer(), nullable=False),
        sa.Column("sales_rows", sa.Boolean(), nullable=False),
        sa.Column("busy_days", sa.Integer(), nullable=False),
        sa.Column("yesterday", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["auction_house_id"],
            ["auction_houses.id"],
            name=op.f("fk_merge_base_auction_house_id_auction_houses"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("auction_house_id", "item_id", name=op.f("pk_merge_base")),
    )
    with op.batch_alter_table("merge_progress") as batch:
        batch.add_column(sa.Column("base_day", sa.Date(), nullable=True))
    with op.batch_alter_table("price_current") as batch:
        for column in DROPPED:
            batch.drop_column(column)
    op.drop_table("auction_ends_stacks")
    op.drop_table("auction_ends_hours")


def downgrade() -> None:
    # The ends and the dropped columns come back empty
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
    with op.batch_alter_table("price_current") as batch:
        batch.add_column(sa.Column("avail_7d", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("ttl_hours", sa.Float(), nullable=True))
        batch.add_column(sa.Column("sell_through", sa.Float(), nullable=True))
        batch.add_column(sa.Column("stacks", sa.Text(), nullable=True))
        batch.add_column(sa.Column("resolved_days", sa.Integer(), nullable=True))
    with op.batch_alter_table("merge_progress") as batch:
        batch.drop_column("base_day")
    op.drop_table("merge_base")
