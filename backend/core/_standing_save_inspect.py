"""In-flight starbase SAVE inspection and leg resolution helpers for the planner."""

from __future__ import annotations

from dataclasses import dataclass

from backend.core._inflight import parse_ship_counts_text
from backend.core._standing_save_night import choose_standing_save_night_decision
from backend.core._standing_save_sync import (
    STANDING_SAVE_SYNC_MERGE_WINDOW_SECONDS,
    choose_standing_save_sync_decision,
)
from backend.core.coercion import coerce_finite_float, coerce_optional_finite_float
from backend.core.coords import normalize_coords
from backend.core.model import GameState, PlanetState
from backend.core.quiet_hours import NIGHT_CHECK_LULL_WINDOW_UTC, is_timestamp_in_utc_windows
from backend.core.standing_save import choose_standing_save_speed_decision, estimate_starbase_round_trip_seconds
from backend.core.wave_predict import predict_next_hostile_wave_timestamps


@dataclass(frozen=True)
class InFlightStarbaseSaveInfo:
    """Aggregated in-flight `s16` SAVE flight count and soonest return timing for a planet."""

    count: int
    soonest_ret_s: float | None
    soonest_s16_count: int
    soonest_est_rt_s: float | None


def inspect_in_flight_starbase_saves(
    state: GameState,
    planet: PlanetState,
    *,
    ref_now: float,
) -> InFlightStarbaseSaveInfo:
    """Inspect active `s16` SAVE flights originating from `planet` without extra page views."""
    p_coords = normalize_coords(str(planet.coords or ""))
    if not p_coords:
        return InFlightStarbaseSaveInfo(count=0, soonest_ret_s=None, soonest_s16_count=0, soonest_est_rt_s=None)
    count = 0
    soonest_ret: float | None = None
    soonest_s16 = 0
    soonest_rt: float | None = None
    for q in state.active_queues or ():
        if str(q.category or "").strip().lower() != "fleet" or bool(getattr(q, "hostile", False)):
            continue
        if normalize_coords(str(q.origin_coords or "")) != p_coords:
            continue
        name_s = str(q.name or "")
        name_l = name_s.strip().lower()
        det = str(q.detail or "")
        det_l = det.strip().lower()
        if det_l.startswith(("shipyard", "weapons factory")) or ("save" not in name_l and "escape" not in name_l):
            continue
        s16_qty = parse_ship_counts_text(det).get("s16", 0)
        if s16_qty <= 0:
            continue
        count += 1
        rem_s: float | None = None
        est_rt_s: float | None = None
        if "↩" in name_s or det_l.startswith("returning"):
            fin_ts = coerce_optional_finite_float(q.finish_ts, None)
            if fin_ts is not None and fin_ts > 0.0:
                rem_s = max(0.0, fin_ts - ref_now)
            elif q.remaining_seconds is not None:
                rem_s = max(0.0, coerce_finite_float(q.remaining_seconds, 0.0))
        else:
            fin_ts = coerce_optional_finite_float(q.finish_ts, None)
            ret_fin = coerce_optional_finite_float(getattr(q, "return_finish_ts", None), None)
            if ret_fin is not None and ret_fin > 0.0:
                rem_s = max(0.0, ret_fin - ref_now)
                if fin_ts is not None and fin_ts > 0.0 and ret_fin > fin_ts:
                    est_rt_s = round(2.0 * (ret_fin - fin_ts), 2)
        if rem_s is not None and (soonest_ret is None or rem_s < soonest_ret):
            soonest_ret = rem_s
            soonest_s16 = s16_qty
            soonest_rt = est_rt_s
    return InFlightStarbaseSaveInfo(
        count=count,
        soonest_ret_s=soonest_ret,
        soonest_s16_count=soonest_s16,
        soonest_est_rt_s=soonest_rt,
    )


def resolve_standing_save_plan_leg(
    state: GameState,
    planet: PlanetState,
    nearest_target: PlanetState,
    *,
    p_coords: str,
    docked_s16: int,
    in_flight: InFlightStarbaseSaveInfo,
    warp_lvl: int,
    target_rt_h: float,
    quiet_window: str,
    ref_now: float,
    locked_planet_ids: frozenset[int],
    res_spice: int,
    min_spice: int,
    max_slots_per_planet: int = 2,
    merge_window_seconds: float = STANDING_SAVE_SYNC_MERGE_WINDOW_SECONDS,
) -> tuple[PlanetState, int, float, str, bool]:
    """Resolve `(target_planet, speed_pct, est_rt_s, note, sync_fuel_only)` for a planet's standing save."""
    near_coords = normalize_coords(str(nearest_target.coords or "")) or str(nearest_target.coords or "").strip()
    if in_flight.count >= max_slots_per_planet or (
        in_flight.count > 0 and in_flight.soonest_ret_s is not None and in_flight.soonest_ret_s <= merge_window_seconds
    ):
        rt_100 = estimate_starbase_round_trip_seconds(p_coords, near_coords, warp_level=warp_lvl, speed_pct=100)
        return nearest_target, 100, rt_100, "", False
    predicted_waves, _cadence_s = predict_next_hostile_wave_timestamps(
        state, planet, now_ts=ref_now, horizon_seconds=48.0 * 3600.0
    )
    night_dec = choose_standing_save_night_decision(
        state,
        planet,
        nearest_target,
        docked_s16_count=docked_s16,
        warp_level=warp_lvl,
        max_rt_hours=target_rt_h,
        quiet_hours_utc=quiet_window,
        now_ts=ref_now,
        excluded_planet_ids=locked_planet_ids,
        available_spice=res_spice,
        reserve_floor_spice=min_spice,
        predicted_wave_ts=predicted_waves,
    )
    if in_flight.count == 1:
        sync_dec = choose_standing_save_sync_decision(
            state,
            planet,
            nearest_target,
            main_remaining_seconds=in_flight.soonest_ret_s,
            docked_s16_count=docked_s16,
            in_flight_s16_count=in_flight.soonest_s16_count,
            in_flight_est_rt_seconds=in_flight.soonest_est_rt_s,
            warp_level=warp_lvl,
            max_rt_hours=target_rt_h,
            quiet_hours_utc=quiet_window,
            now_ts=ref_now,
            excluded_planet_ids=locked_planet_ids,
            available_spice=res_spice,
            reserve_floor_spice=min_spice,
            predicted_wave_ts=predicted_waves,
            merge_window_seconds=merge_window_seconds,
        )
        sync_in_lull = is_timestamp_in_utc_windows((NIGHT_CHECK_LULL_WINDOW_UTC,), ts=ref_now + sync_dec.est_rt_seconds)
        night_clears_lull = night_dec is not None and not is_timestamp_in_utc_windows(
            (NIGHT_CHECK_LULL_WINDOW_UTC,), ts=ref_now + night_dec.est_rt_seconds
        )
        if sync_dec.synced and not (sync_in_lull and night_clears_lull):
            note = sync_dec.sync_note
            if not sync_dec.wave_avoided:
                note = f"{note}; no wave-safe step in range" if note else "no wave-safe step in range"
            return (
                sync_dec.target_planet,
                sync_dec.speed_pct,
                sync_dec.est_rt_seconds,
                note,
                bool(sync_dec.longer_than_normal),
            )
        if night_dec is None:
            return (
                sync_dec.target_planet,
                sync_dec.speed_pct,
                sync_dec.est_rt_seconds,
                sync_dec.sync_note,
                False,
            )
    if night_dec is not None:
        note = night_dec.note
        if not night_dec.wave_avoided:
            note = f"{note}; no wave-safe step in range" if note else "no wave-safe step in range"
        return night_dec.target_planet, night_dec.speed_pct, night_dec.est_rt_seconds, note, False
    speed_dec = choose_standing_save_speed_decision(
        p_coords,
        near_coords,
        warp_level=warp_lvl,
        target_rt_hours=target_rt_h,
        quiet_hours_utc=quiet_window,
        now_ts=ref_now,
        predicted_wave_ts=predicted_waves,
    )
    return nearest_target, speed_dec.speed_pct, speed_dec.est_rt_seconds, speed_dec.wave_note, False


__all__ = [
    "InFlightStarbaseSaveInfo",
    "inspect_in_flight_starbase_saves",
    "resolve_standing_save_plan_leg",
]
