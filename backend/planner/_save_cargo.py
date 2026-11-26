"""Attach the hub working reserve to standing starbase SAVE actions so they carry the surplus (`save-cargo`)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.hostile_alerts import resolve_starbase_hub_planet_id
from backend.core.model import GameState, PlannedAction, Resources
from backend.core.save_cargo import (
    compute_save_cargo_reserve,
    format_save_reserve_note,
    parse_save_reserve_note,
    parse_save_rt_note,
)
from backend.core.standing_save import is_standing_save_reason
from backend.planner._starbase_capacity import evaluate_starbase_capacity

_SPENDING_KINDS: frozenset[str] = frozenset({"BUILD", "RESEARCH", "BUILD_SHIP", "DEMOLISH_BUILDING"})
_FUEL_ONLY_TXT = "RT, fuel only)"
_SURPLUS_TXT = "RT, hub surplus above reserve)"


def forecast_starbases_per_hour(
    state: GameState,
    cfg: StrategyConfig | None = None,
    *,
    existing_plan: Sequence[PlannedAction] = (),
) -> float:
    """Starbases the hub may order per hour: the starbase program's demand or the yards' capacity, if higher.

    Income alone (`potential_s16_per_day`, ~18/day today) under-reads the hub: convoys and loot feed it,
    and 24 h of orders showed 33 starbases. The yards' live capacity (55/day on the hub) bounds what can
    be turned into hulls during the flight, so the larger of demand and capacity is the safe forecast.
    """
    try:
        snap = evaluate_starbase_capacity(state, cfg, existing_plan=existing_plan)
    except (ArithmeticError, TypeError, ValueError, KeyError):
        return 0.0
    per_day = max(
        coerce_finite_float(snap.demand_per_day, 0.0),
        coerce_finite_float(snap.active_cap_per_day, 0.0),
    )
    return max(0.0, per_day) / 24.0


def _planned_hub_costs(
    actions: Sequence[PlannedAction],
    hub_id: int,
    flight_seconds: float,
) -> list[Resources]:
    costs: list[Resources] = []
    for act in actions:
        kind = str(act.kind or "").strip().upper()
        if kind not in _SPENDING_KINDS or coerce_int(act.planet_id, 0) != hub_id:
            continue
        if kind == "BUILD_SHIP" and coerce_int(act.target_id, 0) == 16:
            continue  # starbase orders are already counted by the forecast
        wait_s = act.wait_seconds
        if wait_s is not None and coerce_finite_float(wait_s, 0.0) > flight_seconds:
            continue
        cost = act.cost
        if cost is None or cost.is_zero():
            continue
        costs.append(cost)
    return costs


def attach_save_cargo_reserves(
    state: GameState,
    actions: Sequence[PlannedAction],
    cfg: StrategyConfig,
    *,
    extra_plan: Sequence[PlannedAction] = (),
) -> list[PlannedAction]:
    """Add `[Reserve: ...]` to the hub's standing-save actions; without it the flight stays fuel only."""
    out = list(actions)
    hub_id = resolve_starbase_hub_planet_id(state)
    if hub_id is None:
        return out
    hub_idx = [
        i
        for i, act in enumerate(out)
        if act.kind == "ESCAPE_FLIGHT"
        and coerce_int(act.planet_id, 0) == int(hub_id)
        and is_standing_save_reason(act.reason)
        and parse_save_reserve_note(act.reason) is None
    ]
    if not hub_idx:
        return out
    pool = [*extra_plan, *out]
    s16_per_hour = forecast_starbases_per_hour(state, cfg, existing_plan=pool)
    for i in hub_idx:
        act = out[i]
        rt_s = parse_save_rt_note(act.reason)
        if rt_s is None or rt_s <= 0.0:
            continue
        reserve = compute_save_cargo_reserve(
            s16_per_hour=s16_per_hour,
            flight_seconds=rt_s,
            planned_costs=_planned_hub_costs(pool, int(hub_id), rt_s),
        )
        rsn = str(act.reason or "").replace(_FUEL_ONLY_TXT, _SURPLUS_TXT, 1)
        out[i] = replace(act, reason=f"{rsn} {format_save_reserve_note(reserve)}")
    return out


__all__ = ["attach_save_cargo_reserves", "forecast_starbases_per_hour"]
