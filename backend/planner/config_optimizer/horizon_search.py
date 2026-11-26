"""Horizon-bounded Config Optimizer search (Stage 1 constructive sweep + Stage 2 polish + Pig balance)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

import numpy as np

from backend.planner.config_optimizer._horizon_rollout import constructive_horizon_rollout
from backend.planner.config_optimizer._horizon_tables import HorizonTables
from backend.planner.config_optimizer.constants import IntArray
from backend.planner.config_optimizer.horizon_sim import HorizonSimOutcome, simulate_horizon


@dataclass(frozen=True)
class HorizonSearchResult:
    """Output of `run_horizon_search`: optimal target levels, research, simulation telemetry, and eval count."""

    target_b: IntArray
    target_r: IntArray
    outcome: HorizonSimOutcome
    evaluations: int
    horizon_years: int
    objective: str


def _objective_score(outcome: HorizonSimOutcome, objective: str) -> float:
    if objective == "end_rate":
        base = outcome.end_wk_rate + 1e-5 * outcome.net_ships_built
        return base if outcome.completed_all else base * 0.1
    return outcome.net_ships_built


def _build_role_templates(tables: HorizonTables) -> list[list[str] | None]:
    templates: list[list[str] | None] = [None]
    if tables.n_planets < 4:
        return templates
    unlocked = [
        pi
        for pi in range(tables.n_planets)
        if pi != 0 and tables.locked_spec[pi] == "auto" and not tables.pinned_planet[pi]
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


def _trim_reached_candidate(
    tables: HorizonTables,
    reached_b: IntArray,
    reached_r: IntArray,
    min_b: Sequence[Sequence[int]],
) -> tuple[IntArray, IntArray]:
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


def _stage1_constructive_sweep(
    tables: HorizonTables,
    horizon_years: int,
    objective: str,
    *,
    progress_cb: Callable[[str, float], None] | None,
) -> tuple[IntArray, IntArray, HorizonSimOutcome, int]:
    templates = _build_role_templates(tables)
    pb_fracs = (0.45, 0.70, 0.88) if objective == "net_ships" else (0.45, 0.70, 1.2)
    b17_boosts = (2.0, 12.0)
    seeds: list[tuple[list[str] | None, float, float, int]] = [
        (tpl, pbf, b17b, 0) for tpl in templates for pbf in pb_fracs for b17b in b17_boosts
    ]
    if horizon_years >= 5 and any(not p for p in tables.pinned_planet):
        seeds.append((None, pb_fracs[0], 12.0, 3))
        seeds.append((None, pb_fracs[-1], 12.0, 4 if objective == "end_rate" else 3))

    seen: set[tuple[bytes, bytes]] = set()
    best_b = np.array(tables.size_all_warehouses(tables.min_b, tables.min_r), dtype=np.int64)
    best_r = np.array(tables.min_r, dtype=np.int64)
    best_out = simulate_horizon(tables, best_b, best_r, horizon_years)
    best_key = (int(best_out.completed_all), _objective_score(best_out, objective))
    evals = 1

    for idx, (tpl, pbf, b17b, b17_floor) in enumerate(seeds):
        if progress_cb is not None:
            progress_cb("horizon_seeds", 0.12 + 0.38 * (idx / max(1, len(seeds))))
        seed_min = [list(row) for row in tables.min_b]
        if b17_floor > 0:
            for pi in range(tables.n_planets):
                if not tables.pinned_planet[pi]:
                    cap = min(b17_floor, tables.max_b[pi][tables.bi_b17])
                    if cap > seed_min[pi][tables.bi_b17]:
                        seed_min[pi][tables.bi_b17] = cap
        cb, cr = constructive_horizon_rollout(
            tables, horizon_years, payback_frac=pbf, b17_boost=b17b, role_mask=tpl, min_b=seed_min, max_b=tables.max_b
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
            cand_b, cand_r = _trim_reached_candidate(tables, sim_raw.reached_b, sim_raw.reached_r, tables.min_b)
            cand_out = simulate_horizon(tables, cand_b, cand_r, horizon_years)
            evals += 1
        ckey = (int(cand_out.completed_all), _objective_score(cand_out, objective))
        if ckey > best_key:
            best_key = ckey
            best_b, best_r, best_out = cand_b, cand_r, cand_out
    return best_b, best_r, best_out, evals


def _bottleneck_moves(tables: HorizonTables, bottleneck: str) -> list[tuple[tuple[int, int], ...]]:
    b1, b2, b3, b4, b5, b9, b17 = (
        tables.bi_b1,
        tables.bi_b2,
        tables.bi_b3,
        tables.bi_b4,
        tables.bi_b5,
        tables.bi_b9,
        tables.bi_b17,
    )
    if bottleneck == "metal":
        return [
            ((b17, 1),),
            ((b17, -1),),
            ((b2, 1),),
            ((b1, 1), (b2, 1)),
            ((b1, 1), (b2, 1), (b5, 1)),
            ((b1, 1),),
            ((b3, -1),),
            ((b4, -1),),
        ]
    if bottleneck == "kryptonite":
        return [((b17, 1),), ((b17, -1),), ((b3, 1),), ((b3, 1), (b5, 1)), ((b1, -1),), ((b4, -1),)]
    if bottleneck == "spice":
        return [((b17, 1),), ((b17, -1),), ((b4, 1),), ((b4, 1), (b5, 1)), ((b1, -1),), ((b3, -1),)]
    if bottleneck == "shipyards":
        return [((b9, 1),), ((b17, 1),), ((b9, -1),), ((b17, -1),)]
    return [((b17, 1),), ((b17, -1),), ((b1, 1), (b2, 1)), ((b3, 1),), ((b4, 1),)]


def _tighten_pig_balance(
    tables: HorizonTables,
    best_b: IntArray,
    best_r: IntArray,
    best_out: HorizonSimOutcome,
    horizon_years: int,
    objective: str,
) -> tuple[IntArray, HorizonSimOutcome, int]:
    """Tighten local 2:1 Blast Furnace feed so steady Pig iron leftover stays low (<5-10%)."""
    evals = 0
    best_sc = _objective_score(best_out, objective)
    r_list = best_r.tolist()
    for _round in range(3):
        improved_any = False
        for pi in range(tables.n_planets):
            if tables.pinned_planet[pi]:
                continue
            if best_out.planet_pig_hr[pi] <= 2.04 * best_out.planet_b2_hr[pi] + 1e-6:
                continue
            for bi, delta, tol in ((tables.bi_b2, 1, 0.9990), (tables.bi_b1, -1, 0.9980)):
                nl = int(best_b[pi, bi]) + delta
                if nl < tables.min_b[pi][bi] or nl > tables.max_b[pi][bi]:
                    continue
                row = best_b[pi].tolist()
                row[bi] = nl
                row_sized = tables.size_warehouses_for_planet(pi, row, r_list)
                if sum(row_sized) > tables.fields_max[pi]:
                    continue
                cb = best_b.copy()
                cb[pi] = row_sized
                s_out = simulate_horizon(tables, cb, best_r, horizon_years)
                evals += 1
                if not s_out.completed_all:
                    continue
                sc = _objective_score(s_out, objective)
                reduced_left = s_out.steady_pig_left_hr < best_out.steady_pig_left_hr - 1.0
                if sc > best_sc + 1e-2 or (reduced_left and sc >= best_sc * tol):
                    best_b, best_out, best_sc = cb, s_out, max(best_sc, sc)
                    improved_any = True
                    break
        if not improved_any:
            break
    return best_b, best_out, evals


def _stage2_polish(
    tables: HorizonTables,
    best_b: IntArray,
    best_r: IntArray,
    best_out: HorizonSimOutcome,
    horizon_years: int,
    objective: str,
    *,
    progress_cb: Callable[[str, float], None] | None,
) -> tuple[IntArray, IntArray, HorizonSimOutcome, int]:
    evals = 0
    best_b, best_out, pre_pig = _tighten_pig_balance(tables, best_b, best_r, best_out, horizon_years, objective)
    evals += pre_pig
    best_sc = _objective_score(best_out, objective)
    for ri in (tables.ri_r1, tables.ri_r2):
        for delta in (1, -1):
            nl = int(best_r[ri]) + delta
            if nl < tables.min_r[ri] or nl > tables.max_r[ri]:
                continue
            cr = best_r.copy()
            cr[ri] = nl
            cb = best_b.copy()
            if tables.pays_research_idx >= 0:
                lpi = tables.pays_research_idx
                lab_row = tables.size_warehouses_for_planet(lpi, cb[lpi].tolist(), cr.tolist())
                if sum(lab_row) > tables.fields_max[lpi]:
                    continue
                cb[lpi] = lab_row
            s_out = simulate_horizon(tables, cb, cr, horizon_years)
            evals += 1
            if s_out.completed_all and _objective_score(s_out, objective) > best_sc + 1e-2:
                best_sc = _objective_score(s_out, objective)
                best_b, best_r, best_out = cb, cr, s_out

    r_list = best_r.tolist()
    n_passes = 2 if objective == "end_rate" else 1
    for p_idx in range(n_passes):
        for pi in range(tables.n_planets):
            if progress_cb is not None:
                frac = (p_idx * tables.n_planets + pi) / max(1, n_passes * tables.n_planets)
                progress_cb("horizon_polish", 0.55 + 0.30 * frac)
            if tables.pinned_planet[pi]:
                continue
            for mv in _bottleneck_moves(tables, best_out.bottleneck):
                row = best_b[pi].tolist()
                ok = True
                for bi, d in mv:
                    nl = row[bi] + d
                    if nl < tables.min_b[pi][bi] or nl > tables.max_b[pi][bi]:
                        ok = False
                        break
                    row[bi] = nl
                if not ok:
                    continue
                row_sized = tables.size_warehouses_for_planet(pi, row, r_list)
                if sum(row_sized) > tables.fields_max[pi]:
                    continue
                cb = best_b.copy()
                cb[pi] = row_sized
                s_out = simulate_horizon(tables, cb, best_r, horizon_years)
                evals += 1
                if s_out.completed_all and _objective_score(s_out, objective) > best_sc + 1e-2:
                    best_sc = _objective_score(s_out, objective)
                    best_b, best_out = cb, s_out

    if progress_cb is not None:
        progress_cb("horizon_pig_balance", 0.88)
    best_b, best_out, pig_evals = _tighten_pig_balance(tables, best_b, best_r, best_out, horizon_years, objective)
    return best_b, best_r, best_out, evals + pig_evals


def run_horizon_search(
    tables: HorizonTables,
    *,
    horizon_years: int,
    objective: str = "net_ships",
    progress_cb: Callable[[str, float], None] | None = None,
) -> HorizonSearchResult:
    """Run Stage 1 constructive sweep + Stage 2 bottleneck polish + Pig balance tightening."""
    best_b, best_r, best_out, evals1 = _stage1_constructive_sweep(
        tables, horizon_years, objective, progress_cb=progress_cb
    )
    best_b, best_r, best_out, evals2 = _stage2_polish(
        tables, best_b, best_r, best_out, horizon_years, objective, progress_cb=progress_cb
    )
    return HorizonSearchResult(
        target_b=best_b,
        target_r=best_r,
        outcome=best_out,
        evaluations=evals1 + evals2,
        horizon_years=horizon_years,
        objective=objective,
    )


__all__ = ["HorizonSearchResult", "run_horizon_search"]
