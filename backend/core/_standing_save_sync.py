"""Phase-synchronized target & speed selection for concurrent standing Imperial starbase saves."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import math
import time

from backend.core._standing_save_night import effective_night_save_windows
from backend.core.coercion import coerce_finite_float
from backend.core.coords import flight_time_factor, normalize_coords
from backend.core.escape_fuel import estimate_escape_fuel_spice
from backend.core.model import GameState, PlanetState, normalize_planet_type
from backend.core.quiet_hours import is_timestamp_in_utc_windows
from backend.core.standing_save import (
    DEFAULT_WAVE_AVOID_MARGIN_SECONDS,
    STANDING_SAVE_MAX_ALLOWED_RT_HOURS,
    STANDING_SAVE_SPEED_OPTIONS,
    STARBASE_SAVE_DEFAULT_RT_HOURS,
    _position_gap,
    estimate_starbase_round_trip_seconds,
    planet_has_active_hostile_attack,
)

STANDING_SAVE_SYNC_TIGHT_TOLERANCE_SECONDS: float = 120.0
STANDING_SAVE_SYNC_MERGE_WINDOW_SECONDS: float = 600.0
STANDING_SAVE_SYNC_FUEL_ONLY_MARKER: str = "[Sync: fuel only]"


def is_standing_save_sync_fuel_only_reason(reason: object) -> bool:
    """Return True when ``reason`` marks a longer-than-normal synced save restricted to fuel only."""
    return STANDING_SAVE_SYNC_FUEL_ONLY_MARKER in str(reason or "")


@dataclass(frozen=True)
class _SyncLegCandidate:
    planet: PlanetState
    coords: str
    speed_pct: int
    rt_seconds: float
    fuel_spice: int
    is_nearest: bool
    wave_unsafe: bool
    min_wave_gap_seconds: float | None


@dataclass(frozen=True)
class StandingSaveSyncDecision:
    """Result of phase-synchronized standing-save target and speed selection."""

    synced: bool
    target_planet: PlanetState
    speed_pct: int
    est_rt_seconds: float
    sync_mode: str = "fallback"
    gap_seconds: float = 0.0
    arrival_delta_seconds: float = 0.0
    longer_than_normal: bool = False
    wave_avoided: bool = True
    min_wave_gap_seconds: float | None = None
    sync_note: str = ""


def _fallback_sync_decision(
    nearest_target: PlanetState,
    normal_rt_s: float,
    *,
    note: str = "",
) -> StandingSaveSyncDecision:
    return StandingSaveSyncDecision(
        synced=False,
        target_planet=nearest_target,
        speed_pct=100,
        est_rt_seconds=normal_rt_s,
        sync_note=note,
    )


def _unlocked_sync_destinations(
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


def _build_leg_candidates(
    state: GameState,
    origin_coords: str,
    destinations: Sequence[tuple[PlanetState, str, bool]],
    *,
    s16_count: int,
    warp_level: int,
    max_rt_s: float,
    eff_now: float,
    clean_waves: Sequence[float],
    margin_s: float,
    available_spice: int | None,
    reserve_floor_spice: int,
    enforce_fuel_guard: bool,
) -> list[_SyncLegCandidate]:
    ships = {"s16": max(1, int(s16_count))}
    out: list[_SyncLegCandidate] = []
    for planet, dest_coords, is_near in destinations:
        fuel_s = estimate_escape_fuel_spice(
            ships, origin_coords=origin_coords, dest_coords=dest_coords, researches=state.researches
        )
        if enforce_fuel_guard and not is_near and available_spice is not None:
            if max(reserve_floor_spice, fuel_s) > available_spice:
                continue
        for pct in STANDING_SAVE_SPEED_OPTIONS:
            rt_s = estimate_starbase_round_trip_seconds(
                origin_coords, dest_coords, warp_level=warp_level, speed_pct=pct
            )
            if rt_s > max_rt_s:
                continue
            wave_gap = min(abs((eff_now + rt_s) - w) for w in clean_waves) if (clean_waves and margin_s > 0.0) else None
            out.append(
                _SyncLegCandidate(
                    planet=planet,
                    coords=dest_coords,
                    speed_pct=pct,
                    rt_seconds=rt_s,
                    fuel_spice=fuel_s,
                    is_nearest=is_near,
                    wave_unsafe=(wave_gap is not None and wave_gap <= margin_s),
                    min_wave_gap_seconds=round(wave_gap, 1) if wave_gap is not None else None,
                )
            )
    return out


def _best_k0_candidate(
    cands_b: Sequence[_SyncLegCandidate],
    *,
    rem_main_s: float,
    tol_s: float,
) -> _SyncLegCandidate | None:
    best: tuple[tuple[int, int, int, float, int, int, int], _SyncLegCandidate] | None = None
    for c_b in cands_b:
        gap = abs(c_b.rt_seconds - rem_main_s)
        if gap > tol_s:
            continue
        key = (
            0 if c_b.rt_seconds <= rem_main_s else 1,
            1 if c_b.wave_unsafe else 0,
            0 if c_b.is_nearest else 1,
            gap,
            c_b.fuel_spice,
            -c_b.speed_pct,
            int(c_b.planet.planet_id),
        )
        if best is None or key < best[0]:
            best = (key, c_b)
    return best[1] if best is not None else None


_K1Key = tuple[int, int, int, int, int, int, int, int, float, float, int, int, int, int]


def _best_k1_pair(
    cands_b: Sequence[_SyncLegCandidate],
    cands_m: Sequence[_SyncLegCandidate],
    *,
    rem_main_s: float,
    tol_s: float,
    night_windows: tuple[str, ...],
    eff_now: float,
) -> tuple[_SyncLegCandidate, _SyncLegCandidate] | None:
    best: tuple[_K1Key, _SyncLegCandidate, _SyncLegCandidate] | None = None
    lull_w = ("23:00-06:00",) if night_windows else ()
    for c_b in cands_b:
        b_bad = int(bool(night_windows and is_timestamp_in_utc_windows(night_windows, ts=eff_now + c_b.rt_seconds)))
        b_lull = int(bool(lull_w and is_timestamp_in_utc_windows(lull_w, ts=eff_now + c_b.rt_seconds)))
        for c_m in cands_m:
            target_t = rem_main_s + c_m.rt_seconds
            gap = abs(c_b.rt_seconds - target_t)
            if gap > tol_s:
                continue
            m_bad = int(bool(night_windows and is_timestamp_in_utc_windows(night_windows, ts=eff_now + target_t)))
            m_lull = int(bool(lull_w and is_timestamp_in_utc_windows(lull_w, ts=eff_now + target_t)))
            key = (
                m_bad,
                b_bad,
                m_lull,
                b_lull,
                0 if c_m.is_nearest else 1,
                0 if c_m.speed_pct == 100 else 1,
                1 if (c_b.wave_unsafe or c_m.wave_unsafe) else 0,
                0 if c_b.rt_seconds <= target_t else 1,
                max(c_b.rt_seconds, target_t),
                gap,
                c_b.fuel_spice + c_m.fuel_spice,
                -c_b.speed_pct,
                int(c_b.planet.planet_id),
                int(c_m.planet.planet_id),
            )
            if best is None or key < best[0]:
                best = (key, c_b, c_m)
    return (best[1], best[2]) if best is not None else None


def _emit_sync_decision(
    cand_b: _SyncLegCandidate,
    *,
    mode: str,
    delta_s: float,
    normal_rt_s: float,
    cand_m: _SyncLegCandidate | None = None,
) -> StandingSaveSyncDecision:
    sign = "+" if delta_s >= 0.0 else "-"
    abs_m = int(round(abs(delta_s) / 60.0))
    note = (
        f"Sync k=0 Δ{sign}{abs_m}m"
        if cand_m is None
        else f"Sync k=1 Δ{sign}{abs_m}m via {cand_m.coords}@{cand_m.speed_pct}%"
    )
    return StandingSaveSyncDecision(
        synced=True,
        target_planet=cand_b.planet,
        speed_pct=cand_b.speed_pct,
        est_rt_seconds=cand_b.rt_seconds,
        sync_mode=mode,
        gap_seconds=round(abs(delta_s), 2),
        arrival_delta_seconds=round(delta_s, 2),
        longer_than_normal=(cand_b.rt_seconds > normal_rt_s + 60.0),
        wave_avoided=not cand_b.wave_unsafe,
        min_wave_gap_seconds=cand_b.min_wave_gap_seconds,
        sync_note=note,
    )


def _select_sync_match(
    cands_b: Sequence[_SyncLegCandidate],
    cands_m: Sequence[_SyncLegCandidate],
    nearest_target: PlanetState,
    *,
    rem_main_s: float,
    normal_rt_s: float,
    tight_tol_s: float,
    merge_tol_s: float,
    night_windows: tuple[str, ...],
    eff_now: float,
    prefer_close_k0: bool,
) -> StandingSaveSyncDecision:
    if (k0_t := _best_k0_candidate(cands_b, rem_main_s=rem_main_s, tol_s=tight_tol_s)) is not None:
        return _emit_sync_decision(k0_t, mode="k0_tight", delta_s=k0_t.rt_seconds - rem_main_s, normal_rt_s=normal_rt_s)
    if prefer_close_k0 and (k0_c := _best_k0_candidate(cands_b, rem_main_s=rem_main_s, tol_s=merge_tol_s)) is not None:
        return _emit_sync_decision(k0_c, mode="k0_merge", delta_s=k0_c.rt_seconds - rem_main_s, normal_rt_s=normal_rt_s)
    if (
        k1_t := _best_k1_pair(
            cands_b, cands_m, rem_main_s=rem_main_s, tol_s=tight_tol_s, night_windows=night_windows, eff_now=eff_now
        )
    ) is not None:
        return _emit_sync_decision(
            k1_t[0],
            mode="k1_tight",
            delta_s=k1_t[0].rt_seconds - (rem_main_s + k1_t[1].rt_seconds),
            normal_rt_s=normal_rt_s,
            cand_m=k1_t[1],
        )
    if (k0_m := _best_k0_candidate(cands_b, rem_main_s=rem_main_s, tol_s=merge_tol_s)) is not None:
        return _emit_sync_decision(k0_m, mode="k0_merge", delta_s=k0_m.rt_seconds - rem_main_s, normal_rt_s=normal_rt_s)
    if (
        k1_m := _best_k1_pair(
            cands_b, cands_m, rem_main_s=rem_main_s, tol_s=merge_tol_s, night_windows=night_windows, eff_now=eff_now
        )
    ) is not None:
        return _emit_sync_decision(
            k1_m[0],
            mode="k1_merge",
            delta_s=k1_m[0].rt_seconds - (rem_main_s + k1_m[1].rt_seconds),
            normal_rt_s=normal_rt_s,
            cand_m=k1_m[1],
        )
    return _fallback_sync_decision(nearest_target, normal_rt_s)


def choose_standing_save_sync_decision(
    state: GameState,
    origin: PlanetState,
    nearest_target: PlanetState,
    *,
    main_remaining_seconds: float | None,
    docked_s16_count: int,
    in_flight_s16_count: int = 0,
    in_flight_est_rt_seconds: float | None = None,
    warp_level: int = 0,
    max_rt_hours: float = STARBASE_SAVE_DEFAULT_RT_HOURS,
    quiet_hours_utc: str = "",
    now_ts: float | None = None,
    excluded_planet_ids: frozenset[int] = frozenset(),
    available_spice: int | None = None,
    reserve_floor_spice: int = 0,
    predicted_wave_ts: Sequence[float] = (),
    avoid_margin_seconds: float = DEFAULT_WAVE_AVOID_MARGIN_SECONDS,
    tight_tolerance_seconds: float = STANDING_SAVE_SYNC_TIGHT_TOLERANCE_SECONDS,
    merge_window_seconds: float = STANDING_SAVE_SYNC_MERGE_WINDOW_SECONDS,
) -> StandingSaveSyncDecision:
    """Choose a phase-matched `(target, speed_pct)` so concurrent saves merge onto one slot cleanly."""
    origin_c = normalize_coords(str(origin.coords or "")) or str(origin.coords or "").strip()
    near_c = normalize_coords(str(nearest_target.coords or "")) or str(nearest_target.coords or "").strip()
    normal_rt_s = estimate_starbase_round_trip_seconds(origin_c, near_c, warp_level=warp_level, speed_pct=100)
    eff_now = (
        float(now_ts) if (now_ts is not None and math.isfinite(float(now_ts)) and float(now_ts) > 0.0) else time.time()
    )
    rem_main_s = coerce_finite_float(main_remaining_seconds, -1.0)
    if rem_main_s <= merge_window_seconds:
        return _fallback_sync_decision(nearest_target, normal_rt_s)
    if planet_has_active_hostile_attack(state, origin, now_ts=eff_now):
        return _fallback_sync_decision(nearest_target, normal_rt_s, note="Sync paused: hostile attack on origin")
    destinations = _unlocked_sync_destinations(state, origin, nearest_target, excluded_planet_ids=excluded_planet_ids)
    if not destinations:
        return _fallback_sync_decision(nearest_target, normal_rt_s)
    cap_h = max(
        1.0, min(STANDING_SAVE_MAX_ALLOWED_RT_HOURS, coerce_finite_float(max_rt_hours, STARBASE_SAVE_DEFAULT_RT_HOURS))
    )
    max_rt_s = max(normal_rt_s, cap_h * 3600.0)
    clean_waves = [
        float(w)
        for w in predicted_wave_ts
        if isinstance(w, (int, float)) and not isinstance(w, bool) and math.isfinite(float(w)) and float(w) > 0.0
    ]
    margin_s = max(0.0, float(avoid_margin_seconds))
    cands_b = _build_leg_candidates(
        state,
        origin_c,
        destinations,
        s16_count=docked_s16_count,
        warp_level=warp_level,
        max_rt_s=max_rt_s,
        eff_now=eff_now,
        clean_waves=clean_waves,
        margin_s=margin_s,
        available_spice=available_spice,
        reserve_floor_spice=reserve_floor_spice,
        enforce_fuel_guard=True,
    )
    if not cands_b:
        return _fallback_sync_decision(nearest_target, normal_rt_s)
    cands_m = _build_leg_candidates(
        state,
        origin_c,
        destinations,
        s16_count=max(1, in_flight_s16_count),
        warp_level=warp_level,
        max_rt_s=max_rt_s,
        eff_now=eff_now,
        clean_waves=clean_waves,
        margin_s=margin_s,
        available_spice=None,
        reserve_floor_spice=0,
        enforce_fuel_guard=False,
    )
    night_windows = effective_night_save_windows(quiet_hours_utc)
    in_flight_long = in_flight_est_rt_seconds is not None and float(in_flight_est_rt_seconds) > normal_rt_s + 60.0
    prefer_close_k0 = (in_flight_s16_count > 0 and docked_s16_count > in_flight_s16_count) or in_flight_long
    return _select_sync_match(
        cands_b,
        cands_m,
        nearest_target,
        rem_main_s=rem_main_s,
        normal_rt_s=normal_rt_s,
        tight_tol_s=tight_tolerance_seconds,
        merge_tol_s=merge_window_seconds,
        night_windows=night_windows,
        eff_now=eff_now,
        prefer_close_k0=prefer_close_k0,
    )


__all__ = [
    "STANDING_SAVE_SYNC_FUEL_ONLY_MARKER",
    "STANDING_SAVE_SYNC_MERGE_WINDOW_SECONDS",
    "STANDING_SAVE_SYNC_TIGHT_TOLERANCE_SECONDS",
    "StandingSaveSyncDecision",
    "choose_standing_save_sync_decision",
    "is_standing_save_sync_fuel_only_reason",
]
