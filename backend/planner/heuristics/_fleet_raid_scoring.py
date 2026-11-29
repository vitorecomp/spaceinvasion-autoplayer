"""Raid candidate scoring, Hub slot-hour pricing hold, and low-yield holds."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from backend.combat._loot_split import weighted_resource_value
from backend.combat.flight import estimate_fleet_flight_seconds, estimate_resource_per_hour
from backend.combat.fuel import estimate_escape_fuel_spice
from backend.combat.harvest_floor import ReadyHarvestDemand, raid_competes_with_ready_harvest
from backend.combat.raid_fleet import is_large_raid_loot, select_raid_fleet, too_small_for_capped_target
from backend.combat.simulator import RaidRecommendation, score_raid_target
from backend.combat.specs import plunder_percent_for_specs
from backend.core._open_price_missions import evaluate_attack_open_price
from backend.core.action_priority import extract_yardstick_r_hi_floor
from backend.core.config import StrategyConfig
from backend.core.hub_slot_pricing import (
    is_hub_slot_cost_held,
    is_hub_slot_pricing_active,
    priced_slot_rph,
)
from backend.core.model import GameState, PlanetState, Resources, has_in_flight_fleet_from_planet
from backend.core.page_cost import should_hold_attack_candidate
from backend.core.raid_ships import raid_hulls_docked
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext
from backend.planner.heuristics._fleet_raid_rules import _RaidRules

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
    return _AttackCandidate(
        origin,
        rec,
        total_res,
        flight_s,
        rph,
        False,
        hold_tut,
        ships,
        hold_page_cost=page_hold,
        hold_fuel_cost=fuel_cost if page_hold > 0.0 else 0.0,
        hold_recycle_floor=rec_hold,
        weighted_res=weighted_res,
        priced_rph=priced_rph,
    )


def _open_price_attack_hold_cand(
    state: GameState,
    ctx: _FleetContext,
    origin: PlanetState,
    rec: RaidRecommendation,
    ships: dict[str, int],
    *,
    hold_tut: bool,
    total_res: int,
    flight_s: float,
    rph: float,
    weighted_res: float,
    eff_priced: float,
) -> _AttackCandidate | None:
    op_verdict = evaluate_attack_open_price(
        state,
        planet_id=origin.planet_id,
        plunder_res=rec.combat.expected_loot,
        is_tutorial=ctx.tutorial_fight_pending,
        now_ts=ctx.ref_now,
    )
    if op_verdict.allowed or not op_verdict.hold_reason:
        return None
    return _AttackCandidate(
        origin,
        rec,
        total_res,
        flight_s,
        rph,
        False,
        hold_tut,
        ships,
        weighted_res=weighted_res,
        priced_rph=eff_priced,
        hold_open_price=op_verdict.hold_reason,
    )


def _check_attack_holds(
    state: GameState,
    ctx: _FleetContext,
    rules: _RaidRules,
    entry: _AttackEntry,
    origin: PlanetState,
    rec: RaidRecommendation,
    ships: dict[str, int],
    *,
    plunder_pct: int,
    slots: _SlotReservations | None,
    harvest_demand: ReadyHarvestDemand | None = None,
    docked_s11: int | None = None,
    raids_taken: int = 0,
    low_taken: int = 0,
    hold_tut: bool,
    total_res: int,
    flight_s: float,
    rph: float,
    weighted_res: float,
    eff_priced: float,
) -> _AttackCandidate | None:
    capped = rec.is_spacia or not rec.is_inactive
    if (
        capped
        and ctx.pools.has_attack_fleet
        and not ctx.tutorial_fight_pending
        and too_small_for_capped_target(ships, entry.report, rules.capped_floor, plunder_percent=plunder_pct)
        and ctx.bash_tracker.attacks_last_24h(entry.norm_coords, timestamp=ctx.ref_now) > 0
    ):
        return _AttackCandidate(
            origin,
            rec,
            total_res,
            flight_s,
            rph,
            False,
            hold_tut,
            ships,
            hold_cargo_floor=rules.capped_floor,
            weighted_res=weighted_res,
            priced_rph=eff_priced,
        )
    held = _low_yield_hold_candidate(
        state,
        ctx,
        origin,
        rec,
        rules,
        entry,
        tutorial_fight_pending=ctx.tutorial_fight_pending,
        hold_tut=hold_tut,
        ships=ships,
        total_res=total_res,
        flight_s=flight_s,
        rph=rph,
        weighted_res=weighted_res,
        priced_rph=eff_priced,
        slots=slots,
        harvest_demand=harvest_demand,
        docked_s11=docked_s11,
        raids_taken=raids_taken,
        low_taken=low_taken,
    )
    if held is not None:
        return replace(held, priced_rph=eff_priced)
    if not ctx.tutorial_fight_pending and not entry.res.is_zero():
        op_cand = _open_price_attack_hold_cand(
            state,
            ctx,
            origin,
            rec,
            ships,
            hold_tut=hold_tut,
            total_res=total_res,
            flight_s=flight_s,
            rph=rph,
            weighted_res=weighted_res,
            eff_priced=eff_priced,
        )
        if op_cand is not None:
            return op_cand
    if not ctx.tutorial_fight_pending and not entry.res.is_zero():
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
        if hub_held:
            return _AttackCandidate(
                origin,
                rec,
                total_res,
                flight_s,
                rph,
                False,
                hold_tut,
                ships,
                weighted_res=weighted_res,
                priced_rph=adj_p,
                hold_hub_slot_cost=(adj_p, shadow),
            )
    return None


def _build_attack_candidate(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    rules: _RaidRules,
    entry: _AttackEntry,
    origin: PlanetState,
    rec: RaidRecommendation,
    ships: dict[str, int],
    *,
    plunder_pct: int,
    slots: _SlotReservations | None = None,
    harvest_demand: ReadyHarvestDemand | None = None,
    docked_s11: int | None = None,
    raids_taken: int = 0,
    low_taken: int = 0,
) -> _AttackCandidate | None:
    hold_tut = bool(ctx.tutorial_fight_pending and has_in_flight_fleet_from_planet(state, origin))
    hold_esc = bool(ctx.tutorial_escape_pending and not ctx.tutorial_fight_pending)
    can_exec = bool(
        cfg.allow_raids and ctx.pools.has_attack_fleet and rec.combat.safe_to_attack and not hold_tut and not hold_esc
    )
    total_res = max(0, int(rec.total_plunder_resources))
    if total_res <= 0:
        loot = rec.combat.expected_loot
        total_res = max(0, loot.pig_iron) + max(0, loot.metal) + max(0, loot.kryptonite) + max(0, loot.spice)
    weighted_res = (
        weighted_resource_value(rec.combat.expected_loot, rules.resource_weights)
        if rules.resource_weights is not None
        else float(total_res)
    )
    flight_s = float(rec.flight_seconds or 0.0) or estimate_fleet_flight_seconds(
        origin.coords, entry.norm_coords, ships, researches=state.researches, round_trip=True
    )
    rph = estimate_resource_per_hour(weighted_res, flight_s)
    if not ctx.tutorial_fight_pending and rules.min_rph > 0.0 and rph < rules.min_rph - 1e-6:
        return None
    eff_priced = priced_slot_rph(rph, state=state, planet_id=origin.planet_id, duration_h=flight_s / 3600.0)
    held = _check_attack_holds(
        state,
        ctx,
        rules,
        entry,
        origin,
        rec,
        ships,
        plunder_pct=plunder_pct,
        slots=slots,
        harvest_demand=harvest_demand,
        docked_s11=docked_s11,
        raids_taken=raids_taken,
        low_taken=low_taken,
        hold_tut=hold_tut,
        total_res=total_res,
        flight_s=flight_s,
        rph=rph,
        weighted_res=weighted_res,
        eff_priced=eff_priced,
    )
    if held is not None:
        return held
    r_hi = extract_yardstick_r_hi_floor(state, origin.planet_id)
    hub_low = (
        is_hub_slot_pricing_active(state, origin.planet_id)
        and r_hi is not None
        and r_hi > 0.0
        and eff_priced < r_hi - 1e-6
    )
    large = (
        can_exec
        and not ctx.tutorial_fight_pending
        and not hub_low
        and is_large_raid_loot(total_res, rules.capped_floor)
    )
    undefended = bool(not entry.report.fleet and not entry.report.defense and rec.combat.defender_power <= 0.0)
    return _AttackCandidate(
        origin,
        rec,
        total_res,
        flight_s,
        rph,
        can_exec,
        hold_tut,
        ships,
        large=large,
        undefended=undefended,
        weighted_res=weighted_res,
        priced_rph=eff_priced,
    )


def score_raid_pair(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    rules: _RaidRules,
    entry: _AttackEntry,
    origin: PlanetState,
    docked: Mapping[str, int],
    *,
    slots: _SlotReservations | None = None,
    harvest_demand: ReadyHarvestDemand | None = None,
    raids_taken: int = 0,
    low_taken: int = 0,
) -> _AttackCandidate | None:
    """Score a raid from `origin` on the target of `entry` with the hulls still `docked` there."""
    plunder_pct = plunder_percent_for_specs(getattr(state, "specs", None))
    ships = select_raid_fleet(
        docked,
        entry.report,
        origin.coords,
        entry.norm_coords,
        researches=state.researches,
        plunder_percent=plunder_pct,
        allow_starbases=bool(getattr(cfg, "starbases_fly_missions", False)),
        resource_weights=rules.resource_weights,
    )
    if not ships and ctx.tutorial_fight_pending:
        ships = raid_hulls_docked(docked, allow_starbases=bool(getattr(cfg, "starbases_fly_missions", False)))
    if not ships:
        return None
    rec = score_raid_target(
        origin.coords,
        entry.slot,
        entry.report,
        ships,
        attacker_researches=state.researches,
        bash_tracker=ctx.bash_tracker,
        safety_margin=rules.safety_margin,
        min_loot_spice_eq=0.0 if (entry.res.is_zero() or ctx.tutorial_fight_pending) else rules.min_loot,
        allow_pvp_in_az=cfg.allow_pvp_in_az,
        timestamp=ctx.ref_now,
        plunder_percent=plunder_pct,
        resource_weights=rules.resource_weights,
    )
    if rec is None:
        return None
    return _build_attack_candidate(
        state,
        cfg,
        ctx,
        rules,
        entry,
        origin,
        rec,
        ships,
        plunder_pct=plunder_pct,
        slots=slots,
        harvest_demand=harvest_demand,
        docked_s11=max(0, int(docked.get("s11", 0))),
        raids_taken=raids_taken,
        low_taken=low_taken,
    )


__all__ = ["_AttackCandidate", "_AttackWorkPayload", "score_raid_pair"]
