"""Beyond-target economy candidate expansion for AI-Planner Starbase payback mode."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core import catalog as game_data
from backend.core.coercion import coerce_int
from backend.planner.ai._payback import (
    PAYBACK_EXPAND_BLDG_KEYS,
    PAYBACK_EXPAND_MINE_ENERGY_KEYS,
    PAYBACK_MAX_EXTRA_BLDG_LEVELS,
    PAYBACK_MAX_EXTRA_RES_LEVELS,
)
from backend.planner.ai._sim_types import int_mapping
from backend.planner.config_optimizer import RESOURCE_KEYS, TECH_GRAPH, WAREHOUSE_KEYS, full_cost, warehouse_level_for


def _research_reqs_met(rkey: str, target_r: Mapping[str, int], lab_targets: Mapping[str, int]) -> bool:
    for req_key, req_lvl in TECH_GRAPH.prereqs_of.get(rkey, ()):
        src = str(req_key)
        if src.startswith("r"):
            if target_r.get(src, 0) < int(req_lvl):
                return False
        elif lab_targets.get(src, 0) < int(req_lvl):
            return False
    return True


def _expand_planet_candidates(
    idx: int,
    p: dict[str, object],
    *,
    pay_idx: int,
    res_base: Mapping[str, int],
    research_target: Mapping[str, int],
    in_prog_b_max: Mapping[tuple[int, str], int],
    max_extra_bldg: int,
) -> None:
    lvls = int_mapping(p.get("levels"))
    orig_tgt = int_mapping(p.get("target_levels"))
    demo_floors = int_mapping(p.get("demolish_floors"))
    p["co_target_levels"] = dict(orig_tgt)
    tgt = dict(orig_tgt)
    non_econ_res = sum(
        max(0, v - max(lvls.get(k, 0), in_prog_b_max.get((idx, k), 0)))
        for k, v in orig_tgt.items()
        if k not in PAYBACK_EXPAND_BLDG_KEYS
    )
    inprog_keys = {bk for p_i, bk in in_prog_b_max if p_i == idx}
    inprog_extra = sum(max(0, in_prog_b_max.get((idx, k), 0) - lvls.get(k, 0)) for k in set(lvls) | inprog_keys)
    has_free_field = coerce_int(p.get("fields_max"), 0) - sum(lvls.values()) - inprog_extra - non_econ_res > 0
    if not has_free_field and not p.get("is_placeholder", False):
        p["target_levels"] = tgt
        return

    max_wh_needed = [warehouse_level_for(0.0)] * 4
    if idx == pay_idx:
        for rk in ("r1", "r2"):
            raw_r_lvls = game_data.RESEARCH_BY_ID.get(rk, {}).get("levels")
            r_lvls = raw_r_lvls if isinstance(raw_r_lvls, Mapping) else {}
            for lvl in range(res_base[rk] + 1, research_target[rk] + 1):
                r_info = r_lvls.get(lvl)
                c = full_cost(r_info.get("cost") if isinstance(r_info, Mapping) else None)
                for pos, rkey in enumerate(RESOURCE_KEYS):
                    max_wh_needed[pos] = max(max_wh_needed[pos], warehouse_level_for(float(c[rkey])))

    for bk in PAYBACK_EXPAND_MINE_ENERGY_KEYS:
        if bk in demo_floors or (bk in orig_tgt and orig_tgt[bk] < lvls.get(bk, 0)):
            continue
        cur_base = max(lvls.get(bk, 0), in_prog_b_max.get((idx, bk), 0), orig_tgt.get(bk, 0))
        bid = int(bk[1:])
        expanded_lvl = cur_base
        for lvl in range(cur_base + 1, cur_base + max_extra_bldg + 1):
            c = full_cost(game_data.building_cost(bid, lvl))
            over_wh = any(
                warehouse_level_for(float(c[rkey]))
                > max(lvls.get(whk, 0), in_prog_b_max.get((idx, whk), 0), orig_tgt.get(whk, 0)) + max_extra_bldg
                for rkey, whk in zip(RESOURCE_KEYS, WAREHOUSE_KEYS, strict=True)
            )
            if over_wh:
                break
            expanded_lvl = lvl
            for pos, rkey in enumerate(RESOURCE_KEYS):
                max_wh_needed[pos] = max(max_wh_needed[pos], warehouse_level_for(float(c[rkey])))
        if expanded_lvl > cur_base:
            tgt[bk] = expanded_lvl

    for pos, whk in enumerate(WAREHOUSE_KEYS):
        if whk in demo_floors or (whk in orig_tgt and orig_tgt[whk] < lvls.get(whk, 0)):
            continue
        cur_wh = max(lvls.get(whk, 0), in_prog_b_max.get((idx, whk), 0), orig_tgt.get(whk, 0))
        cap_wh = min(cur_wh + max_extra_bldg, max_wh_needed[pos])
        if cap_wh > cur_wh:
            tgt[whk] = cap_wh
    _balance_warehouse_self_costs(
        tgt,
        lvls=lvls,
        orig_tgt=orig_tgt,
        demo_floors=demo_floors,
        in_prog_b_max=in_prog_b_max,
        idx=idx,
        max_extra_bldg=max_extra_bldg,
    )
    p["target_levels"] = tgt


def _balance_warehouse_self_costs(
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
    for bk in PAYBACK_EXPAND_MINE_ENERGY_KEYS:
        if bk in demo_floors or (bk in orig_tgt and orig_tgt[bk] < lvls.get(bk, 0)):
            continue
        b_base = max(lvls.get(bk, 0), in_prog_b_max.get((idx, bk), 0), orig_tgt.get(bk, 0))
        b_tgt = tgt.get(bk, b_base)
        bid = int(bk[1:])
        best = b_base
        for lvl in range(b_base + 1, b_tgt + 1):
            c = full_cost(game_data.building_cost(bid, lvl))
            if any(warehouse_level_for(float(c[rkey])) > wh_lvl[pos] for pos, rkey in enumerate(RESOURCE_KEYS)):
                break
            best = lvl
        if best != b_tgt:
            if best > orig_tgt.get(bk, 0):
                tgt[bk] = best
            elif bk in orig_tgt:
                tgt[bk] = orig_tgt[bk]
            else:
                tgt.pop(bk, None)


def expand_payback_candidates(
    problem_planets: list[dict[str, object]],
    *,
    lab_planet: int,
    research_now: Mapping[str, int],
    research_target: dict[str, int],
    in_prog_b_max: Mapping[tuple[int, str], int],
    in_prog_r_max: Mapping[str, int],
    max_extra_bldg: int = PAYBACK_MAX_EXTRA_BLDG_LEVELS,
    max_extra_res: int = PAYBACK_MAX_EXTRA_RES_LEVELS,
) -> dict[str, int]:
    """Expand economy targets (`b1..b5`, `b11..b14`, `r1`, `r2`) and return original CO research targets."""
    orig_research_target = dict(research_target)
    pay_idx = next((i for i, p in enumerate(problem_planets) if p.get("pays_for_research")), 0)
    lab_targets = int_mapping(problem_planets[lab_planet].get("target_levels")) if lab_planet >= 0 else {}
    res_base: dict[str, int] = {}
    for rk in ("r1", "r2"):
        base_r = max(research_now.get(rk, 0), in_prog_r_max.get(rk, 0), research_target.get(rk, 0))
        res_base[rk] = base_r
        if lab_planet >= 0 and _research_reqs_met(rk, research_target, lab_targets):
            research_target[rk] = base_r + max_extra_res
    for idx, p in enumerate(problem_planets):
        _expand_planet_candidates(
            idx,
            p,
            pay_idx=pay_idx,
            res_base=res_base,
            research_target=research_target,
            in_prog_b_max=in_prog_b_max,
            max_extra_bldg=max_extra_bldg,
        )
    return orig_research_target


def tag_payback_extra_steps(
    steps: list[dict[str, object]],
    problem_planets: Sequence[Mapping[str, object]],
    co_research_target: Mapping[str, int],
) -> None:
    """Annotate steps added beyond the Config Optimizer target floors with ``is_payback_extra=True``."""
    co_planet_tgts = [int_mapping(p.get("co_target_levels")) for p in problem_planets]
    for s in steps:
        kind = str(s.get("kind") or "")
        key = str(s.get("key") or "")
        lvl_to = coerce_int(s.get("level_to"), 0)
        extra = False
        if kind == "build":
            p_idx = coerce_int(s.get("planet"), -1)
            if 0 <= p_idx < len(co_planet_tgts) and lvl_to > co_planet_tgts[p_idx].get(key, 0):
                extra = True
        elif kind == "research" and key in ("r1", "r2"):
            if lvl_to > co_research_target.get(key, 0):
                extra = True
        elif kind == "ships" and key == "s9":
            p_idx = coerce_int(s.get("planet"), -1)
            if 0 <= p_idx < len(problem_planets) and not bool(problem_planets[p_idx].get("solar_requested_by_co")):
                extra = True
        if extra:
            s["is_payback_extra"] = True


__all__ = ["expand_payback_candidates", "tag_payback_extra_steps"]
