"""Public facade for shipyard unlocks, fleet research, and spare-budget gating."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState
from backend.core.shipyard_ledger import empire_shipyard_queue_models
from backend.planner.heuristics._cargo_helpers import (
    _adaptive_execution_enabled,
    _in_flight_ship_counts,
    compute_infra_transport_targets,
)
from backend.planner.heuristics._common import _ship_offer_map
from backend.planner.heuristics._rubble_fleet_orders import append_rubble_event_fleet_and_wf_orders
from backend.planner.heuristics._shipyard_budget_calc import compute_spare_ship_budget
from backend.planner.heuristics._shipyard_budget_filter import filter_shipyard_actions_by_spare_budget
from backend.planner.heuristics._shipyard_quota_guards import collect_empire_shipyard_targets
from backend.planner.heuristics._shipyard_research import _plan_fleet_research_actions
from backend.planner.heuristics._shipyard_targets import _plan_planet_shipyard_targets
from backend.planner.heuristics._shipyard_unlocks import _plan_unlock_and_advisory_actions
from backend.planner.heuristics._types import (
    AI_INFRA_CARGO_TAG,
    INFRA_TRANSPORT_INCOME_SHARE,
    INFRA_TRANSPORT_MAX_BATCH,
    PlannedAction,
)


def _append_shipyard_target_actions(
    actions: list[PlannedAction],
    state_for_plan: GameState,
    active: PlanetState | None,
    cfg: StrategyConfig,
    *,
    transport_demand: Mapping[str, object] | None,
    raid_cargo_acts: Sequence[PlannedAction],
    existing_plan: Sequence[PlannedAction] = (),
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    priority_resource_need: Mapping[int, object] | None = None,
    now_ts: float | None,
) -> None:
    active_pid = getattr(active, "planet_id", None)
    planets_for_ships = list(state_for_plan.planets) if cfg.allow_multi_planet else ([active] if active else [])
    planets_for_ships.sort(key=lambda p: 0 if p.planet_id == active_pid else 1)
    q_models, emp_unfinished = empire_shipyard_queue_models(state_for_plan, now_ts=now_ts)
    adaptive = _adaptive_execution_enabled(cfg)
    flights_now = _in_flight_ship_counts(state_for_plan) if adaptive else None
    infra_targets = (
        compute_infra_transport_targets(
            state_for_plan, cfg, transport_demand, in_flight_counts=flights_now, now_ts=now_ts
        )
        if adaptive
        else None
    )
    actions.extend(
        collect_empire_shipyard_targets(
            planets_for_ships,
            rc_pids={a.planet_id for a in raid_cargo_acts},
            state_for_plan=state_for_plan,
            cfg=cfg,
            existing_plan=existing_plan,
            planned_research_rows=planned_research_rows,
            now_ts=now_ts,
            plan_planet_fn=_plan_planet_shipyard_targets,
            offer_map_fn=_ship_offer_map,
            extra_kwargs={
                "transport_demand": transport_demand if adaptive else None,
                "in_flight_counts": flights_now,
                "infra_transport_targets": infra_targets,
                "now_ts": now_ts,
                "planet_models": q_models,
                "empire_unfinished": emp_unfinished,
            },
        )
    )
    append_rubble_event_fleet_and_wf_orders(
        actions,
        state_for_plan,
        cfg,
        existing_plan=existing_plan,
        priority_resource_need=priority_resource_need,
        now_ts=now_ts,
    )


__all__ = [
    "AI_INFRA_CARGO_TAG",
    "INFRA_TRANSPORT_INCOME_SHARE",
    "INFRA_TRANSPORT_MAX_BATCH",
    "_append_shipyard_target_actions",
    "_plan_fleet_research_actions",
    "_plan_planet_shipyard_targets",
    "_plan_unlock_and_advisory_actions",
    "compute_spare_ship_budget",
    "filter_shipyard_actions_by_spare_budget",
]
