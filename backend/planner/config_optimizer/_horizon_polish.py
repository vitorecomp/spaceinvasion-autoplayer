"""Stage-2 horizon polish loops: full-planet swaps, shipyard toggle, research tuning, and Pig balance."""

from __future__ import annotations

from collections.abc import Callable

from backend.planner.config_optimizer._horizon_polish_moves import (
    MoveSpec,
    apply_shipyard_k,
    build_planet_polish_moves,
    eval_best_planet_move,
    horizon_objective_score,
    polish_hub_lab,
    prune_negative_roi_levels,
    shipyard_planet_order,
    steady_utilization,
)
from backend.planner.config_optimizer._horizon_tables import HorizonTables
from backend.planner.config_optimizer.constants import IntArray
from backend.planner.config_optimizer.horizon_sim import HorizonSimOutcome, simulate_horizon
from backend.planner.parallel import PlannerPool


def tighten_pig_balance(
    tables: HorizonTables,
    best_b: IntArray,
    best_r: IntArray,
    best_out: HorizonSimOutcome,
    horizon_years: int,
    objective: str,
    *,
    progress_cb: Callable[[str, float], None] | None = None,
    prog: float = 0.50,
) -> tuple[IntArray, HorizonSimOutcome, int]:
    """Tighten local 2:1 Blast Furnace feed so steady Pig iron leftover stays low."""
    evals = 0
    best_sc = horizon_objective_score(best_out, objective)
    r_list = best_r.tolist()
    b1, b2, b3 = tables.bi_b1, tables.bi_b2, tables.bi_b3
    for _ in range(3):
        improved_any = False
        for pi in range(tables.n_planets):
            if progress_cb is not None:
                progress_cb("horizon_pig_balance", prog)
            if tables.pinned_planet[pi]:
                continue
            if best_out.planet_pig_hr[pi] <= 2.04 * best_out.planet_b2_hr[pi] + 1e-6:
                continue
            pig_moves: tuple[tuple[MoveSpec, float], ...] = (
                (((b2, 1),), 0.9995),
                (((b3, -1), (b2, 1)), 0.9995),
                (((b1, -1), (b2, 1)), 0.9995),
                (((b1, -1),), 0.9990),
            )
            for mv, tol in pig_moves:
                if progress_cb is not None:
                    progress_cb("horizon_pig_balance", prog)
                row = best_b[pi].tolist()
                ok = True
                for bi, delta in mv:
                    nl = row[bi] + delta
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
                if not s_out.completed_all:
                    continue
                sc = horizon_objective_score(s_out, objective)
                reduced = s_out.steady_pig_left_hr < best_out.steady_pig_left_hr - 1.0
                if sc > best_sc + 1e-2 or (reduced and sc >= best_sc * tol):
                    best_b, best_out, best_sc = cb, s_out, max(best_sc, sc)
                    improved_any = True
                    break
        if not improved_any:
            break
    return best_b, best_out, evals


def _try_shipyard_toggle(
    tables: HorizonTables,
    pi: int,
    best_b: IntArray,
    best_r: IntArray,
    best_out: HorizonSimOutcome,
    best_sc: float,
    u_yd: float,
    horizon_years: int,
    objective: str,
) -> tuple[IntArray, HorizonSimOutcome, float, int, bool]:
    """Toggle non-hub colony Starbase shipyard OFF (refilling fields) when slack, or ON when shipyards bind."""
    req_b9 = tables.req_b9
    if req_b9 <= 0 or pi == tables.central_idx:
        return best_b, best_out, best_sc, 0, False
    b1, b2, b3, b4, b5, b9 = tables.bi_b1, tables.bi_b2, tables.bi_b3, tables.bi_b4, tables.bi_b5, tables.bi_b9
    r_list = best_r.tolist()
    is_yard = int(best_b[pi, b9]) >= req_b9
    evals = 0

    if (
        is_yard
        and u_yd < 0.85
        and tables.min_b[pi][b9] < req_b9
        and tables.locked_spec[pi] not in ("shipyard", "spice_shipyard")
    ):
        row = best_b[pi].tolist()
        row[b9] = tables.min_b[pi][b9]
        row = tables.size_warehouses_for_planet(pi, row, r_list)
        for _ in range(6):
            added = False
            for fmv in (((b1, 1), (b2, 1), (b5, 1)), ((b1, 1), (b2, 1)), ((b4, 1),), ((b3, 1),)):
                trial = list(row)
                if all(trial[bi] + d <= tables.max_b[pi][bi] for bi, d in fmv):
                    for bi, d in fmv:
                        trial[bi] += d
                    ts = tables.size_warehouses_for_planet(pi, trial, r_list)
                    if sum(ts) <= tables.fields_max[pi]:
                        row, added = ts, True
                        break
            if not added:
                break
        if sum(row) <= tables.fields_max[pi]:
            cb = best_b.copy()
            cb[pi] = row
            o = simulate_horizon(tables, cb, best_r, horizon_years)
            evals += 1
            if o.completed_all and horizon_objective_score(o, objective) > best_sc + 1e-2:
                return cb, o, horizon_objective_score(o, objective), evals, True

    if not is_yard and best_out.bottleneck == "shipyards" and tables.max_b[pi][b9] >= req_b9:
        row = best_b[pi].tolist()
        row[b9] = req_b9
        row = tables.size_warehouses_for_planet(pi, row, r_list)
        while sum(row) > tables.fields_max[pi]:
            trimmed = False
            for tbi in (b3, b4, b1, b2, b5):
                if row[tbi] > tables.min_b[pi][tbi]:
                    row[tbi] -= 1
                    row = tables.size_warehouses_for_planet(pi, row, r_list)
                    trimmed = True
                    break
            if not trimmed:
                break
        if sum(row) <= tables.fields_max[pi]:
            cb = best_b.copy()
            cb[pi] = row
            o = simulate_horizon(tables, cb, best_r, horizon_years)
            evals += 1
            if o.completed_all and horizon_objective_score(o, objective) > best_sc + 1e-2:
                return cb, o, horizon_objective_score(o, objective), evals, True
    return best_b, best_out, best_sc, evals, False


def _polish_research(
    tables: HorizonTables,
    best_b: IntArray,
    best_r: IntArray,
    best_out: HorizonSimOutcome,
    horizon_years: int,
    objective: str,
    *,
    progress_cb: Callable[[str, float], None] | None = None,
    prog: float = 0.85,
) -> tuple[IntArray, IntArray, HorizonSimOutcome, int]:
    evals = 0
    best_sc = horizon_objective_score(best_out, objective)
    for _ in range(2):
        changed = False
        for ri in (tables.ri_r1, tables.ri_r2):
            for delta in (1, -1):
                if progress_cb is not None:
                    progress_cb("horizon_research", prog)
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
                o = simulate_horizon(tables, cb, cr, horizon_years)
                evals += 1
                if o.completed_all and horizon_objective_score(o, objective) > best_sc + 1e-2:
                    best_sc, best_b, best_r, best_out, changed = (
                        horizon_objective_score(o, objective),
                        cb,
                        cr,
                        o,
                        True,
                    )
                    break
        if not changed:
            break
    return best_b, best_r, best_out, evals


def _run_planet_polish_rounds(
    tables: HorizonTables,
    best_b: IntArray,
    best_r: IntArray,
    best_out: HorizonSimOutcome,
    best_sc: float,
    horizon_years: int,
    objective: str,
    *,
    n_rounds: int,
    progress_cb: Callable[[str, float], None] | None = None,
    prog_lo: float = 0.50,
    prog_hi: float = 0.90,
    pool: PlannerPool | None = None,
) -> tuple[IntArray, HorizonSimOutcome, float, int]:
    evals = 0
    r_list = best_r.tolist()
    req_b9 = tables.req_b9
    skip_p = [False] * tables.n_planets
    last_bn = best_out.bottleneck
    for rd in range(n_rounds):
        improved_round = False
        for pi in range(tables.n_planets):
            frac = (rd * tables.n_planets + pi) / max(1, n_rounds * tables.n_planets)
            cur_prog = prog_lo + (prog_hi - prog_lo) * frac
            if progress_cb is not None:
                progress_cb("horizon_polish", cur_prog)
            if tables.pinned_planet[pi]:
                continue
            if best_out.bottleneck != last_bn:
                skip_p = [False] * tables.n_planets
                last_bn = best_out.bottleneck
            if skip_p[pi]:
                continue
            u_m, u_k, u_s, u_yd = steady_utilization(tables, best_b, best_r)
            planet_improved = False
            best_b, best_out, best_sc, tev, toggled = _try_shipyard_toggle(
                tables, pi, best_b, best_r, best_out, best_sc, u_yd, horizon_years, objective
            )
            evals += tev
            if toggled:
                improved_round = planet_improved = True
                skip_p = [False] * tables.n_planets
                u_m, u_k, u_s, u_yd = steady_utilization(tables, best_b, best_r)

            is_yard = req_b9 > 0 and int(best_b[pi, tables.bi_b9]) >= req_b9
            free_f = tables.fields_max[pi] - int(sum(best_b[pi]))
            moves = build_planet_polish_moves(
                tables,
                bn=best_out.bottleneck,
                u_m=u_m,
                u_k=u_k,
                u_s=u_s,
                free_f=free_f,
                is_yard=is_yard,
                b17_lv=int(best_b[pi, tables.bi_b17]),
            )
            mv_b, mv_o, mv_sc, mev = eval_best_planet_move(
                tables,
                pi,
                best_b,
                best_r,
                r_list,
                moves,
                best_sc,
                horizon_years,
                objective,
                progress_cb=progress_cb,
                phase="horizon_polish",
                prog=cur_prog,
                pool=pool,
            )
            evals += mev
            if mv_b is not None and mv_o is not None:
                best_b, best_out, best_sc = mv_b, mv_o, mv_sc
                improved_round = planet_improved = True
            if not planet_improved:
                skip_p[pi] = True
        if not improved_round:
            break
    return best_b, best_out, best_sc, evals


def polish_horizon_candidate(
    tables: HorizonTables,
    start_b: IntArray,
    start_r: IntArray,
    start_out: HorizonSimOutcome,
    horizon_years: int,
    objective: str,
    *,
    progress_cb: Callable[[str, float], None] | None = None,
    prog_lo: float = 0.50,
    prog_hi: float = 0.90,
    pool: PlannerPool | None = None,
) -> tuple[IntArray, IntArray, HorizonSimOutcome, int]:
    """Run full-planet swap, shipyard-toggle, research, hub-lab, and Pig-balance polish on one Stage-1 seed."""
    best_b, best_r, best_out = start_b.copy(), start_r.copy(), start_out
    prog_mid = prog_lo + 0.70 * (prog_hi - prog_lo)
    prog_tail = prog_lo + 0.85 * (prog_hi - prog_lo)
    best_b, best_out, evals = tighten_pig_balance(
        tables, best_b, best_r, best_out, horizon_years, objective, progress_cb=progress_cb, prog=prog_lo
    )
    best_sc = horizon_objective_score(best_out, objective)
    best_b, best_out, best_sc, ep = _run_planet_polish_rounds(
        tables,
        best_b,
        best_r,
        best_out,
        best_sc,
        horizon_years,
        objective,
        n_rounds=9,
        progress_cb=progress_cb,
        prog_lo=prog_lo,
        prog_hi=prog_mid,
        pool=pool,
    )
    evals += ep
    best_b, best_out, elab = polish_hub_lab(
        tables, best_b, best_r, best_out, horizon_years, objective, progress_cb=progress_cb, prog=prog_mid, pool=pool
    )
    evals += elab
    prev_r = best_r.copy()
    best_b, best_r, best_out, er = _polish_research(
        tables, best_b, best_r, best_out, horizon_years, objective, progress_cb=progress_cb, prog=prog_mid
    )
    evals += er
    best_b, best_out, epr, pruned = prune_negative_roi_levels(
        tables, best_b, best_r, best_out, horizon_years, objective, progress_cb=progress_cb, prog=prog_tail, pool=pool
    )
    evals += epr
    if pruned or not (best_r == prev_r).all():
        best_sc = horizon_objective_score(best_out, objective)
        best_b, best_out, best_sc, e_post = _run_planet_polish_rounds(
            tables,
            best_b,
            best_r,
            best_out,
            best_sc,
            horizon_years,
            objective,
            n_rounds=3,
            progress_cb=progress_cb,
            prog_lo=prog_tail,
            prog_hi=prog_hi,
            pool=pool,
        )
        evals += e_post
        best_b, best_out, epr2, _ = prune_negative_roi_levels(
            tables, best_b, best_r, best_out, horizon_years, objective, progress_cb=progress_cb, prog=prog_hi, pool=pool
        )
        evals += epr2
    best_b, best_out, e2 = tighten_pig_balance(
        tables, best_b, best_r, best_out, horizon_years, objective, progress_cb=progress_cb, prog=prog_hi
    )
    return best_b, best_r, best_out, evals + e2


__all__ = [
    "MoveSpec",
    "apply_shipyard_k",
    "build_planet_polish_moves",
    "horizon_objective_score",
    "polish_horizon_candidate",
    "shipyard_planet_order",
    "steady_utilization",
    "tighten_pig_balance",
]
