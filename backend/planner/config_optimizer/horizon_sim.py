"""Fast O(1)-delta discrete-event horizon simulator with per-planet 2:1 smelting and net ship output."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import heapq
import math

import numpy as np

from backend.planner.config_optimizer._horizon_sim_scoring import (
    SimCandidate,
    advance_economy_step,
    compute_afford_wait_s,
    compute_sim_rates,
    pick_planet_best_building,
    pick_planet_demolition,
    pick_sim_research_candidate,
)
from backend.planner.config_optimizer._horizon_tables import (
    MAX_B7_DIV,
    MAX_B9_DIV,
    MAX_B17_DIV,
    SEC_PER_YEAR,
    HorizonTables,
)
from backend.planner.config_optimizer.constants import IntArray

_BN_NAMES: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice", "shipyards")


@dataclass(frozen=True)
class HorizonSimOutcome:
    """Result of simulating target levels over ``[0, horizon_years]``."""

    net_ships_built: float
    gross_ships_cum: float
    end_wk_rate: float
    bottleneck: str
    completed_all: bool
    completed_levels: int
    total_levels: int
    completion_years: float | None
    reached_b: IntArray
    reached_r: IntArray
    steady_pig_mined_hr: float
    steady_pig_smelted_hr: float
    steady_pig_left_hr: float
    planet_pig_hr: tuple[float, ...]
    planet_gmet_hr: tuple[float, ...]
    planet_b2_hr: tuple[float, ...]


class _HorizonSimState:
    """Mutable O(1)-delta discrete-event state for one horizon rollout."""

    def __init__(
        self,
        tables: HorizonTables,
        target_b: Sequence[Sequence[int]],
        target_r: Sequence[int],
        horizon_years: int,
    ) -> None:
        self.t = tables
        self.n = tables.n_planets
        self.t_end = float(horizon_years) * SEC_PER_YEAR
        self.cur_b: list[list[int]] = [list(tables.live_b[pi]) for pi in range(self.n)]
        self.tgt_b: list[list[int]] = [
            [
                int(target_b[pi][bi]) if tables.allow_demolition else max(self.cur_b[pi][bi], int(target_b[pi][bi]))
                for bi in range(tables.num_b)
            ]
            for pi in range(self.n)
        ]
        self.cur_r: list[int] = list(tables.live_r)
        self.tgt_r: list[int] = [max(self.cur_r[ri], int(target_r[ri])) for ri in range(tables.num_r)]
        self.fields_used: list[int] = [sum(self.cur_b[pi]) for pi in range(self.n)]

        self.active_b: list[list[int]] = []
        self.rem_work: list[float] = [0.0] * self.n
        self.total_upgs = 0
        for pi in range(self.n):
            ab: list[int] = []
            rw = 0.0
            for bi in range(tables.num_b):
                c0, t0 = self.cur_b[pi][bi], self.tgt_b[pi][bi]
                if t0 > c0:
                    ab.append(bi)
                    self.total_upgs += t0 - c0
                    if bi != tables.bi_b17:
                        for lv in range(c0 + 1, t0 + 1):
                            rw += tables.btime[bi][lv]
            self.active_b.append(ab)
            self.rem_work[pi] = rw
        self.active_r: list[int] = [ri for ri in range(tables.num_r) if self.tgt_r[ri] > self.cur_r[ri]]
        self.total_upgs += sum(self.tgt_r[ri] - self.cur_r[ri] for ri in self.active_r)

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
        self.p_pig, self.p_b2, self.p_kry = [0.0] * self.n, [0.0] * self.n, [0.0] * self.n
        self.p_spi, self.p_gmet, self.p_ship = [0.0] * self.n, [0.0] * self.n, [0.0] * self.n
        self.p_pdef, self.can_ship_b = [False] * self.n, [False] * self.n
        self._rates_dirty = True
        self._cached_rates: tuple[float, float, float, float, float, float, int] = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4)
        self._p_dirty, self._p_best_sc = [True] * self.n, [-1.0] * self.n
        self._p_best: list[SimCandidate | None] = [None] * self.n
        self._cache_bn, self._cache_inv_sp_s = -1, -1.0
        self.sum_pig = self.sum_b2 = self.sum_kry = self.sum_spi = self.sum_gmet = self.sum_ship = 0.0
        for pi in range(self.n):
            self.refresh_planet(pi)

        self.busy, self.res_busy = [False] * self.n, False
        self.in_flight: list[tuple[float, int, int, int, int, bool]] = []
        self.ev_seq, self.t_now = 0, 0.0
        self.s0, self.s1, self.s2, self.s3 = tables.live_stock4
        self.completed, self.net_ships, self.gross_ships = 0, 0.0, 0.0
        self.completion_t: float | None = 0.0 if self.total_upgs == 0 else None

    def refresh_planet(self, pi: int) -> None:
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
        can_b = True
        for rbi, rbl in t.ship_b_reqs:
            if cb_p[rbi] < rbl:
                can_b = False
                break
        self.can_ship_b[pi] = can_b
        b9c = cb_p[t.bi_b9] if cb_p[t.bi_b9] < MAX_B9_DIV else MAX_B9_DIV
        b17c = cb_p[t.bi_b17] if cb_p[t.bi_b17] < MAX_B17_DIV else MAX_B17_DIV
        yd = t.s_div_per_s[b9c][b17c] if (self.res_u and can_b) else 0.0
        self.sum_pig += pg - self.p_pig[pi]
        self.sum_b2 += b2c - self.p_b2[pi]
        self.sum_kry += kr - self.p_kry[pi]
        self.sum_spi += sp - self.p_spi[pi]
        self.sum_gmet += gm - self.p_gmet[pi]
        self.sum_ship += yd - self.p_ship[pi]
        self.p_pig[pi], self.p_b2[pi], self.p_kry[pi] = pg, b2c, kr
        self.p_spi[pi], self.p_gmet[pi], self.p_ship[pi] = sp, gm, yd
        self.p_pdef[pi] = eu > ep + 1e-6
        self._rates_dirty = True

    def rates(self) -> tuple[float, float, float, float, float, float, int]:
        if self._rates_dirty:
            self._cached_rates = compute_sim_rates(
                self.t,
                sum_pig=self.sum_pig,
                sum_kry=self.sum_kry,
                sum_spi=self.sum_spi,
                sum_gmet=self.sum_gmet,
                sum_ship=self.sum_ship,
            )
            self._rates_dirty = False
        return self._cached_rates

    def pick_candidate(self) -> SimCandidate | None:
        t = self.t
        gp, kr, sp, gm, _yd, _wk, bn = self.rates()
        im0, im1, im2, im3 = t.inv_merchant4
        ex_p = gp - 2.0 * gm
        sp_s = max(1e-3, (ex_p * im0 if ex_p > 0.0 else 0.0) + gm * im1 + kr * im2 + sp * im3)
        inv_sp_s = 1.0 / sp_s
        rem_h = self.t_end - self.t_now
        if (
            bn != self._cache_bn
            or self._cache_inv_sp_s <= 0.0
            or abs(inv_sp_s - self._cache_inv_sp_s) > 0.02 * self._cache_inv_sp_s
        ):
            self._cache_bn = bn
            self._cache_inv_sp_s = inv_sp_s
            for pj in range(self.n):
                self._p_dirty[pj] = True
        use_inv_sp_s = self._cache_inv_sp_s

        best_sc = -1.0
        best: SimCandidate | None = None
        for pi in range(self.n):
            if self.busy[pi] or not self.active_b[pi]:
                continue
            pc = self._p_best[pi]
            if self._p_dirty[pi] or (pc is not None and pc[3] > rem_h + 1e-6):
                cb_p, tb_p = self.cur_b[pi], self.tgt_b[pi]
                b7, b17 = cb_p[t.bi_b7], cb_p[t.bi_b17]
                inv_div = (
                    1.0 / t.b_div[b7 if b7 < MAX_B7_DIV else MAX_B7_DIV][b17 if b17 < MAX_B17_DIV else MAX_B17_DIV]
                )
                if self.fields_used[pi] >= t.fields_max[pi]:
                    self._p_best_sc[pi], self._p_best[pi] = pick_planet_demolition(t, pi, cb_p, tb_p, inv_div, rem_h)
                else:
                    self._p_best_sc[pi], self._p_best[pi] = pick_planet_best_building(
                        t,
                        pi,
                        cb_p,
                        tb_p,
                        self.active_b[pi],
                        self.cur_r,
                        inv_div,
                        rem_h,
                        use_inv_sp_s,
                        bn,
                        self.r1_m,
                        self.p_pdef[pi],
                        self.p_pig[pi],
                        self.p_b2[pi],
                        self.rem_work[pi],
                        self.can_ship_b[pi],
                    )
                self._p_dirty[pi] = False
            ps = self._p_best_sc[pi]
            if ps > best_sc:
                best_sc, best = ps, self._p_best[pi]

        if not self.res_busy and self.active_r:
            best = pick_sim_research_candidate(
                t,
                cur_b=self.cur_b,
                cur_r=self.cur_r,
                tgt_r=self.tgt_r,
                active_r=self.active_r,
                rem_h=rem_h,
                inv_sp_s=use_inv_sp_s,
                best_sc=best_sc,
                best=best,
            )
        return best

    def _complete_events(self) -> bool:
        t = self.t
        completed_any = False
        while self.in_flight and self.in_flight[0][0] <= self.t_now + 1e-6:
            completed_any = True
            _ft, _sq, pi, ki, n_l, is_dem = heapq.heappop(self.in_flight)
            if pi < 0:
                self.completed += 1
                self.cur_r[ki] = max(self.cur_r[ki], n_l)
                self.res_busy = False
                if self.cur_r[ki] >= self.tgt_r[ki] and ki in self.active_r:
                    self.active_r.remove(ki)
                for pj in range(self.n):
                    self._p_dirty[pj] = True
                if ki in (t.ri_r1, t.ri_r2):
                    self.r1_m = 1.0 + 0.02 * float(self.cur_r[t.ri_r1])
                    self.r2_m = 1.0 + 0.01 * float(self.cur_r[t.ri_r2])
                    for pj in range(self.n):
                        self.refresh_planet(pj)
                else:
                    nu = all(self.cur_r[ri] >= rl for ri, rl in t.ship_r_reqs)
                    if nu != self.res_u:
                        self.res_u = nu
                        for pj in range(self.n):
                            self.refresh_planet(pj)
            else:
                old_l = self.cur_b[pi][ki]
                self.cur_b[pi][ki] = n_l
                self.busy[pi] = False
                self._p_dirty[pi] = True
                if is_dem:
                    self.fields_used[pi] = max(0, self.fields_used[pi] - 1)
                else:
                    self.completed += 1
                    if n_l >= self.tgt_b[pi][ki] and ki in self.active_b[pi]:
                        self.active_b[pi].remove(ki)
                    if ki != t.bi_b17:
                        self.rem_work[pi] = max(0.0, self.rem_work[pi] - t.btime[ki][n_l])
                if ki in t.flow_set:
                    fl_n, fl_o = t.bflow[pi][ki][n_l], t.bflow[pi][ki][old_l]
                    bt = self.btot[pi]
                    for k in range(8):
                        bt[k] += fl_n[k] - fl_o[k]
                    self.refresh_planet(pi)
                elif ki in (t.bi_b9, t.bi_b17):
                    self.refresh_planet(pi)
            if self.completed >= self.total_upgs and not self.in_flight and self.completion_t is None:
                self.completion_t = self.t_now
        return completed_any

    def _advance_economy(self, dt: float, cand: SimCandidate | None) -> None:
        gp, kr, sp, gm, yd, wk, _bn = self.rates()
        self.s0, self.s1, self.s2, self.s3, g_add, n_add = advance_economy_step(
            self.t, dt, cand, s0=self.s0, s1=self.s1, s2=self.s2, s3=self.s3, gp=gp, kr=kr, sp=sp, gm=gm, yd=yd, wk=wk
        )
        self.gross_ships += g_add
        self.net_ships += n_add

    def _try_enqueue(self, cand: SimCandidate) -> bool:
        c0, c1, c2, c3 = cand[4]
        tol = max(1e-6, 1e-9 * max(c0, c1, c2, c3))
        n0 = c0 - self.s0 if c0 > self.s0 else 0.0
        n1 = c1 - self.s1 if c1 > self.s1 else 0.0
        n2 = c2 - self.s2 if c2 > self.s2 else 0.0
        n3 = c3 - self.s3 if c3 > self.s3 else 0.0
        if n1 > tol and self.s0 - c0 >= 2.0 * n1 - max(1e-3, 2.0 * tol):
            self.s0 = max(0.0, self.s0 - 2.0 * n1)
            self.s1 += n1
            n1 = 0.0
        if n0 > tol or n1 > tol or n2 > tol or n3 > tol:
            return False
        self.s0, self.s1 = max(0.0, self.s0 - c0), max(0.0, self.s1 - c1)
        self.s2, self.s3 = max(0.0, self.s2 - c2), max(0.0, self.s3 - c3)
        self.ev_seq += 1
        pi, ki, n_l, dur_s, _c4, is_dem = cand
        if pi < 0:
            self.res_busy = True
        else:
            self.busy[pi] = True
            if not is_dem:
                self.fields_used[pi] += 1
        heapq.heappush(self.in_flight, (self.t_now + dur_s, self.ev_seq, pi, ki, n_l, is_dem))
        return True

    def run(self) -> HorizonSimOutcome:
        guard = 0
        pending: SimCandidate | None = None
        while self.t_now < self.t_end - 1e-6 and guard < 40_000:
            guard += 1
            cand = pending if pending is not None else self.pick_candidate()
            pending = None
            if cand is not None:
                if self._try_enqueue(cand):
                    continue
                gp, kr, sp, gm, _yd, _wk, _bn = self.rates()
                t_aff = self.t_now + compute_afford_wait_s(
                    cand[4], s0=self.s0, s1=self.s1, s2=self.s2, s3=self.s3, gp=gp, gm=gm, kr=kr, sp=sp
                )
            else:
                t_aff = math.inf
            t_fin = self.in_flight[0][0] if self.in_flight else math.inf
            t_next = min(self.t_end, t_fin, t_aff)
            if not math.isfinite(t_next):
                break
            if t_next <= self.t_now + 1e-9:
                t_next = min(self.t_end, self.t_now + 1e-3)
            self._advance_economy(t_next - self.t_now, cand)
            self.t_now = t_next
            completed_any = self._complete_events()
            if (
                not completed_any
                and cand is not None
                and t_next < self.t_end - 1e-6
                and cand[3] <= self.t_end - self.t_now + 1e-6
            ):
                pending = cand

        gp, _kr, _sp, gm, _yd, end_wk, bn = self.rates()
        return HorizonSimOutcome(
            net_ships_built=float(self.net_ships),
            gross_ships_cum=float(self.gross_ships),
            end_wk_rate=float(end_wk),
            bottleneck=_BN_NAMES[bn],
            completed_all=(self.completed >= self.total_upgs and not self.in_flight),
            completed_levels=int(self.completed),
            total_levels=int(self.total_upgs),
            completion_years=(self.completion_t / SEC_PER_YEAR) if self.completion_t is not None else None,
            reached_b=np.array(self.cur_b, dtype=np.int64),
            reached_r=np.array(self.cur_r, dtype=np.int64),
            steady_pig_mined_hr=float(gp * 3600.0),
            steady_pig_smelted_hr=float(2.0 * gm * 3600.0),
            steady_pig_left_hr=float(max(0.0, (gp - 2.0 * gm) * 3600.0)),
            planet_pig_hr=tuple(self.p_pig),
            planet_gmet_hr=tuple(self.p_gmet),
            planet_b2_hr=tuple(self.p_b2),
        )


def simulate_horizon(
    tables: HorizonTables,
    target_b: Sequence[Sequence[int]] | IntArray,
    target_r: Sequence[int] | IntArray,
    horizon_years: int,
) -> HorizonSimOutcome:
    """Run the fast O(1)-delta horizon simulator on ``(target_b, target_r)`` over ``[0, horizon_years]``."""
    rows_b = target_b.tolist() if isinstance(target_b, np.ndarray) else target_b
    row_r = target_r.tolist() if isinstance(target_r, np.ndarray) else target_r
    return _HorizonSimState(tables, rows_b, row_r, horizon_years).run()


__all__ = ["HorizonSimOutcome", "simulate_horizon"]
