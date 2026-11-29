"""Rule evaluation and empire cargo-room floor helpers for raid target pairing."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from backend.combat._loot_split import weighted_resource_value
from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.fuel import estimate_escape_fuel_spice
from backend.combat.harvest_floor import ReadyHarvestDemand, raid_competes_with_ready_harvest
from backend.combat.raid_fleet import capped_target_cargo_floor
from backend.combat.simulator import RaidRecommendation
from backend.combat.slot_yardstick import extract_recycle_median_rph_48h
from backend.core.action_priority import extract_yardstick_r_hi_floor
from backend.core.config import StrategyConfig
from backend.core.hub_slot_pricing import is_hub_slot_cost_held
from backend.core.model import GameState, PlanetState, Resources
from backend.core.page_cost import (
    enforcement_view_price_res,
    extract_attack_page_cost_params,
    should_hold_attack_candidate,
)
from backend.core.raid_ships import RAID_CARGO_HULL_KEYS
from backend.planner.heuristics._cargo_helpers import _in_flight_ship_counts
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_slots import _SlotReservations


@dataclass(frozen=True)
class _AttackCandidate:
    planet: PlanetState
    rec: RaidRecommendation
    total_res: int
    flight_s: float
    rph: float
    can_exec: bool
    hold_tut: bool
    ships: dict[str, int]
    hold_ships: bool = False
    hold_slots: bool = False
    hold_cargo_floor: int = 0
    hold_page_cost: float = 0.0
    hold_fuel_cost: float = 0.0
    hold_recycle_floor: float = 0.0
    large: bool = False
    undefended: bool = False
    weighted_res: float = 0.0
    priced_rph: float = 0.0
    hold_hub_slot_cost: tuple[float, float] | None = None
    hold_open_price: str = ""


@dataclass(frozen=True)
class _AttackWorkPayload:
    norm_coords: str
    tag: str
    target_label: str
    candidates: list[_AttackCandidate]


@dataclass(frozen=True)
class _RaidRules:
    min_loot: float
    min_rph: float
    safety_margin: float
    capped_floor: int
    page_cost_threshold: float = 0.0
    recycle_floor_48h: float = 0.0
    view_price_res: int = 3_500
    resource_weights: Mapping[str, float] | None = None


def _raid_cargo_room(state: GameState, ctx: _FleetContext) -> int:
    """Return the cargo room of every raid cargo hull the empire owns: docked at a raid origin or in flight."""
    hulls = dict.fromkeys(RAID_CARGO_HULL_KEYS, 0)
    for _planet, ships in ctx.pools.attack_planets:
        for key in RAID_CARGO_HULL_KEYS:
            hulls[key] += max(0, ships.get(key, 0))
    in_flight = _in_flight_ship_counts(state).get("empire_in_flight")
    if isinstance(in_flight, Mapping):
        for key in RAID_CARGO_HULL_KEYS:
            hulls[key] += max(0, _safe_strategy_int(in_flight.get(key, 0), 0))
    return fleet_cargo_capacity({key: count for key, count in hulls.items() if count > 0})


def _raid_rules(
    cfg: StrategyConfig,
    state: GameState,
    ctx: _FleetContext,
    *,
    resource_weights: Mapping[str, float] | None = None,
) -> _RaidRules:
    margin = _safe_strategy_float(getattr(cfg, "combat_safety_margin", 1.4), 1.4)
    _pc_on, _pc_price, _est_atk, pc_thresh = extract_attack_page_cost_params(state, cfg)
    return _RaidRules(
        min_loot=max(0.0, _safe_strategy_float(getattr(cfg, "raid_min_loot_spice_eq", 1500.0), 1500.0)),
        min_rph=max(0.0, _safe_strategy_float(getattr(cfg, "attack_min_res_per_hour", 0.0), 0.0)),
        safety_margin=margin if margin > 0.0 else 1.4,
        capped_floor=capped_target_cargo_floor(_raid_cargo_room(state, ctx)),
        page_cost_threshold=pc_thresh,
        recycle_floor_48h=extract_recycle_median_rph_48h(state),
        view_price_res=enforcement_view_price_res(state, cfg=cfg, now_ts=ctx.ref_now)[0],
        resource_weights=resource_weights,
    )


def _held_cand(
    origin: PlanetState,
    rec: RaidRecommendation,
    total_res: int,
    flight_s: float,
    rph: float,
    hold_tut: bool,
    ships: dict[str, int],
    *,
    weighted_res: float,
    priced_rph: float,
    hold_cargo_floor: int = 0,
    hold_page_cost: float = 0.0,
    hold_fuel_cost: float = 0.0,
    hold_recycle_floor: float = 0.0,
    hold_hub_slot_cost: tuple[float, float] | None = None,
    hold_open_price: str = "",
) -> _AttackCandidate:
    return _AttackCandidate(
        origin,
        rec,
        total_res,
        flight_s,
        rph,
        False,
        hold_tut,
        ships,
        hold_cargo_floor=hold_cargo_floor,
        hold_page_cost=hold_page_cost,
        hold_fuel_cost=hold_fuel_cost,
        hold_recycle_floor=hold_recycle_floor,
        weighted_res=weighted_res,
        priced_rph=priced_rph,
        hold_hub_slot_cost=hold_hub_slot_cost,
        hold_open_price=hold_open_price,
    )


def _low_yield_hold_candidate(
    state: GameState,
    ctx: _FleetContext,
    origin: PlanetState,
    rec: RaidRecommendation,
    rules: _RaidRules,
    entry: _AttackEntry,
    *,
    tutorial_fight_pending: bool,
    hold_tut: bool,
    ships: dict[str, int],
    total_res: int,
    flight_s: float,
    rph: float,
    weighted_res: float,
    priced_rph: float = 0.0,
    slots: _SlotReservations | None = None,
    harvest_demand: ReadyHarvestDemand | None = None,
    docked_s11: int | None = None,
    raids_taken: int = 0,
    low_taken: int = 0,
) -> _AttackCandidate | None:
    if tutorial_fight_pending or entry.res.is_zero():
        return None
    fuel_spice = estimate_escape_fuel_spice(
        ships, origin_coords=origin.coords, dest_coords=entry.norm_coords, researches=state.researches
    )
    fuel_cost = (
        weighted_resource_value(Resources(spice=fuel_spice), rules.resource_weights)
        if rules.resource_weights is not None
        else float(fuel_spice)
    )
    page_hold = should_hold_attack_candidate(
        expected_loot=weighted_res,
        page_threshold=rules.page_cost_threshold,
        view_price_res=rules.view_price_res,
        is_spacia=entry.slot.is_spacia,
        status_color=entry.slot.status_color,
        has_known_stock=True,
        is_tutorial=False,
        fuel_cost=fuel_cost,
    )
    rec_hold = 0.0
    if rules.recycle_floor_48h > 0.0 and float(rph) < rules.recycle_floor_48h - 1e-6:
        if slots is not None:
            free_s = max(0, slots.free_harvest_slots(ctx, origin) - max(0, int(raids_taken)))
            raw_low = slots.free_low_slots(ctx, origin, dispatched_low=low_taken)
            is_low = slots.is_low_value_for(origin, kind="ATTACK", priority="P2", rph=rph)
        else:
            free_s = max(0, ctx.max_slots_for(origin) - ctx.used_slots_for(origin) - max(0, int(raids_taken)))
            raw_low = None
            is_low = False
        if raid_competes_with_ready_harvest(
            harvest_demand,
            planet_id=origin.planet_id,
            ships=ships,
            free_slots=free_s,
            free_low_slots=raw_low,
            is_low_value=is_low,
            docked_s11=docked_s11,
        ):
            rec_hold = rules.recycle_floor_48h
    if page_hold <= 0.0 and rec_hold <= 0.0:
        return None
    return _held_cand(
        origin,
        rec,
        total_res,
        flight_s,
        rph,
        hold_tut,
        ships,
        hold_page_cost=page_hold,
        hold_fuel_cost=fuel_cost if page_hold > 0.0 else 0.0,
        hold_recycle_floor=rec_hold,
        weighted_res=weighted_res,
        priced_rph=priced_rph,
    )


def _check_hub_slot_cost_hold(
    state: GameState,
    ctx: _FleetContext,
    origin: PlanetState,
    rec: RaidRecommendation,
    ships: dict[str, int],
    *,
    slots: _SlotReservations | None,
    hold_tut: bool,
    total_res: int,
    flight_s: float,
    rph: float,
    weighted_res: float,
) -> _AttackCandidate | None:
    spy_r = slots.spy_res_for(ctx, origin) if slots is not None else 0
    free_u = max(0, ctx.max_slots_for(origin) - ctx.used_slots_for(origin) - ctx.save_res_for(origin) - spy_r)
    hub_held, adj_p, shadow = is_hub_slot_cost_held(
        state,
        origin.planet_id,
        gross_rph=rph,
        duration_h=flight_s / 3600.0,
        free_usable_slots=free_u,
        rph_floor=extract_yardstick_r_hi_floor(state, origin.planet_id),
    )
    if not hub_held:
        return None
    return _held_cand(
        origin,
        rec,
        total_res,
        flight_s,
        rph,
        hold_tut,
        ships,
        weighted_res=weighted_res,
        priced_rph=adj_p,
        hold_hub_slot_cost=(adj_p, shadow),
    )
