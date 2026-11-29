"""`GameState` adapter feeding live hub stock, inflow, and furnace capacity into `starbase_value_weights`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import time

from backend.combat.fuel import compute_planet_escape_fuel_floor
from backend.core.account_end import effective_horizon_hours
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.event_income_horizon import (
    event_income_horizon_factor,
    extract_event_income_windows_from_state,
    window_for_timestamp,
)
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    classify_queue_mission,
    is_in_flight_fleet_job,
    normalize_planet_type,
)
from backend.core.starbase_hub_truth import hub_truth_weights_from_raid_stats
from backend.core.starbase_value import (
    DEFAULT_STARBASE_WINDOW_HOURS,
    RESOURCE_KEYS,
    StarbaseValueResult,
    StarbaseValueWeights,
    starbase_value_weights,
)
from backend.planner._starbase_counts import program_unlock_active, select_hub_planet
from backend.planner.config_optimizer import (
    building_level_flows,
    solar_cell_energy_per_unit,
    technology_multiplier,
)

_FLOW_BLDGS: tuple[str, ...] = ("b1", "b2", "b3", "b4", "b5", "b6")
_MINE_BLDGS: frozenset[str] = frozenset({"b1", "b2", "b3", "b4"})
_P01_CONSUMER_KINDS: frozenset[str] = frozenset({"BUILD", "WAIT_RESOURCES", "RESEARCH", "BUILD_SHIP"})


def _resolve_ref_ts(state: GameState, now_ts: float | None) -> float:
    if now_ts is not None:
        v = coerce_finite_float(now_ts, 0.0)
        if v > 0.0:
            return v
    st_ts = coerce_finite_float(state.timestamp, 0.0)
    return st_ts if st_ts > 0.0 else time.time()


def _raid_and_recycle_inflow_24h_per_hour(
    state: GameState, *, ref_now: float, horizon_hours: float = DEFAULT_STARBASE_WINDOW_HOURS
) -> tuple[float, float, float, float]:
    """Return hourly `(pig_iron, metal, kryptonite, spice)` inflow from last 24h won raids + recycles."""
    rs = state.raid_stats
    if not isinstance(rs, Mapping):
        return (0.0, 0.0, 0.0, 0.0)
    cutoff, skew_max = ref_now - 86_400.0, ref_now + 60.0
    windows = extract_event_income_windows_from_state(state, now_ts=ref_now, lookback_hours=48.0)
    totals = [0.0, 0.0, 0.0, 0.0]

    def _row_mult(ts_val: float, ic: str) -> float:
        if not windows:
            return 1.0
        win = window_for_timestamp(windows, ts_val, income_class=ic)
        if win is None:
            return 1.0
        cap_f = event_income_horizon_factor(remaining_hours=win.remaining_hours(ref_now), horizon_hours=horizon_hours)
        return (1.0 - win.event_share) + win.event_share * cap_f

    raw_battles = rs.get("battle_reports")
    if isinstance(raw_battles, Sequence) and not isinstance(raw_battles, (str, bytes)):
        for row in raw_battles:
            if not isinstance(row, Mapping):
                continue
            ts = coerce_finite_float(row.get("ts", row.get("ingested_ts")), 0.0)
            if ts <= 0.0 or ts < cutoff or ts > skew_max:
                continue
            won_v = row.get("won")
            is_win = bool(won_v) if won_v is not None else str(row.get("outcome") or "").strip().lower() == "win"
            if not is_win:
                continue
            mult = _row_mult(ts, "raid")
            raw_l = row.get("loot")
            lmap: Mapping[str, object] = raw_l if isinstance(raw_l, Mapping) else row
            for idx, rk in enumerate(RESOURCE_KEYS):
                totals[idx] += max(0.0, coerce_finite_float(lmap.get(rk), 0.0)) * mult

    raw_rec = rs.get("recycle_reports")
    if isinstance(raw_rec, Sequence) and not isinstance(raw_rec, (str, bytes)):
        for row in raw_rec:
            if not isinstance(row, Mapping):
                continue
            ts = coerce_finite_float(row.get("ts", row.get("ingested_ts")), 0.0)
            if ts <= 0.0 or ts < cutoff or ts > skew_max:
                continue
            mult = _row_mult(ts, "recycle")
            raw_r = row.get("resources")
            rmap: Mapping[str, object] = raw_r if isinstance(raw_r, Mapping) else row
            for idx, rk in enumerate(RESOURCE_KEYS):
                totals[idx] += max(0.0, coerce_finite_float(rmap.get(rk), 0.0)) * mult

    return (totals[0] / 24.0, totals[1] / 24.0, totals[2] / 24.0, totals[3] / 24.0)


def _empire_steady_flows(
    state: GameState,
    normal_planets: Sequence[PlanetState],
) -> tuple[float, float, float, float, float]:
    """Return `(gross_pig_hr, furn_pig_cap_hr, kry_hr, spice_net_hr, spare_pig_stock)` independent of b2 throttle."""
    speedup = max(1.0, coerce_finite_float(state.speedup_factor, 1.0))
    res_map = state.researches or {}
    r1 = max(0, coerce_int(res_map.get("r1", 0), 0))
    r2 = max(0, coerce_int(res_map.get("r2", 0), 0))
    r2_mult = float(technology_multiplier("r2", r2))
    flow_cache: dict[tuple[str, int, int], tuple[float, ...]] = {}
    gross_pig = furn_pig_cap = kry_hr = spice_hr = spare_pig = 0.0

    for planet in normal_planets:
        lvls = planet.buildings or {}
        if not lvls and coerce_int(planet.fields_used, 0) <= 0:
            continue
        temp = coerce_int(planet.temperature, 0)
        solar = max(0, coerce_int((planet.ships or {}).get("s9", 0), 0))
        spare_pig += float(max(0, coerce_int(planet.resources.pig_iron, 0)))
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
        gross_pig += totals[0] * pwr
        furn_pig_cap += 2.0 * (totals[1] * pwr)
        kry_hr += totals[2] * pwr
        spice_hr += max(0.0, totals[3] * pwr - totals[5])
    return gross_pig, furn_pig_cap, kry_hr, spice_hr, spare_pig


def _extract_p01_colony_need_and_hub_lendable(
    hub: PlanetState,
    cfg: StrategyConfig,
    existing_plan: Sequence[PlannedAction],
    *,
    state: GameState | None = None,
    now_ts: float | None = None,
) -> tuple[dict[str, int], dict[str, int], int]:
    """Return `(colony_p01_need, hub_lendable, total_p01_pig_need)` from `existing_plan`."""
    col_need = dict.fromkeys(RESOURCE_KEYS, 0)
    hub_resv = dict.fromkeys(RESOURCE_KEYS, 0)
    total_pig_need = 0
    for act in existing_plan:
        if act.priority not in ("P0", "P1") or act.kind not in _P01_CONSUMER_KINDS:
            continue
        cost: Resources = act.cost
        miss: Resources = act.missing
        total_pig_need += max(0, coerce_int(cost.pig_iron, 0))
        if act.planet_id == hub.planet_id:
            for rk in RESOURCE_KEYS:
                hub_resv[rk] += max(0, coerce_int(getattr(cost, rk, 0), 0))
        elif not act.executable_now:
            for rk in RESOURCE_KEYS:
                col_need[rk] += max(0, coerce_int(getattr(miss, rk, 0), 0))
    fuel_resv = (
        compute_planet_escape_fuel_floor(state, hub, cfg, now_ts=now_ts).floor_spice
        if state is not None
        else max(500, coerce_int(getattr(cfg, "escape_fuel_pad_floor_spice", 500), 500))
    )
    hub_lend = {
        rk: max(0, coerce_int(getattr(hub.resources, rk, 0), 0) - hub_resv[rk] - (fuel_resv if rk == "spice" else 0))
        for rk in RESOURCE_KEYS
    }
    return col_need, hub_lend, total_pig_need


def empire_pig_headroom(state: GameState) -> float:
    """Return the empire's spare Blast furnace Pig share `(2*b2_cap - mined - spare/24) / (2*b2_cap)` in [0, 1]."""
    normal_planets = [p for p in (state.planets or ()) if normalize_planet_type(p) == "normal"]
    gross_pig, furn_pig_cap, _, _, spare_pig = _empire_steady_flows(state, normal_planets)
    if furn_pig_cap <= 0.0:
        return 0.0
    return max(0.0, min(1.0, (furn_pig_cap - gross_pig - spare_pig / 24.0) / max(furn_pig_cap, 1.0)))


def _hub_truth_result(state: GameState, eff_window_h: float) -> StarbaseValueResult | None:
    found = hub_truth_weights_from_raid_stats(state.raid_stats)
    if found is None:
        return None
    weights, payload = found
    headroom = max(0.0, min(1.0, coerce_finite_float(payload.get("pig_headroom"), 0.0)))
    return StarbaseValueResult(
        weights=weights,
        pig_spend_weight=weights.pig_iron,
        active=True,
        smeltable_share=round(headroom, 6),
        window_hours=coerce_finite_float(payload.get("forward_hours"), eff_window_h),
        meta={"source": "hub_truth", "binding_resource": str(payload.get("binding") or "")},
    )


def compute_state_starbase_value(
    state: GameState,
    cfg: StrategyConfig | None = None,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    window_hours: float | None = None,
    prev_weights: StarbaseValueWeights | Mapping[str, float] | Sequence[float] | None = None,
    hub_lendable_override: object = None,
    now_ts: float | None = None,
) -> StarbaseValueResult:
    """Compute Starbase marginal-output resource weights directly from a live `GameState`."""
    eff_cfg = cfg if isinstance(cfg, StrategyConfig) else StrategyConfig()
    val_mode = str(eff_cfg.planner_valuation or "starbase").strip().lower()
    enabled = bool(eff_cfg.starbase_value_enabled) and not bool(eff_cfg.merchant_mode) and val_mode == "starbase"
    unlocked = bool(program_unlock_active(state, eff_cfg)) if enabled else False
    hub_proto = select_hub_planet(state) if unlocked else None
    hub: PlanetState | None = (
        next(
            (
                p
                for p in (state.planets or ())
                if p.planet_id == int(hub_proto.planet_id) and normalize_planet_type(p) == "normal"
            ),
            None,
        )
        if hub_proto is not None
        else None
    )
    ref_now = _resolve_ref_ts(state, now_ts)
    eff_window_h = (
        window_hours
        if window_hours is not None
        else effective_horizon_hours(DEFAULT_STARBASE_WINDOW_HOURS, state, eff_cfg, now_ts=ref_now)
    )
    if not enabled or not unlocked or hub is None:
        return starbase_value_weights(
            enabled=enabled,
            starbase_unlocked=unlocked,
            has_hub=hub is not None,
            window_hours=eff_window_h,
        )

    hub_truth = _hub_truth_result(state, eff_window_h)
    if hub_truth is not None:
        return hub_truth
    normal_planets = [p for p in (state.planets or ()) if normalize_planet_type(p) == "normal"]
    gross_pig, furn_pig_cap, kry_hr, spice_hr, spare_pig_raw = _empire_steady_flows(state, normal_planets)
    loot_p, loot_m, loot_k, loot_s = _raid_and_recycle_inflow_24h_per_hour(
        state, ref_now=ref_now, horizon_hours=eff_window_h
    )
    col_need, hub_lend, p01_pig_need = _extract_p01_colony_need_and_hub_lendable(
        hub, eff_cfg, existing_plan, state=state, now_ts=ref_now
    )
    spare_pig = max(0.0, spare_pig_raw - float(p01_pig_need))

    smelt_m_hr = min(0.5 * furn_pig_cap, 0.5 * (gross_pig + loot_p))
    inflow_hr = {
        "pig_iron": max(0.0, gross_pig + loot_p - 2.0 * smelt_m_hr),
        "metal": smelt_m_hr + loot_m,
        "kryptonite": kry_hr + loot_k,
        "spice": spice_hr + loot_s,
    }
    return starbase_value_weights(
        enabled=True,
        starbase_unlocked=True,
        has_hub=True,
        hub_stock=hub.resources,
        hub_inflow_per_hour=inflow_hr,
        window_hours=eff_window_h,
        empire_gross_pig_per_hour=gross_pig + loot_p,
        empire_furnace_pig_cap_per_hour=furn_pig_cap,
        empire_spare_pig_stock=spare_pig,
        colony_p01_need=col_need,
        hub_lendable=hub_lendable_override if hub_lendable_override is not None else hub_lend,
        prev_weights=prev_weights,
    )


def _hub_in_flight_escape_spice(state: GameState, hub: object) -> int:
    """Return Spice currently riding in the hub's own standing-save or escape holds."""
    hub_coords = normalize_coords(str(getattr(hub, "coords", "") or ""))
    queue_spice = 0
    q_count = 0
    all_have_cargo = True
    if hub_coords:
        for q in getattr(state, "active_queues", None) or ():
            if not is_in_flight_fleet_job(q) or classify_queue_mission(q) != "ESCAPE_FLIGHT":
                continue
            if normalize_coords(str(getattr(q, "origin_coords", "") or "")) != hub_coords:
                continue
            q_count += 1
            cargo = getattr(q, "cargo", None)
            if cargo is None:
                all_have_cargo = False
            else:
                queue_spice += max(0, coerce_int(getattr(cargo, "spice", 0), 0))
    if q_count > 0 and all_have_cargo:
        return queue_spice

    ht_spice = 0
    found = hub_truth_weights_from_raid_stats(getattr(state, "raid_stats", None))
    if found is not None:
        _, payload = found
        raw_if = payload.get("in_flight")
        if isinstance(raw_if, Mapping):
            ht_spice = max(0, int(round(coerce_finite_float(raw_if.get("spice"), 0.0))))
    return max(queue_spice, ht_spice) if q_count > 0 else ht_spice


def hub_convoy_starbase_policy(
    state: GameState,
    cfg: StrategyConfig,
    hub: object,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    spice_full_pct: int = 95,
    now_ts: float | None = None,
) -> tuple[bool, dict[str, float] | None]:
    """Return `(skip_hub_spice, weight_mapping)` for hub convoys under Starbase resource valuation."""
    sb_val = compute_state_starbase_value(state, cfg, existing_plan=existing_plan, now_ts=now_ts)
    if not sb_val.active:
        return False, None
    sto_s = max(0, coerce_int(getattr(getattr(hub, "storage", None), "spice", 0), 0))
    res_s = max(0, coerce_int(getattr(getattr(hub, "resources", None), "spice", 0), 0))
    eff_s = res_s + _hub_in_flight_escape_spice(state, hub)
    return (sto_s > 0 and eff_s * 100 >= sto_s * int(spice_full_pct)), sb_val.weights.as_mapping()


__all__ = ["compute_state_starbase_value", "empire_pig_headroom", "hub_convoy_starbase_policy"]
