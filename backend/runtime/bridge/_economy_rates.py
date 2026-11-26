"""Economy-rate cache merge, partial passive-ticker preservation, and smelting-slope auto-heal."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
import math
import threading
from weakref import WeakKeyDictionary

from backend.core import catalog as game_data
from backend.core.model import GameState, PlanetState, normalize_planet_type
from backend.runtime.bridge._context import BridgeContext

_MIN_CONTRADICT_DT_S: float = 5.0
_MIN_SLOPE_DT_S: float = 15.0
_MAX_SLOPE_DT_S: float = 1800.0
_MIN_HEAL_STREAK: int = 2
_MAX_CATALOG_RATE_MULT: float = 2.0
_RATE_RATIO_MIN: float = 0.5
_RATE_RATIO_MAX: float = 2.0


@dataclass
class _MetalSlopeSample:
    ts: float
    metal: int
    b2_lvl: int
    streak: int = 0
    last_rate_per_hr: float = 0.0


@dataclass
class _EconomyRatesRuntime:
    last_synced_exec_rates: dict[int, dict[str, int]] = field(default_factory=dict)
    metal_samples: dict[int, _MetalSlopeSample] = field(default_factory=dict)


_ECON_LOCK = threading.Lock()
_ECON_BY_CTX: WeakKeyDictionary[BridgeContext, _EconomyRatesRuntime] = WeakKeyDictionary()


def _econ_rt(ctx: BridgeContext) -> _EconomyRatesRuntime:
    with _ECON_LOCK:
        rt = _ECON_BY_CTX.get(ctx)
        if rt is None:
            rt = _EconomyRatesRuntime()
            _ECON_BY_CTX[ctx] = rt
        return rt


def _is_passive_r2_only(rates: Mapping[str, int]) -> bool:
    return len(rates) == 1 and "resource2" in rates


def _max_smelting_rate_per_hr(state: GameState, planet: PlanetState) -> float | None:
    if normalize_planet_type(planet) in ("asteroid", "raid"):
        return None
    b2_lvl = planet.building_level(2)
    if b2_lvl < 1:
        return None
    e_prod = max(0, int(planet.energy.produced))
    e_used = max(0, int(planet.energy.used))
    if e_prod <= 0:
        return None
    raw_speed = state.speedup_factor
    if not isinstance(raw_speed, (int, float)) or isinstance(raw_speed, bool):
        return None
    speedup = float(raw_speed)
    if not math.isfinite(speedup) or speedup <= 0.0:
        return None
    prod_ratio = min(1.0, e_prod / e_used) if (e_used > 0 and e_prod < e_used) else 1.0
    base = float(game_data.mine_production_per_hour(2, b2_lvl)) * speedup * prod_ratio
    return base if (math.isfinite(base) and base > 0.0) else None


def _observe_metal_slope(
    rt: _EconomyRatesRuntime,
    state: GameState,
    planet: PlanetState,
    *,
    obs_ts: float,
) -> tuple[bool, bool]:
    """Track server `metal` deltas; return `(smelting_this_tick, ready_to_heal_after_2_ticks)`."""
    pid = int(planet.planet_id)
    max_rate = _max_smelting_rate_per_hr(state, planet)
    if obs_ts <= 0.0 or max_rate is None:
        rt.metal_samples.pop(pid, None)
        return False, False
    b2_lvl = planet.building_level(2)
    curr_metal = max(0, int(planet.resources.metal))
    prev = rt.metal_samples.get(pid)
    if prev is None or prev.b2_lvl != b2_lvl or obs_ts < prev.ts:
        rt.metal_samples[pid] = _MetalSlopeSample(ts=obs_ts, metal=curr_metal, b2_lvl=b2_lvl)
        return False, False
    dt = obs_ts - prev.ts
    if dt < _MIN_CONTRADICT_DT_S:
        return False, False
    if dt > _MAX_SLOPE_DT_S:
        rt.metal_samples[pid] = _MetalSlopeSample(ts=obs_ts, metal=curr_metal, b2_lvl=b2_lvl)
        return False, False
    delta = curr_metal - prev.metal
    min_rate = max(1.0, min(500.0, max_rate * 0.02))
    upper_rate = max_rate * _MAX_CATALOG_RATE_MULT
    rate_hr = (delta / dt) * 3600.0 if delta > 0 else 0.0
    plausible_smelt = delta > 0 and min_rate <= rate_hr <= upper_rate
    if dt < _MIN_SLOPE_DT_S:
        return plausible_smelt, False
    if plausible_smelt:
        if prev.streak >= 1 and prev.last_rate_per_hr > 0.0:
            ratio = rate_hr / prev.last_rate_per_hr
            new_streak = (prev.streak + 1) if (_RATE_RATIO_MIN <= ratio <= _RATE_RATIO_MAX) else 1
        else:
            new_streak = 1
        rt.metal_samples[pid] = _MetalSlopeSample(
            ts=obs_ts,
            metal=curr_metal,
            b2_lvl=b2_lvl,
            streak=new_streak,
            last_rate_per_hr=rate_hr,
        )
        return True, new_streak >= _MIN_HEAL_STREAK
    rt.metal_samples[pid] = _MetalSlopeSample(ts=obs_ts, metal=curr_metal, b2_lvl=b2_lvl)
    return False, False


def _sync_new_executor_rates(ctx: BridgeContext, rt: _EconomyRatesRuntime) -> None:
    try:
        exec_rates = ctx.live_executor.last_economy_rates
    except AttributeError:
        exec_rates = {}
    for raw_pid, rates in (exec_rates or {}).items():
        if not rates:
            continue
        pid = int(raw_pid)
        clean = {str(k): int(v) for k, v in rates.items()}
        if pid not in ctx.economy_rates or clean != rt.last_synced_exec_rates.get(pid):
            ctx.economy_rates[pid] = dict(clean)
            rt.last_synced_exec_rates[pid] = dict(clean)


def _merge_passive_r2_rate(
    prev_cached: Mapping[str, int] | None,
    incoming_r2: int,
    *,
    smelting_now: bool,
) -> dict[str, int]:
    merged = dict(prev_cached) if prev_cached else {}
    prev_r2 = int(merged.get("resource2", 0)) if "resource2" in merged else None
    if incoming_r2 == 0:
        if prev_r2 is not None and prev_r2 > 0 and smelting_now:
            return merged
        merged["resource2"] = 0
        return merged
    if prev_r2 is None or prev_r2 <= 0:
        merged["resource2"] = incoming_r2
    return merged


def merge_economy_rates_with_heal(ctx: BridgeContext, state: GameState) -> tuple[GameState, bool]:
    """Merge cached, executor, and passive economy rates onto `state` and auto-heal smelting caches."""
    rt = _econ_rt(ctx)
    raw_ts = state.timestamp
    obs_ts = (
        float(raw_ts)
        if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and math.isfinite(raw_ts) and raw_ts > 0.0
        else 0.0
    )
    changed = False
    updated_planets: list[PlanetState] = []
    reprojecting_cached = state is ctx.last_state or state is ctx.last_recorded_state_obj
    with _ECON_LOCK:
        _sync_new_executor_rates(ctx, rt)
        for planet in state.planets:
            pid = planet.planet_id
            prev_cached = ctx.economy_rates.get(pid)
            if reprojecting_cached:
                if prev_cached is not None and prev_cached != planet.economy_rates:
                    changed = True
                    updated_planets.append(replace(planet, economy_rates=dict(prev_cached)))
                else:
                    updated_planets.append(planet)
                continue
            smelting_now, ready_to_heal = _observe_metal_slope(rt, state, planet, obs_ts=obs_ts)
            if planet.economy_rates:
                if _is_passive_r2_only(planet.economy_rates):
                    inc_r2 = max(0, min(100, int(planet.economy_rates["resource2"])))
                    new_rates = _merge_passive_r2_rate(prev_cached, inc_r2, smelting_now=smelting_now)
                else:
                    new_rates = dict(planet.economy_rates)
                    if int(new_rates.get("resource2", 100)) == 0 and pid in rt.metal_samples:
                        rt.metal_samples[pid].streak = 0
                ctx.economy_rates[pid] = dict(new_rates)
                if ctx.db is not None and prev_cached != new_rates:
                    ctx.db.save_economy_rates(pid, planet.coords, new_rates)
                if new_rates != planet.economy_rates:
                    changed = True
                    updated_planets.append(replace(planet, economy_rates=dict(new_rates)))
                else:
                    updated_planets.append(planet)
            elif pid in ctx.economy_rates:
                cached = dict(ctx.economy_rates[pid])
                if int(cached.get("resource2", 100)) == 0 and ready_to_heal:
                    healed = {**cached, "resource2": 100}
                    ctx.economy_rates[pid] = dict(healed)
                    if ctx.db is not None:
                        ctx.db.save_economy_rates(pid, planet.coords, healed)
                    if pid in rt.metal_samples:
                        rt.metal_samples[pid].streak = 0
                    cached = healed
                changed = True
                updated_planets.append(replace(planet, economy_rates=cached))
            else:
                updated_planets.append(planet)
    out_state = replace(state, planets=tuple(updated_planets)) if changed else state
    return out_state, changed
