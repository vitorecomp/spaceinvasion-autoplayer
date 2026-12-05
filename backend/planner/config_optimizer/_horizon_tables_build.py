"""Builder routines constructing immutable `HorizonTables` from planet plans and catalog math."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core import catalog as game_data
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.planner.config_optimizer._horizon_tables import (
    MAX_B7_DIV,
    MAX_B8_LAB,
    MAX_B9_DIV,
    MAX_B17_DIV,
    MAX_HORIZON_BLVL,
    MAX_HORIZON_RLVL,
    Cost4,
    Flow8,
    HorizonTables,
    extract_solar_virtual,
    extract_stock4,
    precompute_building_tables,
    precompute_research_tables,
)
from backend.planner.config_optimizer._pin_clamp import extract_plan_diagnostics
from backend.planner.config_optimizer._protocols import PlanetLike, as_float_dict, as_int_dict, map_int
from backend.planner.config_optimizer.catalog_math import (
    building_level_flows,
    building_time_divisor,
    catalog_top_level,
    full_cost,
    research_catalog,
    ship_info,
    shipyard_time_divisor,
    solar_cell_energy_per_unit,
)
from backend.planner.config_optimizer.constants import RESOURCE_KEYS, WAREHOUSE_KEYS
from backend.planner.config_optimizer.tech_graph import (
    TECH_GRAPH,
    research_requirements,
    same_planet_building_requirements,
)


def _precompute_planet_flows(
    temps: Sequence[int],
    all_bkeys: Sequence[str],
    flow_bis: Sequence[int],
    speedup: float,
) -> tuple[tuple[tuple[Flow8, ...], ...], ...]:
    zero8: Flow8 = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    zero_tbl = tuple(zero8 for _ in range(MAX_HORIZON_BLVL + 1))
    num_b = len(all_bkeys)
    by_temp: dict[int, tuple[tuple[Flow8, ...], ...]] = {}
    out: list[tuple[tuple[Flow8, ...], ...]] = []
    for tc in temps:
        if tc not in by_temp:
            per_b: list[tuple[Flow8, ...]] = [zero_tbl for _ in range(num_b)]
            for bi in flow_bis:
                bk = all_bkeys[bi]
                tbl: list[Flow8] = [zero8]
                for lvl in range(1, MAX_HORIZON_BLVL + 1):
                    fl = building_level_flows(
                        bk,
                        lvl,
                        {
                            "speedup_factor": speedup,
                            "r1_mining_tech": 0,
                            "r2_energy_tech": 0,
                            "planet_temperature_c": tc,
                        },
                    )
                    tbl.append((fl[0], fl[1], fl[2], fl[3], fl[4], fl[5], fl[6], fl[7]))
                per_b[bi] = tuple(tbl)
            by_temp[tc] = tuple(per_b)
        out.append(by_temp[tc])
    return tuple(out)


DEFAULT_HUB_RESEARCH_LAB_FLOOR: int = 16

_BoundsResult = tuple[
    tuple[tuple[int, ...], ...],
    tuple[tuple[int, ...], ...],
    tuple[tuple[int, ...], ...],
    tuple[tuple[int, int, int, int], ...],
    tuple[tuple[int, int, int, int], ...],
    tuple[Cost4, ...],
]
_MetaResult = tuple[
    tuple[int, ...],
    tuple[str, ...],
    tuple[int, ...],
    tuple[int, ...],
    tuple[float, ...],
    int,
    tuple[str, ...],
    tuple[bool, ...],
]
_PrereqDivResult = tuple[
    tuple[tuple[tuple[int, int], ...], ...],
    tuple[tuple[tuple[int, int], ...], ...],
    tuple[int, ...],
    tuple[tuple[tuple[int, int], ...], ...],
    tuple[tuple[float, ...], ...],
    tuple[tuple[float, ...], ...],
]


def _extract_planet_bounds(
    planet_plans: Sequence[Mapping[str, object]],
    all_bkeys: Sequence[str],
    allow_demolition: bool,
    *,
    central_idx: int = 0,
    req_b9: int = 0,
) -> _BoundsResult:
    live_rows: list[tuple[int, ...]] = []
    min_rows: list[tuple[int, ...]] = []
    max_rows: list[tuple[int, ...]] = []
    wh_hard: list[tuple[int, int, int, int]] = []
    wh_soft: list[tuple[int, int, int, int]] = []
    cap_fixed: list[Cost4] = []
    bi_b8 = all_bkeys.index("b8")
    for pi, plan in enumerate(planet_plans):
        built, reserved = as_int_dict(plan["built_levels"]), as_int_dict(plan.get("reserved_floors"))
        fixed, opt_min, opt_max = (
            as_int_dict(plan["fixed_levels"]),
            as_int_dict(plan["min_levels"]),
            as_int_dict(plan["max_levels"]),
        )
        wh_min = as_int_dict(plan["warehouse_min_levels"])
        wh_set_by = plan.get("warehouse_min_set_by")
        wh_reason = {str(k): str(v) for k, v in wh_set_by.items()} if isinstance(wh_set_by, Mapping) else {}
        cap_m, cap_for = as_float_dict(plan.get("capacity_needed")), plan.get("capacity_needed_for")
        cap_for_m = {str(k): str(v) for k, v in cap_for.items()} if isinstance(cap_for, Mapping) else {}
        cf = tuple(
            0.0 if str(cap_for_m.get(res, "")).startswith("r") else float(cap_m.get(res, 0.0)) for res in RESOURCE_KEYS
        )
        cap_fixed.append((cf[0], cf[1], cf[2], cf[3]))

        is_pinned, is_lab_hub = bool(plan.get("manual_pinned", False)), bool(plan.get("pays_for_research", False))
        raw_locked_b = plan.get("manual_pinned_buildings")
        locked_b = {str(k) for k in raw_locked_b} if isinstance(raw_locked_b, Sequence) else set()
        has_qa = max(built.get("b21", 0), fixed.get("b21", 0), reserved.get("b21", 0)) > 0
        has_b7_for_lab = max(built.get("b7", 0), fixed.get("b7", 0), reserved.get("b7", 0)) >= 2
        hub_needs_yard = pi == central_idx and req_b9 > 0 and not is_pinned and opt_max.get("b9", 0) >= req_b9
        l_row: list[int] = []
        lo_row: list[int] = []
        hi_row: list[int] = []
        for bk in all_bkeys:
            bl = max(0, built.get(bk, 0))
            l_row.append(bl)
            top = min(MAX_HORIZON_BLVL, catalog_top_level(bk))
            if bk in opt_min:
                lo = max(0 if allow_demolition else bl, opt_min[bk], reserved.get(bk, 0))
                if has_qa and bk == "b17":
                    lo = max(lo, 3)
                if hub_needs_yard and bk == "b9":
                    lo = max(lo, req_b9)
                hi = min(top, max(lo, opt_max.get(bk, top)))
            elif bk in WAREHOUSE_KEYS:
                lo = max(bl, reserved.get(bk, 0))
                if wh_reason.get(bk) in ("manual planet config", "manual building pin"):
                    lo = max(lo, wh_min.get(bk, 0))
                hi = top
            else:
                lo = max(fixed.get(bk, 0), 0 if (allow_demolition and bk == "b6") else bl, reserved.get(bk, 0))
                if has_qa and bk == "b7":
                    lo = max(lo, 12)
                if hub_needs_yard and bk == "b7":
                    lo = max(lo, 2)
                hi = lo
            lo_row.append(lo)
            hi_row.append(hi)
        if is_lab_hub and not is_pinned and has_b7_for_lab and "b8" not in locked_b:
            b8_cap = min(MAX_HORIZON_BLVL, MAX_B8_LAB, catalog_top_level("b8"))
            b8_want = min(b8_cap, max(lo_row[bi_b8], DEFAULT_HUB_RESEARCH_LAB_FLOOR))
            headroom = max(0, map_int(plan, "fields_max", 0) - sum(lo_row))
            lo_row[bi_b8] += min(max(0, b8_want - lo_row[bi_b8]), headroom)
            hi_row[bi_b8] = max(hi_row[bi_b8], lo_row[bi_b8])
        live_rows.append(tuple(l_row))
        min_rows.append(tuple(lo_row))
        max_rows.append(tuple(hi_row))
        hard_w = tuple(
            max(
                built.get(wk, 0),
                reserved.get(wk, 0),
                wh_min.get(wk, 0) if wh_reason.get(wk) in ("manual planet config", "manual building pin") else 0,
            )
            for wk in WAREHOUSE_KEYS
        )
        soft_w = tuple(max(hard_w[i], wh_min.get(wk, 0)) for i, wk in enumerate(WAREHOUSE_KEYS))
        wh_hard.append((hard_w[0], hard_w[1], hard_w[2], hard_w[3]))
        wh_soft.append((soft_w[0], soft_w[1], soft_w[2], soft_w[3]))
    return tuple(live_rows), tuple(min_rows), tuple(max_rows), tuple(wh_hard), tuple(wh_soft), tuple(cap_fixed)


def _extract_planet_meta(planet_plans: Sequence[Mapping[str, object]]) -> _MetaResult:
    temps = tuple(map_int(p, "temperature_c", 0) for p in planet_plans)
    pids = tuple(map_int(p, "planet_id", 0) for p in planet_plans)
    names = tuple(
        f"{p['name']} [{p['coords']}] (slot {p['slot_index']})"
        if str(p.get("name") or "").strip() and str(p["name"]) != str(p["coords"])
        else f"{p['coords']} (slot {p['slot_index']})"
        for p in planet_plans
    )
    fmax = tuple(map_int(p, "fields_max", 0) for p in planet_plans)
    solar_base = tuple(
        float(map_int(p, "solar_cells", 0)) * float(solar_cell_energy_per_unit(float(temps[i])))
        for i, p in enumerate(planet_plans)
    )
    pays_idx = next((i for i, p in enumerate(planet_plans) if bool(p.get("pays_for_research"))), -1)
    locked = tuple(str(p.get("locked_specialization") or "auto") for p in planet_plans)
    pinned = tuple(
        bool(p.get("manual_pinned", False)) and str(p.get("manual_pin_scope") or "planet") == "planet"
        for p in planet_plans
    )
    return pids, names, temps, fmax, solar_base, pays_idx, locked, pinned


def _build_ship_specs(
    target_ship_key: str,
    b_idx: Mapping[str, int],
    r_idx: Mapping[str, int],
) -> tuple[Cost4, Cost4, float, tuple[tuple[int, int], ...], tuple[tuple[int, int], ...]]:
    s_info = ship_info(target_ship_key)
    s_cost = full_cost(s_info.get("base_cost"))
    sc4: Cost4 = (
        float(s_cost["pig_iron"]),
        float(s_cost["metal"]),
        float(s_cost["kryptonite"]),
        float(s_cost["spice"]),
    )
    inv_sc4: Cost4 = (
        1.0 / sc4[0] if sc4[0] > 0.0 else 0.0,
        1.0 / sc4[1] if sc4[1] > 0.0 else 0.0,
        1.0 / sc4[2] if sc4[2] > 0.0 else 0.0,
        1.0 / sc4[3] if sc4[3] > 0.0 else 0.0,
    )
    base_time_s = max(1.0, coerce_finite_float(s_info.get("base_build_time_s"), 1.0) or 1.0)
    b_reqs = tuple(
        (b_idx[bk], int(lvl)) for bk, lvl in same_planet_building_requirements(target_ship_key).items() if bk in b_idx
    )
    r_reqs = tuple((r_idx[rk], int(lvl)) for rk, lvl in research_requirements([target_ship_key]).items() if rk in r_idx)
    return sc4, inv_sc4, base_time_s, b_reqs, r_reqs


def _build_prereq_and_divisor_tables(
    all_bkeys: Sequence[str],
    b_idx: Mapping[str, int],
    res_keys: Sequence[str],
    r_idx: Mapping[str, int],
    speedup_factor: float,
    base_ship_time_s: float,
) -> _PrereqDivResult:
    b_prereqs = tuple(
        tuple((b_idx[rk], int(rl)) for rk, rl in same_planet_building_requirements(bk).items() if rk != bk)
        for bk in all_bkeys
    )
    b_r_prereqs = tuple(
        tuple((r_idx[rk], int(rl)) for rk, rl in research_requirements([bk]).items() if rk in r_idx) for bk in all_bkeys
    )
    r_b8_req = tuple(
        max([1, *(int(rl) for pk, rl in TECH_GRAPH.prereqs_of.get(rk, ()) if pk == "b8")]) for rk in res_keys
    )
    r_r_prereqs = tuple(
        tuple((r_idx[pk], int(rl)) for pk, rl in TECH_GRAPH.prereqs_of.get(rk, ()) if pk in r_idx) for rk in res_keys
    )
    b_div = tuple(
        tuple(float(building_time_divisor(b7, b17, speedup_factor)) for b17 in range(MAX_B17_DIV + 1))
        for b7 in range(MAX_B7_DIV + 1)
    )
    s_div_per_s = tuple(
        tuple(
            float(shipyard_time_divisor(b9, b17, speedup_factor)) / base_ship_time_s for b17 in range(MAX_B17_DIV + 1)
        )
        for b9 in range(MAX_B9_DIV + 1)
    )
    return b_prereqs, b_r_prereqs, r_b8_req, r_r_prereqs, b_div, s_div_per_s


def _research_bounds(
    res_keys: Sequence[str],
    own_researches: Mapping[str, int],
    required_research: Mapping[str, int],
    uni_max: Mapping[str, int],
) -> tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...]]:
    live_r = tuple(max(0, coerce_int(own_researches.get(rk, 0), 0)) for rk in res_keys)
    min_r = tuple(max(live_r[i], max(0, coerce_int(required_research.get(rk, 0), 0))) for i, rk in enumerate(res_keys))
    max_r = tuple(
        min(MAX_HORIZON_RLVL, max(min_r[i], max(0, coerce_int(uni_max.get(rk, 0), 0)))) for i, rk in enumerate(res_keys)
    )
    return live_r, min_r, max_r


def build_horizon_tables(
    planet_plans: Sequence[Mapping[str, object]],
    roster_planets: Sequence[PlanetLike],
    *,
    speedup_factor: float,
    target_ship_key: str,
    own_researches: Mapping[str, int],
    required_research: Mapping[str, int],
    uni_max: Mapping[str, int],
    allow_demolition: bool = False,
    external_loot_per_hour: Cost4 = (0.0, 0.0, 0.0, 0.0),
) -> HorizonTables:
    """Build immutable precomputed tables for the horizon optimizer and validate hard feasibility."""
    all_bids = tuple(sorted(int(bid) for bid in game_data.BUILDING_BY_ID))
    all_bkeys = tuple(f"b{bid}" for bid in all_bids)
    b_idx = {bk: i for i, bk in enumerate(all_bkeys)}
    res_keys = tuple(rk for rk, _ in research_catalog())
    r_idx = {rk: i for i, rk in enumerate(res_keys)}
    sc4, inv_sc4, base_s, ship_b_reqs, ship_r_reqs = _build_ship_specs(target_ship_key, b_idx, r_idx)
    merch = game_data.MERCHANT_RATES_IN_SPICE
    inv_m4: Cost4 = (
        1.0 / float(merch["pig_iron"]),
        1.0 / float(merch["metal"]),
        1.0 / float(merch["kryptonite"]),
        1.0 / float(merch["spice"]),
    )
    pids, pnames, temps, fmax, solar_base, pays_idx, locked, pinned = _extract_planet_meta(planet_plans)
    central_idx = next((i for i, p in enumerate(planet_plans) if bool(p.get("is_central_planet"))), 0)
    req_b9 = max((rbl for rbi, rbl in ship_b_reqs if rbi == b_idx["b9"]), default=0)
    flow_bis = (b_idx["b1"], b_idx["b2"], b_idx["b3"], b_idx["b4"], b_idx["b5"], b_idx["b6"])
    bcost4, bcost_sp, btime = precompute_building_tables(all_bids)
    rcost4, rcost_sp, rtime_b8 = precompute_research_tables(res_keys, speedup_factor)
    bflow = _precompute_planet_flows(temps, all_bkeys, flow_bis, speedup_factor)
    live_b, min_b, max_b, wh_hard, wh_soft, cap_fixed = _extract_planet_bounds(
        planet_plans, all_bkeys, allow_demolition, central_idx=central_idx, req_b9=req_b9
    )
    live_r, min_r, max_r = _research_bounds(res_keys, own_researches, required_research, uni_max)
    b_pr, br_pr, r_b8, rr_pr, b_div, s_div = _build_prereq_and_divisor_tables(
        all_bkeys, b_idx, res_keys, r_idx, speedup_factor, base_s
    )
    solar_b5_flr, solar_virt = extract_solar_virtual(planet_plans)
    tables = HorizonTables(
        float(speedup_factor),
        target_ship_key,
        sc4,
        inv_sc4,
        ship_b_reqs,
        ship_r_reqs,
        inv_m4,
        all_bkeys,
        b_idx,
        res_keys,
        r_idx,
        pids,
        pnames,
        temps,
        fmax,
        solar_base,
        solar_b5_flr,
        solar_virt,
        live_b,
        min_b,
        max_b,
        wh_hard,
        wh_soft,
        cap_fixed,
        pays_idx,
        central_idx,
        locked,
        pinned,
        bool(allow_demolition),
        live_r,
        min_r,
        max_r,
        extract_stock4(roster_planets),
        bflow,
        bcost4,
        bcost_sp,
        btime,
        rcost4,
        rcost_sp,
        rtime_b8,
        b_pr,
        br_pr,
        r_b8,
        rr_pr,
        b_div,
        s_div,
        tuple(extract_plan_diagnostics(planet_plans)),
        (
            max(0.0, float(external_loot_per_hour[0])) / 3600.0,
            max(0.0, float(external_loot_per_hour[1])) / 3600.0,
            max(0.0, float(external_loot_per_hour[2])) / 3600.0,
            max(0.0, float(external_loot_per_hour[3])) / 3600.0,
        ),
    )
    tables.check_minimum_feasibility()
    return tables


__all__ = ["build_horizon_tables"]
