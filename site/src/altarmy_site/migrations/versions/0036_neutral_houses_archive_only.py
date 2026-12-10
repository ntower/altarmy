"""Neutral houses are only archived: delete what the feed derived for them

The hourly feed now keeps a neutral (Blackwater) house's snapshots for the archive alone
(`feed.archive_snapshot`) and the merge leaves those houses out, so their prices, hours, sales, ends and
state go. Their snapshots and the auctions not archived yet stay, for the prune to archive. Data only, and
safe for the previous release: it just sees fewer rows (its feed would write them again until replaced).

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-10 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0036"
down_revision: str | None = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

HOUSES = "SELECT id FROM auction_houses WHERE faction = 'Neutral'"
# Every table the feed and merge write per house (price_snapshots and snapshot_bodies stay), but
# auction_ends_daily, which 0037 drops: deleting its neutral rows took minutes on prod
DERIVED = (
    "price_current",
    "copy_counts",
    "price_daily",
    "price_hourly",
    "auction_state",
    "price_sales_daily",
)


def upgrade() -> None:
    for table in DERIVED:
        op.execute(f"DELETE FROM {table} WHERE auction_house_id IN ({HOUSES})")


def downgrade() -> None:
    # The derived rows are gone; the archive's auctions can rebuild them
    pass
