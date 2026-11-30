"""Warehouse-reachability capping and Hub long-plan field reservation helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core import catalog as game_data
from backend.core.coercion import coerce_int
from backend.planner.ai._sim_types import int_mapping
from backend.planner.config_optimizer import (
    RESOURCE_KEYS,
    WAREHOUSE_KEYS,
    full_cost,
    warehouse_level_for,
)

_HUB_RESEARCH_HEADROOM_LEVELS: int = 1


def _research_level_warehouses(rkey: str, level: int) -> tuple[int, int, int, int]:
    raw_lvls = (game_data.RESEARCH_BY_ID.get(rkey) or {}).get("levels")
    r_lvls = raw_lvls if isinstance(raw_lvls, Mapping) else {}
    r_info = r_lvls.get(level)
    cost = full_cost(r_info.get("cost") if isinstance(r_info, Mapping) else None)
    return (
        warehouse_level_for(float(cost[RESOURCE_KEYS[0]])),
        warehouse_level_for(float(cost[RESOURCE_KEYS[1]])),
        warehouse_level_for(float(cost[RESOURCE_KEYS[2]])),
        warehouse_level_for(float(cost[RESOURCE_KEYS[3]])),
    )


def compute_hub_long_plan_wh_floors(
    planet: Mapping[str, object],
    idx: int,
    *,
    is_pay_planet: bool,
    research_now: Mapping[str, int],
    orig_research_target: Mapping[str, int],
    in_prog_b_max: Mapping[tuple[int, str], int],
    in_prog_r_max: Mapping[str, int],
    non_econ_keys: frozenset[str],
) -> dict[str, int]:
    """Return long-plan warehouse floors (`b11..b14`) to reserve on the research-paying Hub before mines eat fields."""
    if not is_pay_planet or bool(planet.get("is_placeholder", False)):
        return {}
    lvls = int_mapping(planet.get("levels"))
    orig_tgt = int_mapping(planet.get("target_levels"))
    demo_floors = int_mapping(planet.get("demolish_floors"))
    fmax = coerce_int(planet.get("fields_max"), 0)
    if fmax <= 0:
        return {}

    inprog_keys = {bk for p_i, bk in in_prog_b_max if p_i == idx}
    inprog_extra = sum(max(0, in_prog_b_max.get((idx, k), 0) - lvls.get(k, 0)) for k in set(lvls) | inprog_keys)
    co_non_econ = sum(
        max(0, v - max(lvls.get(k, 0), in_prog_b_max.get((idx, k), 0)))
        for k, v in orig_tgt.items()
        if k not in non_econ_keys
    )
    free_after_non_econ = fmax - sum(lvls.values()) - inprog_extra - co_non_econ
    if free_after_non_econ <= 0:
        return {}

    cur_base = [max(lvls.get(whk, 0), in_prog_b_max.get((idx, whk), 0)) for whk in WAREHOUSE_KEYS]
    editable = [
        not (whk in demo_floors or (whk in orig_tgt and orig_tgt[whk] < lvls.get(whk, 0))) for whk in WAREHOUSE_KEYS
    ]
    floors = [
        max(cur_base[pos], orig_tgt.get(WAREHOUSE_KEYS[pos], 0)) if editable[pos] else cur_base[pos] for pos in range(4)
    ]
    used_for_co_wh = sum(max(0, floors[pos] - cur_base[pos]) for pos in range(4))
    rem_fields = free_after_non_econ - used_for_co_wh
    if rem_fields <= 0:
        return {WAREHOUSE_KEYS[pos]: floors[pos] for pos in range(4) if floors[pos] > cur_base[pos]}

    co_r1 = max(research_now.get("r1", 0), in_prog_r_max.get("r1", 0), orig_research_target.get("r1", 0))
    if co_r1 > 0:
        reqs = _research_level_warehouses("r1", co_r1 + _HUB_RESEARCH_HEADROOM_LEVELS)
        cand = [max(floors[pos], reqs[pos]) if editable[pos] else floors[pos] for pos in range(4)]
        extra_needed = sum(max(0, cand[pos] - floors[pos]) for pos in range(4))
        if extra_needed > 0 and extra_needed <= rem_fields and all(cand[pos] >= reqs[pos] for pos in range(4)):
            floors = cand

    return {WAREHOUSE_KEYS[pos]: floors[pos] for pos in range(4) if floors[pos] > cur_base[pos]}


def cap_planet_warehouses_to_fields(
    tgt: dict[str, int],
    *,
    lvls: Mapping[str, int],
    orig_tgt: Mapping[str, int],
    demo_floors: Mapping[str, int],
    in_prog_b_max: Mapping[tuple[int, str], int],
    idx: int,
    free_fields: int,
    max_wh_needed: Sequence[int],
    max_extra_bldg: int,
    priority_wh_floors: Mapping[str, int] | None = None,
    is_placeholder: bool = False,
) -> None:
    """Apply `b11..b14` targets bounded by `max_extra_bldg` and available `free_fields`."""
    prio_map = priority_wh_floors or {}
    base_wh = [max(lvls.get(whk, 0), in_prog_b_max.get((idx, whk), 0), orig_tgt.get(whk, 0)) for whk in WAREHOUSE_KEYS]
    editable = [
        not (whk in demo_floors or (whk in orig_tgt and orig_tgt[whk] < lvls.get(whk, 0))) for whk in WAREHOUSE_KEYS
    ]
    desired = [
        min(
            base_wh[pos] + max_extra_bldg,
            max(base_wh[pos], int(max_wh_needed[pos]), int(prio_map.get(WAREHOUSE_KEYS[pos], 0))),
        )
        if editable[pos]
        else base_wh[pos]
        for pos in range(4)
    ]
    if is_placeholder:
        for pos, whk in enumerate(WAREHOUSE_KEYS):
            if editable[pos] and desired[pos] > base_wh[pos]:
                tgt[whk] = desired[pos]
        return

    co_wh_unbuilt = sum(
        max(0, orig_tgt.get(whk, 0) - max(lvls.get(whk, 0), in_prog_b_max.get((idx, whk), 0))) for whk in WAREHOUSE_KEYS
    )
    slack = max(0, int(free_fields) - co_wh_unbuilt)
    allocated = list(base_wh)
    for pass_prio in (True, False):
        for pos, whk in enumerate(WAREHOUSE_KEYS):
            if not editable[pos] or slack <= 0:
                continue
            goal = min(desired[pos], max(allocated[pos], int(prio_map.get(whk, 0)))) if pass_prio else desired[pos]
            add = min(slack, max(0, goal - allocated[pos]))
            if add > 0:
                allocated[pos] += add
                slack -= add
    for pos, whk in enumerate(WAREHOUSE_KEYS):
        if editable[pos] and allocated[pos] > base_wh[pos]:
            tgt[whk] = allocated[pos]


def balance_warehouse_self_costs(
    tgt: dict[str, int],
    *,
    lvls: Mapping[str, int],
    orig_tgt: Mapping[str, int],
    demo_floors: Mapping[str, int],
    in_prog_b_max: Mapping[tuple[int, str], int],
    idx: int,
    max_extra_bldg: int,
) -> None:
    """Ensure expanded warehouses (`b11..b14`) also cover one another's upgrade costs without exceeding caps."""
    base_wh = [max(lvls.get(k, 0), in_prog_b_max.get((idx, k), 0), orig_tgt.get(k, 0)) for k in WAREHOUSE_KEYS]
    editable = [not (k in demo_floors or (k in orig_tgt and orig_tgt[k] < lvls.get(k, 0))) for k in WAREHOUSE_KEYS]
    cap_wh = [base_wh[p] + max_extra_bldg if editable[p] else base_wh[p] for p in range(4)]
    wh_lvl = [max(base_wh[p], tgt.get(WAREHOUSE_KEYS[p], 0)) for p in range(4)]
    for _ in range(8):
        changed = False
        for pos, whk in enumerate(WAREHOUSE_KEYS):
            if not editable[pos]:
                continue
            bid = int(whk[1:])
            feasible = base_wh[pos]
            for lvl in range(base_wh[pos] + 1, min(cap_wh[pos], wh_lvl[pos]) + 1):
                c = full_cost(game_data.building_cost(bid, lvl))
                reqs = [warehouse_level_for(float(c[rkey])) for rkey in RESOURCE_KEYS]
                if any(reqs[q] > cap_wh[q] for q in range(4)):
                    break
                feasible = lvl
                for q in range(4):
                    if reqs[q] > wh_lvl[q]:
                        wh_lvl[q] = reqs[q]
                        changed = True
            if feasible != wh_lvl[pos]:
                wh_lvl[pos] = feasible
                changed = True
        if not changed:
            break
    for pos, whk in enumerate(WAREHOUSE_KEYS):
        if editable[pos] and wh_lvl[pos] > base_wh[pos]:
            tgt[whk] = wh_lvl[pos]


def cap_expanded_buildings_to_warehouses(
    tgt: dict[str, int],
    *,
    lvls: Mapping[str, int],
    orig_tgt: Mapping[str, int],
    demo_floors: Mapping[str, int],
    in_prog_b_max: Mapping[tuple[int, str], int],
    idx: int,
    keys: Sequence[str],
) -> None:
    """Clamp expanded building levels down to what `tgt`'s reachable warehouses can hold."""
    wh_lvl = [max(lvls.get(whk, 0), in_prog_b_max.get((idx, whk), 0), tgt.get(whk, 0)) for whk in WAREHOUSE_KEYS]
    for bk in keys:
        if bk in demo_floors or (bk in orig_tgt and orig_tgt[bk] < lvls.get(bk, 0)):
            continue
        cur_floor = max(lvls.get(bk, 0), in_prog_b_max.get((idx, bk), 0))
        b_tgt = tgt.get(bk, cur_floor)
        if b_tgt <= cur_floor:
            continue
        bid = int(bk[1:])
        best = cur_floor
        for lvl in range(cur_floor + 1, b_tgt + 1):
            cost = full_cost(game_data.building_cost(bid, lvl))
            if any(warehouse_level_for(float(cost[rkey])) > wh_lvl[pos] for pos, rkey in enumerate(RESOURCE_KEYS)):
                break
            best = lvl
        if best != b_tgt:
            if best > orig_tgt.get(bk, 0):
                tgt[bk] = best
            elif bk in orig_tgt:
                tgt[bk] = min(orig_tgt[bk], best) if best < orig_tgt[bk] else orig_tgt[bk]
            else:
                tgt.pop(bk, None)


def finalize_planet_warehouses_and_caps(
    idx: int,
    tgt: dict[str, int],
    *,
    lvls: Mapping[str, int],
    orig_tgt: Mapping[str, int],
    demo_floors: Mapping[str, int],
    in_prog_b_max: Mapping[tuple[int, str], int],
    free_fields: int,
    max_wh_needed: Sequence[int],
    max_extra_bldg: int,
    hub_wh_floors: Mapping[str, int],
    is_placeholder: bool,
    building_keys: Sequence[str],
) -> None:
    """Apply field-bounded warehouses, balance warehouse self-costs, and clamp buildings to reachable storage."""
    cap_planet_warehouses_to_fields(
        tgt,
        lvls=lvls,
        orig_tgt=orig_tgt,
        demo_floors=demo_floors,
        in_prog_b_max=in_prog_b_max,
        idx=idx,
        free_fields=free_fields,
        max_wh_needed=max_wh_needed,
        max_extra_bldg=max_extra_bldg,
        priority_wh_floors=hub_wh_floors,
        is_placeholder=is_placeholder,
    )
    balance_warehouse_self_costs(
        tgt,
        lvls=lvls,
        orig_tgt=orig_tgt,
        demo_floors=demo_floors,
        in_prog_b_max=in_prog_b_max,
        idx=idx,
        max_extra_bldg=max_extra_bldg,
    )
    cap_expanded_buildings_to_warehouses(
        tgt,
        lvls=lvls,
        orig_tgt=orig_tgt,
        demo_floors=demo_floors,
        in_prog_b_max=in_prog_b_max,
        idx=idx,
        keys=building_keys,
    )


def cap_research_targets_to_pay_warehouses(
    problem_planets: Sequence[Mapping[str, object]],
    *,
    pay_idx: int,
    research_now: Mapping[str, int],
    research_target: dict[str, int],
    in_prog_r_max: Mapping[str, int],
) -> None:
    """Clamp `research_target` to levels whose cost fits in `pay_idx`'s reachable `b11..b14` targets."""
    if not (0 <= pay_idx < len(problem_planets)):
        return
    pay_planet = problem_planets[pay_idx]
    pay_lvls = int_mapping(pay_planet.get("levels"))
    pay_tgt = int_mapping(pay_planet.get("target_levels"))
    wh_cap = [max(pay_lvls.get(whk, 0), pay_tgt.get(whk, 0)) for whk in WAREHOUSE_KEYS]
    for rkey, tgt_lvl in list(research_target.items()):
        floor_lvl = max(research_now.get(rkey, 0), in_prog_r_max.get(rkey, 0))
        if tgt_lvl <= floor_lvl:
            continue
        best = floor_lvl
        for lvl in range(floor_lvl + 1, tgt_lvl + 1):
            reqs = _research_level_warehouses(rkey, lvl)
            if any(reqs[pos] > wh_cap[pos] for pos in range(4)):
                break
            best = lvl
        if best < tgt_lvl:
            research_target[rkey] = best


def classify_field_reserved_builds(
    problem: Mapping[str, object],
    steps: Sequence[Mapping[str, object]],
    kind: Sequence[str],
    step_planet: Sequence[int],
    step_keys: Sequence[str],
    is_econ: Sequence[bool],
    is_extra: Sequence[bool],
    expand_bldg_keys: frozenset[str],
    planet_count: int,
    *,
    payback_enabled: bool,
) -> tuple[list[bool], list[int]]:
    """Return `(payback_econ_building, non_econ_reserved_fields)` reserving Hub long-plan fields (`b8`, `b17`, `b11..b14`)."""
    raw_planets = problem.get("planets")
    planets = raw_planets if isinstance(raw_planets, Sequence) else ()
    wh_floors: list[dict[str, int]] = [
        int_mapping(planets[idx].get("reserved_warehouse_floors"))
        if idx < len(planets) and isinstance(planets[idx], Mapping)
        else {}
        for idx in range(planet_count)
    ]
    pb_econ_bldg: list[bool] = []
    non_econ_res = [0] * planet_count
    for s, k_i, p_i, s_k, is_ec, ex in zip(steps, kind, step_planet, step_keys, is_econ, is_extra, strict=True):
        if k_i != "build" or not (0 <= p_i < planet_count):
            pb_econ_bldg.append(False)
            continue
        lvl_to = coerce_int(s.get("level_to"), 0)
        is_reserved_wh = s_k in WAREHOUSE_KEYS and lvl_to <= wh_floors[p_i].get(s_k, 0)
        is_reserved_b17 = s_k == "b17" and (not ex or bool(s.get("is_starbase_capacity", False)))
        is_reserved_non_econ = (s_k not in expand_bldg_keys) and not is_ec
        reserved = is_reserved_non_econ or is_reserved_b17 or is_reserved_wh
        pb_econ_bldg.append(not reserved)
        if payback_enabled and reserved:
            non_econ_res[p_i] += 1
    return pb_econ_bldg, non_econ_res


__all__ = [
    "balance_warehouse_self_costs",
    "cap_expanded_buildings_to_warehouses",
    "cap_planet_warehouses_to_fields",
    "cap_research_targets_to_pay_warehouses",
    "classify_field_reserved_builds",
    "compute_hub_long_plan_wh_floors",
    "finalize_planet_warehouses_and_caps",
]
