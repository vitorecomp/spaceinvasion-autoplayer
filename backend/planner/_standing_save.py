"""Standing Imperial starbase (`s16`) P1 invisible `SAVE` flight planner."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import time

from backend.combat.flight import format_flight_duration
from backend.combat.fuel import estimate_escape_fuel_spice
from backend.core._standing_save_inspect import inspect_in_flight_starbase_saves, resolve_standing_save_plan_leg
from backend.core._standing_save_sync import STANDING_SAVE_SYNC_FUEL_ONLY_MARKER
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
    format_escape_ships_note,
    format_escape_speed_note,
    pick_nearest_own_save_target,
)
from backend.core.standing_save_slots import STANDING_SAVE_MAX_SLOTS_PER_PLANET
from backend.planner.eta import estimate_planet_hourly_economy

STANDING_SAVE_MERGE_WINDOW_SECONDS: float = 600.0


def _resolve_now_ts(state: GameState, now_ts: float | None) -> float:
    if now_ts is not None and (val := coerce_finite_float(now_ts, 0.0)) > 0.0:
        return val
    st_ts = coerce_finite_float(getattr(state, "timestamp", 0.0), 0.0)
    return st_ts if st_ts > 0.0 else time.time()


def _prepared_save_planet_ids(
    state: GameState,
    existing_plan: Sequence[PlannedAction],
    *,
    ref_now: float,
) -> set[int]:
    prepared = {
        int(act.planet_id)
        for act in (existing_plan or ())
        if str(act.kind or "").strip().upper() == "ESCAPE_FLIGHT" and int(act.planet_id) > 0
    }
    p0_targets, _has_attack = plan_ready_escape_targets(state, now_ts=ref_now)
    prepared.update(int(tp.planet_id) for tp, _al, launch_now in p0_targets if launch_now)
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
            return (
                f" [Hold: Fleet slot reserved for {hold_target_label} ({used_slots}/{phys_max} in flight, "
                f"{phys_max - normal_max} reserved)]"
            )
        return f" [Hold: Fleet slots full ({used_slots}/{phys_max} in flight)]"
    return ""


def _compute_standing_save_fuel_wait(
    state: GameState,
    planet: PlanetState,
    *,
    eff_min_spice: int,
    res_spice: int,
) -> tuple[bool, Resources, float | None]:
    if res_spice >= eff_min_spice:
        return True, Resources(), None
    miss_s = max(0, eff_min_spice - res_spice)
    spice_rate_hr = max(
        0.0, coerce_finite_float(estimate_planet_hourly_economy(state, planet).get("spice_per_hr"), 0.0)
    )
    wait_s = (
        round(max(1.0, min(86_400.0 * 30.0, math.ceil(miss_s / (spice_rate_hr / 3600.0)))), 1)
        if (miss_s > 0 and spice_rate_hr > 0.0)
        else None
    )
    return False, Resources(spice=miss_s), wait_s


def _format_standing_save_reason(
    *,
    docked_s16: int,
    t_coords: str,
    speed_pct: int,
    est_rt_s: float,
    sync_fuel_only: bool,
    wave_note: str,
    hold_suffix: str,
) -> str:
    sync_tag = f" {STANDING_SAVE_SYNC_FUEL_ONLY_MARKER}" if sync_fuel_only else ""
    note_tag = f" [{wave_note}]" if wave_note else ""
    return (
        f"{STANDING_SAVE_REASON_PREFIX} {docked_s16}x Imperial starbase -> [{t_coords}] "
        f"at {speed_pct}% (~{format_flight_duration(est_rt_s)} RT, fuel only) "
        f"{STANDING_SAVE_MARKER}{sync_tag} {format_escape_ships_note({'s16': docked_s16})} "
        f"{format_escape_speed_note(speed_pct)} {format_save_rt_note(est_rt_s)}{note_tag}{hold_suffix}"
    )


def _assemble_standing_save_action(
    state: GameState,
    planet: PlanetState,
    target: PlanetState,
    *,
    p_coords: str,
    near_coords: str,
    docked_s16: int,
    speed_pct: int,
    est_rt_s: float,
    wave_note: str,
    sync_fuel_only: bool,
    in_flight_saves: int,
    soonest_ret_s: float | None,
    min_spice: int,
    res_spice: int,
    allow_save: bool,
    allow_multi: bool,
    fleet_slot_limits: Mapping[int, int] | None,
    colony_escape_reserved: int,
) -> PlannedAction:
    pid = int(planet.planet_id)
    t_coords = normalize_coords(str(target.coords or "")) or near_coords
    phys_max = _resolve_phys_slots(state, planet, fleet_slot_limits)
    normal_max = effective_non_escape_slots(phys_max, planet, state=state, colony_reserved=colony_escape_reserved)
    used_slots = count_in_flight_fleets_for_planet(state, planet)
    save_cap_reached = in_flight_saves >= STANDING_SAVE_MAX_SLOTS_PER_PLANET
    merging_soon = (
        in_flight_saves > 0 and soonest_ret_s is not None and soonest_ret_s <= STANDING_SAVE_MERGE_WINDOW_SECONDS
    )
    req_fuel = estimate_escape_fuel_spice(
        {"s16": docked_s16}, origin_coords=p_coords, dest_coords=t_coords, researches=state.researches
    )
    eff_min_spice = max(min_spice, req_fuel)
    has_fuel, missing_res, wait_s = _compute_standing_save_fuel_wait(
        state, planet, eff_min_spice=eff_min_spice, res_spice=res_spice
    )
    allow_planet = allow_multi or state.active_planet_id is None or pid == int(state.active_planet_id)
    can_exec = (
        allow_save
        and allow_planet
        and used_slots < normal_max
        and has_fuel
        and not save_cap_reached
        and not merging_soon
    )
    hold_suffix = _format_standing_save_hold_suffix(
        allow_save=allow_save,
        allow_planet=allow_planet,
        save_cap_reached=save_cap_reached,
        in_flight_saves=in_flight_saves,
        merging_soon=merging_soon,
        soonest_ret_s=soonest_ret_s,
        has_fuel=has_fuel,
        res_spice=res_spice,
        min_spice=eff_min_spice,
        has_normal_slot=used_slots < normal_max,
        used_slots=used_slots,
        normal_max=normal_max,
        phys_max=phys_max,
        hold_target_label=escape_hold_target_label(planet, state=state, physical_slots=phys_max),
    )
    reason = _format_standing_save_reason(
        docked_s16=docked_s16,
        t_coords=t_coords,
        speed_pct=speed_pct,
        est_rt_s=est_rt_s,
        sync_fuel_only=sync_fuel_only,
        wave_note=wave_note,
        hold_suffix=hold_suffix,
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
    nearest_target = pick_nearest_own_save_target(state, planet, excluded_planet_ids=locked_planet_ids)
    if nearest_target is None:
        return None
    p_coords = normalize_coords(str(planet.coords or "")) or str(planet.coords or "").strip()
    near_coords = normalize_coords(str(nearest_target.coords or "")) or str(nearest_target.coords or "").strip()
    if not near_coords:
        return None
    res_spice = max(0, coerce_int(planet.resources.spice, 0))
    in_flight = inspect_in_flight_starbase_saves(state, planet, ref_now=ref_now)
    leg = resolve_standing_save_plan_leg(
        state,
        planet,
        nearest_target,
        p_coords=p_coords,
        docked_s16=docked_s16,
        in_flight=in_flight,
        warp_lvl=warp_lvl,
        target_rt_h=target_rt_h,
        quiet_window=quiet_window,
        ref_now=ref_now,
        locked_planet_ids=locked_planet_ids,
        res_spice=res_spice,
        min_spice=min_spice,
    )
    return _assemble_standing_save_action(
        state,
        planet,
        leg[0],
        p_coords=p_coords,
        near_coords=near_coords,
        docked_s16=docked_s16,
        speed_pct=leg[1],
        est_rt_s=leg[2],
        wave_note=leg[3],
        sync_fuel_only=leg[4],
        in_flight_saves=in_flight.count,
        soonest_ret_s=in_flight.soonest_ret_s,
        min_spice=min_spice,
        res_spice=res_spice,
        allow_save=allow_save,
        allow_multi=allow_multi,
        fleet_slot_limits=fleet_slot_limits,
        colony_escape_reserved=colony_escape_reserved,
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
