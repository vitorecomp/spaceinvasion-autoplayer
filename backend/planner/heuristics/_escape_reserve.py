"""Paced Hub/colony `BUILD_SHIP` (`s3`) and one-way `STATION` planners for colony P0 escape reserves."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet

from backend.combat.flight import estimate_fleet_flight_seconds, format_flight_duration, format_station_ships_spec
from backend.core import catalog
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.colony_escape_reserve import (
    COLONY_ESCAPE_RESERVE_BATCH_MAX,
    COLONY_ESCAPE_RESERVE_DIFFUSION_KEY,
    COLONY_ESCAPE_RESERVE_KRYP_INFLOW_SHARE,
    COLONY_ESCAPE_RESERVE_MIN_DIFFUSION,
    COLONY_ESCAPE_RESERVE_MIN_WF,
    COLONY_ESCAPE_RESERVE_TAG,
    ColonyEscapeReservePlan,
    ColonyReserveEntry,
    compute_colony_escape_reserves,
    transmitter_unit_cost,
)
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import is_hostile_attack_alert, resolve_hostile_locked_planet_ids
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.core.shipyard_ledger import clamp_planet_ship_order_before_end, simulate_planet_shipyard_queue
from backend.planner._starbase_counts import BLACK_HOLE_KEY, BLACK_HOLE_REQUIRED_LEVEL, program_unlock_active
from backend.planner._starbase_prices import STARBASE_RECIPE
from backend.planner.heuristics._cargo_helpers import _max_affordable_units
from backend.planner.heuristics._common import _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._end_date import arrives_before_end
from backend.planner.heuristics._escape_convoy_sizing import (
    allocate_escape_and_cargo_stationing,
    compute_colony_waiting_cargo_needs,
    compute_unbacked_escape_deficits,
)
from backend.planner.heuristics._hub_lender_reserve import compute_hub_inflow_bounds, resolve_now_ts
from backend.planner.heuristics._transport_helpers import _collect_p01_reserved_by_planet
from backend.planner.heuristics._types import WEAPONS_FACTORY


def _subtract_reserve(stock: Resources, reserve: Resources) -> Resources:
    return Resources(
        pig_iron=max(0, _safe_strategy_int(stock.pig_iron, 0) - max(0, _safe_strategy_int(reserve.pig_iron, 0))),
        metal=max(0, _safe_strategy_int(stock.metal, 0) - max(0, _safe_strategy_int(reserve.metal, 0))),
        kryptonite=max(0, _safe_strategy_int(stock.kryptonite, 0) - max(0, _safe_strategy_int(reserve.kryptonite, 0))),
        spice=max(0, _safe_strategy_int(stock.spice, 0) - max(0, _safe_strategy_int(reserve.spice, 0))),
    )


def _hub_starbase_protected_reserve(
    state: GameState,
    hub: PlanetState,
    cfg: StrategyConfig,
    existing_plan: Sequence[PlannedAction],
    p01_by_pid: Mapping[int, list[int]],
) -> Resources:
    p01 = list(p01_by_pid.get(hub.planet_id, [0, 0, 0, 0]))
    s16_planned = [0, 0, 0, 0]
    for act in existing_plan:
        if act.planet_id != hub.planet_id or act.kind != "BUILD_SHIP" or act.target_id != 16:
            continue
        mult = max(1, _safe_strategy_int(act.target_level, 1)) if act.manual_queue_id is None else 1
        vals = (act.cost.pig_iron, act.cost.metal, act.cost.kryptonite, act.cost.spice)
        for idx, raw_v in enumerate(vals):
            s16_planned[idx] += max(0, _safe_strategy_int(raw_v, 0)) * mult
        if act.priority in ("P0", "P1"):
            for idx, raw_v in enumerate(vals):
                p01[idx] = max(0, p01[idx] - max(0, _safe_strategy_int(raw_v, 0)) * mult)

    min_wf = max(1, _safe_strategy_int(getattr(cfg, "starbase_min_weapons_factory_level", 13), 13))
    r15 = max(0, _safe_strategy_int((state.researches or {}).get(BLACK_HOLE_KEY, 0), 0))
    qualifies_s16 = (
        program_unlock_active(state, cfg)
        and hub.building_level(WEAPONS_FACTORY) >= min_wf
        and r15 >= BLACK_HOLE_REQUIRED_LEVEL
    )
    extra_s16 = [max(s16_planned[idx], int(STARBASE_RECIPE[idx]) if qualifies_s16 else 0) for idx in range(4)]
    return Resources(*(max(0, p01[idx] + extra_s16[idx]) for idx in range(4)))


def _hub_hourly_batch_budget(state: GameState, hub: PlanetState, unit_cost: Resources) -> int:
    rs = getattr(state, "raid_stats", None)
    if not isinstance(rs, Mapping) or not isinstance(rs.get("hub_lender_inflow"), Mapping):
        return COLONY_ESCAPE_RESERVE_BATCH_MAX
    inflow_lo, inflow_hi = compute_hub_inflow_bounds(state, hub, 1.0)
    kryp_hr = inflow_lo.kryptonite if inflow_lo.kryptonite > 0 else inflow_hi.kryptonite
    if kryp_hr <= 0:
        return 0
    unit_k = max(1, _safe_strategy_int(unit_cost.kryptonite, 25_000))
    by_inflow = int((float(kryp_hr) * COLONY_ESCAPE_RESERVE_KRYP_INFLOW_SHARE) // float(unit_k))
    return min(COLONY_ESCAPE_RESERVE_BATCH_MAX, max(0, by_inflow))


def _make_s3_build_action(
    planet: PlanetState,
    qty: int,
    unit_cost: Resources,
    reason: str,
) -> PlannedAction:
    return PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=planet.planet_id,
        planet_coords=_safe_strategy_str(planet.coords),
        target_id=3,
        target_level=int(qty),
        target_name="Transmitter",
        cost=unit_cost,
        reason=reason,
        executable_now=True,
    )


def _try_local_colony_build(
    state: GameState,
    cfg: StrategyConfig,
    col: PlanetState,
    entry: ColonyReserveEntry,
    *,
    shortfall: int,
    p01_by_pid: Mapping[int, list[int]],
    busy_build_ship_pids: set[int],
    locked_pids: AbstractSet[int],
    ref_now: float,
) -> PlannedAction | None:
    if shortfall <= 0 or col.planet_id in locked_pids or col.planet_id in busy_build_ship_pids:
        return None
    if col.building_level(WEAPONS_FACTORY) < COLONY_ESCAPE_RESERVE_MIN_WF:
        return None
    if simulate_planet_shipyard_queue(state, col, now_ts=ref_now).is_busy:
        return None
    unit_cost = transmitter_unit_cost(col)
    p01_vals = p01_by_pid.get(col.planet_id, [0, 0, 0, 0])
    avail = _subtract_reserve(col.resources, Resources(*p01_vals))
    max_aff = _max_affordable_units(avail, unit_cost)
    if max_aff <= 0:
        return None
    qty = clamp_planet_ship_order_before_end(
        state, col, min(shortfall, COLONY_ESCAPE_RESERVE_BATCH_MAX, max_aff), 3, cfg, now_ts=ref_now
    )
    if qty <= 0:
        return None
    reason = (
        f"{COLONY_ESCAPE_RESERVE_TAG} {qty} Transmitters locally on [{entry.coords}] "
        f"({entry.name}; deficit {entry.deficit}/{entry.target})"
    )
    return _make_s3_build_action(col, qty, unit_cost, reason)


def _try_hub_reserve_build(
    state: GameState,
    cfg: StrategyConfig,
    plan: ColonyEscapeReservePlan,
    hub: PlanetState,
    deficits: Sequence[ColonyReserveEntry],
    *,
    unbacked_by_pid: Mapping[int, int],
    local_ordered_pids: set[int],
    existing_plan: Sequence[PlannedAction],
    p01_by_pid: Mapping[int, list[int]],
    busy_build_ship_pids: set[int],
    locked_pids: AbstractSet[int],
    ref_now: float,
) -> PlannedAction | None:
    if hub.planet_id in locked_pids or hub.planet_id in busy_build_ship_pids:
        return None
    if hub.building_level(WEAPONS_FACTORY) < COLONY_ESCAPE_RESERVE_MIN_WF:
        return None
    if simulate_planet_shipyard_queue(state, hub, now_ts=ref_now).is_busy:
        return None
    remote_entries = [
        e for e in deficits if e.planet_id not in local_ordered_pids and unbacked_by_pid.get(e.planet_id, 0) > 0
    ]
    unbacked = max(0, sum(unbacked_by_pid[e.planet_id] for e in remote_entries) - plan.hub_queued_reserve_s3)
    if unbacked <= 0 or not remote_entries:
        return None
    unit_cost = transmitter_unit_cost(hub)
    hourly_cap = _hub_hourly_batch_budget(state, hub, unit_cost)
    rem_hourly = max(0, hourly_cap - plan.ordered_1h)
    if rem_hourly <= 0:
        return None
    resv = _hub_starbase_protected_reserve(state, hub, cfg, existing_plan, p01_by_pid)
    avail = _subtract_reserve(hub.resources, resv)
    max_aff = _max_affordable_units(avail, unit_cost)
    if max_aff <= 0:
        return None
    qty = clamp_planet_ship_order_before_end(state, hub, min(rem_hourly, unbacked, max_aff), 3, cfg, now_ts=ref_now)
    if qty <= 0:
        return None
    top = remote_entries[0]
    reason = (
        f"{COLONY_ESCAPE_RESERVE_TAG} {qty} Transmitters on [{hub.coords}] for [{top.coords}] "
        f"({top.name}, deficit {top.deficit}/{top.target}; paced {hourly_cap}/h, "
        f"{plan.ordered_1h} ordered last 1h, backlog {unbacked})"
    )
    return _make_s3_build_action(hub, qty, unit_cost, reason)


def plan_colony_escape_build_actions(
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Plan paced `P2 BUILD_SHIP` (`s3`) orders only for colony shortfalls beyond staged Hub hulls."""
    if not bool(getattr(cfg, "allow_shipyard", False)):
        return []
    if state.tutorial is not None and not state.tutorial.can_complete:
        return []
    if _safe_strategy_int((state.researches or {}).get(COLONY_ESCAPE_RESERVE_DIFFUSION_KEY, 0), 0) < (
        COLONY_ESCAPE_RESERVE_MIN_DIFFUSION
    ):
        return []
    ref_now = resolve_now_ts(state, now_ts)
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=ref_now)
    if rem_end_h is not None and rem_end_h <= 0.0:
        return []
    plan = compute_colony_escape_reserves(state, cfg, now_ts=ref_now)
    if not plan.enabled or plan.total_deficit <= 0:
        return []

    waiting_by_pid, _extra_cargo, _hub_p1 = compute_colony_waiting_cargo_needs(
        state, cfg, plan, existing_plan=existing_plan, now_ts=ref_now
    )
    locked_pids = resolve_hostile_locked_planet_ids(state, now_ts=ref_now)
    by_pid = {p.planet_id: p for p in (state.planets or ())}
    hub = by_pid.get(plan.hub_planet_id) if plan.hub_planet_id is not None else None
    deficits, unbacked_by_pid = compute_unbacked_escape_deficits(
        state, cfg, plan, hub=hub, locked_pids=locked_pids, waiting_by_pid=waiting_by_pid, hub_committed_s3=_hub_p1
    )
    if not deficits:
        return []
    p01_by_pid = _collect_p01_reserved_by_planet(existing_plan)
    busy_ship_pids = {a.planet_id for a in existing_plan if a.kind == "BUILD_SHIP" and a.executable_now}
    allow_multi = bool(getattr(cfg, "allow_multi_planet", True))
    active_pid = state.active_planet_id

    out: list[PlannedAction] = []
    local_pids: set[int] = set()
    for entry in deficits:
        if not allow_multi and active_pid is not None and entry.planet_id != int(active_pid):
            continue
        col = by_pid.get(entry.planet_id)
        if col is None:
            continue
        act = _try_local_colony_build(
            state,
            cfg,
            col,
            entry,
            shortfall=unbacked_by_pid.get(entry.planet_id, 0),
            p01_by_pid=p01_by_pid,
            busy_build_ship_pids=busy_ship_pids,
            locked_pids=locked_pids,
            ref_now=ref_now,
        )
        if act is not None:
            out.append(act)
            local_pids.add(col.planet_id)
            busy_ship_pids.add(col.planet_id)

    if hub is not None and allow_multi:
        hub_act = _try_hub_reserve_build(
            state,
            cfg,
            plan,
            hub,
            deficits,
            unbacked_by_pid=unbacked_by_pid,
            local_ordered_pids=local_pids,
            existing_plan=existing_plan,
            p01_by_pid=p01_by_pid,
            busy_build_ship_pids=busy_ship_pids,
            locked_pids=locked_pids,
            ref_now=ref_now,
        )
        if hub_act is not None:
            out.append(hub_act)
    return out


def plan_colony_escape_station_actions(
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    priority_resource_need: Mapping[int, object] | None = None,
    p1_transports: Sequence[PlannedAction] = (),
    raid_s3_by_pid: Mapping[int, int] | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Plan one-way `P2 STATION` deliveries from Hub idle/staged `s3` sized by escape need and waiting cargo."""
    if not getattr(cfg, "allow_transport", False) or not getattr(cfg, "allow_multi_planet", True):
        return []
    if state.tutorial is not None and not state.tutorial.can_complete:
        return []
    if any(is_hostile_attack_alert(fa) for fa in (state.fleet_alerts or ())):
        return []
    ref_now = resolve_now_ts(state, now_ts)
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=ref_now)
    if rem_end_h is not None and rem_end_h <= 0.0:
        return []
    plan = compute_colony_escape_reserves(state, cfg, now_ts=ref_now)
    if not plan.enabled or plan.hub_planet_id is None or (plan.hub_staged_s3 <= 0 and plan.hub_idle_surplus_s3 <= 0):
        return []

    by_pid = {p.planet_id: p for p in (state.planets or ())}
    hub = by_pid.get(plan.hub_planet_id)
    if hub is None or max(0, _safe_strategy_int(hub.resources.spice, 0)) < 200:
        return []
    locked_pids = resolve_hostile_locked_planet_ids(state, now_ts=ref_now)
    if hub.planet_id in locked_pids:
        return []

    hub_docked = max(0, _safe_strategy_int(hub.ships.get("s3", 0), 0))
    waiting_by_pid, extra_cargo_by_pid, hub_p1_s3 = compute_colony_waiting_cargo_needs(
        state,
        cfg,
        plan,
        existing_plan=existing_plan,
        priority_resource_need=priority_resource_need,
        p1_transports=p1_transports,
        now_ts=ref_now,
    )
    hub_raid_s3 = max(0, _safe_strategy_int((raid_s3_by_pid or {}).get(hub.planet_id, 0), 0))
    eligible = [e for e in plan.entries if e.planet_id not in locked_pids and e.coords]
    ordered_pids, esc_alloc, cargo_alloc = allocate_escape_and_cargo_stationing(
        eligible,
        plan=plan,
        hub_docked_s3=hub_docked,
        hub_committed_s3=max(0, hub_p1_s3) + hub_raid_s3,
        waiting_by_pid=waiting_by_pid,
        extra_cargo_by_pid=extra_cargo_by_pid,
    )
    entry_by_pid = {e.planet_id: e for e in eligible}
    out: list[PlannedAction] = []
    for pid in ordered_pids:
        entry = entry_by_pid[pid]
        q1, q2 = esc_alloc.get(pid, 0), cargo_alloc.get(pid, 0)
        if (qty := q1 + q2) <= 0:
            continue
        flight_s = estimate_fleet_flight_seconds(
            hub.coords, entry.coords, {"s3": qty}, researches=state.researches, round_trip=False
        )
        if not arrives_before_end(flight_s, rem_end_h, round_trip=False):
            continue
        ships_spec = format_station_ships_spec({"s3": qty})
        dur_txt = format_flight_duration(flight_s) if flight_s > 0.0 else "in-system"
        w_mks = waiting_by_pid.get(pid, 0)
        w_note = f", +{q2} cargo s3 for {catalog.fmt_compact_int(w_mks)} waiting" if q2 > 0 else ""
        detail_note = (
            f"deficit {entry.deficit}/{entry.target}{w_note}"
            if q1 > 0
            else f"+{q2} cargo s3 for {catalog.fmt_compact_int(w_mks)} waiting"
        )
        under_alert = any(
            (is_hostile_attack_alert(fa) or bool(getattr(fa, "hostile", False)))
            and normalize_coords(getattr(fa, "target_coords", "")) == entry.coords
            for fa in (state.fleet_alerts or ())
        )
        escape_cap_mks = max(0, entry.docked_s3 + entry.inbound_station_s3) * max(1, plan.cap_per_s3)
        prio = "P1" if (q1 > 0 and (under_alert or entry.cur_mks > escape_cap_mks)) else "P2"
        out.append(
            PlannedAction(
                priority=prio,
                kind="STATION",
                planet_id=hub.planet_id,
                planet_coords=_safe_strategy_str(hub.coords),
                target_id=entry.planet_id,
                target_name=f"Station -> {entry.coords} {ships_spec}",
                reason=f"{COLONY_ESCAPE_RESERVE_TAG} Station {qty}x s3 -> [{entry.coords}] ({entry.name}; {detail_note}, {dur_txt} one-way)",
                executable_now=True,
            )
        )
    return out


__all__ = [
    "plan_colony_escape_build_actions",
    "plan_colony_escape_station_actions",
]
