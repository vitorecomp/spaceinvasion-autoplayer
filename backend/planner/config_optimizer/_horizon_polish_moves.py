"""Move generation, variable shipyard selection, and steady-state utilization helpers for horizon polish."""

from __future__ import annotations

from collections.abc import Callable

from backend.planner.config_optimizer._horizon_tables import MAX_B9_DIV, MAX_B17_DIV, HorizonTables
from backend.planner.config_optimizer.constants import IntArray
from backend.planner.config_optimizer.horizon_sim import HorizonSimOutcome, simulate_horizon
from backend.planner.parallel import PlannerPool

MoveSpec = tuple[tuple[int, int], ...]


def horizon_objective_score(outcome: HorizonSimOutcome, objective: str) -> float:
    """Return scalar objective score for Objective A (`net_ships`) or Objective B (`end_rate`)."""
    if objective == "end_rate":
        base = outcome.end_wk_rate + 1e-5 * outcome.net_ships_built
        return base if outcome.completed_all else base * 0.1
    return outcome.net_ships_built


def shipyard_planet_order(tables: HorizonTables) -> list[int]:
    """Rank planets for Starbase shipyard selection: hub and mandatory yards first, then lowest extra `b9` fields."""
    req_b9 = tables.req_b9
    mandatory: list[int] = []
    optional: list[tuple[int, int, int, int]] = []
    for pi in range(tables.n_planets):
        if (
            pi == tables.central_idx
            or tables.min_b[pi][tables.bi_b9] >= req_b9
            or tables.locked_spec[pi] in ("shipyard", "spice_shipyard")
        ):
            mandatory.append(pi)
        elif not tables.pinned_planet[pi] and tables.max_b[pi][tables.bi_b9] >= req_b9:
            extra_f = max(0, req_b9 - tables.live_b[pi][tables.bi_b9])
            optional.append((extra_f, -tables.live_b[pi][tables.bi_b17], -tables.fields_max[pi], pi))
    optional.sort()
    return mandatory + [item[3] for item in optional]


def apply_shipyard_k(tables: HorizonTables, k: int, order: list[int]) -> tuple[list[list[int]], list[list[int]]]:
    """Configure per-planet `b9` bounds so exactly top-`k` planets are Starbase shipyards (zero partial `b9`)."""
    req_b9 = tables.req_b9
    active = set(order[: max(1, min(k, len(order)))])
    min_b = [list(row) for row in tables.min_b]
    max_b = [list(row) for row in tables.max_b]
    if req_b9 <= 0:
        return min_b, max_b
    for pi in range(tables.n_planets):
        if tables.pinned_planet[pi]:
            continue
        if pi in active:
            min_b[pi][tables.bi_b9] = max(min_b[pi][tables.bi_b9], min(req_b9, max_b[pi][tables.bi_b9]))
        else:
            max_b[pi][tables.bi_b9] = min_b[pi][tables.bi_b9]
    return min_b, max_b


def steady_utilization(tables: HorizonTables, tb: IntArray, tr: IntArray) -> tuple[float, float, float, float]:
    """Compute steady-state utilization ratios `(metal, kryptonite, spice, shipyards)` in `[0, 1]`."""
    r1_m = 1.0 + 0.02 * float(tr[tables.ri_r1])
    r2_m = 1.0 + 0.01 * float(tr[tables.ri_r2])
    gm = b2_tot = kr = sp = yd = 0.0
    res_u = all(int(tr[ri]) >= rl for ri, rl in tables.ship_r_reqs)
    for pi in range(tables.n_planets):
        bt = [0.0] * 8
        row = tb[pi]
        for bi in tables.flow_bis:
            lv = int(row[bi])
            if lv > 0:
                fl = tables.bflow[pi][bi][lv]
                for idx in range(8):
                    bt[idx] += fl[idx]
        virt_e = (
            tables.solar_virt_cap[pi]
            if (tables.solar_virt_cap[pi] > 0.0 and int(row[tables.bi_b5]) >= tables.solar_b5_floor[pi])
            else 0.0
        )
        ep = (bt[6] + tables.solar_e_base[pi]) * r2_m + virt_e
        eu = bt[7]
        pwr = (ep / eu) if (eu > 0.0 and ep < eu) else 1.0
        pg, b2c, pw = bt[0] * r1_m * pwr, bt[1] * pwr, bt[4] * pwr
        b2_tot += b2c
        gm += b2c * ((pg / pw) if (pw > 0.0 and pg < pw) else 1.0)
        kr += bt[2] * r1_m * pwr
        sp += bt[3] * r1_m * pwr - bt[5]
        if res_u and all(int(row[rbi]) >= rbl for rbi, rbl in tables.ship_b_reqs):
            b9c = min(MAX_B9_DIV, int(row[tables.bi_b9]))
            b17c = min(MAX_B17_DIV, int(row[tables.bi_b17]))
            yd += tables.s_div_per_s[b9c][b17c] * 3600.0
    ep_s, em_s, ek_s, es_s = tables.ext_loot4_s
    if ep_s > 0.0 or em_s > 0.0 or ek_s > 0.0 or es_s > 0.0:
        spare_m_hr = max(0.0, b2_tot - gm)
        gm += min(0.5 * ep_s * 3600.0, spare_m_hr) + em_s * 3600.0
        kr += ek_s * 3600.0
        sp += es_s * 3600.0
    m_sb, k_sb, s_sb = gm * tables.inv_ship_cost4[1], kr * tables.inv_ship_cost4[2], sp * tables.inv_ship_cost4[3]
    lim = min(m_sb, k_sb, s_sb, yd)
    return (
        lim / m_sb if m_sb > 1e-9 else 1.0,
        lim / k_sb if k_sb > 1e-9 else 1.0,
        lim / s_sb if s_sb > 1e-9 else 1.0,
        lim / yd if yd > 1e-9 else 1.0,
    )


def build_planet_polish_moves(
    tables: HorizonTables,
    *,
    bn: str,
    u_m: float,
    u_k: float,
    u_s: float,
    free_f: int,
    is_yard: bool,
    b17_lv: int,
) -> list[MoveSpec]:
    """Build bottleneck-aware direct growth and full-planet swap moves for one planet."""
    b1, b2, b3, b4 = tables.bi_b1, tables.bi_b2, tables.bi_b3, tables.bi_b4
    b5, b9, b17 = tables.bi_b5, tables.bi_b9, tables.bi_b17
    moves: list[MoveSpec] = []
    if free_f >= 1:
        moves.append(((b17, 1),))
    if b17_lv < 4:
        if u_k < 0.98:
            moves.append(((b3, -1), (b17, 1)))
        if u_s < 0.98:
            moves.append(((b4, -1), (b17, 1)))
    if bn == "metal" or (bn == "spice" and u_m >= 0.95):
        if free_f >= 3:
            moves.append(((b1, 1), (b2, 1), (b5, 1)))
        if free_f >= 2:
            moves.append(((b1, 1), (b2, 1)))
        if free_f >= 1:
            moves.extend([((b2, 1),), ((b1, 1),)])
        if u_k < 0.96:
            moves.extend(
                [
                    ((b3, -3), (b1, 1), (b2, 1), (b5, 1)),
                    ((b3, -2), (b1, 1), (b2, 1)),
                    ((b3, -1), (b17, 1)),
                    ((b3, -1), (b2, 1)),
                ]
            )
        if bn == "metal" and u_s < 0.95:
            moves.extend([((b4, -3), (b1, 1), (b2, 1), (b5, 1)), ((b4, -2), (b1, 1), (b2, 1)), ((b4, -1), (b17, 1))])
        if bn == "metal" and b17_lv > 4:
            moves.append(((b17, -1), (b2, 1)))
    if bn == "kryptonite":
        if free_f >= 2:
            moves.append(((b3, 1), (b5, 1)))
        if free_f >= 1:
            moves.append(((b3, 1),))
        if u_s < 0.96:
            moves.extend([((b4, -2), (b3, 1), (b5, 1)), ((b4, -1), (b3, 1)), ((b4, -1), (b17, 1))])
        if u_m < 0.96:
            moves.extend([((b1, -1), (b2, -1), (b3, 2)), ((b2, -1), (b3, 1))])
    elif bn == "spice":
        if free_f >= 2:
            moves.append(((b4, 1), (b5, 1)))
        if free_f >= 1:
            moves.append(((b4, 1),))
        if u_k < 0.96:
            moves.extend(
                [
                    ((b3, -3), (b4, 2), (b5, 1)),
                    ((b3, -3), (b1, 1), (b2, 1), (b4, 1)),
                    ((b3, -2), (b4, 1), (b5, 1)),
                    ((b3, -2), (b2, 1), (b4, 1)),
                    ((b3, -1), (b4, 1)),
                    ((b3, -1), (b17, 1)),
                ]
            )
        if u_m < 0.96:
            moves.extend([((b1, -1), (b2, -1), (b4, 2)), ((b1, -1), (b2, -1), (b4, 1), (b5, 1))])
        if b17_lv > 4:
            moves.append(((b17, -1), (b4, 1)))
    elif bn == "shipyards" and is_yard:
        if free_f >= 1:
            moves.append(((b9, 1),))
        if u_k < 0.96:
            moves.extend([((b3, -1), (b17, 1)), ((b3, -1), (b9, 1))])
        if u_s < 0.96:
            moves.extend([((b4, -1), (b17, 1)), ((b4, -1), (b9, 1))])
    return list(dict.fromkeys(moves))


def eval_best_planet_move(
    tables: HorizonTables,
    pi: int,
    best_b: IntArray,
    best_r: IntArray,
    r_list: list[int],
    moves: list[MoveSpec],
    best_sc: float,
    horizon_years: int,
    objective: str,
    *,
    progress_cb: Callable[[str, float], None] | None = None,
    phase: str = "horizon_polish",
    prog: float = 0.50,
    pool: PlannerPool | None = None,
) -> tuple[IntArray | None, HorizonSimOutcome | None, float, int]:
    """Evaluate candidate single-planet building moves and return the best strict improvement."""
    valid_rows: list[list[int]] = []
    for mv in moves:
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
        row_s = tables.size_warehouses_for_planet(pi, row, r_list)
        if sum(row_s) > tables.fields_max[pi]:
            continue
        valid_rows.append(row_s)

    if not valid_rows:
        return None, None, best_sc + 1e-2, 0

    best_cb: IntArray | None = None
    best_o: HorizonSimOutcome | None = None
    best_mv_sc = best_sc + 1e-2
    evals = 0
    if pool is not None and len(valid_rows) >= 2:
        from backend.planner.config_optimizer._horizon_parallel import eval_horizon_planet_move

        if progress_cb is not None:
            progress_cb(phase, prog)
        tasks = [(best_b, best_r, pi, row_s, horizon_years) for row_s in valid_rows]
        outcomes = pool.map(eval_horizon_planet_move, tasks)
        if progress_cb is not None:
            progress_cb(phase, prog)
        best_row: list[int] | None = None
        for row_s, o in zip(valid_rows, outcomes, strict=True):
            evals += 1
            if o.completed_all:
                sc = horizon_objective_score(o, objective)
                if sc > best_mv_sc:
                    best_mv_sc, best_row, best_o = sc, row_s, o
        if best_row is not None:
            best_cb = best_b.copy()
            best_cb[pi] = best_row
        return best_cb, best_o, best_mv_sc, evals

    for row_s in valid_rows:
        if progress_cb is not None:
            progress_cb(phase, prog)
        cb = best_b.copy()
        cb[pi] = row_s
        o = simulate_horizon(tables, cb, best_r, horizon_years)
        evals += 1
        if o.completed_all:
            sc = horizon_objective_score(o, objective)
            if sc > best_mv_sc:
                best_mv_sc, best_cb, best_o = sc, cb, o
    return best_cb, best_o, best_mv_sc, evals


def prune_negative_roi_levels(
    tables: HorizonTables,
    best_b: IntArray,
    best_r: IntArray,
    best_out: HorizonSimOutcome,
    horizon_years: int,
    objective: str,
    *,
    progress_cb: Callable[[str, float], None] | None = None,
    prog: float = 0.85,
    pool: PlannerPool | None = None,
) -> tuple[IntArray, HorizonSimOutcome, int, bool]:
    """Prune single overbuilt levels whose capex exceeds their remaining horizon payback."""
    evals = 0
    best_sc = horizon_objective_score(best_out, objective)
    r_list = best_r.tolist()
    changed_any = False
    prune_bis = (tables.bi_b5, tables.bi_b4, tables.bi_b3, tables.bi_b1, tables.bi_b2, tables.bi_b17)
    for _ in range(2):
        changed = False
        for pi in range(tables.n_planets):
            if progress_cb is not None:
                progress_cb("horizon_prune", prog)
            if tables.pinned_planet[pi]:
                continue
            moves: list[MoveSpec] = [
                ((bi, -1),)
                for bi in prune_bis
                if (lv := int(best_b[pi, bi])) > tables.min_b[pi][bi]
                and (bi == tables.bi_b5 or tables.bcost_sp[bi][lv] >= 5e9)
            ]
            if not moves:
                continue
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
                phase="horizon_prune",
                prog=prog,
                pool=pool,
            )
            evals += mev
            if mv_b is not None and mv_o is not None:
                best_b, best_out, best_sc = mv_b, mv_o, mv_sc
                changed = changed_any = True
        if not changed:
            break
    return best_b, best_out, evals, changed_any


def polish_hub_lab(
    tables: HorizonTables,
    best_b: IntArray,
    best_r: IntArray,
    best_out: HorizonSimOutcome,
    horizon_years: int,
    objective: str,
    *,
    progress_cb: Callable[[str, float], None] | None = None,
    prog: float = 0.85,
    pool: PlannerPool | None = None,
) -> tuple[IntArray, HorizonSimOutcome, int]:
    """Tune hub Research lab (`b8`) up to its allowed ceiling using free fields or excess non-bottleneck fields."""
    lpi = tables.pays_research_idx
    if lpi < 0 or tables.pinned_planet[lpi]:
        return best_b, best_out, 0
    b8, b3, b4 = tables.bi_b8, tables.bi_b3, tables.bi_b4
    if tables.max_b[lpi][b8] <= int(best_b[lpi, b8]):
        return best_b, best_out, 0
    evals = 0
    best_sc = horizon_objective_score(best_out, objective)
    r_list = best_r.tolist()
    while int(best_b[lpi, b8]) < tables.max_b[lpi][b8]:
        improved = False
        _u_m, u_k, u_s, _u_yd = steady_utilization(tables, best_b, best_r)
        cands: list[MoveSpec] = [((b8, 1),)]
        if u_k < 0.98:
            cands.append(((b3, -1), (b8, 1)))
        if u_s < 0.98:
            cands.append(((b4, -1), (b8, 1)))
        mv_b, mv_o, mv_sc, mev = eval_best_planet_move(
            tables,
            lpi,
            best_b,
            best_r,
            r_list,
            cands,
            best_sc,
            horizon_years,
            objective,
            progress_cb=progress_cb,
            phase="horizon_hub_lab",
            prog=prog,
            pool=pool,
        )
        evals += mev
        if mv_b is not None and mv_o is not None:
            best_b, best_out, best_sc, improved = mv_b, mv_o, mv_sc, True
        if not improved:
            break
    return best_b, best_out, evals


__all__ = [
    "MoveSpec",
    "apply_shipyard_k",
    "build_planet_polish_moves",
    "eval_best_planet_move",
    "horizon_objective_score",
    "polish_hub_lab",
    "prune_negative_roi_levels",
    "shipyard_planet_order",
    "steady_utilization",
]
