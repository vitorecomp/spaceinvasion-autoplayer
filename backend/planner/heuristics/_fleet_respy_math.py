"""Shared precomputed ship-table, flight-time, fuel, and spy-budget helpers for spy/respy fast paths."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import ship_effective_speed
from backend.combat.simulator import unit_combat_score
from backend.combat.specs import fleeter_fuel_multiplier, fleeter_inactive_speed_multiplier
from backend.core.catalog import SHIP_SLUG_BY_KEY, cap_json_int, resolve_unit, safe_finite_float, safe_int
from backend.core.coords import extract_coords_parts, flight_distance_parts, flight_time_factor_parts
from backend.core.escape_fuel import ESCAPE_FUEL_DISTANCE_DIVISOR
from backend.core.flight_math import FLIGHT_SECONDS_SCALE
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int
from backend.planner.heuristics._fleet_raid_prep import _SQRT_3000, _RaidShipTable


def fleet_stats_local(ships: Mapping[str, int], tbl: _RaidShipTable) -> tuple[float, float, int, float]:
    """Return `(atk_power, stealth_strike, cargo_cap, slowest_sqrt_speed)` from a precomputed `_RaidShipTable`."""
    atk_p, stl_p, cap, slow_spd, slow_sqrt = 0.0, 0.0, 0, 0.0, _SQRT_3000
    for k, n in ships.items():
        atk_p += n * tbl.power[k]
        stl_p += n * tbl.stealth[k]
        cap += n * tbl.cargo[k]
        if (spd := tbl.speed[k]) > 0.0 and (slow_spd == 0.0 or spd < slow_spd):
            slow_spd, slow_sqrt = spd, tbl.sqrt_speed[k]
    return atk_p, stl_p, cap, slow_sqrt


def build_unweighted_ship_table(
    researches: Mapping[str, object] | None,
    *,
    plunder_pct: int,
    safety_margin: float,
    allow_starbases: bool,
    specs: Mapping[str, object] | None = None,
) -> _RaidShipTable:
    """Precompute unweighted per-ship cargo, speed, combat power, stealth, and fuel for `researches` & `specs`."""
    res = researches if isinstance(researches, Mapping) else {}
    atk, shd, dfn = (max(0, safe_int(res.get(k, 0), 0)) for k in ("r8", "r9", "r10"))
    cargo, speed, sqrt_speed, power, stealth, base_fuel = {}, {}, {}, {}, {}, {}
    for key, slug in SHIP_SLUG_BY_KEY.items():
        cargo[key] = fleet_cargo_capacity({key: 1})
        spd = ship_effective_speed(key, res, specs=specs)
        speed[key], sqrt_speed[key] = spd, (math.sqrt(spd) if spd > 0.0 else _SQRT_3000)
        power[key], stealth[key] = unit_combat_score("ships", {key: 1}, atk_lvl=atk, shd_lvl=shd, def_lvl=dfn)
        info = resolve_unit("ships", slug)
        stats = info.get("stats") if isinstance(info, Mapping) else None
        base_fuel[key] = max(0, safe_int(stats.get("fuel", 0), 0)) if isinstance(stats, Mapping) else 0
    raw_m = safe_finite_float(safety_margin, 1.4)
    return _RaidShipTable(
        plunder_pct=plunder_pct,
        safety_margin=raw_m if (math.isfinite(raw_m) and raw_m >= 0.0) else 1.4,
        weights=None,
        allow_starbases=allow_starbases,
        cargo=cargo,
        speed=speed,
        sqrt_speed=sqrt_speed,
        power=power,
        stealth=stealth,
        base_fuel=base_fuel,
        inactive_sqrt_mult=math.sqrt(fleeter_inactive_speed_multiplier(specs)),
        fuel_multiplier=fleeter_fuel_multiplier(specs),
    )


def min_flight_times_from_parts(
    origin_parts: Sequence[tuple[int, int, int] | None], target_coords: str, *, sqrt_speed: float
) -> tuple[float, float]:
    """Exact fast equivalent of `min_flight_times_seconds` using pre-parsed origins and sqrt speed."""
    t_parts = extract_coords_parts(target_coords)
    best_factor = min(flight_time_factor_parts(op, t_parts) for op in origin_parts)
    best_out = round(max(1.0, FLIGHT_SECONDS_SCALE * best_factor / sqrt_speed), 2)
    return best_out, round(2.0 * best_out, 2)


def s10_rt_seconds_fast(
    probe_origin_parts: tuple[int, int, int] | None, target_coords: str, *, s10_sqrt_speed: float
) -> float:
    """Exact fast equivalent of `estimate_fleet_flight_seconds(probe, target, {'s10': 1}, round_trip=True)`."""
    factor = flight_time_factor_parts(probe_origin_parts, extract_coords_parts(target_coords))
    return round(max(1.0, 2.0 * (FLIGHT_SECONDS_SCALE * factor / s10_sqrt_speed)), 2)


def estimate_fuel_parts(
    ships: Mapping[str, int],
    orig_parts: tuple[int, int, int] | None,
    orig_ok: bool,
    dest_parts: tuple[int, int, int] | None,
    dest_ok: bool,
    tbl: _RaidShipTable,
) -> int:
    """Exact fast equivalent of `estimate_escape_fuel_spice` using pre-parsed coords and `_RaidShipTable`."""
    if not ships:
        return 0
    fd_div = (
        flight_distance_parts(orig_parts, dest_parts) if (orig_ok and dest_ok) else 1000.0
    ) / ESCAPE_FUEL_DISTANCE_DIVISOR
    f_mult = tbl.fuel_multiplier
    if len(ships) == 1:
        sk, qty = next(iter(ships.items()))
        if qty <= 0 or sk == "s9" or (bf := tbl.base_fuel.get(sk, 0)) <= 0:
            return 0
        total = float(qty) * float(bf) * fd_div * f_mult
        return int(cap_json_int(math.ceil(total))) if (math.isfinite(total) and total > 0.0) else 0
    v_fleet = 0.0
    for sk, qty in ships.items():
        if qty > 0 and sk != "s9":
            eff = spd if (spd := tbl.speed.get(sk, 0.0)) > 0.0 else 1.0
            if v_fleet == 0.0 or eff < v_fleet:
                v_fleet = eff
    if v_fleet == 0.0:
        return 0
    total = 0.0
    for sk, qty in ships.items():
        if qty > 0 and sk != "s9" and (bf := tbl.base_fuel.get(sk, 0)) > 0:
            eff = spd if (spd := tbl.speed.get(sk, 0.0)) > 0.0 else 1.0
            total += float(qty) * float(bf) * fd_div * (v_fleet / eff)
    total *= f_mult
    return int(cap_json_int(math.ceil(total))) if (math.isfinite(total) and total > 0.0) else 0


def extract_spy_budget_counts(stats_sources: Sequence[Mapping[str, object]]) -> tuple[int, int, int]:
    """Extract `(unspied_24h, respy_24h, discovery_spies_1h)` from telemetry sources."""
    for src in stats_sources:
        raw_budget = src.get("spy_budget_24h")
        if isinstance(raw_budget, Mapping):
            return (
                max(0, _safe_strategy_int(raw_budget.get("unspied", raw_budget.get("unspied_24h", 0)), 0)),
                max(0, _safe_strategy_int(raw_budget.get("respy", raw_budget.get("respy_24h", 0)), 0)),
                max(0, _safe_strategy_int(raw_budget.get("discovery_spies_1h", 0), 0)),
            )
    return 0, 0, 0


def extract_discovery_refusal_state(
    stats_sources: Sequence[Mapping[str, object]], *, ref_now: float
) -> tuple[bool, float, int]:
    """Extract `(paused, paused_until_ts, consecutive_refusals)` for discovery refusal cooldowns."""
    for src in stats_sources:
        raw_state = src.get("discovery_refusal_state")
        if not isinstance(raw_state, Mapping):
            continue
        hour_end = _safe_strategy_float(raw_state.get("utc_hour_end"), 0.0)
        if hour_end > 0.0 and ref_now >= hour_end:
            return False, 0.0, 0
        return (
            bool(raw_state.get("paused", False)),
            _safe_strategy_float(raw_state.get("paused_until_ts"), 0.0),
            max(0, _safe_strategy_int(raw_state.get("consecutive_refusals"), 0)),
        )
    return False, 0.0, 0


__all__ = [
    "build_unweighted_ship_table",
    "estimate_fuel_parts",
    "extract_discovery_refusal_state",
    "extract_spy_budget_counts",
    "fleet_stats_local",
    "min_flight_times_from_parts",
    "s10_rt_seconds_fast",
]
