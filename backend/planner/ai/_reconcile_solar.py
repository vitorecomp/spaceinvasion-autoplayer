"""AI-Planner ``SHIPS`` (``s9``) step reconciliation helper."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.core import catalog as game_data
from backend.core.coercion import coerce_finite_float, coerce_int, coerce_optional_int
from backend.core.model import PlannedAction, Resources, normalize_planet_type
from backend.core.ship_timing import clamp_ship_build_quantity
from backend.core.shipyard_ledger import clamp_planet_ship_order_before_end
from backend.planner.ai._problem_queues import best_donor_travel_sec
from backend.planner.ai._protocols import GameStateLike, PlanetLike
from backend.planner.ai._reconcile_helpers import (
    ReadConfigLike,
    ShipOffersPlanetLike,
    UnitOfferLike,
    config_allow_shipyard,
    match_step_planet,
    resources_can_afford,
    resources_float_list,
    resources_is_zero,
    resources_missing,
    storage_exceeds_cost,
)
from backend.planner.ai._sim_types import mapping_or_empty
from backend.planner.ai._transport_helpers import (
    merge_need_entry,
    planet_hourly_rates,
    storage_cap_ratio_for,
)
from backend.planner.ai._types import coerce_resources_obj
from backend.planner.config_optimizer import RESOURCE_KEYS, full_cost
from backend.planner.heuristics._queues import queued_solar_cells_for_planet


def _clamp_solar_batch_48h(state: GameStateLike, planet: PlanetLike, qty: int) -> int:
    speedup_raw = coerce_finite_float(state.speedup_factor, 1.0)
    return clamp_ship_build_quantity(
        qty,
        game_data.SOLAR_CELL_ID,
        wf_level=max(1, planet.building_level(game_data.WEAPONS_FACTORY_ID)),
        micro_level=max(0, planet.building_level(17)),
        speedup=max(1.0, speedup_raw),
    )


def _solar_ship_offer(planet: PlanetLike) -> UnitOfferLike | None:
    if not isinstance(planet, ShipOffersPlanetLike):
        return None
    for off in planet.ship_offers or ():
        if int(off.unit_id) == game_data.SOLAR_CELL_ID:
            return off
    return None


def _scaled_ship_cost(planet: PlanetLike, qty: int) -> tuple[UnitOfferLike | None, Resources, Resources]:
    offer = _solar_ship_offer(planet)
    unit_cost = (
        coerce_resources_obj(offer.cost)
        if (offer is not None and not resources_is_zero(offer.cost))
        else Resources(**full_cost(game_data.solar_cell_cost()))
    )
    total_cost = Resources(
        pig_iron=unit_cost.pig_iron * qty,
        metal=unit_cost.metal * qty,
        kryptonite=unit_cost.kryptonite * qty,
        spice=unit_cost.spice * qty,
    )
    return offer, unit_cost, total_cost


def _ship_step_reason(
    state: GameStateLike,
    planet: PlanetLike,
    *,
    seq: int,
    rem_qty: int,
    allow_shipyard: bool,
    allow_planet: bool,
    b9_live: int,
    b9_eff: int,
    storage_blocked: bool,
    payback_days: object = None,
) -> str:
    r2_cur = max(0, coerce_int((state.researches or {}).get("r2", 0), 0))
    b5_cur = planet.building_level(game_data.FUSION_PLANT_ID)
    cell_e = game_data.solar_cell_energy_per_unit(planet.temperature, r2_cur)
    cmp = game_data.compare_solar_vs_fusion(planet.temperature, b5_cur, r2_cur, energy_needed=float(rem_qty) * cell_e)
    base_reason = f"AI-Planner #{seq}: {game_data.solar_advantage_reason(cmp, cells=rem_qty)}"
    if isinstance(payback_days, (int, float)) and not isinstance(payback_days, bool):
        base_reason = f"{base_reason} (payback {float(payback_days):.1f}d)"
    if not allow_shipyard:
        return f"{base_reason} (shipyard disabled)"
    if not allow_planet:
        return f"{base_reason} (multi-planet disabled)"
    if b9_live < 1 and b9_eff >= 1:
        return f"{base_reason} (Weapons factory L1 in construction)"
    if b9_live < 1:
        return f"{base_reason} (requires Weapons factory 0/1)"
    if storage_blocked:
        return f"{base_reason} (storage capacity exceeded)"
    return base_reason


def reconcile_ships_step(
    state: GameStateLike,
    step: Mapping[str, object],
    config: ReadConfigLike,
    *,
    entity_key: str,
    target_level: int,
    seq: int,
    planets_by_id: Mapping[int, PlanetLike],
    planets_by_coords: Mapping[str, PlanetLike],
    handled_shipyard_planets: set[int],
    in_flight_buildings: Mapping[int, Mapping[str, int]],
    allow_multi_planet: bool,
) -> PlannedAction | None:
    """Reconcile a single ``SHIPS`` (``s9``) step into a P1 ``BUILD_SHIP`` action."""
    if entity_key != game_data.SOLAR_CELL_KEY or target_level <= 0:
        return None
    planet = match_step_planet(step, planets_by_id, planets_by_coords)
    if planet is None:
        return None
    pid = int(planet.planet_id)
    if pid in handled_shipyard_planets or normalize_planet_type(planet) == "raid":
        return None

    is_active = state.active_planet_id is not None and pid == int(state.active_planet_id)
    stationed_s9 = max(0, coerce_int((planet.ships or {}).get(game_data.SOLAR_CELL_KEY, 0), 0))
    queued_s9 = queued_solar_cells_for_planet(state, planet, is_active_planet=is_active)

    from_lvl = max(0, coerce_int(step.get("from_level"), 0))
    raw_cum = coerce_optional_int(step.get("solar_cumulative_to", step.get("solar_cumulative_target")), None)
    cum_target = raw_cum if raw_cum is not None else (from_lvl + target_level)
    if isinstance(config, game_data.SolarConfigLike):
        cum_target = min(cum_target, game_data.resolve_solar_params(config).max_per_planet)

    if stationed_s9 >= cum_target:
        return None
    already_s9 = stationed_s9 + queued_s9
    if already_s9 >= cum_target or queued_s9 > 0:
        handled_shipyard_planets.add(pid)
        return None

    rem_qty = min(target_level, cum_target - already_s9)
    if rem_qty <= 0:
        return None
    rem_qty = _clamp_solar_batch_48h(state, planet, rem_qty)
    rem_qty = clamp_planet_ship_order_before_end(state, planet, rem_qty, game_data.SOLAR_CELL_ID, config)
    if rem_qty <= 0:
        return None
    handled_shipyard_planets.add(pid)

    offer, unit_cost, total_cost = _scaled_ship_cost(planet, rem_qty)
    b9_live = planet.building_level(game_data.WEAPONS_FACTORY_ID)
    b9_eff = max(b9_live, coerce_int((in_flight_buildings.get(pid) or {}).get("b9", 0), 0))
    allow_planet = is_active or allow_multi_planet
    allow_shipyard = config_allow_shipyard(config)
    storage_blocked = storage_exceeds_cost(planet, game_data.WEAPONS_FACTORY_ID, total_cost)
    offer_ok = True if offer is None else (bool(offer.can_build) or resources_can_afford(planet.resources, total_cost))
    can_exec = (
        allow_planet
        and allow_shipyard
        and b9_live >= 1
        and offer_ok
        and (not storage_blocked)
        and (not resources_is_zero(total_cost))
        and resources_can_afford(planet.resources, total_cost)
    )
    out_reason = _ship_step_reason(
        state,
        planet,
        seq=seq,
        rem_qty=rem_qty,
        allow_shipyard=allow_shipyard,
        allow_planet=allow_planet,
        b9_live=b9_live,
        b9_eff=b9_eff,
        storage_blocked=storage_blocked,
        payback_days=step.get("payback_days") if isinstance(step, Mapping) else None,
    )
    return PlannedAction(
        priority="P1",
        kind="BUILD_SHIP",
        planet_id=pid,
        planet_coords=str(planet.coords),
        target_id=game_data.SOLAR_CELL_ID,
        target_name="Solar cells",
        target_level=rem_qty,
        cost=unit_cost,
        missing=resources_missing(planet.resources, total_cost),
        reason=out_reason,
        executable_now=can_exec,
    )


def apply_early_ship_step(
    state: GameStateLike,
    step: Mapping[str, object],
    *,
    entity_key: str,
    target_level: int,
    seq: int,
    planets_by_id: Mapping[int, PlanetLike],
    planets_by_coords: Mapping[str, PlanetLike],
    normal_planets: Sequence[PlanetLike],
    empire_ships: Mapping[str, int],
    researches: Mapping[str, int],
    research_now: Mapping[str, int],
    eff_buildings_by_pid: Mapping[int, Mapping[str, int]],
    queue_rem_by_pid: Mapping[int, float],
    exec_dur_by_pid: Mapping[int, float],
    exec_cost_by_pid: Mapping[int, Sequence[float]],
    inbound_cargo_by_pid: Mapping[int, Sequence[float]],
    early_checked_ship_planets: set[int],
    needs: dict[int, dict[str, object]],
    dispatch_delay_sec: float,
    speedup: float,
    use_measured_travel_law: bool = True,
) -> None:
    """Queue early inter-planet transport needs for an upcoming ``SHIPS`` (``s9``) step."""
    if entity_key != game_data.SOLAR_CELL_KEY or target_level <= 0:
        return
    planet = match_step_planet(step, planets_by_id, planets_by_coords)
    if planet is None or normalize_planet_type(planet) == "raid":
        return
    pid = int(planet.planet_id)
    if pid in early_checked_ship_planets:
        return
    b9_live = planet.building_level(game_data.WEAPONS_FACTORY_ID)
    b9_eff = max(b9_live, coerce_int(mapping_or_empty(eff_buildings_by_pid.get(pid)).get("b9"), 0))
    if b9_eff < 1:
        return

    is_active = state.active_planet_id is not None and pid == int(state.active_planet_id)
    stationed_s9 = max(0, coerce_int((planet.ships or {}).get(game_data.SOLAR_CELL_KEY, 0), 0))
    queued_s9 = queued_solar_cells_for_planet(state, planet, is_active_planet=is_active)
    from_lvl = max(0, coerce_int(step.get("from_level"), 0))
    raw_cum = coerce_optional_int(step.get("solar_cumulative_to", step.get("solar_cumulative_target")), None)
    cum_target = raw_cum if raw_cum is not None else (from_lvl + target_level)
    if stationed_s9 + queued_s9 >= cum_target or queued_s9 > 0:
        early_checked_ship_planets.add(pid)
        return
    rem_qty = min(target_level, cum_target - (stationed_s9 + queued_s9))
    early_checked_ship_planets.add(pid)
    if rem_qty <= 0:
        return
    rem_qty = _clamp_solar_batch_48h(state, planet, rem_qty)

    rem_s = 0.0 if b9_live >= 1 else float(queue_rem_by_pid.get(pid, 0.0) + exec_dur_by_pid.get(pid, 0.0))
    ow_s = best_donor_travel_sec(
        planet, normal_planets, empire_ships, researches, use_measured_travel_law=use_measured_travel_law
    )
    lead_sec = float(ow_s) + float(dispatch_delay_sec)
    if rem_s > lead_sec:
        return

    unit_c = game_data.solar_cell_cost()
    cost_vals = [float(max(0, int(unit_c.get(rk, 0))) * rem_qty) for rk in RESOURCE_KEYS]
    res_vals = resources_float_list(planet.resources)
    inbound = inbound_cargo_by_pid.get(pid, (0.0, 0.0, 0.0, 0.0))
    exec_sub = exec_cost_by_pid.get(pid, (0.0, 0.0, 0.0, 0.0))
    prod = planet_hourly_rates(planet, speedup=speedup, research_now=research_now)
    wait_hr = max(rem_s, ow_s) / 3600.0
    gap = [
        max(
            0,
            math.ceil(cost_vals[pos] - max(0.0, res_vals[pos] + inbound[pos] - exec_sub[pos] + prod[pos] * wait_hr)),
        )
        for pos in range(4)
    ]
    if sum(gap) <= 0:
        return
    merge_need_entry(
        needs,
        pid,
        gap=gap,
        label=f"AI-Planner #{seq}: {rem_qty}x Solar cells",
        need_by_sec=rem_s,
        lead_sec=lead_sec,
        cap_ratio=storage_cap_ratio_for(planet, cost_vals),
    )


def apply_early_ship_steps(
    state: GameStateLike,
    steps: Sequence[object],
    *,
    planet_index: tuple[Mapping[int, PlanetLike], Mapping[str, PlanetLike], Sequence[PlanetLike]],
    ship_and_research: tuple[Mapping[str, int], Mapping[str, int]],
    in_progress_maps: tuple[
        Mapping[int, Mapping[str, int]],
        Mapping[int, float],
        Mapping[int, float],
        Mapping[int, Sequence[float]],
        Mapping[int, Sequence[float]],
    ],
    initial_need_pids: set[int],
    needs: dict[int, dict[str, object]],
    dispatch_delay_sec: float,
    speedup: float,
    use_measured_travel_law: bool = True,
) -> None:
    """Queue early transport needs across all upcoming ``SHIPS`` (``s9``) plan steps."""
    planets_by_id, planets_by_coords, normal_planets = planet_index
    empire_ships, research_now = ship_and_research
    eff_buildings_by_pid, queue_rem_by_pid, exec_dur_by_pid, exec_cost_by_pid, inbound_cargo_by_pid = in_progress_maps
    researches = state.researches or {}
    early_checked_ship_planets = set(initial_need_pids)
    for step in steps:
        if not isinstance(step, Mapping):
            continue
        if str(step.get("kind") or "").strip().upper() != "SHIPS":
            continue
        entity_key = str(step.get("entity_key") or "").strip()
        target_level = coerce_int(step.get("target_level"), 0)
        seq = coerce_int(step.get("seq"), 0)
        apply_early_ship_step(
            state,
            step,
            entity_key=entity_key,
            target_level=target_level,
            seq=seq,
            planets_by_id=planets_by_id,
            planets_by_coords=planets_by_coords,
            normal_planets=normal_planets,
            empire_ships=empire_ships,
            researches=researches,
            research_now=research_now,
            eff_buildings_by_pid=eff_buildings_by_pid,
            queue_rem_by_pid=queue_rem_by_pid,
            exec_dur_by_pid=exec_dur_by_pid,
            exec_cost_by_pid=exec_cost_by_pid,
            inbound_cargo_by_pid=inbound_cargo_by_pid,
            early_checked_ship_planets=early_checked_ship_planets,
            needs=needs,
            dispatch_delay_sec=dispatch_delay_sec,
            speedup=speedup,
            use_measured_travel_law=use_measured_travel_law,
        )
