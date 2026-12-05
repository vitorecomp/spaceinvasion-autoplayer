"""Immutable precomputed lookup tables and single-planet warehouse sizer for horizon optimization."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from backend.core import catalog as game_data
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.planner.config_optimizer._pin_clamp import format_overfull_planet_error
from backend.planner.config_optimizer._projection_helpers import _HasResources, _ResourcesLike
from backend.planner.config_optimizer._protocols import PlanetLike, map_int
from backend.planner.config_optimizer.catalog_math import (
    build_monotonic_base_times,
    building_cost_map,
    building_levels_map,
    full_cost,
    research_info,
    spice_eq,
    warehouse_level_for,
)

SEC_PER_WEEK: float = 168.0 * 3600.0
SEC_PER_YEAR: float = 52.0 * SEC_PER_WEEK
MAX_HORIZON_BLVL: int = 85
MAX_HORIZON_RLVL: int = 40
MAX_B7_DIV: int = 29
MAX_B9_DIV: int = 29
MAX_B17_DIV: int = 29
MAX_B8_LAB: int = 25

Cost4 = tuple[float, float, float, float]
Flow8 = tuple[float, float, float, float, float, float, float, float]


@dataclass(frozen=True)
class HorizonTables:
    """Immutable precomputed lookup tables for fast discrete-event horizon simulation."""

    speedup: float
    target_ship_key: str
    ship_cost4: Cost4
    inv_ship_cost4: Cost4
    ship_b_reqs: tuple[tuple[int, int], ...]
    ship_r_reqs: tuple[tuple[int, int], ...]
    inv_merchant4: Cost4
    all_bkeys: tuple[str, ...]
    b_idx: Mapping[str, int]
    res_keys: tuple[str, ...]
    r_idx: Mapping[str, int]
    planet_ids: tuple[int, ...]
    planet_names: tuple[str, ...]
    temps: tuple[int, ...]
    fields_max: tuple[int, ...]
    solar_e_base: tuple[float, ...]
    solar_b5_floor: tuple[int, ...]
    solar_virt_cap: tuple[float, ...]
    live_b: tuple[tuple[int, ...], ...]
    min_b: tuple[tuple[int, ...], ...]
    max_b: tuple[tuple[int, ...], ...]
    wh_hard_floor: tuple[tuple[int, int, int, int], ...]
    wh_soft_floor: tuple[tuple[int, int, int, int], ...]
    cap_fixed: tuple[Cost4, ...]
    pays_research_idx: int
    central_idx: int
    locked_spec: tuple[str, ...]
    pinned_planet: tuple[bool, ...]
    allow_demolition: bool
    live_r: tuple[int, ...]
    min_r: tuple[int, ...]
    max_r: tuple[int, ...]
    live_stock4: Cost4
    bflow: tuple[tuple[tuple[Flow8, ...], ...], ...]
    bcost4: tuple[tuple[Cost4, ...], ...]
    bcost_sp: tuple[tuple[float, ...], ...]
    btime: tuple[tuple[float, ...], ...]
    rcost4: tuple[tuple[Cost4, ...], ...]
    rcost_sp: tuple[tuple[float, ...], ...]
    rtime_b8: tuple[tuple[tuple[float, ...], ...], ...]
    b_prereqs: tuple[tuple[tuple[int, int], ...], ...]
    b_r_prereqs: tuple[tuple[tuple[int, int], ...], ...]
    r_b8_req: tuple[int, ...]
    r_r_prereqs: tuple[tuple[tuple[int, int], ...], ...]
    b_div: tuple[tuple[float, ...], ...]
    s_div_per_s: tuple[tuple[float, ...], ...]
    plan_diag: tuple[tuple[int, dict[str, str], bool], ...]
    ext_loot4_s: Cost4 = (0.0, 0.0, 0.0, 0.0)
    num_b: int = field(init=False)
    num_r: int = field(init=False)
    n_planets: int = field(init=False)
    bi_b1: int = field(init=False)
    bi_b2: int = field(init=False)
    bi_b3: int = field(init=False)
    bi_b4: int = field(init=False)
    bi_b5: int = field(init=False)
    bi_b6: int = field(init=False)
    bi_b7: int = field(init=False)
    bi_b8: int = field(init=False)
    bi_b9: int = field(init=False)
    bi_b10: int = field(init=False)
    bi_b17: int = field(init=False)
    bi_b18: int = field(init=False)
    bi_b21: int = field(init=False)
    ri_r1: int = field(init=False)
    ri_r2: int = field(init=False)
    wh_indices: tuple[int, int, int, int] = field(init=False)
    wh_set: frozenset[int] = field(init=False)
    flow_bis: tuple[int, ...] = field(init=False)
    flow_set: frozenset[int] = field(init=False)
    req_b9: int = field(init=False)

    def __post_init__(self) -> None:
        bi = self.b_idx
        wh_i = (bi["b11"], bi["b12"], bi["b13"], bi["b14"])
        fl_i = (bi["b1"], bi["b2"], bi["b3"], bi["b4"], bi["b5"], bi["b6"])
        req_b9 = 0
        bi_b9 = bi["b9"]
        for rbi, rbl in self.ship_b_reqs:
            if rbi == bi_b9 and rbl > req_b9:
                req_b9 = rbl
        derived: dict[str, object] = {
            "num_b": len(self.all_bkeys),
            "num_r": len(self.res_keys),
            "n_planets": len(self.planet_ids),
            "bi_b1": bi["b1"],
            "bi_b2": bi["b2"],
            "bi_b3": bi["b3"],
            "bi_b4": bi["b4"],
            "bi_b5": bi["b5"],
            "bi_b6": bi["b6"],
            "bi_b7": bi["b7"],
            "bi_b8": bi["b8"],
            "bi_b9": bi_b9,
            "bi_b10": bi["b10"],
            "bi_b17": bi["b17"],
            "bi_b18": bi["b18"],
            "bi_b21": bi.get("b21", -1),
            "ri_r1": self.r_idx["r1"],
            "ri_r2": self.r_idx["r2"],
            "wh_indices": wh_i,
            "wh_set": frozenset(wh_i),
            "flow_bis": fl_i,
            "flow_set": frozenset(fl_i),
            "req_b9": req_b9,
        }
        for attr, val in derived.items():
            object.__setattr__(self, attr, val)

    def size_warehouses_for_planet(
        self,
        pi: int,
        row_b: Sequence[int],
        target_r: Sequence[int],
        *,
        include_soft_floors: bool = False,
    ) -> list[int]:
        """Return a copy of ``row_b`` with ``b11..b14`` sized for upgrade, research, ship, and floor needs."""
        out = [int(v) for v in row_b]
        bc4 = self.bcost4
        live_p = self.live_b[pi]
        wh_i = self.wh_indices
        m0, m1, m2, m3 = self.cap_fixed[pi]
        for bi in range(self.num_b):
            if bi in self.wh_set:
                continue
            cur_l, tgt_l = live_p[bi], out[bi]
            if tgt_l > cur_l:
                cb = bc4[bi]
                for lv in range(cur_l + 1, min(tgt_l, MAX_HORIZON_BLVL) + 1):
                    v0, v1, v2, v3 = cb[lv]
                    m0 = v0 if v0 > m0 else m0
                    m1 = v1 if v1 > m1 else m1
                    m2 = v2 if v2 > m2 else m2
                    m3 = v3 if v3 > m3 else m3
        if pi == self.pays_research_idx:
            for ri in range(self.num_r):
                cur_r, tgt_r = self.live_r[ri], int(target_r[ri])
                if tgt_r > cur_r:
                    cr = self.rcost4[ri]
                    for lv in range(cur_r + 1, min(tgt_r, MAX_HORIZON_RLVL) + 1):
                        v0, v1, v2, v3 = cr[lv]
                        m0 = v0 if v0 > m0 else m0
                        m1 = v1 if v1 > m1 else m1
                        m2 = v2 if v2 > m2 else m2
                        m3 = v3 if v3 > m3 else m3
        if all(out[rbi] >= rbl for rbi, rbl in self.ship_b_reqs):
            sc0, sc1, sc2, sc3 = self.ship_cost4
            m0, m1, m2, m3 = max(m0, sc0), max(m1, sc1), max(m2, sc2), max(m3, sc3)
        hard_f = self.wh_hard_floor[pi]
        for rpos, mx in enumerate((m0, m1, m2, m3)):
            wbi = wh_i[rpos]
            req = warehouse_level_for(mx)
            flr = hard_f[rpos]
            out[wbi] = req if req > flr else flr
        self._close_warehouse_own_costs(out, live_p)
        if include_soft_floors:
            self._apply_soft_warehouse_floors(pi, out, live_p)
        return out

    def _close_warehouse_own_costs(self, row: list[int], live_p: Sequence[int]) -> None:
        wh_i = self.wh_indices
        bc4 = self.bcost4
        for _ in range(3):
            changed = False
            for wbi in wh_i:
                cur_l, tgt_l = live_p[wbi], row[wbi]
                if tgt_l > cur_l:
                    v0, v1, v2, v3 = bc4[wbi][min(tgt_l, MAX_HORIZON_BLVL)]
                    for rp2, mx2 in enumerate((v0, v1, v2, v3)):
                        req2 = warehouse_level_for(mx2)
                        if req2 > row[wh_i[rp2]]:
                            row[wh_i[rp2]] = req2
                            changed = True
            if not changed:
                break

    def _apply_soft_warehouse_floors(self, pi: int, row: list[int], live_p: Sequence[int]) -> None:
        """Raise warehouses toward soft floors ONLY while fitting ``fields_max``."""
        fmax = self.fields_max[pi]
        soft_f = self.wh_soft_floor[pi]
        for rpos, wbi in enumerate(self.wh_indices):
            goal = soft_f[rpos]
            while row[wbi] < goal:
                trial = list(row)
                trial[wbi] += 1
                self._close_warehouse_own_costs(trial, live_p)
                if sum(trial) > fmax:
                    break
                row[:] = trial

    def size_all_warehouses(
        self,
        tgt_b: Sequence[Sequence[int]],
        target_r: Sequence[int],
        *,
        include_soft_floors: bool = False,
    ) -> list[list[int]]:
        """Size warehouses across all planets consistently with ``target_r``."""
        return [
            self.size_warehouses_for_planet(pi, tgt_b[pi], target_r, include_soft_floors=include_soft_floors)
            for pi in range(self.n_planets)
        ]

    def check_minimum_feasibility(self) -> None:
        """Raise ``ValueError`` if any planet's hard floors + required warehouses exceed ``fields_max``."""
        for pi in range(self.n_planets):
            row = self.size_warehouses_for_planet(pi, self.min_b[pi], self.min_r, include_soft_floors=False)
            if sum(row) > self.fields_max[pi]:
                wh_lvls = [row[wbi] for wbi in self.wh_indices]
                non_wh_sum = sum(row) - sum(wh_lvls)
                raise ValueError(
                    format_overfull_planet_error(
                        self.planet_names[pi],
                        self.fields_max[pi],
                        non_wh_sum,
                        0,
                        wh_lvls,
                        self.plan_diag[pi],
                    )
                )


def precompute_building_tables(
    all_bids: Sequence[int],
) -> tuple[tuple[tuple[Cost4, ...], ...], tuple[tuple[float, ...], ...], tuple[tuple[float, ...], ...]]:
    """Precompute building cost4, SpiceEq cost, and monotonic base build-time tables."""
    bcost4: list[tuple[Cost4, ...]] = []
    bcost_sp: list[tuple[float, ...]] = []
    btime: list[tuple[float, ...]] = []
    for bid in all_bids:
        lvls_map = building_levels_map(bid)
        tmap = build_monotonic_base_times(lvls_map, max(MAX_HORIZON_BLVL, len(lvls_map)))
        c4l: list[Cost4] = [(0.0, 0.0, 0.0, 0.0)]
        cspl: list[float] = [0.0]
        tl: list[float] = [0.0]
        for lvl in range(1, MAX_HORIZON_BLVL + 1):
            fc = full_cost(building_cost_map(bid, lvl))
            c4l.append((float(fc["pig_iron"]), float(fc["metal"]), float(fc["kryptonite"]), float(fc["spice"])))
            cspl.append(max(1.0, float(spice_eq(fc))))
            tl.append(max(1.0, float(tmap.get(lvl, 1.0))))
        bcost4.append(tuple(c4l))
        bcost_sp.append(tuple(cspl))
        btime.append(tuple(tl))
    return tuple(bcost4), tuple(bcost_sp), tuple(btime)


def precompute_research_tables(
    res_keys: Sequence[str],
    speedup: float,
) -> tuple[tuple[tuple[Cost4, ...], ...], tuple[tuple[float, ...], ...], tuple[tuple[tuple[float, ...], ...], ...]]:
    """Precompute research cost4, SpiceEq cost, and lab-indexed duration tables."""
    rcost4: list[tuple[Cost4, ...]] = []
    rcost_sp: list[tuple[float, ...]] = []
    rtime_b8: list[tuple[tuple[float, ...], ...]] = []
    for rk in res_keys:
        info = research_info(rk)
        raw_lvls = info.get("levels")
        lvls_r = (
            {int(k): dict(v) for k, v in raw_lvls.items() if isinstance(v, Mapping)}
            if isinstance(raw_lvls, Mapping)
            else {}
        )
        tmap = build_monotonic_base_times(lvls_r, max(MAX_HORIZON_RLVL, len(lvls_r)))
        c4l: list[Cost4] = [(0.0, 0.0, 0.0, 0.0)]
        cspl: list[float] = [0.0]
        tl_b8: list[tuple[float, ...]] = [tuple(0.0 for _ in range(MAX_B8_LAB + 1))]
        for lvl in range(1, MAX_HORIZON_RLVL + 1):
            row = lvls_r.get(lvl) or {}
            fc = full_cost(row.get("cost") if isinstance(row, Mapping) else None)
            c4l.append((float(fc["pig_iron"]), float(fc["metal"]), float(fc["kryptonite"]), float(fc["spice"])))
            cspl.append(max(1.0, float(spice_eq(fc))))
            bt = max(1.0, float(tmap.get(lvl, 1.0)))
            tl_b8.append(tuple(float(game_data.research_seconds(bt, b8, speedup)) for b8 in range(MAX_B8_LAB + 1)))
        rcost4.append(tuple(c4l))
        rcost_sp.append(tuple(cspl))
        rtime_b8.append(tuple(tl_b8))
    return tuple(rcost4), tuple(rcost_sp), tuple(rtime_b8)


def extract_stock4(roster_planets: Sequence[PlanetLike]) -> Cost4:
    """Sum empire starting resources `(pig_iron, metal, kryptonite, spice)` across roster planets."""
    p0 = p1 = p2 = p3 = 0.0
    for pl in roster_planets:
        if isinstance(pl, _HasResources) and isinstance(pl.resources, _ResourcesLike):
            res = pl.resources
            p0 += float(max(0, coerce_int(res.pig_iron, 0)))
            p1 += float(max(0, coerce_int(res.metal, 0)))
            p2 += float(max(0, coerce_int(res.kryptonite, 0)))
            p3 += float(max(0, coerce_int(res.spice, 0)))
    return (p0, p1, p2, p3)


def extract_solar_virtual(planet_plans: Sequence[Mapping[str, object]]) -> tuple[tuple[int, ...], tuple[float, ...]]:
    """Extract per-planet solar crossover `b5` floors and virtual solar energy caps."""
    flr = tuple(
        map_int(p, "solar_crossover_b5_floor", 0) if bool(p.get("solar_virtual_enabled")) else 0 for p in planet_plans
    )
    virt = tuple(
        max(0.0, float(coerce_finite_float(p.get("solar_cap_energy"), 0.0)))
        if bool(p.get("solar_virtual_enabled"))
        else 0.0
        for p in planet_plans
    )
    return flr, virt


__all__ = [
    "MAX_B7_DIV",
    "MAX_B8_LAB",
    "MAX_B9_DIV",
    "MAX_B17_DIV",
    "MAX_HORIZON_BLVL",
    "MAX_HORIZON_RLVL",
    "SEC_PER_WEEK",
    "SEC_PER_YEAR",
    "Cost4",
    "Flow8",
    "HorizonTables",
    "extract_solar_virtual",
    "extract_stock4",
    "precompute_building_tables",
    "precompute_research_tables",
]
