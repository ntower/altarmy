"""writ_houses: the writ items' ladders of the houses the site doesn't process in full

One row per Blizzard house (`writfeed`), replaced every hour. Additive: the previous release never reads it.

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-13 23:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0038"
down_revision: str | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "writ_houses",
        sa.Column("game_version", sa.String(16), nullable=False),
        sa.Column("api_region", sa.String(8), nullable=False),
        sa.Column("house_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("gathered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("auctions", sa.Integer(), nullable=False),
        sa.Column("body", sa.LargeBinary(), nullable=False),
        sa.PrimaryKeyConstraint("game_version", "api_region", "house_id", name="pk_writ_houses"),
    )


def downgrade() -> None:
    op.drop_table("writ_houses")
