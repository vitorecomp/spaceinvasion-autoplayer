"""Raid candidate scoring, Hub slot-hour pricing hold, and low-yield holds."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from backend.combat._loot_split import weighted_resource_value
from backend.combat.flight import estimate_fleet_flight_seconds, estimate_resource_per_hour
from backend.combat.harvest_floor import ReadyHarvestDemand
from backend.combat.raid_fleet import is_large_raid_loot, select_raid_fleet
from backend.combat.simulator import RaidRecommendation, score_raid_target
from backend.combat.specs import plunder_percent_for_specs
from backend.core.action_priority import extract_yardstick_r_hi_floor
from backend.core.config import StrategyConfig
from backend.core.hub_slot_pricing import (
    is_hub_slot_pricing_active,
    priced_slot_rph,
)
from backend.core.model import GameState, PlanetState, has_in_flight_fleet_from_planet
from backend.core.raid_ships import raid_hulls_docked
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext
from backend.planner.heuristics._fleet_raid_holds import (
    _AttackCandidate as _AttackCandidate,
)
from backend.planner.heuristics._fleet_raid_holds import (
    _AttackWorkPayload as _AttackWorkPayload,
)
from backend.planner.heuristics._fleet_raid_holds import check_attack_holds
from backend.planner.heuristics._fleet_raid_rules import _RaidRules, is_stage0_enabled, is_stage0_entry

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_slots import _SlotReservations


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
    specs = getattr(state, "specs", None)
    is_inact = bool(entry.slot.status_color == "yellow" and not entry.slot.is_spacia)
    flight_s = float(rec.flight_seconds or 0.0) or estimate_fleet_flight_seconds(
        origin.coords,
        entry.norm_coords,
        ships,
        researches=state.researches,
        round_trip=True,
        specs=specs,
        is_inactive=is_inact,
    )
    rph = estimate_resource_per_hour(weighted_res, flight_s)
    if not ctx.tutorial_fight_pending and rules.min_rph > 0.0 and rph < rules.min_rph - 1e-6:
        return None
    eff_priced = priced_slot_rph(rph, state=state, planet_id=origin.planet_id, duration_h=flight_s / 3600.0)
    stage0_target = is_stage0_entry(
        entry,
        cfg,
        home_galaxy=rules.home_galaxy,
        tutorial_fight_pending=ctx.tutorial_fight_pending,
    )
    held = check_attack_holds(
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
        stage0_target=stage0_target,
    )
    if held is not None:
        return held
    return _finish_attack_candidate(
        state,
        ctx,
        rules,
        entry,
        origin,
        rec,
        ships,
        total_res=total_res,
        flight_s=flight_s,
        rph=rph,
        can_exec=can_exec,
        hold_tut=hold_tut,
        weighted_res=weighted_res,
        eff_priced=eff_priced,
        stage0_target=stage0_target,
    )


def _finish_attack_candidate(
    state: GameState,
    ctx: _FleetContext,
    rules: _RaidRules,
    entry: _AttackEntry,
    origin: PlanetState,
    rec: RaidRecommendation,
    ships: dict[str, int],
    *,
    total_res: int,
    flight_s: float,
    rph: float,
    can_exec: bool,
    hold_tut: bool,
    weighted_res: float,
    eff_priced: float,
    stage0_target: bool,
) -> _AttackCandidate:
    r_hi = extract_yardstick_r_hi_floor(state, origin.planet_id)
    hub_low = (
        is_hub_slot_pricing_active(state, origin.planet_id)
        and r_hi is not None
        and r_hi > 0.0
        and eff_priced < r_hi - 1e-6
    )
    large = (
        can_exec
        and not stage0_target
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
        is_spacia=entry.slot.is_spacia,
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
    stage0_target = is_stage0_entry(
        entry,
        cfg,
        home_galaxy=rules.home_galaxy,
        tutorial_fight_pending=ctx.tutorial_fight_pending,
    )
    if (
        is_stage0_enabled(cfg)
        and not ctx.tutorial_fight_pending
        and not entry.slot.is_spacia
        and entry.slot.status_color == "yellow"
    ):
        if not stage0_target:
            return None
        if entry.defence_hidden or entry.report.fleet or entry.report.defense:
            return None
        eff_docked: Mapping[str, int] = {"s3": max(0, int(docked.get("s3", 0)))}
        if eff_docked["s3"] <= 0:
            return None
    else:
        eff_docked = docked
    specs = getattr(state, "specs", None)
    plunder_pct = plunder_percent_for_specs(specs)
    ships = select_raid_fleet(
        eff_docked,
        entry.report,
        origin.coords,
        entry.norm_coords,
        researches=state.researches,
        plunder_percent=plunder_pct,
        allow_starbases=False if stage0_target else bool(getattr(cfg, "starbases_fly_missions", False)),
        resource_weights=rules.resource_weights,
        specs=specs,
        is_inactive=bool(entry.slot.status_color == "yellow" and not entry.slot.is_spacia),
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
        specs=specs,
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
