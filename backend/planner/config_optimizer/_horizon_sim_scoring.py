"""Candidate scoring and empire-rate helpers for `horizon_sim`."""

from __future__ import annotations

from collections.abc import Sequence
import math

from backend.planner.config_optimizer._horizon_tables import (
    MAX_B8_LAB,
    SEC_PER_WEEK,
    Cost4,
    HorizonTables,
)

SimCandidate = tuple[int, int, int, float, Cost4, bool]  # (pi, ki, next_lvl, dur_s, cost4, is_demolish)


def compute_sim_rates(
    t: HorizonTables,
    *,
    sum_pig: float,
    sum_kry: float,
    sum_spi: float,
    sum_gmet: float,
    sum_ship: float,
    sum_b2: float = 0.0,
) -> tuple[float, float, float, float, float, float, int]:
    """Return ``(gp_s, kr_s, sp_s, gm_s, yd_s, ships_per_wk, bn_idx)``."""
    ep_s, em_s, ek_s, es_s = t.ext_loot4_s
    gp = sum_pig / 3600.0 + ep_s
    kr = sum_kry / 3600.0 + ek_s
    sp = ((sum_spi / 3600.0) if sum_spi > 0.0 else 0.0) + es_s
    spare_m_s = (sum_b2 - sum_gmet) / 3600.0 if sum_b2 > sum_gmet else 0.0
    ext_smelt_m_s = min(0.5 * ep_s, spare_m_s) if (ep_s > 0.0 and spare_m_s > 0.0) else 0.0
    gm = sum_gmet / 3600.0 + ext_smelt_m_s
    tot_m = gm + em_s
    yd = sum_ship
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
    bl = math.inf
    bn = 4
    net_pig = gp - 2.0 * gm if gp > 2.0 * gm else 0.0
    if isc[0] > 0.0 and net_pig * isc[0] < bl:
        bl, bn = net_pig * isc[0], 0
    if isc[1] > 0.0 and tot_m * isc[1] < bl:
        bl, bn = tot_m * isc[1], 1
    if isc[2] > 0.0 and kr * isc[2] < bl:
        bl, bn = kr * isc[2], 2
    if isc[3] > 0.0 and sp * isc[3] < bl:
        bl, bn = sp * isc[3], 3
    if yd < bl:
        bl, bn = yd, 4
    return gp, kr, sp, gm, yd, (bl * SEC_PER_WEEK if math.isfinite(bl) else 0.0), bn


def _prereqs_met(
    prs: tuple[tuple[int, int], ...],
    rprs: tuple[tuple[int, int], ...],
    cb_p: Sequence[int],
    cur_r: Sequence[int],
) -> bool:
    for rbi, rbl in prs:
        if cb_p[rbi] < rbl:
            return False
    for rri, rrl in rprs:
        if cur_r[rri] < rrl:
            return False
    return True


def pick_planet_demolition(
    t: HorizonTables,
    pi: int,
    cb_p: Sequence[int],
    tb_p: Sequence[int],
    inv_div: float,
    rem_h: float,
) -> tuple[float, SimCandidate | None]:
    """Return a demolition candidate for an overfull planet if ``allow_demolition`` is enabled."""
    if not t.allow_demolition:
        return -1.0, None
    has_qa = t.bi_b21 >= 0 and (cb_p[t.bi_b21] > 0 or tb_p[t.bi_b21] > 0)
    for dbi in range(t.num_b):
        if dbi == t.bi_b21:
            continue
        if has_qa and dbi == t.bi_b17 and cb_p[dbi] <= 3:
            continue
        if cb_p[dbi] > tb_p[dbi]:
            dur_d = t.btime[dbi][cb_p[dbi]] * inv_div
            if dur_d <= rem_h + 1e-6:
                return 1e12, (pi, dbi, cb_p[dbi] - 1, dur_d, (0.0, 0.0, 0.0, 0.0), True)
    return -1.0, None


def pick_planet_best_building(
    t: HorizonTables,
    pi: int,
    cb_p: Sequence[int],
    tb_p: Sequence[int],
    active_b_pi: Sequence[int],
    cur_r: Sequence[int],
    inv_div: float,
    rem_h: float,
    inv_sp_s: float,
    bn: int,
    r1_m: float,
    p_pdef: bool,
    p_pig_pi: float,
    p_b2_pi: float,
    rem_work_pi: float,
    can_ship_b: bool,
) -> tuple[float, SimCandidate | None]:
    """Scan active buildings on planet ``pi`` and return ``(best_sc, best)`` without inner allocations."""
    best_sc = -1.0
    best: SimCandidate | None = None
    im0, im1, im2, im3 = t.inv_merchant4
    bf_p = t.bflow[pi]
    b_prereqs, b_r_prereqs = t.b_prereqs, t.b_r_prereqs
    btime, bcost_sp, bcost4, wh_set = t.btime, t.bcost_sp, t.bcost4, t.wh_set
    bi_b1, bi_b2, bi_b3, bi_b4 = t.bi_b1, t.bi_b2, t.bi_b3, t.bi_b4
    bi_b5, bi_b7, bi_b9, bi_b17, bi_b18 = t.bi_b5, t.bi_b7, t.bi_b9, t.bi_b17, t.bi_b18
    req_b9 = t.req_b9
    rem_lim = rem_h + 1e-6
    sqrt = math.sqrt
    sm_def = p_b2_pi > 0.5 * p_pig_pi + 1e-6

    for bi in active_b_pi:
        c_l = cb_p[bi]
        t_l = tb_p[bi]
        if c_l >= t_l:
            continue
        prs, rprs = b_prereqs[bi], b_r_prereqs[bi]
        if (prs or rprs) and not _prereqs_met(prs, rprs, cb_p, cur_r):
            continue
        n_l = c_l + 1
        dur_s = btime[bi][n_l] * inv_div
        if dur_s > rem_lim:
            continue
        csp = bcost_sp[bi][n_l]
        if bi == bi_b1:
            g_hr = (bf_p[bi][n_l][0] - bf_p[bi][c_l][0]) * r1_m * im0
            roi = 1800.0 / (sqrt((csp / g_hr) / 24.0) if g_hr > 1e-3 and csp > 24.0 * g_hr else 1.0)
            w = (2400.0 + 2.0 * roi) if (sm_def or bn in (0, 1)) else (200.0 + 0.5 * roi)
        elif bi == bi_b2:
            g_hr = (bf_p[bi][n_l][1] - bf_p[bi][c_l][1]) * im1
            roi = 1800.0 / (sqrt((csp / g_hr) / 24.0) if g_hr > 1e-3 and csp > 24.0 * g_hr else 1.0)
            w = (2400.0 + 2.0 * roi) if bn == 1 else (200.0 + 0.5 * roi)
        elif bi == bi_b3:
            g_hr = (bf_p[bi][n_l][2] - bf_p[bi][c_l][2]) * r1_m * im2
            roi = 1800.0 / (sqrt((csp / g_hr) / 24.0) if g_hr > 1e-3 and csp > 24.0 * g_hr else 1.0)
            w = (2400.0 + 2.0 * roi) if bn == 2 else (200.0 + 0.5 * roi)
        elif bi == bi_b4:
            g_hr = (bf_p[bi][n_l][3] - bf_p[bi][c_l][3]) * r1_m * im3
            roi = 1800.0 / (sqrt((csp / g_hr) / 24.0) if g_hr > 1e-3 and csp > 24.0 * g_hr else 1.0)
            w = (2400.0 + 2.0 * roi) if bn == 3 else (200.0 + 0.5 * roi)
        elif bi == bi_b5:
            w = 80_000.0 if p_pdef else 140.0
        elif bi == bi_b17:
            saved_s = 0.5 * rem_work_pi * inv_div
            if bn == 4 and can_ship_b:
                w = 4000.0
            elif saved_s > (dur_s * 2.0 if dur_s * 2.0 > 21_600.0 else 21_600.0):
                ratio = saved_s / (csp * inv_sp_s if csp * inv_sp_s > 86_400.0 else 86_400.0)
                w = 6000.0 * (10.0 if ratio > 10.0 else ratio)
            else:
                w = 200.0
        elif bi == bi_b7 and c_l < (12 if t_l > 12 else t_l):
            w = 2500.0
        elif bi == bi_b18:
            w = 5000.0
        elif bi == t.bi_b8 and pi == t.pays_research_idx:
            w = 4500.0
        elif bi == bi_b9:
            w = 3500.0 if (bn == 4 or c_l < req_b9) else 150.0
        else:
            w = 25.0 if bi in wh_set else 40.0
        denom = dur_s + csp * inv_sp_s
        sc_v = w / (denom if denom > 60.0 else 60.0)
        if sc_v > best_sc:
            best_sc = sc_v
            best = (pi, bi, n_l, dur_s, bcost4[bi][n_l], False)
    return best_sc, best


def pick_sim_research_candidate(
    t: HorizonTables,
    *,
    cur_b: Sequence[Sequence[int]],
    cur_r: Sequence[int],
    tgt_r: Sequence[int],
    active_r: Sequence[int],
    rem_h: float,
    inv_sp_s: float,
    best_sc: float,
    best: SimCandidate | None,
) -> SimCandidate | None:
    """Evaluate active research candidates against ``best_sc`` and return updated best."""
    bi_b8 = t.bi_b8
    best_b8 = 0
    for pj in range(t.n_planets):
        lv = cur_b[pj][bi_b8]
        if lv > best_b8:
            best_b8 = lv
    if best_b8 <= 0:
        return best
    b8_cl = best_b8 if best_b8 < MAX_B8_LAB else MAX_B8_LAB
    for ri in active_r:
        c_l = cur_r[ri]
        if c_l >= tgt_r[ri] or best_b8 < t.r_b8_req[ri]:
            continue
        rprs = t.r_r_prereqs[ri]
        if rprs:
            blocked = False
            for pri, prl in rprs:
                if cur_r[pri] < prl:
                    blocked = True
                    break
            if blocked:
                continue
        n_l = c_l + 1
        dur_s = t.rtime_b8[ri][n_l][b8_cl]
        if dur_s > rem_h + 1e-6:
            continue
        csp = t.rcost_sp[ri][n_l]
        eff_dt = dur_s + csp * inv_sp_s
        if eff_dt < 60.0:
            eff_dt = 60.0
        aff_d = (csp * inv_sp_s) / 86_400.0
        damp = 1.0 / (1.0 + (aff_d - 7.0 if aff_d > 7.0 else 0.0))
        is_ship_req = False
        for sri, srl in t.ship_r_reqs:
            if sri == ri and c_l < srl:
                is_ship_req = True
                break
        w = (25_000.0 if is_ship_req else (800.0 if ri in (t.ri_r1, t.ri_r2) else 100.0)) * damp
        sc_v = w / eff_dt
        if sc_v > best_sc:
            best_sc = sc_v
            best = (-1, ri, n_l, dur_s, t.rcost4[ri][n_l], False)
    return best


def compute_afford_wait_s(
    cost4: Cost4,
    *,
    s0: float,
    s1: float,
    s2: float,
    s3: float,
    gp: float,
    gm: float,
    kr: float,
    sp: float,
    dm: float = 0.0,
) -> float:
    """Return seconds to wait until stocks + per-planet smelting + direct external Metal can pay ``cost4``."""
    c0, c1, c2, c3 = cost4
    n1 = c1 - s1 if c1 > s1 else 0.0
    n2 = c2 - s2 if c2 > s2 else 0.0
    n3 = c3 - s3 if c3 > s3 else 0.0
    tw = 0.0
    if n2 > 0.0:
        w2 = n2 / kr if kr > 1e-9 else math.inf
        if w2 > tw:
            tw = w2
    if n3 > 0.0 and tw < math.inf:
        w3 = n3 / sp if sp > 1e-9 else math.inf
        if w3 > tw:
            tw = w3
    tot_m = gm + dm if dm > 0.0 else gm
    if n1 > 0.0 and tw < math.inf:
        w1 = n1 / tot_m if tot_m > 1e-9 else math.inf
        if w1 > tw:
            tw = w1
    if dm > 0.0:
        tp0 = c0 - s0
        if tp0 > 1e-6 and tw < math.inf:
            w0a = tp0 / gp if gp > 1e-9 else math.inf
            if w0a > tw:
                tw = w0a
        tp = c0 + 2.0 * n1 - s0
        if tp > 1e-6 and tw < math.inf:
            denom = gp + 2.0 * dm
            w0 = tp / denom if denom > 1e-9 else math.inf
            if w0 > tw:
                tw = w0
    else:
        tp = c0 + 2.0 * n1 - s0
        if tp > 1e-6 and tw < math.inf:
            w0 = tp / gp if gp > 1e-9 else math.inf
            if w0 > tw:
                tw = w0
    if not math.isfinite(tw):
        return tw
    return tw * (1.0 + 1e-11) + 1e-4 if tw > 0.0 else 1e-4


def advance_economy_step(
    t: HorizonTables,
    dt: float,
    cand: SimCandidate | None,
    *,
    s0: float,
    s1: float,
    s2: float,
    s3: float,
    gp: float,
    kr: float,
    sp: float,
    gm: float,
    yd: float,
    wk: float,
) -> tuple[float, float, float, float, float, float]:
    """Advance stocks, per-planet smelting cap, direct external Metal, and net ships built over ``dt`` seconds."""
    dm = t.ext_loot4_s[1]
    gross_add = (wk / SEC_PER_WEEK) * dt
    s0 += gp * dt
    if dm > 0.0:
        s1 += dm * dt
    s2 += kr * dt
    s3 += sp * dt
    rp = cand[4][0] if cand is not None else 0.0
    sm = min(gm * dt, 0.5 * max(0.0, s0 - rp))
    if sm > 0.0:
        s0 -= 2.0 * sm
        s1 += sm
    net_add = 0.0
    if yd > 0.0:
        sc0, sc1, sc2, sc3 = t.ship_cost4
        isc = t.inv_ship_cost4
        if cand is not None:
            c0, c1, c2, c3 = cand[4]
            a0, a1, a2, a3 = max(0.0, s0 - c0), max(0.0, s1 - c1), max(0.0, s2 - c2), max(0.0, s3 - c3)
        else:
            a0, a1, a2, a3 = s0, s1, s2, s3
        cb_s = yd * dt
        if isc[0] > 0.0:
            cb_s = min(cb_s, a0 * isc[0])
        if isc[1] > 0.0:
            cb_s = min(cb_s, a1 * isc[1])
        if isc[2] > 0.0:
            cb_s = min(cb_s, a2 * isc[2])
        if isc[3] > 0.0:
            cb_s = min(cb_s, a3 * isc[3])
        if cb_s > 0.0:
            s0 = max(0.0, s0 - cb_s * sc0)
            s1 = max(0.0, s1 - cb_s * sc1)
            s2 = max(0.0, s2 - cb_s * sc2)
            s3 = max(0.0, s3 - cb_s * sc3)
            net_add = cb_s
    return s0, s1, s2, s3, gross_add, net_add


def try_pay_cost4(cost4: Cost4, s0: float, s1: float, s2: float, s3: float) -> tuple[bool, float, float, float, float]:
    """Pay ``cost4`` from stocks (smelting Pig iron at 2:1 if needed); return ``(paid, s0, s1, s2, s3)``."""
    c0, c1, c2, c3 = cost4
    tol = max(1e-6, 1e-9 * max(c0, c1, c2, c3))
    n0 = c0 - s0 if c0 > s0 else 0.0
    n1 = c1 - s1 if c1 > s1 else 0.0
    n2 = c2 - s2 if c2 > s2 else 0.0
    n3 = c3 - s3 if c3 > s3 else 0.0
    if n1 > tol and s0 - c0 >= 2.0 * n1 - max(1e-3, 2.0 * tol):
        s0 = max(0.0, s0 - 2.0 * n1)
        s1 += n1
        n1 = 0.0
    if n0 > tol or n1 > tol or n2 > tol or n3 > tol:
        return False, s0, s1, s2, s3
    return True, max(0.0, s0 - c0), max(0.0, s1 - c1), max(0.0, s2 - c2), max(0.0, s3 - c3)


__all__ = [
    "SimCandidate",
    "advance_economy_step",
    "compute_afford_wait_s",
    "compute_sim_rates",
    "pick_planet_best_building",
    "pick_planet_demolition",
    "pick_sim_research_candidate",
    "try_pay_cost4",
]
