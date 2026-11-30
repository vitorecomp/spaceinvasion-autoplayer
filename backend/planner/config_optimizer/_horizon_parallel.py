"""Worker-process evaluation helpers for multi-core Horizon Config Optimizer Stage-1 and Stage-2 search."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager

import numpy as np

from backend.planner.config_optimizer._horizon_polish_moves import apply_shipyard_k, horizon_objective_score
from backend.planner.config_optimizer._horizon_rollout import constructive_horizon_rollout
from backend.planner.config_optimizer._horizon_tables import HorizonTables
from backend.planner.config_optimizer.constants import IntArray
from backend.planner.config_optimizer.horizon_sim import HorizonSimOutcome, simulate_horizon
from backend.planner.parallel import PlannerPool, open_planner_pool, resolve_planner_workers

_CO_HOR_TABLES: HorizonTables | None = None


def init_horizon_worker(tables: HorizonTables) -> None:
    """Bind immutable `HorizonTables` once per pool worker process."""
    global _CO_HOR_TABLES
    _CO_HOR_TABLES = tables


def trim_reached_candidate(
    tables: HorizonTables,
    reached_b: IntArray,
    reached_r: IntArray,
    min_b: Sequence[Sequence[int]],
) -> tuple[IntArray, IntArray]:
    """Clamp and warehouse-size a partially completed horizon rollout back inside planet field caps."""
    tr = np.maximum(reached_r, np.array(tables.min_r, dtype=np.int64))
    tr_list = tr.tolist()
    tb_raw = [
        [max(int(reached_b[pi, bi]), int(min_b[pi][bi])) for bi in range(tables.num_b)]
        for pi in range(tables.n_planets)
    ]
    if tables.pays_research_idx >= 0:
        lpi = tables.pays_research_idx
        while sum(tables.size_warehouses_for_planet(lpi, tb_raw[lpi], tr_list)) > tables.fields_max[lpi]:
            changed = False
            for ri in (tables.ri_r1, tables.ri_r2):
                if tr_list[ri] > tables.min_r[ri]:
                    tr_list[ri] -= 1
                    changed = True
                    break
            if not changed:
                break
    tb_sized = tables.size_all_warehouses(tb_raw, tr_list)
    for pi in range(tables.n_planets):
        while sum(tb_sized[pi]) > tables.fields_max[pi]:
            slacks = [
                (tb_sized[pi][bi] - int(min_b[pi][bi]), bi)
                for bi in (
                    tables.bi_b1,
                    tables.bi_b2,
                    tables.bi_b3,
                    tables.bi_b4,
                    tables.bi_b5,
                    tables.bi_b17,
                    tables.bi_b9,
                )
                if tb_sized[pi][bi] > int(min_b[pi][bi])
            ]
            if not slacks:
                break
            slacks.sort(reverse=True)
            tb_sized[pi][slacks[0][1]] -= 1
            tb_sized[pi] = tables.size_warehouses_for_planet(pi, tb_sized[pi], tr_list)
    return np.array(tb_sized, dtype=np.int64), np.array(tr_list, dtype=np.int64)


def eval_horizon_stage1_rollout(
    args: tuple[list[str] | None, float, float, int, int, list[int], int],
) -> tuple[IntArray, IntArray]:
    """Run one Stage-1 constructive rollout inside a worker process."""
    if _CO_HOR_TABLES is None:
        raise RuntimeError("Horizon Config Optimizer worker tables were not initialized.")
    tpl, pbf, b17b, b17_floor, k_y, order, horizon_years = args
    tables = _CO_HOR_TABLES
    seed_min, seed_max = apply_shipyard_k(tables, k_y, order)
    if b17_floor > 0:
        for pi in range(tables.n_planets):
            if not tables.pinned_planet[pi]:
                cap = min(b17_floor, seed_max[pi][tables.bi_b17])
                if cap > seed_min[pi][tables.bi_b17]:
                    seed_min[pi][tables.bi_b17] = cap
    return constructive_horizon_rollout(
        tables, horizon_years, payback_frac=pbf, b17_boost=b17b, role_mask=tpl, min_b=seed_min, max_b=seed_max
    )


def eval_horizon_stage1_sim(
    args: tuple[IntArray, IntArray, int, str, int, int],
) -> tuple[tuple[int, float], int, int, IntArray, IntArray, HorizonSimOutcome, int]:
    """Simulate one deduplicated Stage-1 candidate (trimming & re-simulating if incomplete)."""
    if _CO_HOR_TABLES is None:
        raise RuntimeError("Horizon Config Optimizer worker tables were not initialized.")
    cb, cr, horizon_years, objective, b17_floor, k_y = args
    tables = _CO_HOR_TABLES
    sim_raw = simulate_horizon(tables, cb, cr, horizon_years)
    evals = 1
    if sim_raw.completed_all:
        cand_b, cand_r, cand_out = cb, cr, sim_raw
    else:
        cand_b, cand_r = trim_reached_candidate(tables, sim_raw.reached_b, sim_raw.reached_r, tables.min_b)
        cand_out = simulate_horizon(tables, cand_b, cand_r, horizon_years)
        evals += 1
    ckey = (int(cand_out.completed_all), horizon_objective_score(cand_out, objective))
    return ckey, b17_floor, k_y, cand_b, cand_r, cand_out, evals


def eval_horizon_planet_move(args: tuple[IntArray, IntArray, int, list[int], int]) -> HorizonSimOutcome:
    """Evaluate one single-planet Stage-2 candidate move inside a worker process."""
    if _CO_HOR_TABLES is None:
        raise RuntimeError("Horizon Config Optimizer worker tables were not initialized.")
    best_b, best_r, pi, row_s, horizon_years = args
    cb = best_b.copy()
    cb[pi] = row_s
    return simulate_horizon(_CO_HOR_TABLES, cb, best_r, horizon_years)


@contextmanager
def open_horizon_eval_pool(
    tables: HorizonTables,
    *,
    max_workers: int | None = None,
) -> Iterator[PlannerPool | None]:
    """Open one bounded Tier-B pool initialized with `tables` for the full Horizon search."""
    workers = resolve_planner_workers(max_workers)
    if workers <= 1:
        yield None
        return
    with open_planner_pool(workers, initializer=init_horizon_worker, initargs=(tables,)) as pool:
        yield pool


__all__ = [
    "eval_horizon_planet_move",
    "eval_horizon_stage1_rollout",
    "eval_horizon_stage1_sim",
    "init_horizon_worker",
    "open_horizon_eval_pool",
    "trim_reached_candidate",
]
