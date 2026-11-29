"""Night-lull and operator-quiet-hours standing starbase SAVE selector (`night-save`)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import math
import time

from backend.core.coercion import coerce_finite_float
from backend.core.coords import flight_time_factor, normalize_coords
from backend.core.escape_fuel import estimate_escape_fuel_spice
from backend.core.model import GameState, PlanetState, normalize_planet_type
from backend.core.quiet_hours import (
    NIGHT_CHECK_LULL_WINDOW_UTC,
    NIGHT_SAVE_LEAD_SECONDS,
    is_in_night_save_window,
    is_timestamp_in_utc_windows,
)
from backend.core.standing_save import (
    DEFAULT_WAVE_AVOID_MARGIN_SECONDS,
    STANDING_SAVE_MAX_ALLOWED_RT_HOURS,
    STANDING_SAVE_SPEED_OPTIONS,
    STARBASE_SAVE_DEFAULT_RT_HOURS,
    _position_gap,
    estimate_starbase_round_trip_seconds,
    planet_has_active_hostile_attack,
)


@dataclass(frozen=True)
class NightSaveDecision:
    """Selected target, speed step, and night/quiet avoidance result for a standing SAVE leg."""

    night_active: bool
    target_planet: PlanetState
    speed_pct: int
    est_rt_seconds: float
    avoids_window: bool
    wave_avoided: bool = True
    note: str = ""


def effective_night_save_windows(quiet_hours_utc: str = "") -> tuple[str, ...]:
    """Return `operator_quiet_hours_utc` UNION the `23:00-06:00 UTC` anti-bot check lull."""
    q = str(quiet_hours_utc or "").strip()
    return (NIGHT_CHECK_LULL_WINDOW_UTC, q) if q else (NIGHT_CHECK_LULL_WINDOW_UTC,)


def _unlocked_night_destinations(
    state: GameState,
    origin: PlanetState,
    nearest_target: PlanetState,
    *,
    excluded_planet_ids: frozenset[int],
) -> list[tuple[PlanetState, str, bool]]:
    norm_orig = normalize_coords(str(origin.coords or ""))
    orig_pid = int(origin.planet_id)
    near_pid = int(nearest_target.planet_id)
    ranked: list[tuple[int, float, int, int, int, PlanetState, str, bool]] = []
    for planet in state.planets or ():
        pid = int(planet.planet_id)
        if pid == orig_pid or pid in excluded_planet_ids:
            continue
        norm_c = normalize_coords(str(planet.coords or ""))
        if not norm_c or (norm_orig and norm_c == norm_orig):
            continue
        is_near = pid == near_pid
        factor = flight_time_factor(norm_orig or origin.coords, norm_c)
        pos_gap = _position_gap(norm_orig, norm_c) if norm_orig else 999
        type_rank = 0 if normalize_planet_type(planet) == "normal" else 1
        ranked.append((0 if is_near else 1, factor, pos_gap, type_rank, pid, planet, norm_c, is_near))
    ranked.sort(key=lambda item: item[:5])
    return [(item[5], item[6], item[7]) for item in ranked]


def choose_standing_save_night_decision(
    state: GameState,
    origin: PlanetState,
    nearest_target: PlanetState,
    *,
    docked_s16_count: int = 1,
    warp_level: int = 0,
    max_rt_hours: float = STARBASE_SAVE_DEFAULT_RT_HOURS,
    quiet_hours_utc: str = "",
    now_ts: float | None = None,
    excluded_planet_ids: frozenset[int] = frozenset(),
    available_spice: int | None = None,
    reserve_floor_spice: int = 0,
    predicted_wave_ts: Sequence[float] = (),
    avoid_margin_seconds: float = DEFAULT_WAVE_AVOID_MARGIN_SECONDS,
    lead_seconds: float = NIGHT_SAVE_LEAD_SECONDS,
) -> NightSaveDecision | None:
    """When inside (or <=2h before) quiet+night lull, pick the longest capped leg avoiding return into it."""
    eff_now = (
        float(now_ts) if (now_ts is not None and math.isfinite(float(now_ts)) and float(now_ts) > 0.0) else time.time()
    )
    windows = effective_night_save_windows(quiet_hours_utc)
    if not is_in_night_save_window(windows, now_ts=eff_now, lead_seconds=lead_seconds):
        return None
    if planet_has_active_hostile_attack(state, origin, now_ts=eff_now):
        return None

    origin_c = normalize_coords(str(origin.coords or "")) or str(origin.coords or "").strip()
    near_c = normalize_coords(str(nearest_target.coords or "")) or str(nearest_target.coords or "").strip()
    normal_rt_s = estimate_starbase_round_trip_seconds(origin_c, near_c, warp_level=warp_level, speed_pct=100)
    cap_h = max(
        1.0, min(STANDING_SAVE_MAX_ALLOWED_RT_HOURS, coerce_finite_float(max_rt_hours, STARBASE_SAVE_DEFAULT_RT_HOURS))
    )
    max_rt_s = max(normal_rt_s, cap_h * 3600.0)
    destinations = _unlocked_night_destinations(
        state, origin, nearest_target, excluded_planet_ids=excluded_planet_ids
    ) or [(nearest_target, near_c, True)]

    clean_waves = [
        float(w)
        for w in predicted_wave_ts
        if isinstance(w, (int, float)) and not isinstance(w, bool) and math.isfinite(float(w)) and float(w) > 0.0
    ]
    margin_s = max(0.0, float(avoid_margin_seconds))
    ships = {"s16": max(1, int(docked_s16_count))}
    best: (
        tuple[
            tuple[int, int, int, float, int, int, int, int],
            PlanetState,
            int,
            float,
            bool,
            bool,
        ]
        | None
    ) = None

    for dest, dest_c, is_near in destinations:
        fuel_s = estimate_escape_fuel_spice(
            ships, origin_coords=origin_c, dest_coords=dest_c, researches=state.researches
        )
        if not is_near and available_spice is not None and max(reserve_floor_spice, fuel_s) > available_spice:
            continue
        for pct in STANDING_SAVE_SPEED_OPTIONS:
            rt_s = estimate_starbase_round_trip_seconds(origin_c, dest_c, warp_level=warp_level, speed_pct=pct)
            if rt_s > max_rt_s:
                continue
            land_ts = eff_now + rt_s
            avoids_win = not is_timestamp_in_utc_windows(windows, ts=land_ts)
            avoids_lull = not is_timestamp_in_utc_windows((NIGHT_CHECK_LULL_WINDOW_UTC,), ts=land_ts)
            wave_gap = min(abs(land_ts - w) for w in clean_waves) if (clean_waves and margin_s > 0.0) else None
            wave_ok = wave_gap is None or wave_gap > margin_s
            key = (
                0 if avoids_win else 1,
                0 if avoids_lull else 1,
                0 if wave_ok else 1,
                -rt_s,
                0 if is_near else 1,
                fuel_s,
                -pct,
                int(dest.planet_id),
            )
            if best is None or key < best[0]:
                best = (key, dest, pct, rt_s, avoids_win, wave_ok)

    if best is None:
        return None
    _k, dest, pct, rt_s, avoids_win, wave_ok = best
    note = "Night lull hold (returns after window)" if avoids_win else "Night lull hold (max capped leg)"
    return NightSaveDecision(
        night_active=True,
        target_planet=dest,
        speed_pct=pct,
        est_rt_seconds=rt_s,
        avoids_window=avoids_win,
        wave_avoided=wave_ok,
        note=note,
    )


__all__ = [
    "NightSaveDecision",
    "choose_standing_save_night_decision",
    "effective_night_save_windows",
]
