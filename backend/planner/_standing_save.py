"""Standing Imperial starbase (`s16`) P1 invisible `SAVE` flight planner."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import time

from backend.combat.flight import format_flight_duration
from backend.combat.fuel import estimate_escape_fuel_spice
from backend.core._inflight import parse_ship_counts_text
from backend.core.coercion import coerce_finite_float, coerce_int, fmt_compact_int
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import (
    DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS,
    effective_non_escape_slots,
    escape_hold_target_label,
    order_escape_planets,
    plan_ready_escape_targets,
    resolve_hostile_locked_planet_ids,
    resolve_starbase_hub_planet_id,
    starbase_count,
)
from backend.core.model import GameState, PlanetState, PlannedAction, Resources, count_in_flight_fleets_for_planet
from backend.core.save_cargo import format_save_rt_note
from backend.core.standing_save import (
    STANDING_SAVE_MARKER,
    STANDING_SAVE_REASON_PREFIX,
    STARBASE_SAVE_DEFAULT_MIN_DOCKED,
    STARBASE_SAVE_DEFAULT_RT_HOURS,
    choose_standing_save_speed_decision,
    estimate_starbase_round_trip_seconds,
    format_escape_ships_note,
    format_escape_speed_note,
    pick_nearest_own_save_target,
)
from backend.core.wave_predict import predict_next_hostile_wave_timestamps
from backend.planner.eta import estimate_planet_hourly_economy

STANDING_SAVE_MAX_SLOTS_PER_PLANET: int = 2
STANDING_SAVE_MERGE_WINDOW_SECONDS: float = 600.0


def _resolve_now_ts(state: GameState, now_ts: float | None) -> float:
    if now_ts is not None:
        val = coerce_finite_float(now_ts, 0.0)
        if val > 0.0:
            return val
    st_ts = coerce_finite_float(getattr(state, "timestamp", 0.0), 0.0)
    if st_ts > 0.0:
        return st_ts
    return time.time()


def _prepared_save_planet_ids(
    state: GameState,
    existing_plan: Sequence[PlannedAction],
    *,
    ref_now: float,
) -> set[int]:
    prepared: set[int] = {
        int(act.planet_id)
        for act in (existing_plan or ())
        if str(act.kind or "").strip().upper() == "ESCAPE_FLIGHT" and int(act.planet_id) > 0
    }
    p0_targets, _has_attack = plan_ready_escape_targets(state, now_ts=ref_now)
    for target_planet, _alert, launch_now in p0_targets:
        if launch_now:
            prepared.add(int(target_planet.planet_id))
    return prepared


def _resolve_phys_slots(
    state: GameState,
    planet: PlanetState,
    fleet_slot_limits: Mapping[int, int] | None,
) -> int:
    if isinstance(fleet_slot_limits, Mapping) and planet.planet_id in fleet_slot_limits:
        return max(1, coerce_int(fleet_slot_limits[planet.planet_id], 1))
    from backend.planner.heuristics._fleet_slot_limits import fleet_slot_limit

    return max(1, fleet_slot_limit(state, planet))


def _in_flight_starbase_saves_for_planet(
    state: GameState,
    planet: PlanetState,
    *,
    ref_now: float,
) -> tuple[int, float | None]:
    """Return `(active_save_count, soonest_returning_seconds)` for `s16` SAVE flights from `planet`."""
    p_coords = normalize_coords(str(planet.coords or ""))
    if not p_coords:
        return 0, None
    count = 0
    soonest_ret: float | None = None
    for q in state.active_queues or ():
        if str(q.category or "").strip().lower() != "fleet" or bool(getattr(q, "hostile", False)):
            continue
        if normalize_coords(str(q.origin_coords or "")) != p_coords:
            continue
        name_l = str(q.name or "").strip().lower()
        det = str(q.detail or "")
        det_l = det.strip().lower()
        if det_l.startswith(("shipyard", "weapons factory")):
            continue
        if "save" not in name_l and "escape" not in name_l:
            continue
        if parse_ship_counts_text(det).get("s16", 0) <= 0:
            continue
        count += 1
        is_returning = "↩" in str(q.name or "") or det_l.startswith("returning")
        if is_returning:
            rem_s: float | None = None
            if q.finish_ts is not None and coerce_finite_float(q.finish_ts, 0.0) > 0.0:
                rem_s = max(0.0, float(q.finish_ts) - ref_now)
            elif q.remaining_seconds is not None:
                rem_s = max(0.0, coerce_finite_float(q.remaining_seconds, 0.0))
            if rem_s is not None and (soonest_ret is None or rem_s < soonest_ret):
                soonest_ret = rem_s
    return count, soonest_ret


def _format_standing_save_hold_suffix(
    *,
    allow_save: bool,
    allow_planet: bool,
    save_cap_reached: bool,
    in_flight_saves: int,
    merging_soon: bool,
    soonest_ret_s: float | None,
    has_fuel: bool,
    res_spice: int,
    min_spice: int,
    has_normal_slot: bool,
    used_slots: int,
    normal_max: int,
    phys_max: int,
    hold_target_label: str = "starbase escape",
) -> str:
    if not allow_save:
        return " [Hold: allow_fleetsave=false in Config]"
    if not allow_planet:
        return " (multi-planet disabled)"
    if save_cap_reached:
        return (
            f" [Hold: {in_flight_saves}/{STANDING_SAVE_MAX_SLOTS_PER_PLANET} standing SAVE slots already in flight; "
            f"newly docked s16 will join next returning SAVE]"
        )
    if merging_soon and soonest_ret_s is not None:
        wait_m = max(1, int(round(soonest_ret_s / 60.0)))
        return f" [Hold: standing SAVE returning in ~{wait_m}m; newly docked s16 will consolidate on relaunch]"
    if not has_fuel:
        missing_f = max(1, int(min_spice) - int(res_spice))
        return (
            f" [Hold: Not enough Spice fuel — missing {fmt_compact_int(missing_f)} Spice "
            f"(need {fmt_compact_int(min_spice)}, have {fmt_compact_int(res_spice)})]"
        )
    if not has_normal_slot:
        if normal_max < phys_max and used_slots < phys_max:
            res_n = phys_max - normal_max
            return (
                f" [Hold: Fleet slot reserved for {hold_target_label} ({used_slots}/{phys_max} in flight, "
                f"{res_n} reserved)]"
            )
        return f" [Hold: Fleet slots full ({used_slots}/{phys_max} in flight)]"
    return ""


def _resolve_standing_save_speed(
    state: GameState,
    planet: PlanetState,
    *,
    p_coords: str,
    t_coords: str,
    in_flight_saves: int,
    warp_lvl: int,
    target_rt_h: float,
    quiet_window: str,
    ref_now: float,
) -> tuple[int, float, str]:
    if in_flight_saves > 0:
        return 100, estimate_starbase_round_trip_seconds(p_coords, t_coords, warp_level=warp_lvl, speed_pct=100), ""
    predicted_waves, _cadence_s = predict_next_hostile_wave_timestamps(
        state, planet, now_ts=ref_now, horizon_seconds=48.0 * 3600.0
    )
    speed_dec = choose_standing_save_speed_decision(
        p_coords,
        t_coords,
        warp_level=warp_lvl,
        target_rt_hours=target_rt_h,
        quiet_hours_utc=quiet_window,
        now_ts=ref_now,
        predicted_wave_ts=predicted_waves,
    )
    return speed_dec.speed_pct, speed_dec.est_rt_seconds, speed_dec.wave_note


def _compute_standing_save_fuel_wait(
    state: GameState,
    planet: PlanetState,
    *,
    eff_min_spice: int,
    res_spice: int,
) -> tuple[bool, Resources, float | None]:
    has_fuel = res_spice >= eff_min_spice
    if has_fuel:
        return True, Resources(), None
    miss_s = max(0, eff_min_spice - res_spice)
    wait_s: float | None = None
    if miss_s > 0:
        spice_rate_hr = max(
            0.0, coerce_finite_float(estimate_planet_hourly_economy(state, planet).get("spice_per_hr"), 0.0)
        )
        if spice_rate_hr > 0.0:
            wait_s = round(max(1.0, min(86_400.0 * 30.0, math.ceil(miss_s / (spice_rate_hr / 3600.0)))), 1)
    return False, Resources(spice=miss_s), wait_s


def _build_planet_standing_save_action(
    state: GameState,
    planet: PlanetState,
    *,
    min_docked: int,
    target_rt_h: float,
    quiet_window: str,
    min_spice: int,
    warp_lvl: int,
    allow_save: bool,
    allow_multi: bool,
    ref_now: float,
    fleet_slot_limits: Mapping[int, int] | None,
    colony_escape_reserved: int = DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS,
    locked_planet_ids: frozenset[int] = frozenset(),
) -> PlannedAction | None:
    docked_s16 = starbase_count(planet)
    if docked_s16 < min_docked:
        return None
    target = pick_nearest_own_save_target(state, planet, excluded_planet_ids=locked_planet_ids)
    if target is None:
        return None
    t_coords = normalize_coords(str(target.coords or "")) or str(target.coords or "").strip()
    p_coords = normalize_coords(str(planet.coords or "")) or str(planet.coords or "").strip()
    if not t_coords:
        return None

    pid = int(planet.planet_id)
    in_flight_saves, soonest_ret_s = _in_flight_starbase_saves_for_planet(state, planet, ref_now=ref_now)
    speed_pct, est_rt_s, wave_note = _resolve_standing_save_speed(
        state,
        planet,
        p_coords=p_coords,
        t_coords=t_coords,
        in_flight_saves=in_flight_saves,
        warp_lvl=warp_lvl,
        target_rt_h=target_rt_h,
        quiet_window=quiet_window,
        ref_now=ref_now,
    )
    phys_max = _resolve_phys_slots(state, planet, fleet_slot_limits)
    normal_max = effective_non_escape_slots(phys_max, planet, state=state, colony_reserved=colony_escape_reserved)
    used_slots = count_in_flight_fleets_for_planet(state, planet)
    has_normal_slot = used_slots < normal_max
    hold_target_label = escape_hold_target_label(planet, state=state, physical_slots=phys_max)
    save_cap_reached = in_flight_saves >= STANDING_SAVE_MAX_SLOTS_PER_PLANET
    merging_soon = (
        in_flight_saves > 0 and soonest_ret_s is not None and soonest_ret_s <= STANDING_SAVE_MERGE_WINDOW_SECONDS
    )
    req_fuel = estimate_escape_fuel_spice(
        {"s16": docked_s16}, origin_coords=p_coords, dest_coords=t_coords, researches=state.researches
    )
    eff_min_spice = max(min_spice, req_fuel)
    res_spice = max(0, coerce_int(planet.resources.spice, 0))
    has_fuel, missing_res, wait_s = _compute_standing_save_fuel_wait(
        state, planet, eff_min_spice=eff_min_spice, res_spice=res_spice
    )
    allow_planet = allow_multi or state.active_planet_id is None or pid == int(state.active_planet_id)
    can_exec = (
        allow_save and allow_planet and has_normal_slot and has_fuel and not save_cap_reached and not merging_soon
    )

    reason = (
        f"{STANDING_SAVE_REASON_PREFIX} {docked_s16}x Imperial starbase -> [{t_coords}] "
        f"at {speed_pct}% (~{format_flight_duration(est_rt_s)} RT, fuel only) "
        f"{STANDING_SAVE_MARKER} {format_escape_ships_note({'s16': docked_s16})} "
        f"{format_escape_speed_note(speed_pct)} {format_save_rt_note(est_rt_s)}"
        + (f" [{wave_note}]" if wave_note else "")
    ) + _format_standing_save_hold_suffix(
        allow_save=allow_save,
        allow_planet=allow_planet,
        save_cap_reached=save_cap_reached,
        in_flight_saves=in_flight_saves,
        merging_soon=merging_soon,
        soonest_ret_s=soonest_ret_s,
        has_fuel=has_fuel,
        res_spice=res_spice,
        min_spice=eff_min_spice,
        has_normal_slot=has_normal_slot,
        used_slots=used_slots,
        normal_max=normal_max,
        phys_max=phys_max,
        hold_target_label=hold_target_label,
    )

    return PlannedAction(
        priority="P1",
        kind="ESCAPE_FLIGHT",
        planet_id=pid,
        planet_coords=p_coords,
        target_id=int(target.planet_id),
        target_level=speed_pct,
        target_name=f"Save -> {t_coords} [{docked_s16}x s16 @ {speed_pct}%]",
        cost=Resources(),
        missing=missing_res,
        wait_seconds=wait_s,
        reason=reason,
        executable_now=can_exec,
    )


def plan_standing_starbase_save_actions(
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
    fleet_slot_limits: Mapping[int, int] | None = None,
) -> list[PlannedAction]:
    """Emit P1 `ESCAPE_FLIGHT` actions keeping docked `s16` starbases in continuous invisible `SAVE` flights.

    Carries only docked `s16` hulls (fuel only here; `attach_save_cargo_reserves` later adds the hub's
    working reserve so the hub's flights carry its surplus), uses a normal fleet slot (leaving the
    reserved emergency escape slot for P0 escape of all other hulls), targets the nearest other own
    planet, and chooses the visible speed step (`100..10%`) matching `starbase_save_round_trip_hours`
    (or long enough to return after `operator_quiet_hours_utc` ends, capped at `10%`).
    """
    if not bool(getattr(cfg, "starbase_standing_save_enabled", True)):
        return []
    if state.tutorial is not None and state.tutorial.can_complete:
        return []
    if not state.planets:
        return []

    ref_now = _resolve_now_ts(state, now_ts)
    min_docked = max(1, coerce_int(getattr(cfg, "starbase_save_min_docked", STARBASE_SAVE_DEFAULT_MIN_DOCKED), 1))
    target_rt_h = max(
        1.0,
        min(
            48.0,
            coerce_finite_float(
                getattr(cfg, "starbase_save_round_trip_hours", STARBASE_SAVE_DEFAULT_RT_HOURS),
                STARBASE_SAVE_DEFAULT_RT_HOURS,
            ),
        ),
    )
    quiet_window = str(getattr(cfg, "operator_quiet_hours_utc", "") or "")
    pad_floor_cfg = max(0, coerce_int(getattr(cfg, "escape_fuel_pad_floor_spice", 500), 500))
    min_spice = min(pad_floor_cfg, 50)
    warp_lvl = max(0, coerce_int((state.researches or {}).get("r6", 0), 0))
    allow_save = bool(getattr(cfg, "allow_fleetsave", False))
    allow_multi = bool(getattr(cfg, "allow_multi_planet", True))
    colony_esc_res = max(
        0, coerce_int(getattr(cfg, "colony_escape_reserved_slots", DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS), 1)
    )

    prepared_pids = _prepared_save_planet_ids(state, existing_plan, ref_now=ref_now)
    locked_pids = resolve_hostile_locked_planet_ids(state, now_ts=ref_now)
    hub_id = resolve_starbase_hub_planet_id(state)
    ordered = order_escape_planets(
        (p for p in state.planets if starbase_count(p) >= min_docked),
        hub_planet_id=hub_id,
    )
    if not ordered:
        return []

    out: list[PlannedAction] = []
    for planet in ordered:
        if int(planet.planet_id) in prepared_pids:
            continue
        act = _build_planet_standing_save_action(
            state,
            planet,
            min_docked=min_docked,
            target_rt_h=target_rt_h,
            quiet_window=quiet_window,
            min_spice=min_spice,
            warp_lvl=warp_lvl,
            allow_save=allow_save,
            allow_multi=allow_multi,
            ref_now=ref_now,
            fleet_slot_limits=fleet_slot_limits,
            colony_escape_reserved=colony_esc_res,
            locked_planet_ids=locked_pids,
        )
        if act is not None:
            out.append(act)
    return out


__all__ = ["plan_standing_starbase_save_actions"]
