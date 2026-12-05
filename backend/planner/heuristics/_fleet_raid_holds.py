"""Attack candidate dataclasses and raid hold gates (Stage-0 floor, cargo cap, low yield, Hub slot cost)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from backend.combat._loot_split import weighted_resource_value
from backend.combat.fuel import estimate_escape_fuel_spice
from backend.combat.harvest_floor import ReadyHarvestDemand, raid_competes_with_ready_harvest
from backend.combat.raid_fleet import too_small_for_capped_target
from backend.combat.simulator import RaidRecommendation
from backend.core.action_priority import extract_yardstick_r_hi_floor
from backend.core.hub_slot_pricing import is_hub_slot_cost_held
from backend.core.model import GameState, PlanetState, Resources
from backend.core.page_cost import should_hold_attack_candidate
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext
from backend.planner.heuristics._fleet_open_price import resolve_attack_open_price_hold
from backend.planner.heuristics._fleet_raid_rules import _RaidRules

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_raid_eval import _BasePairScore
    from backend.planner.heuristics._fleet_slots import _SlotReservations


@dataclass(frozen=True)
class _AttackCandidate:
    planet: PlanetState
    rec: RaidRecommendation | None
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
    base_score: _BasePairScore | None = None
    is_spacia: bool = False


@dataclass(frozen=True)
class _AttackWorkPayload:
    norm_coords: str
    tag: str
    target_label: str
    candidates: list[_AttackCandidate]


def is_threshold_held(cand: _AttackCandidate) -> bool:
    """Return True when `cand` is held by a cargo-floor, page-cost, recycle-floor, open-price, or Hub hold."""
    return (
        cand.hold_cargo_floor > 0
        or cand.hold_page_cost > 0.0
        or cand.hold_recycle_floor > 0.0
        or cand.hold_hub_slot_cost is not None
        or bool(cand.hold_open_price)
    )


def eval_recycle_floor_hold(
    ctx: _FleetContext,
    rules: _RaidRules,
    origin: PlanetState,
    *,
    stage0_target: bool,
    res_is_zero: bool,
    rph: float,
    ships: Mapping[str, int],
    slots: _SlotReservations | None,
    harvest_demand: ReadyHarvestDemand | None,
    docked_s11: int | None,
    raids_taken: int,
    low_taken: int,
    is_spacia: bool = False,
) -> float:
    """Return `recycle_floor_48h` hold threshold when a raid competes with ready harvests, else `0.0`."""
    if (
        stage0_target
        or (bool(getattr(rules, "full_events_mode", False)) and is_spacia)
        or ctx.tutorial_fight_pending
        or res_is_zero
        or rules.recycle_floor_48h <= 0.0
        or float(rph) >= rules.recycle_floor_48h - 1e-6
    ):
        return 0.0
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
        return rules.recycle_floor_48h
    return 0.0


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
    stage0_target: bool = False,
) -> _AttackCandidate | None:
    if tutorial_fight_pending or entry.res.is_zero():
        return None
    fuel_spice = estimate_escape_fuel_spice(
        ships,
        origin_coords=origin.coords,
        dest_coords=entry.norm_coords,
        researches=state.researches,
        specs=getattr(state, "specs", None),
    )
    fuel_cost = (
        weighted_resource_value(Resources(spice=fuel_spice), rules.resource_weights)
        if rules.resource_weights is not None
        else float(fuel_spice)
    )
    eff_threshold = (
        rules.page_cost_threshold
        if rules.page_cost_threshold > 0.0
        else (rules.page_price_res if (stage0_target and rules.page_cost_enabled) else 0.0)
    )
    page_hold = should_hold_attack_candidate(
        expected_loot=weighted_res,
        page_threshold=eff_threshold,
        view_price_res=rules.view_price_res,
        is_spacia=entry.slot.is_spacia,
        status_color=entry.slot.status_color,
        has_known_stock=True,
        is_tutorial=False,
        fuel_cost=fuel_cost,
    )
    rec_hold = eval_recycle_floor_hold(
        ctx,
        rules,
        origin,
        stage0_target=stage0_target,
        res_is_zero=entry.res.is_zero(),
        rph=rph,
        ships=ships,
        slots=slots,
        harvest_demand=harvest_demand,
        docked_s11=docked_s11,
        raids_taken=raids_taken,
        low_taken=low_taken,
        is_spacia=entry.slot.is_spacia,
    )
    hold_op = (
        (resolve_attack_open_price_hold(state, ctx, origin, rec, ships) or "")
        if (page_hold <= 0.0 and rec_hold <= 0.0)
        else ""
    )
    if page_hold <= 0.0 and rec_hold <= 0.0 and not hold_op:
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
        hold_open_price=hold_op,
        is_spacia=entry.slot.is_spacia,
    )


def _check_hub_slot_hold(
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


def _check_capped_cargo_hold(
    ctx: _FleetContext,
    rules: _RaidRules,
    entry: _AttackEntry,
    origin: PlanetState,
    rec: RaidRecommendation,
    ships: dict[str, int],
    *,
    plunder_pct: int,
    stage0_target: bool,
    hold_tut: bool,
    total_res: int,
    flight_s: float,
    rph: float,
    weighted_res: float,
    eff_priced: float,
) -> _AttackCandidate | None:
    capped = rec.is_spacia or not rec.is_inactive
    if not (
        not stage0_target
        and capped
        and ctx.pools.has_attack_fleet
        and not ctx.tutorial_fight_pending
        and too_small_for_capped_target(ships, entry.report, rules.capped_floor, plunder_percent=plunder_pct)
        and ctx.bash_tracker.attacks_last_24h(entry.norm_coords, timestamp=ctx.ref_now) > 0
    ):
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
        hold_cargo_floor=rules.capped_floor,
        weighted_res=weighted_res,
        priced_rph=eff_priced,
        is_spacia=entry.slot.is_spacia,
    )


def check_attack_holds(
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
    stage0_target: bool = False,
) -> _AttackCandidate | None:
    """Return a non-executable held candidate if any Stage-0, cargo-cap, page/view/fuel, or Hub cost floor triggers."""
    capped_hold = _check_capped_cargo_hold(
        ctx,
        rules,
        entry,
        origin,
        rec,
        ships,
        plunder_pct=plunder_pct,
        stage0_target=stage0_target,
        hold_tut=hold_tut,
        total_res=total_res,
        flight_s=flight_s,
        rph=rph,
        weighted_res=weighted_res,
        eff_priced=eff_priced,
    )
    if capped_hold is not None:
        return capped_hold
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
        stage0_target=stage0_target,
    )
    if held is not None:
        return replace(held, priced_rph=eff_priced)
    if (
        not stage0_target
        and not ctx.tutorial_fight_pending
        and not entry.res.is_zero()
        and not (bool(getattr(rules, "full_events_mode", False)) and entry.slot.is_spacia)
    ):
        return _check_hub_slot_hold(
            state,
            ctx,
            origin,
            rec,
            ships,
            slots=slots,
            hold_tut=hold_tut,
            total_res=total_res,
            flight_s=flight_s,
            rph=rph,
            weighted_res=weighted_res,
        )
    return None


__all__ = [
    "_AttackCandidate",
    "_AttackWorkPayload",
    "check_attack_holds",
    "eval_recycle_floor_hold",
    "is_threshold_held",
]
