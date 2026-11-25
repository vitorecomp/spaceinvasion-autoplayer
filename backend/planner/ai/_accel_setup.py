"""Problem setup helpers for Microsystem accelerator (`b17`) candidate expansion and ledger/prereq tagging."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core import catalog as game_data
from backend.core.coercion import coerce_int
from backend.planner._accelerator_payback import (
    MIN_DEV_CENTER_FOR_B17,
    MIN_ENERGY_TECH_FOR_B17,
    compute_shipyard_ledger_b17_gain,
    compute_teleporter_b17_prereq_levels,
)
from backend.planner.ai._sim_types import int_mapping
from backend.planner.ai._types import PlanetLike
from backend.planner.config_optimizer import RESOURCE_KEYS, WAREHOUSE_KEYS, full_cost, warehouse_level_for


def expand_b17_candidate(
    idx: int,
    p: Mapping[str, object],
    tgt: dict[str, int],
    max_wh_needed: list[int],
    *,
    lvls: Mapping[str, int],
    orig_tgt: Mapping[str, int],
    demo_floors: Mapping[str, int],
    in_prog_b_max: Mapping[tuple[int, str], int],
    research_now: Mapping[str, int],
    research_target: Mapping[str, int],
    free_fields: int,
    max_extra_bldg: int,
) -> None:
    """Propose `b17` `0->2` candidate levels on eligible colonies without exceeding free field/warehouse slack."""
    if bool(p.get("is_placeholder", False)) or "b17" in demo_floors:
        return
    cur_b17 = max(lvls.get("b17", 0), in_prog_b_max.get((idx, "b17"), 0), orig_tgt.get("b17", 0))
    if cur_b17 >= 2 or orig_tgt.get("b17", cur_b17) < lvls.get("b17", 0):
        return
    cur_r2 = max(research_now.get("r2", 0), research_target.get("r2", 0))
    cur_b7 = max(lvls.get("b7", 0), in_prog_b_max.get((idx, "b7"), 0), tgt.get("b7", 0))
    if cur_r2 < MIN_ENERGY_TECH_FOR_B17 or cur_b7 < MIN_DEV_CENTER_FOR_B17:
        return
    free_slack = int(free_fields)
    if free_slack <= 0:
        return
    wh_base = [max(lvls.get(whk, 0), in_prog_b_max.get((idx, whk), 0), orig_tgt.get(whk, 0)) for whk in WAREHOUSE_KEYS]
    max_wh_cap = [base + max_extra_bldg for base in wh_base]
    expanded_lvl = cur_b17
    for lvl in range(cur_b17 + 1, 3):
        c = full_cost(game_data.building_cost(17, lvl))
        reqs = [warehouse_level_for(float(c[rkey])) for rkey in RESOURCE_KEYS]
        if any(reqs[pos] > max_wh_cap[pos] for pos in range(4)):
            break
        extra_wh_fields = sum(max(0, reqs[pos] - wh_base[pos]) for pos in range(4))
        if 1 + extra_wh_fields > free_slack:
            break
        free_slack -= 1 + extra_wh_fields
        expanded_lvl = lvl
        for pos in range(4):
            wh_base[pos] = max(wh_base[pos], reqs[pos])
            max_wh_needed[pos] = max(max_wh_needed[pos], reqs[pos])
    if expanded_lvl > cur_b17:
        tgt["b17"] = expanded_lvl


def tag_accelerator_metadata(
    steps: list[dict[str, object]],
    problem_planets: Sequence[Mapping[str, object]],
    *,
    state: object | None,
    owned_normal: Sequence[PlanetLike],
    starbase_config: object | None,
) -> None:
    """Annotate `b17` steps with Teleporter prerequisite flags and 72h shipyard-ledger binding gains."""
    tele_prereqs = compute_teleporter_b17_prereq_levels(state, starbase_config) if state is not None else {}
    live_by_pid = {coerce_int(p.planet_id, 0): p for p in owned_normal if coerce_int(p.planet_id, 0) > 0}
    b18_targets: dict[int, int] = {}
    for p_idx, p in enumerate(problem_planets):
        if int_mapping(p.get("target_levels")).get("b18", 0) >= 1:
            b18_targets[p_idx] = 2
    for s in steps:
        if str(s.get("kind") or "") != "build" or str(s.get("key") or "") != "b17":
            continue
        p_idx = coerce_int(s.get("planet"), -1)
        lvl_to = coerce_int(s.get("level_to"), 0)
        if not (0 <= p_idx < len(problem_planets)):
            continue
        pid = coerce_int(problem_planets[p_idx].get("planet_id"), 0)
        prereq_cap = max(tele_prereqs.get(pid, 0), b18_targets.get(p_idx, 0))
        if 0 < lvl_to <= prereq_cap:
            s["is_teleporter_prereq"] = True
        live_p = live_by_pid.get(pid)
        if live_p is not None and state is not None:
            ship_g = compute_shipyard_ledger_b17_gain(
                state, starbase_config, planet=live_p, from_b17=lvl_to - 1, to_b17=lvl_to
            )
            if any(x > 0.0 for x in ship_g):
                s["shipyard_ledger_gain"] = ship_g


__all__ = ["expand_b17_candidate", "tag_accelerator_metadata"]
