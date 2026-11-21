"""SQLAlchemy ORM models for plan evaluation samples and runtime lifecycle events."""

from __future__ import annotations

from sqlalchemy import CheckConstraint, Index, desc, text
from sqlalchemy.orm import Mapped, mapped_column

from backend.db.models.base import Base, JsonbText, identity_pk


class PlanEvalSample(Base):
    """Append-only periodic sample of what the live plan is doing, kept to judge a plan afterwards."""

    __tablename__ = "plan_eval_samples"
    __table_args__ = (
        CheckConstraint("adaptive_execution IN (0, 1)", name="ck_plan_eval_samples_adaptive_execution"),
        Index("idx_plan_eval_samples_bucket", desc("sample_bucket")),
        Index("idx_plan_eval_samples_ts_brin", "ts", postgresql_using="brin"),
    )

    id: Mapped[int] = mapped_column(identity_pk(), primary_key=True)
    sample_bucket: Mapped[int] = mapped_column(unique=True)
    ts: Mapped[float] = mapped_column()
    planner_mode: Mapped[str] = mapped_column(server_default=text("''"))
    adaptive_execution: Mapped[int] = mapped_column(server_default=text("0"))
    plan_run_id: Mapped[int | None] = mapped_column()
    total_colonies: Mapped[int] = mapped_column(server_default=text("0"))
    active_builders: Mapped[int] = mapped_column(server_default=text("0"))
    idle_with_affordable: Mapped[int] = mapped_column(server_default=text("0"))
    furnaces_on: Mapped[int] = mapped_column(server_default=text("0"))
    furnace_capacity_per_hour: Mapped[float] = mapped_column(server_default=text("0"))
    metal_per_hour: Mapped[float] = mapped_column(server_default=text("0"))
    stock_total: Mapped[float] = mapped_column(server_default=text("0"))
    lost_per_hour: Mapped[float] = mapped_column(server_default=text("0"))
    empire_json: Mapped[str] = mapped_column(JsonbText(), server_default=text("'{}'::jsonb"))
    colonies_json: Mapped[str] = mapped_column(JsonbText(default_empty="[]"), server_default=text("'[]'::jsonb"))


class RuntimeEvent(Base):
    """Append-only log of process and automation lifecycle events (boots, pauses, anti-bot gates)."""

    __tablename__ = "runtime_events"
    __table_args__ = (
        Index("idx_runtime_events_kind_ts", "kind", desc("ts")),
        Index("idx_runtime_events_ts_brin", "ts", postgresql_using="brin"),
    )

    id: Mapped[int] = mapped_column(identity_pk(), primary_key=True)
    ts: Mapped[float] = mapped_column()
    kind: Mapped[str] = mapped_column()
    source: Mapped[str] = mapped_column(server_default=text("''"))
    plan_run_id: Mapped[int | None] = mapped_column()
    message: Mapped[str] = mapped_column(server_default=text("''"))
    details_json: Mapped[str] = mapped_column(JsonbText(), server_default=text("'{}'::jsonb"))


__all__ = ["PlanEvalSample", "RuntimeEvent"]
