"""Add plan evaluation samples, runtime events, and plan provenance on executed actions.

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-21 03:30:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _create_plan_eval_samples() -> None:
    op.create_table(
        "plan_eval_samples",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), primary_key=True),
        sa.Column("sample_bucket", sa.BigInteger(), nullable=False, unique=True),
        sa.Column("ts", sa.Double(), nullable=False),
        sa.Column("planner_mode", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("adaptive_execution", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("plan_run_id", sa.BigInteger(), nullable=True),
        sa.Column("total_colonies", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("active_builders", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("idle_with_affordable", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("furnaces_on", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("furnace_capacity_per_hour", sa.Double(), nullable=False, server_default=sa.text("0")),
        sa.Column("metal_per_hour", sa.Double(), nullable=False, server_default=sa.text("0")),
        sa.Column("stock_total", sa.Double(), nullable=False, server_default=sa.text("0")),
        sa.Column("lost_per_hour", sa.Double(), nullable=False, server_default=sa.text("0")),
        sa.Column("empire_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("colonies_json", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.CheckConstraint("adaptive_execution IN (0, 1)", name="ck_plan_eval_samples_adaptive_execution"),
    )
    op.create_index("idx_plan_eval_samples_bucket", "plan_eval_samples", [sa.desc(sa.column("sample_bucket"))])
    op.create_index("idx_plan_eval_samples_ts_brin", "plan_eval_samples", ["ts"], postgresql_using="brin")


def _create_runtime_events() -> None:
    op.create_table(
        "runtime_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), primary_key=True),
        sa.Column("ts", sa.Double(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("plan_run_id", sa.BigInteger(), nullable=True),
        sa.Column("message", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("details_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    op.create_index("idx_runtime_events_kind_ts", "runtime_events", ["kind", sa.desc(sa.column("ts"))])
    op.create_index("idx_runtime_events_ts_brin", "runtime_events", ["ts"], postgresql_using="brin")


def upgrade() -> None:
    """Create `plan_eval_samples` and `runtime_events`, and add nullable `action_history.details_json`."""
    _create_plan_eval_samples()
    _create_runtime_events()
    op.add_column("action_history", sa.Column("details_json", JSONB(), nullable=True))


def downgrade() -> None:
    """Remove the objects revision 0005 created (development and test databases only)."""
    op.drop_column("action_history", "details_json")
    op.drop_index("idx_runtime_events_ts_brin", table_name="runtime_events")
    op.drop_index("idx_runtime_events_kind_ts", table_name="runtime_events")
    op.drop_table("runtime_events")
    op.drop_index("idx_plan_eval_samples_ts_brin", table_name="plan_eval_samples")
    op.drop_index("idx_plan_eval_samples_bucket", table_name="plan_eval_samples")
    op.drop_table("plan_eval_samples")
