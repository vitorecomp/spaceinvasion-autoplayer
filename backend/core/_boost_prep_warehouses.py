"""Dynamic 1.5x-ROI warehouse need sizing and readiness forecast for `boost-prep` (Page 18)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import time

from backend.core import catalog
from backend.core.coercion import coerce_finite_float, coerce_int, coerce_optional_finite_float
from backend.core.coords import normalize_coords
from backend.core.model import (
    GameState,
    PlanetState,
    homeworld_planet_id,
    is_building_allowed_on_planet_type,
    is_undersized_fresh_colony,
    normalize_planet_type,
)

BOOST_PREP_WAREHOUSE_MIN_ROI: float = 1.5
BOOST_PREP_FACTOR: float = 5.0
BOOST_PREP_DURATION_HOURS: float = 24.0
BOOST_PREP_SPICE_CLIFF_WARN_RATIO: float = 0.78

_MAX_WH_LEVEL: int = 20
_MAX_EXP_SHIFT: int = 40
_WAREHOUSE_SPECS: tuple[tuple[str, int, str, float], ...] = (
    ("pig_iron", 11, "Pig iron warehouse", 0.49),
    ("metal", 12, "Metal warehouse", 1.0),
    ("kryptonite", 13, "Kryptonite warehouse", 2.5 / 3.0),
    ("spice", 14, "Spice warehouse", 2.5),
)


@dataclass(frozen=True)
class BoostPrepWarehouseNeed:
    """One dynamic 1.5x-ROI warehouse upgrade candidate for a planet before `boost_day_start_utc`."""

    planet_id: int
    planet_coords: str
    resource: str
    warehouse_id: int
    warehouse_name: str
    current_level: int
    effective_level: int
    target_level: int
    projected_24h: float
    current_cap: int
    target_cap: int
    cost_pig_iron: int
    cost_metal: int
    cost_meq: float
    saved_meq: float
    one_day_roi: float
    build_seconds: float
    finish_ts: float | None
    fits_before_start: bool
    free_fields_ok: bool


def _projected_mining_tech_level(state: GameState, target_ts: float | None, now_ts: float) -> int:
    r1 = max(0, coerce_int((state.researches or {}).get("r1", 0), 0))
    if target_ts is None:
        return r1
    for job in state.active_queues or ():
        if str(getattr(job, "category", "") or "").strip().lower() != "research":
            continue
        nm = str(getattr(job, "name", "") or "").lower()
        if "mining" not in nm and "bergbau" not in nm:
            continue
        fin = coerce_optional_finite_float(getattr(job, "finish_ts", None))
        rem = coerce_optional_finite_float(getattr(job, "remaining_seconds", None))
        est_fin = (
            fin if (fin is not None and fin > 0.0) else ((now_ts + rem) if (rem is not None and rem >= 0.0) else None)
        )
        if est_fin is not None and est_fin <= target_ts:
            return max(r1 + 1, coerce_int(getattr(job, "target_level", 0), 0))
    return r1


def _planet_building_queue_info(
    state: GameState, planet: PlanetState, now_ts: float
) -> tuple[float, dict[str, int], int]:
    pid = int(planet.planet_id)
    coords = normalize_coords(str(planet.coords or ""))
    is_active = state.active_planet_id is not None and int(state.active_planet_id) == pid
    total_s = 0.0
    in_fl: dict[str, int] = {}
    job_count = 0
    for job in state.active_queues or ():
        if str(getattr(job, "category", "") or "").strip().lower() != "building":
            continue
        j_pid = coerce_int(getattr(job, "planet_id", 0), 0)
        j_coords = normalize_coords(str(getattr(job, "origin_coords", "") or getattr(job, "planet_coords", "") or ""))
        if j_pid > 0:
            if j_pid != pid:
                continue
        elif j_coords:
            if not coords or j_coords != coords:
                continue
        elif not is_active:
            continue
        job_count += 1
        fin = coerce_optional_finite_float(getattr(job, "finish_ts", None))
        rem = coerce_optional_finite_float(getattr(job, "remaining_seconds", None))
        if fin is not None and fin > now_ts:
            total_s += fin - now_ts
        elif rem is not None and rem > 0.0:
            total_s += rem
        j_bid = coerce_int(getattr(job, "building_id", 0), 0)
        if j_bid > 0:
            key = f"b{j_bid}"
            cur_eff = max(planet.building_level(j_bid), in_fl.get(key, 0))
            tgt = max(cur_eff + 1, coerce_int(getattr(job, "target_level", 0), 0))
            in_fl[key] = tgt
    return total_s, in_fl, job_count


def _warehouse_build_seconds(wh_id: int, level: int, planet: PlanetState, speedup: float) -> float:
    base_s = coerce_finite_float(catalog.building_level_stats(wh_id, level).get("base_time_s", 0.0), 0.0)
    if base_s <= 0.0:
        return 0.0
    b7 = max(0, planet.building_level(7))
    b17 = max(0, min(30, planet.building_level(17)))
    return base_s / max(1.0, float(b7 + 1) * float(1 << b17) * max(1.0, speedup))


def _projected_24h_boost_output(
    planet: PlanetState, *, r1_lvl: int, speedup: float, is_case_b: bool
) -> dict[str, float]:
    temp = coerce_int(planet.temperature, 20) if planet.temperature is not None else 20
    b1, b2, b3, b4 = (planet.building_level(i) for i in (1, 2, 3, 4))
    p_g = (catalog.mine_production_per_hour(1, b1, temperature=temp, mining_tech_level=r1_lvl) + 30.0) * speedup
    m_1 = catalog.mine_production_per_hour(2, b2, temperature=temp, mining_tech_level=0) * speedup
    p_b = 2.0 * m_1
    k_1 = (catalog.mine_production_per_hour(3, b3, temperature=temp, mining_tech_level=r1_lvl) + 15.0) * speedup
    s_1 = catalog.mine_production_per_hour(4, b4, temperature=temp, mining_tech_level=r1_lvl) * speedup
    mult, hrs = BOOST_PREP_FACTOR, BOOST_PREP_DURATION_HOURS
    return {
        "pig_iron": max(0.0, ((mult * p_g - p_b) * hrs) if is_case_b else ((p_g - p_b) * mult * hrs)),
        "metal": max(0.0, (m_1 * hrs) if is_case_b else (m_1 * mult * hrs)),
        "kryptonite": max(0.0, k_1 * mult * hrs),
        "spice": max(0.0, s_1 * mult * hrs),
    }


def _live_cap_at_level(planet: PlanetState, rk: str, wh_id: int, built_lvl: int, target_lvl: int) -> int:
    cap_now = max(0, coerce_int(getattr(planet.storage, rk, 0), 0))
    if cap_now > 0 and target_lvl >= built_lvl:
        return int(cap_now) << min(_MAX_EXP_SHIFT, max(0, target_lvl - built_lvl))
    cat_cap = coerce_int(catalog.building_level_stats(wh_id, target_lvl).get("storage_capacity", 0), 0)
    return int(round(cat_cap * 1.10)) if wh_id == 11 else cat_cap


def _planet_warehouse_candidates(
    planet: PlanetState,
    *,
    in_fl: Mapping[str, int],
    gen24: Mapping[str, float],
    speedup: float,
    free_fields: int,
    include_all_levels: bool,
) -> list[BoostPrepWarehouseNeed]:
    pid = int(planet.planet_id)
    coords = str(planet.coords or "")
    cands: list[BoostPrepWarehouseNeed] = []
    for rk, wh_id, wh_name, m_val in _WAREHOUSE_SPECS:
        if not is_building_allowed_on_planet_type(planet, wh_id):
            continue
        built_lvl = max(0, planet.building_level(wh_id))
        cur_lvl = max(built_lvl, coerce_int(in_fl.get(f"b{wh_id}"), 0))
        while cur_lvl < _MAX_WH_LEVEL:
            cap_cur = _live_cap_at_level(planet, rk, wh_id, built_lvl, cur_lvl)
            if float(cap_cur) >= gen24[rk]:
                break
            next_lvl = cur_lvl + 1
            cap_next = _live_cap_at_level(planet, rk, wh_id, built_lvl, next_lvl)
            saved_meq = max(0.0, min(gen24[rk], float(cap_next)) - float(cap_cur)) * m_val
            cost_map = catalog.building_cost(wh_id, next_lvl)
            c_pig = max(0, coerce_int(cost_map.get("pig_iron", 0), 0))
            c_met = max(0, coerce_int(cost_map.get("metal", 0), 0))
            cost_meq = 0.49 * float(c_pig) + float(c_met)
            if cost_meq <= 0.0 or (saved_meq / cost_meq) < BOOST_PREP_WAREHOUSE_MIN_ROI:
                break
            cands.append(
                BoostPrepWarehouseNeed(
                    planet_id=pid,
                    planet_coords=coords,
                    resource=rk,
                    warehouse_id=wh_id,
                    warehouse_name=wh_name,
                    current_level=built_lvl,
                    effective_level=cur_lvl,
                    target_level=next_lvl,
                    projected_24h=round(gen24[rk], 1),
                    current_cap=cap_cur,
                    target_cap=cap_next,
                    cost_pig_iron=c_pig,
                    cost_metal=c_met,
                    cost_meq=round(cost_meq, 1),
                    saved_meq=round(saved_meq, 1),
                    one_day_roi=round(saved_meq / cost_meq, 2),
                    build_seconds=round(_warehouse_build_seconds(wh_id, next_lvl, planet, speedup), 1),
                    finish_ts=None,
                    fits_before_start=True,
                    free_fields_ok=free_fields > 0,
                )
            )
            cur_lvl = next_lvl
            if not include_all_levels:
                break
    return cands


def compute_boost_prep_warehouse_needs(
    state: GameState,
    cfg: object,
    *,
    prep_mode: str,
    target_ts: float | None,
    in_flight_buildings: Mapping[int, Mapping[str, int]] | None = None,
    now_ts: float | None = None,
    include_all_levels: bool = False,
) -> list[BoostPrepWarehouseNeed]:
    """Compute per-planet 1.5x-ROI warehouse needs completing before `target_ts`."""
    if prep_mode == "suppressed":
        return []
    eff_now = float(now_ts) if (now_ts is not None and math.isfinite(now_ts) and now_ts > 0.0) else time.time()
    speedup = max(1.0, coerce_finite_float(getattr(state, "speedup_factor", 1.0), 1.0))
    r1_lvl = _projected_mining_tech_level(state, target_ts, eff_now)
    min_col_f = max(50, coerce_int(getattr(cfg, "min_colony_fields", 300), 300))
    is_case_b = prep_mode == "prep_b"
    in_fl_all = in_flight_buildings or {}
    out: list[BoostPrepWarehouseNeed] = []

    for planet in state.planets or ():
        if normalize_planet_type(planet) != "normal" or is_undersized_fresh_colony(planet, state, min_col_f):
            continue
        fmax = coerce_int(planet.fields_max, 0)
        fused = max(0, coerce_int(planet.fields_used, 0))
        q_busy_s, q_in_fl, q_jobs = _planet_building_queue_info(state, planet, eff_now)
        explicit_fl = in_fl_all.get(int(planet.planet_id)) or {}
        in_fl: dict[str, int] = dict(q_in_fl)
        for k, lv in explicit_fl.items():
            in_fl[k] = max(in_fl.get(k, 0), coerce_int(lv, 0))
        in_fl_extra = max(
            q_jobs,
            sum(
                max(0, coerce_int(lv, 0) - planet.building_level(coerce_int(k[1:], 0)))
                for k, lv in in_fl.items()
                if k.startswith("b") and k[1:].isdigit()
            ),
        )
        free_fields = max(0, fmax - fused - in_fl_extra) if fmax > 0 else _MAX_WH_LEVEL
        gen24 = _projected_24h_boost_output(planet, r1_lvl=r1_lvl, speedup=speedup, is_case_b=is_case_b)
        p_needs = _planet_warehouse_candidates(
            planet,
            in_fl=in_fl,
            gen24=gen24,
            speedup=speedup,
            free_fields=free_fields,
            include_all_levels=include_all_levels,
        )
        p_needs.sort(key=lambda n: (-n.one_day_roi, n.build_seconds, n.warehouse_id, n.target_level))
        running_s = q_busy_s
        rem_fields = free_fields
        for n in p_needs:
            fin_ts = eff_now + running_s + n.build_seconds
            fits = target_ts is None or fin_ts <= target_ts
            f_ok = rem_fields > 0
            if fits and f_ok:
                running_s += n.build_seconds
                rem_fields -= 1
            out.append(
                BoostPrepWarehouseNeed(
                    **{**n.__dict__, "finish_ts": round(fin_ts, 1), "fits_before_start": fits, "free_fields_ok": f_ok}
                )
            )
    return out


def collect_boost_prep_warnings(
    state: GameState, *, target_ts: float | None, stacking_outcome: str
) -> tuple[bool, list[str]]:
    """Return `(speed_bonus_ok, warnings)` for the boost-prep readiness forecast."""
    warnings: list[str] = []
    if stacking_outcome == "2":
        warnings.append("Suppressed: stacking-check Outcome 2 (additive on 1x base)")
    elif stacking_outcome in ("unknown", "inconclusive"):
        warnings.append("Stacking check not yet confirmed (defaulting to Prep-A)")
    sb = getattr(state, "speed_bonus", None)
    sb_ok = True
    if sb is not None:
        until_ts = coerce_optional_finite_float(getattr(sb, "active_until_ts", None))
        if target_ts is not None and until_ts is not None and until_ts < target_ts + 86400.0:
            sb_ok = False
            warnings.append("Speed-Up active_until ends before T+24h")
        sp_first = coerce_optional_finite_float(getattr(sb, "spice_first", None))
        sp_own = coerce_optional_finite_float(getattr(sb, "spice_own", None))
        if sp_first and sp_own and sp_own >= (0.002 * sp_first * BOOST_PREP_SPICE_CLIFF_WARN_RATIO):
            warnings.append("spice_own approaching 20x->10x Speed-Up cliff")
    return sb_ok, warnings


def hub_spice_fill_pct_for_state(state: GameState) -> float:
    """Return Hub Spice fill percentage (`0.0..100.0+`), or `0.0` when unavailable."""
    normal_planets = [p for p in (state.planets or ()) if normalize_planet_type(p) == "normal"]
    hw_id = homeworld_planet_id(state)
    hub = next(
        (p for p in normal_planets if hw_id is not None and int(p.planet_id) == hw_id),
        normal_planets[0] if normal_planets else None,
    )
    if hub is None or coerce_int(hub.storage.spice, 0) <= 0:
        return 0.0
    return round(100.0 * float(hub.resources.spice) / float(hub.storage.spice), 1)


__all__ = [
    "BOOST_PREP_DURATION_HOURS",
    "BOOST_PREP_FACTOR",
    "BOOST_PREP_SPICE_CLIFF_WARN_RATIO",
    "BOOST_PREP_WAREHOUSE_MIN_ROI",
    "BoostPrepWarehouseNeed",
    "collect_boost_prep_warnings",
    "compute_boost_prep_warehouse_needs",
    "hub_spice_fill_pct_for_state",
]
