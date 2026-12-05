"""Constructive payback-horizon rollout generating high-quality seeds for `horizon_search`."""

from __future__ import annotations

from collections.abc import Sequence
import heapq
import math

import numpy as np

from backend.planner.config_optimizer._horizon_rollout_score import (
    RolloutCand,
    pick_mandatory_rollout,
    rollout_econ_weights,
    score_planet_rollout,
    score_research_rollout,
)
from backend.planner.config_optimizer._horizon_sim_scoring import compute_afford_wait_s
from backend.planner.config_optimizer._horizon_tables import (
    MAX_B7_DIV,
    MAX_B9_DIV,
    MAX_B17_DIV,
    SEC_PER_YEAR,
    HorizonTables,
)
from backend.planner.config_optimizer.constants import IntArray


class _ConstructiveRollout:
    """Dynamic constructive horizon rollout choosing mines, b5, b9, b17 (everywhere), and r1/r2."""

    def __init__(
        self,
        tables: HorizonTables,
        horizon_years: int,
        *,
        payback_frac: float,
        b17_boost: float,
        role_mask: Sequence[str] | None,
        min_b: Sequence[Sequence[int]],
        max_b: Sequence[Sequence[int]],
    ) -> None:
        self.t = tables
        self.n = tables.n_planets
        self.t_end = float(horizon_years) * SEC_PER_YEAR
        self.payback_frac = float(payback_frac)
        self.b17_boost = float(b17_boost)
        self.cur_b: list[list[int]] = [list(tables.live_b[pi]) for pi in range(self.n)]
        self.cur_r: list[int] = list(tables.live_r)
        self.fields_used: list[int] = [sum(self.cur_b[pi]) for pi in range(self.n)]
        self.min_bl: list[list[int]] = [list(min_b[pi]) for pi in range(self.n)]
        self.max_bl: list[list[int]] = [list(max_b[pi]) for pi in range(self.n)]

        role_allowed = {
            "all": (tables.bi_b1, tables.bi_b2, tables.bi_b3, tables.bi_b4),
            "auto": (tables.bi_b1, tables.bi_b2, tables.bi_b3, tables.bi_b4),
            "metal": (tables.bi_b1, tables.bi_b2),
            "kryptonite": (tables.bi_b3,),
            "spice": (tables.bi_b4,),
            "shipyard": (),
            "spice_shipyard": (tables.bi_b4,),
        }
        self.p_allowed: list[tuple[int, ...]] = []
        for pi in range(self.n):
            spec = tables.locked_spec[pi]
            if spec != "auto" and spec in role_allowed:
                self.p_allowed.append(role_allowed[spec])
            elif role_mask is not None and pi < len(role_mask):
                self.p_allowed.append(role_allowed.get(role_mask[pi], role_allowed["all"]))
            else:
                self.p_allowed.append(role_allowed["all"])

        self.btot: list[list[float]] = [[0.0] * 8 for _ in range(self.n)]
        for pi in range(self.n):
            bt = self.btot[pi]
            for bi in tables.flow_bis:
                lv = self.cur_b[pi][bi]
                if lv > 0:
                    fl = tables.bflow[pi][bi][lv]
                    for k in range(8):
                        bt[k] += fl[k]

        self.r1_m = 1.0 + 0.02 * float(self.cur_r[tables.ri_r1])
        self.r2_m = 1.0 + 0.01 * float(self.cur_r[tables.ri_r2])
        self.res_u = all(self.cur_r[ri] >= rl for ri, rl in tables.ship_r_reqs)
        self.p_pig = [0.0] * self.n
        self.p_b2 = [0.0] * self.n
        self.p_kry = [0.0] * self.n
        self.p_spi = [0.0] * self.n
        self.p_gmet = [0.0] * self.n
        self.p_ship = [0.0] * self.n
        self.p_pdef = [False] * self.n
        self.sum_pig = self.sum_b2 = self.sum_kry = self.sum_spi = self.sum_gmet = self.sum_ship = 0.0
        for pi in range(self.n):
            self._refresh(pi)

        self.busy = [False] * self.n
        self.res_busy = False
        self.in_flight: list[tuple[float, int, int, int, int]] = []
        self.ev_seq = 0
        self.t_now = 0.0
        self.s0, self.s1, self.s2, self.s3 = tables.live_stock4

    def _refresh(self, pi: int) -> None:
        t = self.t
        bt = self.btot[pi]
        cb_p = self.cur_b[pi]
        virt_e = t.solar_virt_cap[pi] if (t.solar_virt_cap[pi] > 0.0 and cb_p[t.bi_b5] >= t.solar_b5_floor[pi]) else 0.0
        ep = (bt[6] + t.solar_e_base[pi]) * self.r2_m + virt_e
        eu = bt[7]
        pwr = (ep / eu) if (eu > 0.0 and ep < eu) else 1.0
        pg = bt[0] * self.r1_m * pwr
        b2c = bt[1] * pwr
        pw = bt[4] * pwr
        gm = b2c * ((pg / pw) if (pw > 0.0 and pg < pw) else 1.0)
        kr = bt[2] * self.r1_m * pwr
        sp = bt[3] * self.r1_m * pwr - bt[5]
        can_ship = self.res_u and all(cb_p[rbi] >= rbl for rbi, rbl in t.ship_b_reqs)
        b9c = cb_p[t.bi_b9] if cb_p[t.bi_b9] < MAX_B9_DIV else MAX_B9_DIV
        b17c = cb_p[t.bi_b17] if cb_p[t.bi_b17] < MAX_B17_DIV else MAX_B17_DIV
        yd = t.s_div_per_s[b9c][b17c] if can_ship else 0.0
        self.sum_pig += pg - self.p_pig[pi]
        self.sum_b2 += b2c - self.p_b2[pi]
        self.sum_kry += kr - self.p_kry[pi]
        self.sum_spi += sp - self.p_spi[pi]
        self.sum_gmet += gm - self.p_gmet[pi]
        self.sum_ship += yd - self.p_ship[pi]
        self.p_pig[pi], self.p_b2[pi], self.p_kry[pi], self.p_spi[pi], self.p_gmet[pi], self.p_ship[pi] = (
            pg,
            b2c,
            kr,
            sp,
            gm,
            yd,
        )
        self.p_pdef[pi] = eu > ep + 1e-6

    def _pick(self) -> RolloutCand | None:
        rem_s = self.t_end - self.t_now
        if rem_s <= 60.0:
            return None
        t = self.t
        _gp, gm, kr, sp, lmin, wp, wm, wk, ws, inv_sp_s = rollout_econ_weights(
            t,
            sum_pig=self.sum_pig,
            sum_gmet=self.sum_gmet,
            sum_kry=self.sum_kry,
            sum_spi=self.sum_spi,
            sum_b2=self.sum_b2,
        )
        mand = pick_mandatory_rollout(
            t,
            cur_b=self.cur_b,
            min_bl=self.min_bl,
            max_bl=self.max_bl,
            cur_r=self.cur_r,
            fields_used=self.fields_used,
            busy=self.busy,
            res_busy=self.res_busy,
            p_pdef=self.p_pdef,
            rem_s=rem_s,
            inv_sp_s=inv_sp_s,
        )
        if mand is not None:
            return mand
        best_sc = 0.0
        best: RolloutCand | None = None
        for pi in range(self.n):
            if self.busy[pi] or self.fields_used[pi] >= t.fields_max[pi]:
                continue
            cb_p, mb_p, xb_p = self.cur_b[pi], self.min_bl[pi], self.max_bl[pi]
            req_res_f = sum(mb_p[bi] - cb_p[bi] for bi in range(t.num_b) if mb_p[bi] > cb_p[bi])
            free_f = t.fields_max[pi] - self.fields_used[pi]
            if free_f <= req_res_f + (2 if free_f <= 16 else 4):
                continue
            b7, b17 = cb_p[t.bi_b7], cb_p[t.bi_b17]
            inv_div = 1.0 / t.b_div[b7 if b7 < MAX_B7_DIV else MAX_B7_DIV][b17 if b17 < MAX_B17_DIV else MAX_B17_DIV]
            best_sc, best = score_planet_rollout(
                t,
                pi=pi,
                cb_p=cb_p,
                xb_p=xb_p,
                alw=self.p_allowed[pi],
                bt=self.btot[pi],
                p_pig_pi=self.p_pig[pi],
                p_b2_pi=self.p_b2[pi],
                r1_m=self.r1_m,
                r2_m=self.r2_m,
                rem_s=rem_s,
                lmin=lmin,
                yd=self.sum_ship,
                wp=wp,
                wm=wm,
                wk=wk,
                ws=ws,
                inv_sp_s=inv_sp_s,
                inv_div=inv_div,
                payback_frac=self.payback_frac,
                b17_boost=self.b17_boost,
                best_sc=best_sc,
                best=best,
            )
        if not self.res_busy:
            mine_gm = (self.sum_gmet / 3600.0) if t.ext_loot4_s[1] > 0.0 or t.ext_loot4_s[0] > 0.0 else gm
            mine_kr = (self.sum_kry / 3600.0) if t.ext_loot4_s[2] > 0.0 else kr
            mine_sp = (max(0.0, self.sum_spi / 3600.0)) if t.ext_loot4_s[3] > 0.0 else sp
            best_sc, best = score_research_rollout(
                t,
                cur_b=self.cur_b,
                cur_r=self.cur_r,
                r1_m=self.r1_m,
                gm=mine_gm,
                kr=mine_kr,
                sp=mine_sp,
                rem_s=rem_s,
                wp=wp,
                wm=wm,
                wk=wk,
                ws=ws,
                inv_sp_s=inv_sp_s,
                payback_frac=self.payback_frac,
                best_sc=best_sc,
                best=best,
            )
        return best

    def _finish_events(self) -> None:
        t = self.t
        while self.in_flight and self.in_flight[0][0] <= self.t_now + 1e-6:
            _ft, _sq, pi, ki, n_l = heapq.heappop(self.in_flight)
            if pi < 0:
                self.cur_r[ki] = max(self.cur_r[ki], n_l)
                self.res_busy = False
                if ki in (t.ri_r1, t.ri_r2):
                    self.r1_m = 1.0 + 0.02 * float(self.cur_r[t.ri_r1])
                    self.r2_m = 1.0 + 0.01 * float(self.cur_r[t.ri_r2])
                    for pj in range(self.n):
                        self._refresh(pj)
                else:
                    nu = all(self.cur_r[ri] >= rl for ri, rl in t.ship_r_reqs)
                    if nu != self.res_u:
                        self.res_u = nu
                        for pj in range(self.n):
                            self._refresh(pj)
            else:
                old_l = self.cur_b[pi][ki]
                self.cur_b[pi][ki] = n_l
                self.busy[pi] = False
                if ki in t.flow_set:
                    fl_n, fl_o = t.bflow[pi][ki][n_l], t.bflow[pi][ki][old_l]
                    bt = self.btot[pi]
                    for k in range(8):
                        bt[k] += fl_n[k] - fl_o[k]
                    self._refresh(pi)
                elif ki in (t.bi_b9, t.bi_b17):
                    self._refresh(pi)

    def _finalize_targets(self) -> tuple[IntArray, IntArray]:
        t = self.t
        final_r = [max(self.cur_r[ri], t.min_r[ri]) for ri in range(t.num_r)]
        tgt_b = [[max(self.cur_b[pi][bi], self.min_bl[pi][bi]) for bi in range(t.num_b)] for pi in range(self.n)]
        if t.pays_research_idx >= 0:
            lpi = t.pays_research_idx
            while sum(t.size_warehouses_for_planet(lpi, tgt_b[lpi], final_r)) > t.fields_max[lpi]:
                trimmed = False
                for ri in (t.ri_r1, t.ri_r2):
                    if final_r[ri] > t.min_r[ri]:
                        final_r[ri] -= 1
                        trimmed = True
                        break
                if not trimmed:
                    break
        out_b = t.size_all_warehouses(tgt_b, final_r)
        for pi in range(self.n):
            while sum(out_b[pi]) > t.fields_max[pi]:
                slacks = [
                    (out_b[pi][bi] - self.min_bl[pi][bi], bi)
                    for bi in (t.bi_b1, t.bi_b2, t.bi_b3, t.bi_b4, t.bi_b5, t.bi_b17, t.bi_b9)
                    if out_b[pi][bi] > self.min_bl[pi][bi]
                ]
                if not slacks:
                    break
                slacks.sort(reverse=True)
                out_b[pi][slacks[0][1]] -= 1
                out_b[pi] = t.size_warehouses_for_planet(pi, out_b[pi], final_r)
        return np.array(out_b, dtype=np.int64), np.array(final_r, dtype=np.int64)

    def run(self) -> tuple[IntArray, IntArray]:
        t = self.t
        guard = 0
        while self.t_now < self.t_end - 1e-6 and guard < 20_000:
            guard += 1
            cand = self._pick()
            if cand is not None:
                c0, c1, c2, c3 = cand[4]
                n0, n1, n2, n3 = (
                    max(0.0, c0 - self.s0),
                    max(0.0, c1 - self.s1),
                    max(0.0, c2 - self.s2),
                    max(0.0, c3 - self.s3),
                )
                if n1 > 1e-6 and self.s0 - c0 >= 2.0 * n1 - 1e-3:
                    self.s0 -= 2.0 * n1
                    self.s1 += n1
                    n1 = 0.0
                if n0 <= 1e-6 and n1 <= 1e-6 and n2 <= 1e-6 and n3 <= 1e-6:
                    self.s0, self.s1 = max(0.0, self.s0 - c0), max(0.0, self.s1 - c1)
                    self.s2, self.s3 = max(0.0, self.s2 - c2), max(0.0, self.s3 - c3)
                    self.ev_seq += 1
                    pi, ki, n_l, dur_s = cand[0], cand[1], cand[2], cand[3]
                    if pi < 0:
                        self.res_busy = True
                    else:
                        self.busy[pi] = True
                        self.fields_used[pi] += 1
                    heapq.heappush(self.in_flight, (self.t_now + dur_s, self.ev_seq, pi, ki, n_l))
                    continue
                gp, gm, kr, sp = rollout_econ_weights(
                    t,
                    sum_pig=self.sum_pig,
                    sum_gmet=self.sum_gmet,
                    sum_kry=self.sum_kry,
                    sum_spi=self.sum_spi,
                    sum_b2=self.sum_b2,
                )[:4]
                t_aff = self.t_now + compute_afford_wait_s(
                    cand[4],
                    s0=self.s0,
                    s1=self.s1,
                    s2=self.s2,
                    s3=self.s3,
                    gp=gp,
                    gm=gm,
                    kr=kr,
                    sp=sp,
                    dm=t.ext_loot4_s[1],
                )
            else:
                t_aff = math.inf
            t_fin = self.in_flight[0][0] if self.in_flight else math.inf
            t_next = min(self.t_end, t_fin, t_aff)
            if not math.isfinite(t_next):
                break
            if t_next <= self.t_now + 1e-9:
                t_next = min(self.t_end, self.t_now + 1e-3)
            dt = t_next - self.t_now
            gp, gm, kr, sp = rollout_econ_weights(
                t,
                sum_pig=self.sum_pig,
                sum_gmet=self.sum_gmet,
                sum_kry=self.sum_kry,
                sum_spi=self.sum_spi,
                sum_b2=self.sum_b2,
            )[:4]
            self.s0 += gp * dt
            if t.ext_loot4_s[1] > 0.0:
                self.s1 += t.ext_loot4_s[1] * dt
            self.s2 += kr * dt
            self.s3 += sp * dt
            rp = cand[4][0] if cand is not None else 0.0
            sm = min(gm * dt, 0.5 * max(0.0, self.s0 - rp))
            self.s0 -= 2.0 * sm
            self.s1 += sm
            self.t_now = t_next
            self._finish_events()
        return self._finalize_targets()


def constructive_horizon_rollout(
    tables: HorizonTables,
    horizon_years: int,
    *,
    payback_frac: float,
    b17_boost: float,
    role_mask: Sequence[str] | None,
    min_b: Sequence[Sequence[int]],
    max_b: Sequence[Sequence[int]],
) -> tuple[IntArray, IntArray]:
    """Run one constructive horizon-bounded rollout and return feasible ``(target_b, target_r)``."""
    return _ConstructiveRollout(
        tables,
        horizon_years,
        payback_frac=payback_frac,
        b17_boost=b17_boost,
        role_mask=role_mask,
        min_b=min_b,
        max_b=max_b,
    ).run()


__all__ = ["constructive_horizon_rollout"]
