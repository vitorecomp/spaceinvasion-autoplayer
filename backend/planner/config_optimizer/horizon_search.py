"""Horizon-bounded Config Optimizer search (Stage 1 variable-shipyard sweep + Stage 2 top-2 swap polish)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

from backend.planner.config_optimizer._horizon_parallel import (
    eval_horizon_stage1_rollout,
    eval_horizon_stage1_sim,
    open_horizon_eval_pool,
    trim_reached_candidate,
)
from backend.planner.config_optimizer._horizon_polish import (
    apply_shipyard_k,
    horizon_objective_score,
    polish_horizon_candidate,
    shipyard_planet_order,
    tighten_pig_balance,
)
from backend.planner.config_optimizer._horizon_rollout import constructive_horizon_rollout
from backend.planner.config_optimizer._horizon_tables import HorizonTables
from backend.planner.config_optimizer.constants import IntArray
from backend.planner.config_optimizer.horizon_sim import HorizonSimOutcome, simulate_horizon
from backend.planner.parallel import PlannerPool


@dataclass(frozen=True)
class HorizonSearchResult:
    """Output of `run_horizon_search`: optimal target levels, research, simulation telemetry, and eval count."""

    target_b: IntArray
    target_r: IntArray
    outcome: HorizonSimOutcome
    evaluations: int
    horizon_years: int
    objective: str
    shipyard_planets_count: int = 1
    polished_seeds: int = 1


_objective_score = horizon_objective_score
_tighten_pig_balance = tighten_pig_balance


def _build_role_templates(tables: HorizonTables) -> list[list[str] | None]:
    templates: list[list[str] | None] = [None]
    if tables.n_planets < 4:
        return templates
    unlocked = [
        pi
        for pi in range(tables.n_planets)
        if pi != tables.central_idx and tables.locked_spec[pi] == "auto" and not tables.pinned_planet[pi]
    ]
    if len(unlocked) < 3:
        return templates
    by_temp = sorted(unlocked, key=lambda pi: (tables.temps[pi], -tables.fields_max[pi], pi))
    n_spi = max(1, round(len(unlocked) * 0.22))
    n_kry = max(1, round(len(unlocked) * 0.18))
    spi_set = set(by_temp[:n_spi])
    kry_set = set(by_temp[-n_kry:]) - spi_set
    tpl = ["all"] * tables.n_planets
    for pi in unlocked:
        if pi in spi_set:
            tpl[pi] = "spice"
        elif pi in kry_set:
            tpl[pi] = "kryptonite"
        else:
            tpl[pi] = "metal"
    templates.append(tpl)
    return templates


_trim_reached_candidate = trim_reached_candidate


def _build_stage1_seeds(
    tables: HorizonTables,
    horizon_years: int,
    objective: str,
) -> tuple[list[int], list[tuple[list[str] | None, float, float, int, int]]]:
    order = shipyard_planet_order(tables)
    n = tables.n_planets
    k_cands = sorted({max(1, min(n, k)) for k in (1, 2, min(4, n), n)})
    templates = _build_role_templates(tables)
    hi_pbf = 0.70 if objective == "net_ships" else 1.2
    seeds: list[tuple[list[str] | None, float, float, int, int]] = []
    for k_y in k_cands:
        seeds.append((None, hi_pbf, 12.0, 0, k_y))
        if horizon_years >= 5 and any(not p for p in tables.pinned_planet):
            seeds.append((None, 0.45, 12.0, 3, k_y))
            if k_y <= 2:
                seeds.append((None, 0.45, 12.0, 4, k_y))
    if len(templates) > 1:
        seeds.append((templates[1], hi_pbf, 12.0, 0, k_cands[min(1, len(k_cands) - 1)]))
    return order, seeds


def _stage1_constructive_sweep(
    tables: HorizonTables,
    horizon_years: int,
    objective: str,
    *,
    progress_cb: Callable[[str, float], None] | None,
    pool: PlannerPool | None = None,
) -> tuple[list[tuple[IntArray, IntArray, HorizonSimOutcome]], int]:
    """Evaluate Stage-1 constructive seeds across shipyard counts `K` and `b17` floors; return top-2 distinct."""
    order, seeds = _build_stage1_seeds(tables, horizon_years, objective)
    seen: set[tuple[bytes, bytes]] = set()
    base_b = np.array(tables.size_all_warehouses(tables.min_b, tables.min_r), dtype=np.int64)
    base_r = np.array(tables.min_r, dtype=np.int64)
    base_out = simulate_horizon(tables, base_b, base_r, horizon_years)
    evaluated: list[tuple[tuple[int, float], int, int, IntArray, IntArray, HorizonSimOutcome]] = [
        ((int(base_out.completed_all), horizon_objective_score(base_out, objective)), -1, 0, base_b, base_r, base_out)
    ]
    seen.add((base_b.tobytes(), base_r.tobytes()))
    evals = 1

    if pool is not None and len(seeds) >= 2:
        if progress_cb is not None:
            progress_cb("horizon_seeds", 0.10)
        roll_tasks = [
            (tpl, pbf, b17b, b17_floor, k_y, order, horizon_years) for tpl, pbf, b17b, b17_floor, k_y in seeds
        ]
        rollouts = pool.map(eval_horizon_stage1_rollout, roll_tasks)
        if progress_cb is not None:
            progress_cb("horizon_seeds", 0.25)
        sim_tasks: list[tuple[IntArray, IntArray, int, str, int, int]] = []
        for (_tpl, _pbf, _b17b, b17_floor, k_y), (cb, cr) in zip(seeds, rollouts, strict=True):
            sig = (cb.tobytes(), cr.tobytes())
            if sig in seen:
                continue
            seen.add(sig)
            sim_tasks.append((cb, cr, horizon_years, objective, b17_floor, k_y))
        for idx, (ckey, b17_floor, k_y, cand_b, cand_r, cand_out, s_evals) in enumerate(
            pool.imap(eval_horizon_stage1_sim, sim_tasks)
        ):
            evals += s_evals
            evaluated.append((ckey, b17_floor, k_y, cand_b, cand_r, cand_out))
            if progress_cb is not None:
                progress_cb("horizon_seeds", 0.25 + 0.20 * ((idx + 1) / max(1, len(sim_tasks))))
    else:
        for idx, (tpl, pbf, b17b, b17_floor, k_y) in enumerate(seeds):
            if progress_cb is not None:
                progress_cb("horizon_seeds", 0.10 + 0.35 * (idx / max(1, len(seeds))))
            seed_min, seed_max = apply_shipyard_k(tables, k_y, order)
            if b17_floor > 0:
                for pi in range(tables.n_planets):
                    if not tables.pinned_planet[pi]:
                        cap = min(b17_floor, seed_max[pi][tables.bi_b17])
                        if cap > seed_min[pi][tables.bi_b17]:
                            seed_min[pi][tables.bi_b17] = cap
            cb, cr = constructive_horizon_rollout(
                tables, horizon_years, payback_frac=pbf, b17_boost=b17b, role_mask=tpl, min_b=seed_min, max_b=seed_max
            )
            sig = (cb.tobytes(), cr.tobytes())
            if sig in seen:
                continue
            seen.add(sig)
            sim_raw = simulate_horizon(tables, cb, cr, horizon_years)
            evals += 1
            if sim_raw.completed_all:
                cand_b, cand_r, cand_out = cb, cr, sim_raw
            else:
                cand_b, cand_r = trim_reached_candidate(tables, sim_raw.reached_b, sim_raw.reached_r, tables.min_b)
                cand_out = simulate_horizon(tables, cand_b, cand_r, horizon_years)
                evals += 1
            ckey = (int(cand_out.completed_all), horizon_objective_score(cand_out, objective))
            evaluated.append((ckey, b17_floor, k_y, cand_b, cand_r, cand_out))

    evaluated.sort(key=lambda item: item[0], reverse=True)
    top_entries = [evaluated[0]]
    first_bf, first_k = evaluated[0][1], evaluated[0][2]
    alt = next((c for c in evaluated[1:] if c[1] != first_bf), None)
    if alt is None:
        alt = next((c for c in evaluated[1:] if c[2] != first_k), None)
    if alt is not None:
        top_entries.append(alt)
    elif len(evaluated) > 1:
        top_entries.append(evaluated[1])
    return [(item[3], item[4], item[5]) for item in top_entries], evals


def run_horizon_search(
    tables: HorizonTables,
    *,
    horizon_years: int,
    objective: str = "net_ships",
    progress_cb: Callable[[str, float], None] | None = None,
    max_workers: int | None = None,
) -> HorizonSearchResult:
    """Run Stage 1 variable-shipyard sweep + Stage 2 full-planet swap polish on the top-2 seeds."""
    with open_horizon_eval_pool(tables, max_workers=max_workers) as eval_pool:
        top_seeds, evals = _stage1_constructive_sweep(
            tables, horizon_years, objective, progress_cb=progress_cb, pool=eval_pool
        )
        best_b, best_r, best_out = top_seeds[0]
        best_key = (int(best_out.completed_all), horizon_objective_score(best_out, objective))
        n_pol = len(top_seeds)
        for s_idx, (sb, sr, so) in enumerate(top_seeds):
            lo = 0.45 + 0.45 * (s_idx / max(1, n_pol))
            hi = 0.45 + 0.45 * ((s_idx + 1) / max(1, n_pol))
            pb, pr, po, p_evals = polish_horizon_candidate(
                tables,
                sb,
                sr,
                so,
                horizon_years,
                objective,
                progress_cb=progress_cb,
                prog_lo=lo,
                prog_hi=hi,
                pool=eval_pool,
            )
            evals += p_evals
            pkey = (int(po.completed_all), horizon_objective_score(po, objective))
            if pkey > best_key:
                best_key, best_b, best_r, best_out = pkey, pb, pr, po

    req_b9 = tables.req_b9
    yards = (
        sum(1 for pi in range(tables.n_planets) if int(best_b[pi, tables.bi_b9]) >= req_b9)
        if req_b9 > 0
        else tables.n_planets
    )
    return HorizonSearchResult(
        target_b=best_b,
        target_r=best_r,
        outcome=best_out,
        evaluations=evals,
        horizon_years=horizon_years,
        objective=objective,
        shipyard_planets_count=yards,
        polished_seeds=n_pol,
    )


__all__ = ["HorizonSearchResult", "run_horizon_search"]
