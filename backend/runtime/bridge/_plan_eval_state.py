"""Runtime-only state behind plan evaluation telemetry: recent live plans and the last sample taken."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field

from backend.core.model import PlannedAction, Resources

LIVE_PLAN_HISTORY: int = 3


def _new_plan_history() -> deque[tuple[float, tuple[PlannedAction, ...]]]:
    return deque(maxlen=LIVE_PLAN_HISTORY)


@dataclass
class PlanEvalRuntime:
    """Recent live plans (newest last), the last sample bucket, and the last AI reconciliation by-products."""

    plan_history: deque[tuple[float, tuple[PlannedAction, ...]]] = field(default_factory=_new_plan_history)
    last_bucket: int = -1
    field_conflicts: tuple[Mapping[str, object], ...] = ()
    inbound_cargo: dict[int, Resources] | None = None
    debris_query_stats: dict[str, object] | None = None
    debris_harvest_funnel: dict[str, object] | None = None
    night_flush_wait_rounds_by_pid: dict[int, int] = field(default_factory=dict)
    night_flush_attempted_pids: set[int] = field(default_factory=set)


__all__ = ["LIVE_PLAN_HISTORY", "PlanEvalRuntime"]
