"""Frozen DTO dataclasses for plan evaluation samples and runtime lifecycle events."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PlanEvalSampleRecord:
    """Typed periodic plan evaluation sample row (`plan_eval_samples`)."""

    id: int
    sample_bucket: int
    ts: float
    planner_mode: str
    adaptive_execution: bool
    plan_run_id: int | None
    total_colonies: int
    active_builders: int
    idle_with_affordable: int
    furnaces_on: int
    furnace_capacity_per_hour: float
    metal_per_hour: float
    stock_total: float
    lost_per_hour: float
    empire_json: str
    colonies_json: str


@dataclass(frozen=True)
class RuntimeEventRecord:
    """Typed process or automation lifecycle event row (`runtime_events`)."""

    id: int
    ts: float
    kind: str
    source: str
    plan_run_id: int | None
    message: str
    details_json: str


__all__ = ["PlanEvalSampleRecord", "RuntimeEventRecord"]
