"""Defense-in-depth reachability pruning for AI-Planner candidate steps."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging

from backend.core.coercion import coerce_int
from backend.planner.ai._sim_types import int_mapping
from backend.planner.config_optimizer import RESOURCE_KEYS, TECH_GRAPH, WAREHOUSE_KEYS

_LOGGER = logging.getLogger(__name__)
_LOGGED_PRUNED_KEYS: set[tuple[str, str, str, int, str]] = set()


def reset_pruned_step_log_cache() -> None:
    """Clear the once-per-candidate warning deduplication cache (primarily for tests)."""
    _LOGGED_PRUNED_KEYS.clear()


def _base_levels_with_in_progress(
    problem_planets: Sequence[Mapping[str, object]],
    research_now: Mapping[str, int],
    in_prog_b_max: Mapping[tuple[int, str], int] | None,
    in_prog_r_max: Mapping[str, int] | None,
) -> tuple[list[dict[str, int]], dict[str, int]]:
    base_p: list[dict[str, int]] = [int_mapping(p.get("levels")) for p in problem_planets]
    if in_prog_b_max:
        for (p_idx, bk), lvl in in_prog_b_max.items():
            if 0 <= p_idx < len(base_p):
                base_p[p_idx][bk] = max(base_p[p_idx].get(bk, 0), int(lvl))
    base_r: dict[str, int] = dict(research_now)
    if in_prog_r_max:
        for rk, lvl in in_prog_r_max.items():
            base_r[rk] = max(base_r.get(rk, 0), int(lvl))
    return base_p, base_r


def _step_unreachable_reason(
    step: Mapping[str, object],
    problem_planets: Sequence[Mapping[str, object]],
    max_planet_levels: Sequence[Mapping[str, int]],
    max_research_levels: Mapping[str, int],
) -> str | None:
    reqs = step.get("requires")
    if isinstance(reqs, Sequence):
        for req in reqs:
            owner, req_key, req_lvl = int(req[0]), str(req[1]), int(req[2])
            if owner < 0:
                have = int(max_research_levels.get(req_key, 0))
                where = "planned research"
            else:
                have = int(max_planet_levels[owner].get(req_key, 0)) if 0 <= owner < len(max_planet_levels) else 0
                where = f"plan of {problem_planets[owner]['coords']}" if 0 <= owner < len(problem_planets) else "planet"
            if have < req_lvl:
                node = TECH_GRAPH.nodes.get(req_key) or {}
                r_name = str(node.get("name") or req_key)
                return f"needs {r_name} {req_lvl}, but {where} ends at {have}"
    pay_idx = coerce_int(step.get("pay_planet"), 0)
    pay_levels = max_planet_levels[pay_idx] if 0 <= pay_idx < len(max_planet_levels) else {}
    wh_lvls = step.get("warehouse_levels")
    if isinstance(wh_lvls, Sequence):
        for resource, wh_key, needed in zip(RESOURCE_KEYS, WAREHOUSE_KEYS, wh_lvls, strict=False):
            if int(needed) > int(pay_levels.get(wh_key, 0)):
                node = TECH_GRAPH.nodes.get(wh_key) or {}
                w_name = str(node.get("name") or wh_key)
                coords = problem_planets[pay_idx]["coords"] if 0 <= pay_idx < len(problem_planets) else "?"
                return (
                    f"costs more {resource} than {w_name} on {coords} holds at level "
                    f"{pay_levels.get(wh_key, 0)} (level {needed} needed)"
                )
    return None


def prune_unreachable_steps(
    steps: list[dict[str, object]],
    problem_planets: Sequence[Mapping[str, object]],
    research_now: Mapping[str, int],
    research_target: dict[str, int],
    *,
    in_prog_b_max: Mapping[tuple[int, str], int] | None = None,
    in_prog_r_max: Mapping[str, int] | None = None,
) -> list[dict[str, object]]:
    """Drop unreachable candidate steps (and chain/prereq dependents), log each once, and re-index IDs."""
    surviving = list(steps)
    while surviving:
        max_p, max_r = _base_levels_with_in_progress(problem_planets, research_now, in_prog_b_max, in_prog_r_max)
        for st in surviving:
            kind = str(st.get("kind") or "")
            key = str(st.get("key") or "")
            lvl_to = coerce_int(st.get("level_to"), 0)
            p_idx = coerce_int(st.get("planet"), -1)
            if kind == "build" and 0 <= p_idx < len(max_p):
                max_p[p_idx][key] = max(max_p[p_idx].get(key, 0), lvl_to)
            elif kind == "research":
                max_r[key] = max(max_r.get(key, 0), lvl_to)

        dropped_chains: set[object] = set()
        kept: list[dict[str, object]] = []
        changed = False
        for st in surviving:
            chain = st.get("chain")
            reason: str | None = (
                "earlier step in chain pruned"
                if chain in dropped_chains
                else _step_unreachable_reason(st, problem_planets, max_p, max_r)
            )
            if reason is not None:
                changed = True
                if chain is not None:
                    dropped_chains.add(chain)
                p_idx = coerce_int(st.get("planet"), -1)
                coords = str(problem_planets[p_idx].get("coords") or "") if 0 <= p_idx < len(problem_planets) else ""
                sig = (
                    str(st.get("kind") or ""),
                    coords,
                    str(st.get("key") or ""),
                    coerce_int(st.get("level_to"), 0),
                    reason,
                )
                if sig not in _LOGGED_PRUNED_KEYS:
                    _LOGGED_PRUNED_KEYS.add(sig)
                    _LOGGER.warning(
                        "AI-Planner dropped unreachable candidate %s %s%s: %s",
                        st.get("name") or st.get("key"),
                        st.get("level_to"),
                        f" on {coords}" if coords else "",
                        reason,
                    )
                continue
            kept.append(st)
        surviving = kept
        if not changed:
            break

    if len(surviving) != len(steps):
        final_p, final_r = _base_levels_with_in_progress(problem_planets, research_now, in_prog_b_max, in_prog_r_max)
        for idx, st in enumerate(surviving):
            st["id"] = idx
            kind, key, lvl_to, p_idx = (
                str(st.get("kind") or ""),
                str(st.get("key") or ""),
                coerce_int(st.get("level_to"), 0),
                coerce_int(st.get("planet"), -1),
            )
            if kind == "build" and 0 <= p_idx < len(final_p):
                final_p[p_idx][key] = max(final_p[p_idx].get(key, 0), lvl_to)
            elif kind == "research":
                final_r[key] = max(final_r.get(key, 0), lvl_to)
        for rk in list(research_target):
            if research_target[rk] > final_r.get(rk, 0):
                research_target[rk] = final_r.get(rk, 0)
        for p_idx, p in enumerate(problem_planets):
            if isinstance(p, dict) and isinstance(p.get("target_levels"), dict):
                tl = p["target_levels"]
                for bk in list(tl):
                    if coerce_int(tl.get(bk), 0) > final_p[p_idx].get(bk, 0):
                        tl[bk] = final_p[p_idx].get(bk, 0)
    return surviving


__all__ = ["prune_unreachable_steps", "reset_pruned_step_log_cache"]
