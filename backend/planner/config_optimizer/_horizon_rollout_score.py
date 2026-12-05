"""Candidate scoring helpers for `_horizon_rollout`."""

from __future__ import annotations

from collections.abc import Sequence

from backend.planner.config_optimizer._horizon_tables import (
    MAX_B7_DIV,
    MAX_B8_LAB,
    MAX_B9_DIV,
    MAX_B17_DIV,
    MAX_HORIZON_BLVL,
    Cost4,
    HorizonTables,
)

RolloutCand = tuple[int, int, int, float, Cost4]


def rollout_econ_weights(
    t: HorizonTables,
    *,
    sum_pig: float,
    sum_gmet: float,
    sum_kry: float,
    sum_spi: float,
    sum_b2: float = 0.0,
) -> tuple[float, float, float, float, float, float, float, float, float, float]:
    """Return ``(gp, gm, kr, sp, lmin, wp, wm, wk, ws, inv_sp_s)`` dynamic marginal weights."""
    ep_s, em_s, ek_s, es_s = t.ext_loot4_s
    gp = sum_pig / 3600.0 + ep_s
    kr = sum_kry / 3600.0 + ek_s
    sp = ((sum_spi / 3600.0) if sum_spi > 0.0 else 0.0) + es_s
    spare_m_s = (sum_b2 - sum_gmet) / 3600.0 if sum_b2 > sum_gmet else 0.0
    ext_smelt_m_s = min(0.5 * ep_s, spare_m_s) if (ep_s > 0.0 and spare_m_s > 0.0) else 0.0
    gm = sum_gmet / 3600.0 + ext_smelt_m_s
    tot_m = gm + em_s
    if gp <= 0.0 or tot_m <= 0.0 or kr <= 0.0 or sp <= 0.0:
        base = float(t.n_planets) * t.speedup / 3600.0
        if gp <= 0.0:
            gp = 60.0 * base
        if tot_m <= 0.0:
            gm = 30.0 * base
            tot_m = gm + em_s
        if kr <= 0.0:
            kr = 15.0 * base
        if sp <= 0.0:
            sp = 5.0 * base
    isc = t.inv_ship_cost4
    im_s = isc[1] if isc[1] > 0.0 else 1.0 / 3_000_000.0
    ik_s = isc[2] if isc[2] > 0.0 else 1.0 / 2_000_000.0
    is_s = isc[3] if isc[3] > 0.0 else 1.0 / 500_000.0
    lm, lk, ls = max(tot_m * im_s, 1e-9), max(kr * ik_s, 1e-9), max(sp * is_s, 1e-9)
    lmin = min(lm, lk, ls)
    im, ik, isp = (lmin / lm) ** 2.5, (lmin / lk) ** 2.5, (lmin / ls) ** 2.5
    norm = 3.0 / (im + ik + isp + 1e-12)
    wm, wk, ws = im * norm * im_s, ik * norm * ik_s, isp * norm * is_s
    wp = 0.45 * wm
    im0, im1, im2, im3 = t.inv_merchant4
    sp_s = max(1e-3, tot_m * im1 + kr * im2 + sp * im3 + max(0.0, gp - 2.0 * gm) * im0)
    return gp, gm, kr, sp, lmin, wp, wm, wk, ws, 1.0 / sp_s


def pick_mandatory_rollout(
    t: HorizonTables,
    *,
    cur_b: Sequence[Sequence[int]],
    min_bl: Sequence[Sequence[int]],
    max_bl: Sequence[Sequence[int]],
    cur_r: Sequence[int],
    fields_used: Sequence[int],
    busy: Sequence[bool],
    res_busy: bool,
    p_pdef: Sequence[bool],
    rem_s: float,
    inv_sp_s: float,
) -> RolloutCand | None:
    """Return the first unblocked mandatory floor, power-deficit b5, or required research step."""
    aff_cap = min(14.0 * 86_400.0, 0.25 * rem_s)
    for pi in range(t.n_planets):
        if busy[pi] or fields_used[pi] >= t.fields_max[pi]:
            continue
        cb_p, mb_p = cur_b[pi], min_bl[pi]
        b7, b17 = cb_p[t.bi_b7], cb_p[t.bi_b17]
        inv_div = 1.0 / t.b_div[b7 if b7 < MAX_B7_DIV else MAX_B7_DIV][b17 if b17 < MAX_B17_DIV else MAX_B17_DIV]
        for bi in (t.bi_b7, t.bi_b8, t.bi_b17, t.bi_b18, t.bi_b9, t.bi_b10):
            c_l = cb_p[bi]
            if c_l < mb_p[bi]:
                if any(cb_p[rbi] < rbl for rbi, rbl in t.b_prereqs[bi]):
                    continue
                if any(cur_r[rri] < rrl for rri, rrl in t.b_r_prereqs[bi]):
                    continue
                n_l = c_l + 1
                if t.bcost_sp[bi][n_l] * inv_sp_s > aff_cap and rem_s > 60.0 * 86_400.0:
                    continue
                dur_s = t.btime[bi][n_l] * inv_div
                if dur_s <= rem_s:
                    return (pi, bi, n_l, dur_s, t.bcost4[bi][n_l])
        req_res_f = sum(mb_p[bi] - cb_p[bi] for bi in range(t.num_b) if mb_p[bi] > cb_p[bi])
        free_f = t.fields_max[pi] - fields_used[pi]
        if p_pdef[pi] and cb_p[t.bi_b5] < max_bl[pi][t.bi_b5] and free_f > req_res_f:
            n_l = cb_p[t.bi_b5] + 1
            dur_s = t.btime[t.bi_b5][n_l] * inv_div
            if dur_s <= rem_s * 0.9:
                return (pi, t.bi_b5, n_l, dur_s, t.bcost4[t.bi_b5][n_l])
    if not res_busy:
        best_b8 = max(cur_b[pj][t.bi_b8] for pj in range(t.n_planets))
        if best_b8 > 0:
            b8c = best_b8 if best_b8 < MAX_B8_LAB else MAX_B8_LAB
            for ri in range(t.num_r):
                c_l = cur_r[ri]
                if c_l < t.min_r[ri] and best_b8 >= t.r_b8_req[ri]:
                    if any(cur_r[pri] < prl for pri, prl in t.r_r_prereqs[ri]):
                        continue
                    n_l = c_l + 1
                    if t.rcost_sp[ri][n_l] * inv_sp_s > aff_cap and rem_s > 60.0 * 86_400.0:
                        continue
                    dur_s = t.rtime_b8[ri][n_l][b8c]
                    if dur_s <= rem_s:
                        return (-1, ri, n_l, dur_s, t.rcost4[ri][n_l])
    return None


def score_b17_b9_rollout(
    t: HorizonTables,
    *,
    pi: int,
    cb_p: Sequence[int],
    xb_p: Sequence[int],
    alw: Sequence[int],
    rem_s: float,
    lmin: float,
    yd: float,
    wp: float,
    wm: float,
    wk: float,
    ws: float,
    inv_sp_s: float,
    inv_div: float,
    payback_frac: float,
    b17_boost: float,
    best_sc: float,
    best: RolloutCand | None,
) -> tuple[float, RolloutCand | None]:
    """Score `b17` (on EVERY planet type) and `b9` (when shipyard capacity is tight)."""
    b7, b17 = cb_p[t.bi_b7], cb_p[t.bi_b17]
    if b7 >= 12 and b17 < min(15, xb_p[t.bi_b17]):
        n_l = b17 + 1
        c0, c1, c2, c3 = t.bcost4[t.bi_b17][n_l]
        c_val = c0 * wp + c1 * wm + c2 * wk + c3 * ws
        dur_s = t.btime[t.bi_b17][n_l] * inv_div
        next_md = next_mg = 0.0
        for mbi in (*alw, t.bi_b5):
            ml = cb_p[mbi] + 1
            if ml <= xb_p[mbi] and ml <= MAX_HORIZON_BLVL:
                md = t.btime[mbi][ml] * inv_div
                mc4 = t.bcost4[mbi][ml]
                mcv = mc4[0] * wp + mc4[1] * wm + mc4[2] * wk + mc4[3] * ws
                if mcv < 15.0 * c_val + 1e-6:
                    next_md = max(next_md, md)
                    next_mg = max(next_mg, mcv / max(1.0, payback_frac * rem_s))
        y_val = 0.0
        if yd < lmin * 1.15 and all(cb_p[rbi] >= rbl for rbi, rbl in t.ship_b_reqs):
            b9c = cb_p[t.bi_b9] if cb_p[t.bi_b9] < MAX_B9_DIV else MAX_B9_DIV
            d_yd = t.s_div_per_s[b9c][n_l] - t.s_div_per_s[b9c][b17]
            y_val = min(d_yd, max(0.0, lmin * 1.15 - yd)) * rem_s
        net_v = b17_boost * (1.25 * next_md) * max(next_mg, lmin * 0.05) + y_val - c_val
        if net_v > 0.0 and dur_s <= rem_s * 0.5:
            sc_v = net_v / max(60.0, dur_s + t.bcost_sp[t.bi_b17][n_l] * inv_sp_s)
            if sc_v > best_sc:
                best_sc, best = sc_v, (pi, t.bi_b17, n_l, dur_s, t.bcost4[t.bi_b17][n_l])

    req_b9 = t.req_b9
    if yd < lmin * 1.05 and b7 >= 2 and cb_p[t.bi_b9] < min(25, xb_p[t.bi_b9]):
        n_l = cb_p[t.bi_b9] + 1
        c0, c1, c2, c3 = t.bcost4[t.bi_b9][n_l]
        c_val = c0 * wp + c1 * wm + c2 * wk + c3 * ws
        dur_s = t.btime[t.bi_b9][n_l] * inv_div
        b17c = b17 if b17 < MAX_B17_DIV else MAX_B17_DIV
        if n_l <= req_b9:
            yv = lmin * rem_s * 0.25 - c_val
        else:
            d_yd = t.s_div_per_s[n_l][b17c] - t.s_div_per_s[n_l - 1][b17c]
            yv = min(d_yd, max(0.0, lmin * 1.1 - yd)) * rem_s - c_val
        if yv > 0.0 and dur_s <= rem_s * 0.5:
            sc_v = yv / max(60.0, dur_s + t.bcost_sp[t.bi_b9][n_l] * inv_sp_s)
            if sc_v > best_sc:
                best_sc, best = sc_v, (pi, t.bi_b9, n_l, dur_s, t.bcost4[t.bi_b9][n_l])
    return best_sc, best


def score_planet_mines_rollout(
    t: HorizonTables,
    *,
    pi: int,
    cb_p: Sequence[int],
    xb_p: Sequence[int],
    alw: Sequence[int],
    bt: Sequence[float],
    p_pig_pi: float,
    p_b2_pi: float,
    r1_m: float,
    r2_m: float,
    rem_s: float,
    wp: float,
    wm: float,
    wk: float,
    ws: float,
    inv_sp_s: float,
    inv_div: float,
    payback_frac: float,
    best_sc: float,
    best: RolloutCand | None,
) -> tuple[float, RolloutCand | None]:
    """Score mine upgrades (`b1..b4`) on planet ``pi`` with marginal fusion-plant energy cost."""
    bf_p = t.bflow[pi]
    sm_hungry = p_b2_pi > 0.5 * p_pig_pi + 1e-6
    for bi in alw:
        c_l = cb_p[bi]
        if c_l >= xb_p[bi] or c_l >= MAX_HORIZON_BLVL:
            continue
        n_l = c_l + 1
        dur_s = t.btime[bi][n_l] * inv_div
        if dur_s > rem_s * 0.65:
            continue
        c0, c1, c2, c3 = t.bcost4[bi][n_l]
        fl_n, fl_o = bf_p[bi][n_l], bf_p[bi][c_l]
        virt_e = t.solar_virt_cap[pi] if (t.solar_virt_cap[pi] > 0.0 and cb_p[t.bi_b5] >= t.solar_b5_floor[pi]) else 0.0
        e_need = (bt[7] + fl_n[7] - fl_o[7]) - ((bt[6] + t.solar_e_base[pi]) * r2_m + virt_e)
        if e_need > 1e-6 and cb_p[t.bi_b5] < MAX_HORIZON_BLVL:
            b5n = cb_p[t.bi_b5] + 1
            b5de = (bf_p[t.bi_b5][b5n][6] - bf_p[t.bi_b5][b5n - 1][6]) * r2_m
            fb5 = min(1.0, e_need / b5de) if b5de > 1.0 else 1.0
            bc5 = t.bcost4[t.bi_b5][b5n]
            c0, c1, c2, c3 = c0 + fb5 * bc5[0], c1 + fb5 * bc5[1], c2 + fb5 * bc5[2], c3 + fb5 * bc5[3]
        if bi == t.bi_b1:
            dp_hr = (fl_n[0] - fl_o[0]) * r1_m
            paired = (0.25 * dp_hr) if (t.bi_b2 in alw and p_pig_pi <= 2.08 * p_b2_pi + 1e-6) else 0.0
            direct = min(p_b2_pi - 0.5 * p_pig_pi, 0.5 * dp_hr) if sm_hungry else 0.0
            eff_hr = direct if direct > paired else paired
            if eff_hr <= 1e-6:
                continue
            g_s = (eff_hr / 3600.0) * wm
        elif bi == t.bi_b2:
            db2_hr = fl_n[1] - fl_o[1]
            av = 0.5 * p_pig_pi - p_b2_pi
            direct = min(db2_hr, av) if av > 1e-6 else 0.0
            paired = (0.45 * db2_hr) if (t.bi_b1 in alw and p_b2_pi <= 0.72 * p_pig_pi + 1e-6) else 0.0
            eff_hr = direct if direct > paired else paired
            if eff_hr <= 1e-6:
                continue
            g_s = (eff_hr / 3600.0) * wm
        elif bi == t.bi_b3:
            g_s = ((fl_n[2] - fl_o[2]) * r1_m / 3600.0) * wk
        else:
            g_s = ((fl_n[3] - fl_o[3]) * r1_m / 3600.0) * ws
        c_val = c0 * wp + c1 * wm + c2 * wk + c3 * ws
        if c_val <= 1e-9 or g_s <= 1e-12 or (dur_s + c_val / g_s) > payback_frac * rem_s:
            continue
        sc_v = (g_s * (rem_s - dur_s) - c_val) / max(60.0, dur_s + t.bcost_sp[bi][n_l] * inv_sp_s)
        if sc_v > best_sc:
            best_sc, best = sc_v, (pi, bi, n_l, dur_s, t.bcost4[bi][n_l])
    return best_sc, best


def score_research_rollout(
    t: HorizonTables,
    *,
    cur_b: Sequence[Sequence[int]],
    cur_r: Sequence[int],
    r1_m: float,
    gm: float,
    kr: float,
    sp: float,
    rem_s: float,
    wp: float,
    wm: float,
    wk: float,
    ws: float,
    inv_sp_s: float,
    payback_frac: float,
    best_sc: float,
    best: RolloutCand | None,
) -> tuple[float, RolloutCand | None]:
    """Score `r1`/`r2` upgrades in constructive rollout while enforcing lab-planet field cap."""
    best_b8 = max(cur_b[pj][t.bi_b8] for pj in range(t.n_planets))
    b8c = best_b8 if best_b8 < MAX_B8_LAB else MAX_B8_LAB
    for ri in (t.ri_r1, t.ri_r2):
        c_l = cur_r[ri]
        if c_l >= t.max_r[ri] or best_b8 < t.r_b8_req[ri]:
            continue
        n_l = c_l + 1
        if t.pays_research_idx >= 0:
            trial_r = list(cur_r)
            trial_r[ri] = n_l
            lab_row = t.size_warehouses_for_planet(t.pays_research_idx, cur_b[t.pays_research_idx], trial_r)
            if sum(lab_row) > t.fields_max[t.pays_research_idx]:
                continue
        dur_s = t.rtime_b8[ri][n_l][b8c]
        if dur_s > rem_s * 0.5:
            continue
        c0, c1, c2, c3 = t.rcost4[ri][n_l]
        c_val = c0 * wp + c1 * wm + c2 * wk + c3 * ws
        g_s = (0.02 / r1_m) * (kr * wk + sp * ws + 0.5 * gm * wm) if ri == t.ri_r1 else 0.005 * sp * ws
        if g_s > 1e-12 and (dur_s + c_val / g_s) <= payback_frac * rem_s:
            sc_v = (g_s * (rem_s - dur_s) - c_val) / max(60.0, dur_s + t.rcost_sp[ri][n_l] * inv_sp_s)
            if sc_v > best_sc:
                best_sc, best = sc_v, (-1, ri, n_l, dur_s, t.rcost4[ri][n_l])
    return best_sc, best


def score_planet_rollout(
    t: HorizonTables,
    *,
    pi: int,
    cb_p: Sequence[int],
    xb_p: Sequence[int],
    alw: Sequence[int],
    bt: Sequence[float],
    p_pig_pi: float,
    p_b2_pi: float,
    r1_m: float,
    r2_m: float,
    rem_s: float,
    lmin: float,
    yd: float,
    wp: float,
    wm: float,
    wk: float,
    ws: float,
    inv_sp_s: float,
    inv_div: float,
    payback_frac: float,
    b17_boost: float,
    best_sc: float,
    best: RolloutCand | None,
) -> tuple[float, RolloutCand | None]:
    """Score mines, `b17`, and `b9` on planet ``pi`` in one call."""
    best_sc, best = score_planet_mines_rollout(
        t,
        pi=pi,
        cb_p=cb_p,
        xb_p=xb_p,
        alw=alw,
        bt=bt,
        p_pig_pi=p_pig_pi,
        p_b2_pi=p_b2_pi,
        r1_m=r1_m,
        r2_m=r2_m,
        rem_s=rem_s,
        wp=wp,
        wm=wm,
        wk=wk,
        ws=ws,
        inv_sp_s=inv_sp_s,
        inv_div=inv_div,
        payback_frac=payback_frac,
        best_sc=best_sc,
        best=best,
    )
    return score_b17_b9_rollout(
        t,
        pi=pi,
        cb_p=cb_p,
        xb_p=xb_p,
        alw=alw,
        rem_s=rem_s,
        lmin=lmin,
        yd=yd,
        wp=wp,
        wm=wm,
        wk=wk,
        ws=ws,
        inv_sp_s=inv_sp_s,
        inv_div=inv_div,
        payback_frac=payback_frac,
        b17_boost=b17_boost,
        best_sc=best_sc,
        best=best,
    )


__all__ = [
    "RolloutCand",
    "pick_mandatory_rollout",
    "rollout_econ_weights",
    "score_b17_b9_rollout",
    "score_planet_mines_rollout",
    "score_planet_rollout",
    "score_research_rollout",
]
