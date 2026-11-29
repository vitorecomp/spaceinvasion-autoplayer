"""Attach the hub working reserve (+ manual queue + registered research reserves) to standing SAVE flights."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, MutableMapping, Sequence
from dataclasses import replace
import math
import time

from backend.combat.fuel import compute_planet_escape_fuel_floor
from backend.core._standing_save_night import effective_night_save_windows
from backend.core._standing_save_sync import is_standing_save_sync_fuel_only_reason
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.hostile_alerts import resolve_starbase_hub_planet_id
from backend.core.model import GameState, PlannedAction, Resources
from backend.core.quiet_hours import is_in_night_save_window
from backend.core.save_cargo import (
    NIGHT_SAVE_MAX_RESERVE_STARBASES,
    PadReserveBreakdown,
    compute_pad_reserve_breakdown,
    normalize_extra_reserves_mapping,
    normalize_pad_reserve_source,
    parse_save_reserve_note,
    parse_save_rt_note,
    replace_save_reserve_note,
    resources_to_dict,
)
from backend.core.standing_save import (
    is_standing_save_action,
    is_standing_save_reason,
    planet_has_active_hostile_attack,
)
from backend.planner._pad_reserve import (
    compute_manual_queue_pad_reserve_costs,
    has_active_hub_standing_save_state,
)
from backend.planner._starbase_capacity import evaluate_starbase_capacity

_SPENDING_KINDS: frozenset[str] = frozenset({"BUILD", "RESEARCH", "BUILD_SHIP", "DEMOLISH_BUILDING"})
_FUEL_ONLY_TXT = "RT, fuel only)"
_SURPLUS_TXT = "RT, hub surplus above reserve)"


def register_pad_reserve(
    reserves: MutableMapping[str, list[Resources]] | None,
    source: str,
    cost: Resources | Iterable[Resources],
) -> dict[str, list[Resources]]:
    """Register one or more extra pad-reserve costs under a labeled ``source`` (e.g. ``\"research\"``)."""
    out: dict[str, list[Resources]] = (
        {str(k): list(v) for k, v in reserves.items()} if isinstance(reserves, Mapping) else {}
    )
    key = normalize_pad_reserve_source(source)
    items: list[Resources]
    if isinstance(cost, Resources):
        items = [cost] if not cost.is_zero() else []
    elif isinstance(cost, Iterable) and not isinstance(cost, (str, bytes, Mapping)):
        items = [c for c in cost if isinstance(c, Resources) and not c.is_zero()]
    else:
        items = []
    if items:
        out.setdefault(key, []).extend(items)
        if isinstance(reserves, MutableMapping):
            reserves.setdefault(key, []).extend(items)
    return out


def forecast_starbases_per_hour(
    state: GameState,
    cfg: StrategyConfig | None = None,
    *,
    existing_plan: Sequence[PlannedAction] = (),
) -> float:
    """Starbases the hub may order per hour: the starbase program's demand or the yards' capacity, if higher."""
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
    *,
    exclude_manual: bool = True,
    exclude_research: bool = False,
) -> list[Resources]:
    costs: list[Resources] = []
    for act in actions:
        if exclude_manual and act.manual_queue_id is not None:
            continue
        kind = str(act.kind or "").strip().upper()
        if kind not in _SPENDING_KINDS or coerce_int(act.planet_id, 0) != hub_id:
            continue
        if exclude_research and kind == "RESEARCH":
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


def _resolve_save_cargo_now_ts(state: GameState | None, now_ts: float | None) -> float:
    if now_ts is not None and math.isfinite(float(now_ts)) and float(now_ts) > 0.0:
        return float(now_ts)
    if state is not None:
        st_ts = coerce_finite_float(getattr(state, "timestamp", 0.0), 0.0)
        if st_ts > 0.0:
            return st_ts
    return time.time()


def _night_working_starbases_cap(
    state: GameState | None,
    cfg: StrategyConfig,
    *,
    now_ts: float | None = None,
) -> int | None:
    eff_now = _resolve_save_cargo_now_ts(state, now_ts)
    windows = effective_night_save_windows(str(getattr(cfg, "operator_quiet_hours_utc", "") or ""))
    return NIGHT_SAVE_MAX_RESERVE_STARBASES if is_in_night_save_window(windows, now_ts=eff_now) else None


def hold_night_standing_save_for_starbase_flush(
    state: GameState,
    actions: Sequence[PlannedAction],
    cfg: StrategyConfig,
    *,
    extra_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Hold non-P0 standing saves inside night window until ready `BUILD_SHIP` s16 orders finish flushing."""
    eff_now = _resolve_save_cargo_now_ts(state, now_ts)
    windows = effective_night_save_windows(str(getattr(cfg, "operator_quiet_hours_utc", "") or ""))
    if not is_in_night_save_window(windows, now_ts=eff_now):
        return list(actions)
    flush_qty_by_pid: dict[int, int] = {}
    for act in (*extra_plan, *actions):
        if (
            act.kind == "BUILD_SHIP"
            and act.executable_now
            and coerce_int(act.target_id, 0) == 16
            and (pid := coerce_int(act.planet_id, 0)) > 0
        ):
            qty = max(1, coerce_int(act.target_level, 1))
            flush_qty_by_pid[pid] = flush_qty_by_pid.get(pid, 0) + qty
    if not flush_qty_by_pid:
        return list(actions)
    planets_by_pid = {coerce_int(p.planet_id, 0): p for p in (state.planets or ())}
    out = list(actions)
    for idx, act in enumerate(out):
        if not act.executable_now or act.kind != "ESCAPE_FLIGHT" or str(act.priority or "").upper() == "P0":
            continue
        if not is_standing_save_action(act):
            continue
        pid = coerce_int(act.planet_id, 0)
        qty = flush_qty_by_pid.get(pid, 0)
        if qty <= 0:
            continue
        planet = planets_by_pid.get(pid)
        if planet is None or planet_has_active_hostile_attack(state, planet, now_ts=eff_now):
            continue
        hold_tag = f"[Hold: Flush {qty}x s16 before night save]"
        new_reason = act.reason if hold_tag in str(act.reason or "") else f"{act.reason} {hold_tag}".strip()
        out[idx] = replace(act, executable_now=False, reason=new_reason)
    return out


def _hub_pad_reserve_breakdown(
    state: GameState,
    pool: Sequence[PlannedAction],
    cfg: StrategyConfig,
    *,
    hub_id: int,
    flight_seconds: float,
    include_working: bool,
    extra_costs: Iterable[Resources] = (),
    extra_reserves: Mapping[str, Resources | Iterable[Resources]] | None = None,
    manual_queue: Sequence[Mapping[str, object]] = (),
    s16_per_hour: float | None = None,
    now_ts: float | None = None,
) -> PadReserveBreakdown:
    extra_map = normalize_extra_reserves_mapping(extra_reserves, extra_costs=extra_costs)
    mq_costs = compute_manual_queue_pad_reserve_costs(
        state,
        hub_id,
        cfg,
        manual_queue=manual_queue,
        actions=pool,
        flight_seconds=flight_seconds,
    )
    eff_rate = (
        forecast_starbases_per_hour(state, cfg, existing_plan=pool)
        if (include_working and s16_per_hour is None)
        else (float(s16_per_hour) if s16_per_hour is not None else 0.0)
    )
    planned = (
        _planned_hub_costs(
            pool,
            hub_id,
            flight_seconds,
            exclude_manual=True,
            exclude_research="research" in extra_map,
        )
        if include_working
        else []
    )
    hub_planet = next((p for p in (state.planets or ()) if int(p.planet_id) == int(hub_id)), None)
    pad_floor = compute_planet_escape_fuel_floor(state, hub_planet, cfg).floor_spice if hub_planet is not None else 0
    return compute_pad_reserve_breakdown(
        s16_per_hour=eff_rate,
        flight_seconds=flight_seconds,
        planned_costs=planned,
        manual_queue_costs=mq_costs,
        extra_reserves=extra_reserves,
        extra_costs=extra_costs,
        include_working=include_working,
        pad_fuel_floor_spice=pad_floor,
        max_working_starbases=_night_working_starbases_cap(state, cfg, now_ts=now_ts),
    )


def attach_save_cargo_reserves(
    state: GameState,
    actions: Sequence[PlannedAction],
    cfg: StrategyConfig,
    *,
    extra_plan: Sequence[PlannedAction] = (),
    extra_costs: Iterable[Resources] = (),
    extra_reserves: Mapping[str, Resources | Iterable[Resources]] | None = None,
    manual_queue: Sequence[Mapping[str, object]] = (),
    replace_existing: bool = False,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Add/update `[Reserve: ...]` on the hub's standing-save actions (including manual queue and extra reserves)."""
    out = list(actions)
    hub_id = resolve_starbase_hub_planet_id(state)
    if hub_id is None:
        return out
    has_updates = bool(replace_existing or manual_queue or extra_reserves or extra_costs)
    hub_idx = [
        i
        for i, act in enumerate(out)
        if act.kind == "ESCAPE_FLIGHT"
        and coerce_int(act.planet_id, 0) == int(hub_id)
        and is_standing_save_reason(act.reason)
        and not is_standing_save_sync_fuel_only_reason(act.reason)
        and (has_updates or parse_save_reserve_note(act.reason) is None)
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
        bd = _hub_pad_reserve_breakdown(
            state,
            pool,
            cfg,
            hub_id=int(hub_id),
            flight_seconds=rt_s,
            include_working=True,
            extra_costs=extra_costs,
            extra_reserves=extra_reserves,
            manual_queue=manual_queue,
            s16_per_hour=s16_per_hour,
            now_ts=now_ts,
        )
        new_reason = replace_save_reserve_note(
            act.reason,
            bd.standing_save_reserve(),
            fuel_only_marker=_FUEL_ONLY_TXT,
            surplus_marker=_SURPLUS_TXT,
        )
        out[i] = replace(act, reason=new_reason)
    return out


def summarize_hub_pad_reserve(
    state: GameState | None,
    actions: Sequence[PlannedAction],
    cfg: StrategyConfig,
    *,
    extra_plan: Sequence[PlannedAction] = (),
    extra_costs: Iterable[Resources] = (),
    extra_reserves: Mapping[str, Resources | Iterable[Resources]] | None = None,
    manual_queue: Sequence[Mapping[str, object]] = (),
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Return dashboard breakdown `{working, manual_queue, research, other, total}` for the hub pad reserve."""
    if state is None:
        return None
    hub_id = resolve_starbase_hub_planet_id(state)
    if hub_id is None:
        return None
    hub = next((p for p in (state.planets or ()) if coerce_int(p.planet_id, 0) == int(hub_id)), None)
    if hub is None:
        return None
    pool = [*extra_plan, *actions]
    has_save, flight_s = has_active_hub_standing_save_state(state, hub, pool, cfg)
    bd = _hub_pad_reserve_breakdown(
        state,
        pool,
        cfg,
        hub_id=int(hub_id),
        flight_seconds=flight_s,
        include_working=has_save,
        extra_costs=extra_costs,
        extra_reserves=extra_reserves,
        manual_queue=manual_queue,
        now_ts=now_ts,
    )
    if not has_save and bd.total.is_zero():
        return None
    return {
        "planet_id": int(hub.planet_id),
        "planet_coords": str(hub.coords or ""),
        "flight_seconds": round(float(flight_s), 1),
        "has_standing_save": bool(has_save),
        "working": resources_to_dict(bd.working),
        "manual_queue": resources_to_dict(bd.manual_queue),
        "research": resources_to_dict(bd.research),
        "other": resources_to_dict(bd.other),
        "total": resources_to_dict(bd.total),
    }


__all__ = [
    "attach_save_cargo_reserves",
    "forecast_starbases_per_hour",
    "hold_night_standing_save_for_starbase_flush",
    "register_pad_reserve",
    "summarize_hub_pad_reserve",
]
