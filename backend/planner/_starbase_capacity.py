"""Starbase shipyard capacity vs demand model (income + 3-day stock backlog, b17 vs colony b9)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import time
from typing import Protocol, runtime_checkable

from backend.core import catalog
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.economy_focus import effective_payback_window_days
from backend.core.event_income_horizon import (
    cap_battle_reports_24h_per_hour,
    extract_event_income_windows_from_state,
)
from backend.core.model import Resources, normalize_planet_type
from backend.core.ship_timing import ship_unit_build_seconds
from backend.planner._starbase_counts import (
    STARBASE_SHIP_ID,
    count_in_flight_starbases,
    effective_hub_buildings_and_queue,
    normal_planet_count,
    program_unlock_active,
    select_hub_planet,
)
from backend.planner._starbase_prices import STARBASE_RECIPE, PriceVec4, compute_starbase_price_vector
from backend.planner.config_optimizer import (
    RESOURCE_KEYS,
    building_level_flows,
    building_time_divisor,
    solar_cell_energy_per_unit,
    technology_multiplier,
)

STARBASE_CAPACITY_PREFIX: str = "Starbase capacity:"
STARBASE_STOCK_BACKLOG_DAYS: float = 3.0
DEV_CENTER_ID: int = 7
WEAPONS_FACTORY_ID: int = 9
MICROSYSTEM_ID: int = 17
DEV_CENTER_FOR_B9: int = 3
DEV_CENTER_FOR_B17: int = 12
ENERGY_TECH_KEY: str = "r2"
ENERGY_TECH_FOR_B17: int = 10
_FLOW_BLDGS: tuple[str, ...] = ("b1", "b2", "b3", "b4", "b5", "b6")
_MINE_BLDGS: frozenset[str] = frozenset({"b1", "b2", "b3", "b4"})
_RESERVE_KINDS: frozenset[str] = frozenset({"BUILD", "WAIT_RESOURCES", "RESEARCH", "BUILD_SHIP"})


@runtime_checkable
class _CapConfigProto(Protocol):
    starbase_program_enabled: bool
    starbase_min_weapons_factory_level: int
    starbase_colony_shipyards_enabled: bool
    starbase_shipyard_max_planets: int
    planner_valuation: str
    payback_window_days: float
    min_colony_fields: int


@runtime_checkable
class _CapPlanetProto(Protocol):
    planet_id: int
    coords: str
    planet_type: str
    fields_max: int
    fields_used: int
    buildings: Mapping[str, int]
    ships: Mapping[str, int]
    resources: object

    def building_level(self, building_id: int) -> int: ...


@runtime_checkable
class _CapPlanetTempProto(Protocol):
    temperature: int


@runtime_checkable
class _CapStateProto(Protocol):
    planets: Sequence[_CapPlanetProto]
    researches: Mapping[str, int]
    active_planet_id: int | None
    active_queues: Sequence[object]


@runtime_checkable
class _CapRaidStatsStateProto(Protocol):
    raid_stats: Mapping[str, object] | None
    timestamp: float
    speedup_factor: float


@runtime_checkable
class _CapActionProto(Protocol):
    priority: str
    kind: str
    planet_id: int
    target_level: int | None
    cost: object
    missing: object
    reason: str


@dataclass(frozen=True)
class StarbaseCapacitySnapshot:
    """Empire starbase demand vs active/planned shipyard capacity."""

    active_shipyard_planets: int
    planned_shipyard_planets: int
    active_cap_per_day: float
    planned_cap_per_day: float
    potential_s16_per_day: float
    stock_starbases: float
    demand_per_day: float
    price_weights: PriceVec4
    unlock_in_reach: bool


@dataclass(frozen=True)
class StarbaseCapacityChoice:
    """Best capacity expansion candidate (hub `b17` or colony `b9->13`) passing payback."""

    kind: str  # "hub_b17" | "colony_b9"
    planet_id: int
    planet_coords: str
    target_building_id: int
    target_level: int
    added_per_day: float
    delta_per_day: float
    weighted_cost: float
    build_hours: float
    payback_hours: float
    demand_per_day: float
    capacity_per_day: float
    needs_r2_10: bool
    reason: str


def _fmt_compact(val: float) -> str:
    if val >= 1_000_000_000.0:
        return f"{val / 1_000_000_000.0:.2f}B"
    if val >= 1_000_000.0:
        return f"{val / 1_000_000.0:.2f}M"
    if val >= 1_000.0:
        return f"{val / 1_000.0:.1f}k"
    return str(int(round(val)))


def _res_tuple(raw: object | None) -> tuple[int, int, int, int]:
    if raw is None:
        return (0, 0, 0, 0)
    if isinstance(raw, Mapping):
        return tuple(max(0, coerce_int(raw.get(k, 0), 0)) for k in RESOURCE_KEYS)  # type: ignore[return-value]
    if isinstance(raw, Resources):
        return (max(0, raw.pig_iron), max(0, raw.metal), max(0, raw.kryptonite), max(0, raw.spice))
    return (0, 0, 0, 0)


def capacity_unlock_in_reach(researches: Mapping[str, int] | None) -> bool:
    """Return True once Graviton >= 8 or Black hole research >= 1 (avoid premature spending)."""
    rmap = researches or {}
    return max(0, coerce_int(rmap.get("r13", 0), 0)) >= 8 or max(0, coerce_int(rmap.get("r15", 0), 0)) >= 1


def starbase_shipyard_rate_per_day(
    b9_level: int,
    b17_level: int,
    speedup: float,
    *,
    min_wf: int = 13,
) -> float:
    """Return Imperial starbases/day produced by one shipyard (`0` when `b9 < min_wf`)."""
    if coerce_int(b9_level, 0) < max(1, min_wf):
        return 0.0
    unit_s = ship_unit_build_seconds(
        STARBASE_SHIP_ID,
        wf_level=b9_level,
        micro_level=b17_level,
        speedup=max(1.0, float(speedup)),
    )
    return (86_400.0 / unit_s) if (unit_s is not None and unit_s > 0.0) else 0.0


def _state_speedup(state: object) -> float:
    if isinstance(state, _CapRaidStatsStateProto):
        sp = coerce_finite_float(state.speedup_factor, 1.0)
        return sp if sp > 0.0 else 1.0
    return 1.0


def _won_loot_24h_from_state(
    state: object, *, payback_window_hours: float = 336.0, now_ts: float | None = None
) -> PriceVec4:
    if not isinstance(state, _CapRaidStatsStateProto):
        return (0.0, 0.0, 0.0, 0.0)
    rs = state.raid_stats
    raw_reports = rs.get("battle_reports") if isinstance(rs, Mapping) else None
    if not isinstance(raw_reports, Sequence) or isinstance(raw_reports, (str, bytes)):
        return (0.0, 0.0, 0.0, 0.0)
    st_ts = coerce_finite_float(state.timestamp, 0.0)
    ref_now = (
        coerce_finite_float(now_ts, 0.0)
        if now_ts is not None and coerce_finite_float(now_ts, 0.0) > 0.0
        else (st_ts if st_ts > 0.0 else time.time())
    )
    windows = extract_event_income_windows_from_state(state, now_ts=ref_now, lookback_hours=48.0)
    if windows and any(w.matches_class("raid") for w in windows):
        rows = [r for r in raw_reports if isinstance(r, Mapping)]
        return cap_battle_reports_24h_per_hour(rows, windows, now_ts=ref_now, horizon_hours=payback_window_hours)
    cutoff, skew_max = ref_now - 86_400.0, ref_now + 60.0
    totals = [0.0, 0.0, 0.0, 0.0]
    for row in raw_reports:
        if not isinstance(row, Mapping):
            continue
        ts = coerce_finite_float(row.get("ts", row.get("ingested_ts")), 0.0)
        if ts <= 0.0 or ts < cutoff or ts > skew_max:
            continue
        won_v = row.get("won")
        is_win = bool(won_v) if won_v is not None else str(row.get("outcome") or "").strip().lower() == "win"
        if not is_win:
            continue
        raw_l = row.get("loot")
        lmap: Mapping[str, object] = raw_l if isinstance(raw_l, Mapping) else row
        for idx, rk in enumerate(RESOURCE_KEYS):
            totals[idx] += max(0.0, coerce_finite_float(lmap.get(rk), 0.0))
    return (totals[0] / 24.0, totals[1] / 24.0, totals[2] / 24.0, totals[3] / 24.0)


def empire_potential_and_weights(
    state: object,
    *,
    prev_prices: object = None,
    payback_window_hours: float = 336.0,
    now_ts: float | None = None,
) -> tuple[float, PriceVec4, dict[str, object]]:
    """Compute `(potential_s16_per_day, bottleneck_weights, meta)` directly from live `GameState`."""
    speedup = _state_speedup(state)
    res_map = state.researches or {} if isinstance(state, _CapStateProto) else {}
    r1 = max(0, coerce_int(res_map.get("r1", 0), 0))
    r2 = max(0, coerce_int(res_map.get("r2", 0), 0))
    r2_mult = float(technology_multiplier("r2", r2))
    flow_cache: dict[tuple[str, int, int], tuple[float, ...]] = {}
    mined_pig = b2_cap = kry_hr = spice_hr = spare_pig = 0.0
    planets = state.planets if isinstance(state, _CapStateProto) else ()
    for p in planets:
        if normalize_planet_type(p) != "normal":
            continue
        lvls = p.buildings or {}
        if not lvls and coerce_int(p.fields_used, 0) <= 0:
            continue
        temp = coerce_int(p.temperature, 0) if isinstance(p, _CapPlanetTempProto) else 0
        solar = max(0, coerce_int((p.ships or {}).get("s9", 0), 0))
        spare_pig += float(_res_tuple(p.resources)[0])
        totals = [0.0] * 8
        for bk in _FLOW_BLDGS:
            lvl = max(0, coerce_int(lvls.get(bk, 0), 0))
            if lvl <= 0:
                continue
            ck = (bk, lvl, temp)
            flows = flow_cache.get(ck)
            if flows is None:
                ctx = {
                    "speedup_factor": speedup,
                    "planet_temperature_c": temp,
                    "r1_mining_tech": r1 if bk in _MINE_BLDGS else 0,
                    "r2_energy_tech": r2,
                }
                flows = flow_cache[ck] = tuple(float(v) for v in building_level_flows(bk, lvl, ctx))
            for pos, fv in enumerate(flows):
                totals[pos] += fv
        if solar > 0:
            totals[6] += float(solar) * float(solar_cell_energy_per_unit(temp)) * r2_mult
        pwr = min(1.0, totals[6] / totals[7]) if totals[7] > 0.0 else 1.0
        mined_pig += totals[0] * pwr
        b2_cap += totals[1] * pwr
        kry_hr += totals[2] * pwr
        spice_hr += totals[3] * pwr - totals[5]
    weights, meta = compute_starbase_price_vector(
        mined_pig_per_hour=mined_pig,
        b2_metal_cap_per_hour=b2_cap,
        kryptonite_per_hour=kry_hr,
        spice_per_hour=spice_hr,
        spare_pig_stock=spare_pig,
        won_loot_24h_per_hour=_won_loot_24h_from_state(state, payback_window_hours=payback_window_hours, now_ts=now_ts),
        prev_prices=prev_prices,
    )
    pot = max(0.0, coerce_finite_float(meta.get("potential_starbases_per_day"), 0.0))
    return pot, weights, meta


def empire_starbase_stock_above_reserves(
    state: object,
    *,
    existing_plan: Sequence[object] = (),
) -> tuple[float, tuple[int, int, int]]:
    """Compute how many full starbases empire Metal/Kry/Spice stock above P0/P1 reserves can pay."""
    resv_by_pid: dict[int, list[int]] = {}
    missing_pool = [0, 0, 0]
    saw_build: set[int] = set()
    saw_res: set[int] = set()
    for raw_act in existing_plan:
        if not isinstance(raw_act, _CapActionProto):
            continue
        if raw_act.priority not in ("P0", "P1") or raw_act.kind not in _RESERVE_KINDS:
            continue
        rsn = str(raw_act.reason or "")
        if rsn.startswith(STARBASE_CAPACITY_PREFIX):
            continue
        pid = int(raw_act.planet_id)
        cost_t = _res_tuple(raw_act.cost)
        miss_t = _res_tuple(raw_act.missing)
        mult = 1
        if raw_act.kind in ("BUILD", "WAIT_RESOURCES"):
            if pid in saw_build:
                continue
            saw_build.add(pid)
        elif raw_act.kind == "RESEARCH":
            if pid in saw_res or "running" in rsn.lower():
                continue
            saw_res.add(pid)
        elif raw_act.kind == "BUILD_SHIP":
            mult = max(1, coerce_int(raw_act.target_level, 1))
        bucket = resv_by_pid.setdefault(pid, [0, 0, 0])
        for i in range(3):
            bucket[i] += cost_t[i + 1] * mult
            missing_pool[i] += miss_t[i + 1]
    avail = [0, 0, 0]
    planets = state.planets if isinstance(state, _CapStateProto) else ()
    for p in planets:
        if normalize_planet_type(p) != "normal":
            continue
        stock = _res_tuple(p.resources)
        resv = resv_by_pid.get(int(p.planet_id), [0, 0, 0])
        for i in range(3):
            avail[i] += max(0, stock[i + 1] - resv[i])
    free = tuple(max(0, avail[i] - missing_pool[i]) for i in range(3))
    sb_cnt = min(free[0] / STARBASE_RECIPE[1], free[1] / STARBASE_RECIPE[2], free[2] / STARBASE_RECIPE[3])
    return max(0.0, sb_cnt), (free[0], free[1], free[2])


def evaluate_starbase_capacity(
    state: object,
    config: object | None = None,
    *,
    existing_plan: Sequence[object] = (),
    potential_s16_per_day: float | None = None,
    price_weights: PriceVec4 | None = None,
    now_ts: float | None = None,
) -> StarbaseCapacitySnapshot:
    """Compute live empire Starbase demand vs active & planned shipyard capacity."""
    speedup = _state_speedup(state)
    min_wf = max(1, config.starbase_min_weapons_factory_level) if isinstance(config, _CapConfigProto) else 13
    col_on = bool(config.starbase_colony_shipyards_enabled) if isinstance(config, _CapConfigProto) else True
    hub = select_hub_planet(state)  # type: ignore[arg-type]
    hub_pid = int(hub.planet_id) if hub is not None else -1
    pb_h = (
        max(0.0, effective_payback_window_days(config, default=14.0)) * 24.0
        if isinstance(config, _CapConfigProto)
        else 336.0
    )
    eff_pot, auto_w, _ = empire_potential_and_weights(state, payback_window_hours=pb_h, now_ts=now_ts)
    pot = max(0.0, float(potential_s16_per_day)) if potential_s16_per_day is not None else eff_pot
    w = price_weights if price_weights is not None else auto_w
    stock_sb, _ = empire_starbase_stock_above_reserves(state, existing_plan=existing_plan)
    rem_end_h = resolve_remaining_end_hours(state, config, now_ts=now_ts)
    if rem_end_h is not None:
        if rem_end_h <= 0.0:
            demand = 0.0
        else:
            backlog_d = max(1e-6, min(STARBASE_STOCK_BACKLOG_DAYS, rem_end_h / 24.0))
            demand = pot + stock_sb / backlog_d
    else:
        demand = pot + stock_sb / STARBASE_STOCK_BACKLOG_DAYS
    res_map = state.researches if isinstance(state, _CapStateProto) else {}

    act_n = plan_n = 0
    act_cap = plan_cap = 0.0
    planets = state.planets if isinstance(state, _CapStateProto) else ()
    for p in planets:
        if normalize_planet_type(p) != "normal":
            continue
        pid = int(p.planet_id)
        is_hub = pid == hub_pid
        if not is_hub and not col_on:
            continue
        live_b9 = max(0, coerce_int(p.building_level(WEAPONS_FACTORY_ID), 0))
        live_b17 = max(0, coerce_int(p.building_level(MICROSYSTEM_ID), 0))
        if live_b9 >= min_wf:
            act_n += 1
            act_cap += starbase_shipyard_rate_per_day(live_b9, live_b17, speedup, min_wf=min_wf)
        eff_b, _ = effective_hub_buildings_and_queue(state, p)  # type: ignore[arg-type]
        eff_b9 = max(live_b9, eff_b.get("b9", 0))
        eff_b17 = max(live_b17, eff_b.get("b17", 0))
        planned_b9 = max(eff_b9, min_wf) if is_hub else eff_b9
        if planned_b9 >= min_wf:
            plan_n += 1
            plan_cap += starbase_shipyard_rate_per_day(planned_b9, eff_b17, speedup, min_wf=min_wf)
    return StarbaseCapacitySnapshot(
        active_shipyard_planets=act_n,
        planned_shipyard_planets=plan_n,
        active_cap_per_day=act_cap,
        planned_cap_per_day=plan_cap,
        potential_s16_per_day=pot,
        stock_starbases=stock_sb,
        demand_per_day=demand,
        price_weights=w,
        unlock_in_reach=capacity_unlock_in_reach(res_map),
    )


def _bundle_cost_and_hours(
    steps: Sequence[tuple[str, int, int]],
    b7_lvl: int,
    b17_lvl: int,
    lab_b8: int,
    speedup: float,
    w: PriceVec4,
) -> tuple[float, float]:
    cost_w = dur_h = 0.0
    cur_b7, cur_b17 = b7_lvl, b17_lvl
    for kind_s, uid, lvl in steps:
        c_raw: object
        if kind_s == "b":
            c_raw = catalog.building_cost(uid, lvl)
            row = catalog.building_level_stats(uid, lvl)
            base_s = coerce_finite_float(row.get("base_time_s"), 0.0)
            div = building_time_divisor(cur_b7, cur_b17, speedup)
            dur_h += base_s / max(1.0, div) / 3600.0
            if uid == DEV_CENTER_ID:
                cur_b7 = max(cur_b7, lvl)
            elif uid == MICROSYSTEM_ID:
                cur_b17 = max(cur_b17, lvl)
        else:
            r_row = (catalog.RESEARCH_BY_ID.get(f"r{uid}") or {}).get("levels", {}).get(lvl, {})
            c_raw = r_row.get("cost") if isinstance(r_row, Mapping) else {}
            base_s = coerce_finite_float(r_row.get("base_time_s"), 0.0) if isinstance(r_row, Mapping) else 0.0
            dur_h += catalog.research_seconds(base_s, lab_b8, speedup) / 3600.0
        ct = _res_tuple(c_raw)
        cost_w += w[0] * ct[0] + w[1] * ct[1] + w[2] * ct[2] + w[3] * ct[3]
    return cost_w, dur_h


def _eval_hub_b17_choice(
    state: _CapStateProto,
    hub: _CapPlanetProto,
    snap: StarbaseCapacitySnapshot,
    *,
    min_wf: int,
    speedup: float,
    lab_b8: int,
    r2_cur: int,
    pb_win_h: float,
    recipe_w: float,
) -> StarbaseCapacityChoice | None:
    eff_hub, _ = effective_hub_buildings_and_queue(state, hub)  # type: ignore[arg-type]
    live_b7, live_b17 = hub.building_level(DEV_CENTER_ID), hub.building_level(MICROSYSTEM_ID)
    eff_b7, eff_b17 = max(live_b7, eff_hub.get("b7", 0)), max(live_b17, eff_hub.get("b17", 0))
    eff_b9 = max(min_wf, hub.building_level(WEAPONS_FACTORY_ID), eff_hub.get("b9", 0))
    need_fields = max(0, DEV_CENTER_FOR_B17 - live_b7) + (eff_b17 + 1 - live_b17)
    if hub.fields_max > 0 and (hub.fields_max - hub.fields_used) < need_fields:
        return None
    nxt_b17 = eff_b17 + 1
    steps: list[tuple[str, int, int]] = [("b", DEV_CENTER_ID, lvl) for lvl in range(eff_b7 + 1, DEV_CENTER_FOR_B17 + 1)]
    steps.extend(("r", 2, lvl) for lvl in range(r2_cur + 1, ENERGY_TECH_FOR_B17 + 1))
    steps.append(("b", MICROSYSTEM_ID, nxt_b17))
    cost_w, dur_h = _bundle_cost_and_hours(steps, eff_b7, eff_b17, lab_b8, speedup, snap.price_weights)
    added = starbase_shipyard_rate_per_day(eff_b9, nxt_b17, speedup, min_wf=min_wf) - starbase_shipyard_rate_per_day(
        eff_b9, eff_b17, speedup, min_wf=min_wf
    )
    delta = min(snap.demand_per_day - snap.planned_cap_per_day, added)
    pb_h = dur_h + cost_w / (delta * recipe_w / 24.0) if delta > 0.0 else math.inf
    if pb_h >= math.inf or (pb_win_h > 0.0 and pb_h > pb_win_h):
        return None
    rsn = (
        f"{STARBASE_CAPACITY_PREFIX} Microsystem accelerator {nxt_b17} at hub, "
        f"+{added:.2f}/day for {_fmt_compact(cost_w)}, "
        f"demand {snap.demand_per_day:.1f}/day vs capacity {snap.planned_cap_per_day:.2f}"
    )
    return StarbaseCapacityChoice(
        "hub_b17",
        int(hub.planet_id),
        str(hub.coords or ""),
        MICROSYSTEM_ID,
        nxt_b17,
        added,
        delta,
        cost_w,
        dur_h,
        pb_h,
        snap.demand_per_day,
        snap.planned_cap_per_day,
        r2_cur < ENERGY_TECH_FOR_B17,
        rsn,
    )


def _eval_colony_b9_choice(
    state: _CapStateProto,
    col: _CapPlanetProto,
    snap: StarbaseCapacitySnapshot,
    *,
    min_wf: int,
    min_col_fields: int,
    speedup: float,
    lab_b8: int,
    pb_win_h: float,
    recipe_w: float,
) -> StarbaseCapacityChoice | None:
    if coerce_int(col.fields_used, 0) <= 0 and not (col.buildings or {}):
        return None
    if col.fields_max > 0 and col.fields_max < min_col_fields:
        return None
    eff_col, _ = effective_hub_buildings_and_queue(state, col)  # type: ignore[arg-type]
    col_b7, col_b9, col_b17 = (
        col.building_level(DEV_CENTER_ID),
        col.building_level(WEAPONS_FACTORY_ID),
        col.building_level(MICROSYSTEM_ID),
    )
    eff_b7, eff_b9, eff_b17 = (
        max(col_b7, eff_col.get("b7", 0)),
        max(col_b9, eff_col.get("b9", 0)),
        max(col_b17, eff_col.get("b17", 0)),
    )
    if eff_b9 >= min_wf:
        return None
    need_f = max(0, DEV_CENTER_FOR_B9 - col_b7) + (min_wf - col_b9)
    if col.fields_max > 0 and (col.fields_max - col.fields_used) < need_f:
        return None
    steps = [("b", DEV_CENTER_ID, lvl) for lvl in range(eff_b7 + 1, DEV_CENTER_FOR_B9 + 1)]
    steps.extend(("b", WEAPONS_FACTORY_ID, lvl) for lvl in range(eff_b9 + 1, min_wf + 1))
    cost_w, dur_h = _bundle_cost_and_hours(steps, eff_b7, eff_b17, lab_b8, speedup, snap.price_weights)
    added = starbase_shipyard_rate_per_day(min_wf, eff_b17, speedup, min_wf=min_wf)
    delta = min(snap.demand_per_day - snap.planned_cap_per_day, added)
    pb_h = dur_h + cost_w / (delta * recipe_w / 24.0) if delta > 0.0 else math.inf
    if pb_h >= math.inf or (pb_win_h > 0.0 and pb_h > pb_win_h):
        return None
    rsn = (
        f"{STARBASE_CAPACITY_PREFIX} Weapons factory {min_wf} at [{col.coords}], "
        f"+{added:.2f}/day for {_fmt_compact(cost_w)}, "
        f"demand {snap.demand_per_day:.1f}/day vs capacity {snap.planned_cap_per_day:.2f}"
    )
    return StarbaseCapacityChoice(
        "colony_b9",
        int(col.planet_id),
        str(col.coords or ""),
        WEAPONS_FACTORY_ID,
        min_wf,
        added,
        delta,
        cost_w,
        dur_h,
        pb_h,
        snap.demand_per_day,
        snap.planned_cap_per_day,
        False,
        rsn,
    )


def select_starbase_capacity_upgrade(
    state: object,
    config: object | None = None,
    *,
    existing_plan: Sequence[object] = (),
    potential_s16_per_day: float | None = None,
    price_weights: PriceVec4 | None = None,
    now_ts: float | None = None,
) -> StarbaseCapacityChoice | None:
    """Select cheapest payback capacity upgrade (`hub b17` or colony `b9->min_wf`) when demand > cap."""
    if not isinstance(state, _CapStateProto) or not program_unlock_active(state, config):  # type: ignore[arg-type]
        return None
    rem_end_h = resolve_remaining_end_hours(state, config, now_ts=now_ts)
    if rem_end_h is not None and rem_end_h <= 0.0:
        return None
    snap = evaluate_starbase_capacity(
        state,
        config,
        existing_plan=existing_plan,
        potential_s16_per_day=potential_s16_per_day,
        price_weights=price_weights,
        now_ts=now_ts,
    )
    if not snap.unlock_in_reach or snap.demand_per_day <= snap.planned_cap_per_day + 1e-6:
        return None
    hub = select_hub_planet(state)  # type: ignore[arg-type]
    if not isinstance(hub, _CapPlanetProto):
        return None
    w = snap.price_weights
    recipe_w = w[1] * STARBASE_RECIPE[1] + w[2] * STARBASE_RECIPE[2] + w[3] * STARBASE_RECIPE[3]
    if recipe_w <= 0.0:
        return None
    speedup = _state_speedup(state)
    min_wf = max(1, config.starbase_min_weapons_factory_level) if isinstance(config, _CapConfigProto) else 13
    col_on = bool(config.starbase_colony_shipyards_enabled) if isinstance(config, _CapConfigProto) else True
    max_ship = max(0, config.starbase_shipyard_max_planets) if isinstance(config, _CapConfigProto) else 0
    min_col_f = max(50, config.min_colony_fields) if isinstance(config, _CapConfigProto) else 300
    pb_win_h = (
        max(0.0, effective_payback_window_days(config, default=14.0)) * 24.0
        if isinstance(config, _CapConfigProto) and str(config.planner_valuation).strip().lower() == "starbase"
        else 0.0
    )
    if rem_end_h is not None:
        pb_win_h = min(pb_win_h, rem_end_h) if pb_win_h > 0.0 else rem_end_h
    r2_cur = max(0, coerce_int((state.researches or {}).get(ENERGY_TECH_KEY, 0), 0))
    lab_b8 = max(1, coerce_int(hub.building_level(8), 1))

    cands: list[StarbaseCapacityChoice] = []
    if (
        c_hub := _eval_hub_b17_choice(
            state,
            hub,
            snap,
            min_wf=min_wf,
            speedup=speedup,
            lab_b8=lab_b8,
            r2_cur=r2_cur,
            pb_win_h=pb_win_h,
            recipe_w=recipe_w,
        )
    ) is not None:
        cands.append(c_hub)
    if col_on and (max_ship == 0 or snap.planned_shipyard_planets < max_ship):
        for col in state.planets:
            if normalize_planet_type(col) != "normal" or int(col.planet_id) == int(hub.planet_id):
                continue
            if (
                c_col := _eval_colony_b9_choice(
                    state,
                    col,
                    snap,
                    min_wf=min_wf,
                    min_col_fields=min_col_f,
                    speedup=speedup,
                    lab_b8=lab_b8,
                    pb_win_h=pb_win_h,
                    recipe_w=recipe_w,
                )
            ) is not None:
                cands.append(c_col)
    if not cands:
        return None
    return min(cands, key=lambda c: (round(c.payback_hours, 4), 0 if c.kind == "hub_b17" else 1, c.planet_id))


def b17_energy_tech_target(
    state: object,
    config: object | None = None,
    *,
    now_ts: float | None = None,
) -> int:
    """Return `10` when Starbase capacity picks hub `b17` and `r2 < 10`, else `0`."""
    choice = select_starbase_capacity_upgrade(state, config, now_ts=now_ts)
    return ENERGY_TECH_FOR_B17 if (choice is not None and choice.kind == "hub_b17" and choice.needs_r2_10) else 0


def summarize_starbase_shipyards(
    state: object | None,
    config: object | None = None,
    *,
    existing_plan: Sequence[object] = (),
    potential_s16_per_day: float | None = None,
) -> dict[str, object]:
    """Summarize shipyard capacity, 3-day stock+income demand, and bottlenecks for telemetry."""
    if not isinstance(state, _CapStateProto):
        return {
            "eligible_planets": 0,
            "planned_planets": 0,
            "total_s16_per_day": 0.0,
            "potential_s16_per_day": 0.0,
            "stock_starbases": 0.0,
            "demand_per_day": 0.0,
            "utilization_pct": 0.0,
            "bottleneck": "income",
            "hub_docked": 0,
            "colony_docked": 0,
            "in_transit_s16": 0,
            "recommended_upgrade": None,
            "normal_planets": 0,
        }
    snap = evaluate_starbase_capacity(
        state, config, existing_plan=existing_plan, potential_s16_per_day=potential_s16_per_day
    )
    hub = select_hub_planet(state)  # type: ignore[arg-type]
    hub_pid = int(hub.planet_id) if hub is not None else -1
    hub_docked = col_docked = 0
    for p in state.planets:
        if normalize_planet_type(p) != "normal":
            continue
        q_s16 = max(0, coerce_int((p.ships or {}).get("s16", 0), 0))
        if int(p.planet_id) == hub_pid:
            hub_docked += q_s16
        else:
            col_docked += q_s16
    choice = select_starbase_capacity_upgrade(
        state, config, existing_plan=existing_plan, potential_s16_per_day=potential_s16_per_day
    )
    util = (
        round(min(999.9, 100.0 * snap.demand_per_day / snap.active_cap_per_day), 1)
        if snap.active_cap_per_day > 0.0
        else (100.0 if snap.demand_per_day > 0.0 else 0.0)
    )
    return {
        "eligible_planets": snap.active_shipyard_planets,
        "planned_planets": snap.planned_shipyard_planets,
        "total_s16_per_day": round(snap.active_cap_per_day, 2),
        "potential_s16_per_day": round(snap.potential_s16_per_day, 2),
        "stock_starbases": round(snap.stock_starbases, 2),
        "demand_per_day": round(snap.demand_per_day, 2),
        "utilization_pct": util,
        "bottleneck": "shipyard" if snap.demand_per_day > snap.active_cap_per_day else "income",
        "hub_docked": hub_docked,
        "colony_docked": col_docked,
        "in_transit_s16": count_in_flight_starbases(state),  # type: ignore[arg-type]
        "recommended_upgrade": choice.reason if choice is not None else None,
        "normal_planets": normal_planet_count(state),  # type: ignore[arg-type]
    }
