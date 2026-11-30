"""Add append-only `toplist_snapshots` archive table for daily rank watching.

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-29 22:30:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create append-only `toplist_snapshots` table and its supporting indexes."""
    op.create_table(
        "toplist_snapshots",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), primary_key=True),
        sa.Column("ts", sa.Double(), nullable=False),
        sa.Column("day_utc", sa.Text(), nullable=False),
        sa.Column("point_type", sa.Text(), nullable=False, server_default=sa.text("'1'")),
        sa.Column("page_place", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("rank", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("alliance", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("points", sa.BigInteger(), nullable=False),
    )
    op.create_index("idx_toplist_snapshots_day_rank", "toplist_snapshots", ["day_utc", "rank"])
    op.create_index("idx_toplist_snapshots_rank_ts", "toplist_snapshots", ["rank", sa.desc(sa.column("ts"))])
    op.create_index("idx_toplist_snapshots_ts_brin", "toplist_snapshots", ["ts"], postgresql_using="brin")


def downgrade() -> None:
    """Drop `toplist_snapshots` table and indexes created by revision 0006 (development/test only)."""
    op.drop_index("idx_toplist_snapshots_ts_brin", table_name="toplist_snapshots")
    op.drop_index("idx_toplist_snapshots_rank_ts", table_name="toplist_snapshots")
    op.drop_index("idx_toplist_snapshots_day_rank", table_name="toplist_snapshots")
    op.drop_table("toplist_snapshots")
