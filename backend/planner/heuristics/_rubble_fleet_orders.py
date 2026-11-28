"""Rubblefields-event dynamic Recycler shipyard ordering and colony Weapons factory unlock rules."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import estimate_fleet_flight_seconds
from backend.combat.harvest_floor import MAX_RECYCLE_OUTBOUND_SECONDS
from backend.core import catalog
from backend.core._hostile_slots import DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS, effective_non_escape_slots
from backend.core._rubble_pace import resolve_rubble_period_end_epoch
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.event_rules import find_rubble_space_pass_task, resolve_rubblefields_event_state
from backend.core.hostile_alerts import (
    effective_now_ts,
    resolve_hostile_locked_planet_ids,
    resolve_starbase_hub_planet_id,
)
from backend.core.model import GameState, PlanetState, PlannedAction, homeworld_planet_id
from backend.core.raid_slots import extract_slot_rph
from backend.core.ship_timing import ship_unit_build_seconds
from backend.core.shipyard_ledger import empire_shipyard_queue_models
from backend.planner.heuristics._cargo_helpers import _in_flight_ship_counts
from backend.planner.heuristics._common import (
    _norm_planet_type,
    _safe_strategy_float,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._queues import _eff_level, _effective_building_levels_and_energy
from backend.planner.heuristics._rubble_fleet_wf import (
    RECYCLER_SHIP_ID,
    RUBBLE_WF_TARGET_LEVEL,
    _DebrisBucket,
    _drain_work_hours,
    _emit_yard_recycler_orders,
    _in_flight_recycle_coverage,
    _plan_colony_weapons_factory_builds,
    _simulate_additional_needed,
    _uncovered_debris_targets,
)
from backend.planner.heuristics._shipyard_quota_guards import is_static_quota_ship_action, resolve_ship_offer_meta
from backend.planner.heuristics._types import RUBBLE_FLEET_ORDER_TAG, WEAPONS_FACTORY

_RECYCLER_PAYBACK_MULT: float = 2.0


def _resolve_event_remaining_hours(
    state: GameState, cfg: StrategyConfig, ev: Mapping[str, object], ref_now: float
) -> float:
    rs = state.raid_stats if isinstance(state.raid_stats, Mapping) else {}
    sp_status = rs.get("space_pass_status")
    sp_task = find_rubble_space_pass_task(sp_status)
    end_epoch = resolve_rubble_period_end_epoch(ev, sp_status, sp_task, now_ts=ref_now)
    rem_h = ((end_epoch - ref_now) / 3600.0) if end_epoch is not None else 24.0
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=ref_now)
    if rem_end_h is not None:
        rem_h = min(rem_h, rem_end_h)
    return max(0.0, rem_h)


def _hub_has_unmet_p0(state: GameState, existing_plan: Sequence[PlannedAction], locked_pids: AbstractSet[int]) -> bool:
    hub_pid = resolve_starbase_hub_planet_id(state) or homeworld_planet_id(state)
    if hub_pid is None:
        return False
    if hub_pid in locked_pids:
        return True
    return any(act.planet_id == hub_pid and _safe_strategy_str(act.priority).upper() == "P0" for act in existing_plan)


def _qualifies_for_recycler(state: GameState, planet: PlanetState, eff_buildings: Mapping[str, int]) -> bool:
    if _eff_level(planet, eff_buildings, WEAPONS_FACTORY) < RUBBLE_WF_TARGET_LEVEL:
        return False
    return not catalog.missing_prerequisites(
        "ships", "recycler", buildings=eff_buildings, researches=state.researches or {}
    )


def _launchable_recycle_slots(
    state: GameState,
    cfg: StrategyConfig,
    ev: Mapping[str, object],
    *,
    existing_plan: Sequence[PlannedAction],
    used_by_orig: Mapping[str, int],
    in_flight_recycle_fleets: int,
    locked_pids: AbstractSet[int],
    best_debris_rph: float,
    recycler_planet_count: int,
    attack_planet_count: int,
) -> int:
    harvest_cap = min(12, max(5, 3 * max(attack_planet_count, recycler_planet_count, 1)))
    competing_attacks = sum(
        1
        for act in existing_plan
        if act.kind == "ATTACK"
        and act.executable_now
        and (best_debris_rph <= 0.0 or extract_slot_rph(act) >= best_debris_rph)
    )
    listable_slots = max(0, harvest_cap - competing_attacks)
    if listable_slots <= 0:
        return 0

    col_res = max(
        0,
        _safe_strategy_int(
            getattr(cfg, "colony_escape_reserved_slots", DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS),
            DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS,
        ),
    )
    spy_res = max(0, _safe_strategy_int(getattr(cfg, "reserved_spy_slots", 1), 1))
    rs = state.raid_stats if isinstance(state.raid_stats, Mapping) else {}
    raw_limits = rs.get("fleet_slot_limits")
    limits = raw_limits if isinstance(raw_limits, Mapping) else {}

    free_slots_total = 0
    for planet in state.planets or ():
        if _norm_planet_type(planet) == "raid" or planet.planet_id in locked_pids:
            continue
        pid = planet.planet_id
        fallback = 1 + max(0, planet.building_level(10))
        phys = max(0, _safe_strategy_int(limits.get(pid, limits.get(str(pid), fallback)), fallback))
        usable = effective_non_escape_slots(phys, planet, state=state, colony_reserved=col_res)
        has_probes = _safe_strategy_int((planet.ships or {}).get("s10", 0), 0) > 0
        eff_spy = min(spy_res, max(0, usable - 1)) if (spy_res > 0 and has_probes) else 0
        orig_c = normalize_coords(_safe_strategy_str(planet.coords))
        used = max(_safe_strategy_int(getattr(planet, "active_fleet_slots", 0), 0), used_by_orig.get(orig_c, 0))
        free_slots_total += max(0, usable - eff_spy - used)

    max_conc = _safe_strategy_int(ev.get("max_concurrent_slots"), 0)
    conc_open = max(0, max_conc - in_flight_recycle_fleets) if max_conc > 0 else free_slots_total
    return min(listable_slots, free_slots_total, conc_open)


def _collect_recycle_yards_and_buckets(
    state: GameState,
    targets_raw: Sequence[tuple[str, int]],
    *,
    locked_pids: AbstractSet[int],
    per_rec_cap: int,
    rem_event_h: float,
) -> tuple[list[PlanetState], list[_DebrisBucket], float, int, int]:
    active = state.active_planet()
    active_pid = getattr(active, "planet_id", None)
    qualifying_yards: list[PlanetState] = []
    attack_planets = 0
    rec_planets = 0
    for planet in state.planets or ():
        if _norm_planet_type(planet) == "raid":
            continue
        ships = planet.ships or {}
        if any(_safe_strategy_int(ships.get(k, 0), 0) > 0 for k in ("s4", "s5", "s6", "s7", "s13", "s14", "s15")):
            attack_planets += 1
        if planet.planet_id in locked_pids:
            continue
        eff_b, _ = _effective_building_levels_and_energy(state, planet, is_active_planet=planet.planet_id == active_pid)
        has_rec_yard = _qualifies_for_recycler(state, planet, eff_b)
        if _safe_strategy_int(ships.get("s11", 0), 0) > 0 or has_rec_yard:
            rec_planets += 1
        if has_rec_yard:
            qualifying_yards.append(planet)

    eval_origins = qualifying_yards or [
        p for p in (state.planets or ()) if _norm_planet_type(p) != "raid" and p.planet_id not in locked_pids
    ]
    buckets: list[_DebrisBucket] = []
    best_one_wave_rph = 0.0
    researches = state.researches or {}
    for tc, rem_d in targets_raw:
        best_rt_h: float | None = None
        for yard in eval_origins:
            if not yard.coords:
                continue
            out_s = estimate_fleet_flight_seconds(yard.coords, tc, {"s11": 1}, researches=researches, round_trip=False)
            if out_s <= 0.0 or out_s > MAX_RECYCLE_OUTBOUND_SECONDS:
                continue
            rt_h = (2.0 * out_s) / 3600.0
            if rt_h <= rem_event_h + 1e-9 and (best_rt_h is None or rt_h < best_rt_h):
                best_rt_h = rt_h
        if best_rt_h is None:
            continue
        best_one_wave_rph = max(best_one_wave_rph, float(rem_d) / max(1e-6, best_rt_h))
        work_h = (float(rem_d) / float(per_rec_cap)) * best_rt_h
        buckets.append(_DebrisBucket(coords=tc, rem_debris=float(rem_d), rt_h=best_rt_h, rem_work_h=work_h))
    buckets.sort(key=lambda b: (b.rt_h, -b.rem_debris))
    return qualifying_yards, buckets, best_one_wave_rph, max(1, rec_planets), max(1, attack_planets)


def _yard_timing_baseline(
    state: GameState, qualifying_yards: list[PlanetState], q_models: Mapping[int, object]
) -> tuple[float, float]:
    speedup = max(1.0, float(state.speedup_factor or 1.0))
    if not qualifying_yards:
        unit_s = ship_unit_build_seconds(
            RECYCLER_SHIP_ID, wf_level=RUBBLE_WF_TARGET_LEVEL, micro_level=0, speedup=speedup
        )
        return 0.0, (unit_s / 3600.0) if unit_s else 0.0
    qualifying_yards.sort(
        key=lambda p: (
            _safe_strategy_float(getattr(q_models.get(p.planet_id), "queued_hours", 0.0), 0.0),
            -p.building_level(WEAPONS_FACTORY),
            -p.building_level(17),
        )
    )
    top_yard = qualifying_yards[0]
    queue_delay_h = _safe_strategy_float(getattr(q_models.get(top_yard.planet_id), "queued_hours", 0.0), 0.0)
    unit_s = ship_unit_build_seconds(
        RECYCLER_SHIP_ID,
        wf_level=max(1, top_yard.building_level(WEAPONS_FACTORY)),
        micro_level=max(0, top_yard.building_level(17)),
        speedup=speedup,
    )
    return queue_delay_h, (unit_s / 3600.0) if unit_s else 0.0


def _emp_owned_recyclers(state: GameState, emp_q_totals: Mapping[int, int]) -> int:
    docked = sum(max(0, _safe_strategy_int((p.ships or {}).get("s11", 0), 0)) for p in (state.planets or ()))
    queued = max(0, _safe_strategy_int(emp_q_totals.get(RECYCLER_SHIP_ID, 0), 0))
    inflight = max(0, _safe_strategy_int(_in_flight_ship_counts(state).get("s11", 0), 0))
    return docked + queued + inflight


def plan_rubble_event_recycler_and_wf_orders(
    state: GameState,
    cfg: StrategyConfig,
    existing_plan: Sequence[PlannedAction] = (),
    *,
    priority_resource_need: Mapping[int, object] | None = None,
    now_ts: float | None = None,
) -> tuple[list[PlannedAction], list[PlannedAction], bool]:
    """Plan active Rubblefields-event `s11` orders & `b9` colony unlocks (`(s11_orders, wf_builds, suppress_static_s11)`)."""
    if not getattr(cfg, "allow_shipyard", True):
        return [], [], False
    ref_now = float(now_ts) if now_ts is not None else effective_now_ts(state)
    ev = resolve_rubblefields_event_state(state, cfg, now_ts=ref_now)
    if not bool(ev.get("event_active")):
        return [], [], False

    locked_pids = resolve_hostile_locked_planet_ids(state, now_ts=ref_now)
    if _hub_has_unmet_p0(state, existing_plan, locked_pids):
        return [], [], True
    rem_event_h = _resolve_event_remaining_hours(state, cfg, ev, ref_now)
    if rem_event_h <= 0.0:
        return [], [], True

    miner_spec = max(0, _safe_strategy_int(getattr(getattr(state, "specializations", None), "miner", 0), 0))
    per_rec_cap = max(1, _safe_strategy_int(fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_spec), 20_000))
    covered_by_coords, used_by_orig, in_flight_rec_fleets = _in_flight_recycle_coverage(state, per_rec_cap)
    targets_raw = _uncovered_debris_targets(state, covered_by_coords)
    if not targets_raw:
        return [], [], True

    qualifying_yards, buckets, best_one_wave_rph, rec_planets, attack_planets = _collect_recycle_yards_and_buckets(
        state, targets_raw, locked_pids=locked_pids, per_rec_cap=per_rec_cap, rem_event_h=rem_event_h
    )
    if not buckets:
        return [], [], True
    launchable = _launchable_recycle_slots(
        state,
        cfg,
        ev,
        existing_plan=existing_plan,
        used_by_orig=used_by_orig,
        in_flight_recycle_fleets=in_flight_rec_fleets,
        locked_pids=locked_pids,
        best_debris_rph=best_one_wave_rph,
        recycler_planet_count=rec_planets,
        attack_planet_count=attack_planets,
    )
    if launchable <= 0:
        return [], [], True

    q_models, emp_q_totals = empire_shipyard_queue_models(state, now_ts=ref_now, include_raid=True)
    _, unit_cost = resolve_ship_offer_meta("recycler", None)
    unit_res = float(unit_cost.pig_iron + unit_cost.metal + unit_cost.kryptonite + unit_cost.spice)
    min_extra_harvest = _RECYCLER_PAYBACK_MULT * max(1.0, unit_res)
    queue_delay_h, unit_build_h = _yard_timing_baseline(state, qualifying_yards, q_models)
    desired_add, uncovered_pool = _simulate_additional_needed(
        buckets[:launchable],
        emp_owned_s11=_emp_owned_recyclers(state, emp_q_totals),
        per_rec_cap=per_rec_cap,
        rem_event_h=rem_event_h,
        queue_delay_h=queue_delay_h,
        unit_build_h=unit_build_h,
        min_extra_harvest=min_extra_harvest,
    )
    if desired_add <= 0:
        return [], [], True

    s11_orders = _emit_yard_recycler_orders(
        state,
        cfg,
        qualifying_yards,
        q_models=q_models,
        desired_additional=desired_add,
        existing_plan=existing_plan,
        priority_resource_need=priority_resource_need,
        rem_event_h=rem_event_h,
        ref_now=ref_now,
    )
    ordered_now = sum(max(0, a.target_level or 0) for a in s11_orders if a.executable_now)
    if ordered_now > 0:
        _drain_work_hours(uncovered_pool, float(ordered_now) * max(0.0, rem_event_h - queue_delay_h), per_rec_cap)
        uncovered_pool = [b for b in uncovered_pool if b.rem_work_h > 1e-6]
    wf_builds = (
        _plan_colony_weapons_factory_builds(
            state,
            uncovered_pool=uncovered_pool,
            per_rec_cap=per_rec_cap,
            unit_res=unit_res,
            min_extra_harvest=min_extra_harvest,
            rem_event_h=rem_event_h,
            existing_plan=existing_plan,
            priority_resource_need=priority_resource_need,
            locked_pids=locked_pids,
        )
        if desired_add > ordered_now
        else []
    )
    return s11_orders, wf_builds, True


def append_rubble_event_fleet_and_wf_orders(
    plan: list[PlannedAction],
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    priority_resource_need: Mapping[int, object] | None = None,
    now_ts: float | None = None,
) -> None:
    """Append event Recycler & Weapons factory orders in place and suppress redundant static `s11` quotas."""
    context_plan = [*existing_plan, *plan]
    s11_orders, wf_builds, suppress_static = plan_rubble_event_recycler_and_wf_orders(
        state, cfg, context_plan, priority_resource_need=priority_resource_need, now_ts=now_ts
    )
    if suppress_static:
        plan[:] = [a for a in plan if not (is_static_quota_ship_action(a) and a.target_id == RECYCLER_SHIP_ID)]
    if s11_orders:
        plan.extend(s11_orders)
    if wf_builds:
        plan.extend(wf_builds)


__all__ = [
    "RECYCLER_SHIP_ID",
    "RUBBLE_FLEET_ORDER_TAG",
    "RUBBLE_WF_TARGET_LEVEL",
    "append_rubble_event_fleet_and_wf_orders",
    "plan_rubble_event_recycler_and_wf_orders",
]
