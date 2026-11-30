"""Fast memoized raid-pair scorer using precomputed ship, origin, target, and pool tables."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from backend.combat._loot_split import compute_quarter_pass_loot
from backend.combat.flight import estimate_resource_per_hour
from backend.combat.harvest_floor import ReadyHarvestDemand, raid_competes_with_ready_harvest
from backend.combat.raid_fleet import is_large_raid_loot
from backend.core.config import StrategyConfig
from backend.core.coords import flight_time_factor_parts
from backend.core.flight_math import FLIGHT_SECONDS_SCALE
from backend.core.hub_slot_pricing import HUB_DUAL_STANDING_SAVE_PROB, HUB_SLOT_CONGESTION_PROB
from backend.core.page_cost import should_hold_attack_candidate
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext
from backend.planner.heuristics._fleet_raid_eval import (
    _BasePairScore,
    build_raid_recommendation_fast,
    estimate_fuel_fast,
    fleet_stats_fast,
    select_cargo_fleet_fast,
)
from backend.planner.heuristics._fleet_raid_prep import (
    _DockedPoolMeta,
    _OriginFastMeta,
    _RaidShipTable,
    _spice_eq_tuple,
    _TargetFastMeta,
    _weighted_tuple,
)
from backend.planner.heuristics._fleet_raid_rules import _RaidRules
from backend.planner.heuristics._fleet_raid_scoring import _AttackCandidate

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_slots import _SlotReservations

_HUB_LOCK_FACTOR: float = HUB_SLOT_CONGESTION_PROB * HUB_DUAL_STANDING_SAVE_PROB


def _assemble_base_pair(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    rules: _RaidRules,
    tbl: _RaidShipTable,
    origin: _OriginFastMeta,
    target: _TargetFastMeta,
    ships: Mapping[str, int],
    *,
    atk_power: float,
    def_power: float,
    ratio: float,
    stealth_strike: float,
    cap: int,
    loot_t: tuple[int, int, int, int],
    loot_sp_eq: float,
    flight_s: float,
    weighted_res: float,
    rph: float,
) -> _BasePairScore:
    rec, total_res = build_raid_recommendation_fast(
        tbl,
        origin,
        target,
        atk_power=atk_power,
        def_power=def_power,
        ratio=ratio,
        stealth_strike=stealth_strike,
        cap=cap,
        loot_t=loot_t,
        loot_sp_eq=loot_sp_eq,
        flight_s=flight_s,
        weighted_res=weighted_res,
        rph=rph,
    )
    dur_h = flight_s / 3600.0
    if rph <= 0.0:
        eff_priced = 0.0
    elif origin.hub_pricing_active and dur_h > origin.hub_h_ref:
        eff_priced = rph / max(1.0, 1.0 + _HUB_LOCK_FACTOR * ((dur_h - origin.hub_h_ref) / origin.hub_h_ref))
    else:
        eff_priced = rph
    capped_held = bool(
        target.capped
        and ctx.pools.has_attack_fleet
        and not ctx.tutorial_fight_pending
        and cap < target.capped_need
        and target.attacks_24h > 0
    )
    page_hold = 0.0
    fuel_cost = 0.0
    if not capped_held and not ctx.tutorial_fight_pending and not target.res_is_zero:
        fuel_spice = estimate_fuel_fast(ships, origin, target, tbl)
        fuel_cost = (
            _weighted_tuple((0, 0, 0, fuel_spice), tbl.weights) if tbl.weights is not None else float(fuel_spice)
        )
        page_hold = should_hold_attack_candidate(
            expected_loot=weighted_res,
            page_threshold=rules.page_cost_threshold,
            view_price_res=rules.view_price_res,
            is_spacia=target.entry.slot.is_spacia,
            status_color=target.entry.slot.status_color,
            has_known_stock=True,
            is_tutorial=False,
            fuel_cost=fuel_cost,
        )
    hold_esc = bool(ctx.tutorial_escape_pending and not ctx.tutorial_fight_pending)
    can_exec = bool(cfg.allow_raids and ctx.pools.has_attack_fleet and not origin.hold_tut and not hold_esc)
    hub_low = bool(
        origin.hub_pricing_active and origin.r_hi is not None and origin.r_hi > 0.0 and eff_priced < origin.r_hi - 1e-6
    )
    large = bool(
        can_exec
        and not ctx.tutorial_fight_pending
        and not hub_low
        and is_large_raid_loot(total_res, rules.capped_floor)
    )
    return _BasePairScore(
        rec=rec,
        ships=dict(ships),
        total_res=total_res,
        weighted_res=weighted_res,
        flight_s=flight_s,
        rph=rph,
        eff_priced=eff_priced,
        can_exec=can_exec,
        hold_tut=origin.hold_tut,
        capped_held=capped_held,
        page_hold=page_hold,
        fuel_cost=fuel_cost,
        large=large,
        undefended=bool(target.undefended_base and def_power <= 0.0),
    )


def _compute_base_pair(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    rules: _RaidRules,
    tbl: _RaidShipTable,
    origin: _OriginFastMeta,
    target: _TargetFastMeta,
    pool: _DockedPoolMeta,
) -> _BasePairScore | None:
    factor = flight_time_factor_parts(origin.coords_parts, target.slot_parts)
    hulls_def = target.def_ship_power + max(0.0, target.def_turret_power - pool.hulls_stealth * 0.5)
    using_all = target.loot <= 0 or hulls_def > 0.0
    if not ctx.tutorial_fight_pending and rules.min_rph > 0.0:
        if not using_all:
            if not pool.cargo:
                return None
            fast_sqrt = pool.fastest_cargo_sqrt
        else:
            fast_sqrt = pool.hulls_sqrt_speed
        min_fs = round(max(1.0, 2.0 * (FLIGHT_SECONDS_SCALE * factor / fast_sqrt)), 2)
        if estimate_resource_per_hour(target.max_weighted_res, min_fs) < rules.min_rph - 1e-6:
            return None
    if using_all:
        ships = pool.hulls
    else:
        ships = select_cargo_fleet_fast(pool, target, factor, tbl)
        if not ships and ctx.tutorial_fight_pending:
            ships = pool.hulls
            using_all = True
    if not ships:
        return None
    if using_all:
        atk_p, stl_p, cap, slow_sqrt, def_p = (
            pool.hulls_atk_power,
            pool.hulls_stealth,
            pool.hulls_cap,
            pool.hulls_sqrt_speed,
            hulls_def,
        )
    else:
        atk_p, stl_p, cap, slow_sqrt = fleet_stats_fast(ships, tbl)
        def_p = target.def_ship_power + max(0.0, target.def_turret_power - stl_p * 0.5)
    ratio = (atk_p / def_p) if def_p > 0.0 else (999.0 if atk_p > 0.0 else 0.0)
    if not (atk_p > 0.0 and cap > 0 and ratio >= tbl.safety_margin):
        return None
    loot_t = compute_quarter_pass_loot(target.avail, cap)
    loot_sp_eq = _spice_eq_tuple(loot_t)
    if loot_sp_eq < target.min_loot_req:
        return None
    weighted_res = _weighted_tuple(loot_t, tbl.weights)
    flight_s = round(max(1.0, 2.0 * (FLIGHT_SECONDS_SCALE * factor / slow_sqrt)), 2)
    rph = estimate_resource_per_hour(weighted_res, flight_s)
    if not ctx.tutorial_fight_pending and rules.min_rph > 0.0 and rph < rules.min_rph - 1e-6:
        return None
    return _assemble_base_pair(
        cfg,
        ctx,
        rules,
        tbl,
        origin,
        target,
        ships,
        atk_power=atk_p,
        def_power=def_p,
        ratio=ratio,
        stealth_strike=stl_p,
        cap=cap,
        loot_t=loot_t,
        loot_sp_eq=loot_sp_eq,
        flight_s=flight_s,
        weighted_res=weighted_res,
        rph=rph,
    )


def _eval_recycle_floor_hold(
    ctx: _FleetContext,
    rules: _RaidRules,
    origin: _OriginFastMeta,
    target: _TargetFastMeta,
    base: _BasePairScore,
    pool: _DockedPoolMeta,
    *,
    slots: _SlotReservations | None,
    harvest_demand: ReadyHarvestDemand | None,
    raids_taken: int,
    low_taken: int,
) -> float:
    if (
        ctx.tutorial_fight_pending
        or target.res_is_zero
        or rules.recycle_floor_48h <= 0.0
        or float(base.rph) >= rules.recycle_floor_48h - 1e-6
    ):
        return 0.0
    if slots is not None:
        free_s = max(0, slots.free_harvest_slots(ctx, origin.planet) - max(0, int(raids_taken)))
        raw_low = slots.free_low_slots(ctx, origin.planet, dispatched_low=low_taken)
        is_low = slots.is_low_value_for(origin.planet, kind="ATTACK", priority="P2", rph=base.rph)
    else:
        free_s = max(0, origin.max_slots - origin.used_slots - max(0, int(raids_taken)))
        raw_low = None
        is_low = False
    if raid_competes_with_ready_harvest(
        harvest_demand,
        planet_id=origin.planet_id,
        ships=base.ships,
        free_slots=free_s,
        free_low_slots=raw_low,
        is_low_value=is_low,
        docked_s11=pool.docked_s11,
    ):
        return rules.recycle_floor_48h
    return 0.0


@dataclass
class _RaidPlanCache:
    entries_ref: Sequence[_AttackEntry]
    cfg: StrategyConfig
    rules: _RaidRules
    tbl: _RaidShipTable
    origins: dict[int, _OriginFastMeta]
    targets: dict[str, _TargetFastMeta]
    base_cache: dict[tuple[int, str, tuple[tuple[str, int], ...]], _BasePairScore | None] = field(default_factory=dict)

    def _pool_cache_key(
        self, target: _TargetFastMeta, pool: _DockedPoolMeta, tut_fight: bool
    ) -> tuple[tuple[str, int], ...]:
        if not tut_fight and not target.has_defense and target.loot > 0 and pool.cargo:
            loot = target.loot
            return tuple((k, min(c, -(-loot // r1))) for k, c in pool.cargo.items() if (r1 := self.tbl.cargo[k]) > 0)
        return pool.full_sig

    def score_pair(
        self,
        ctx: _FleetContext,
        origin_id: int,
        target_coords: str,
        pool: _DockedPoolMeta,
        *,
        slots: _SlotReservations | None,
        harvest_demand: ReadyHarvestDemand | None,
        raids_taken: int,
        low_taken: int,
        hub_can_hold: bool,
    ) -> _AttackCandidate | None:
        target = self.targets.get(target_coords)
        if target is None:
            return None
        origin = self.origins[origin_id]
        ckey = (origin_id, target_coords, self._pool_cache_key(target, pool, ctx.tutorial_fight_pending))
        if ckey in self.base_cache:
            base = self.base_cache[ckey]
        else:
            base = _compute_base_pair(self.cfg, ctx, self.rules, self.tbl, origin, target, pool)
            self.base_cache[ckey] = base
        if base is None:
            return None
        if base.capped_held:
            return _AttackCandidate(
                origin.planet,
                base.rec,
                base.total_res,
                base.flight_s,
                base.rph,
                False,
                base.hold_tut,
                base.ships,
                hold_cargo_floor=self.rules.capped_floor,
                weighted_res=base.weighted_res,
                priced_rph=base.eff_priced,
            )
        rec_hold = _eval_recycle_floor_hold(
            ctx,
            self.rules,
            origin,
            target,
            base,
            pool,
            slots=slots,
            harvest_demand=harvest_demand,
            raids_taken=raids_taken,
            low_taken=low_taken,
        )
        if base.page_hold > 0.0 or rec_hold > 0.0:
            return _AttackCandidate(
                origin.planet,
                base.rec,
                base.total_res,
                base.flight_s,
                base.rph,
                False,
                base.hold_tut,
                base.ships,
                hold_page_cost=base.page_hold,
                hold_fuel_cost=base.fuel_cost if base.page_hold > 0.0 else 0.0,
                hold_recycle_floor=rec_hold,
                weighted_res=base.weighted_res,
                priced_rph=base.eff_priced,
            )
        if (
            not ctx.tutorial_fight_pending
            and not target.res_is_zero
            and hub_can_hold
            and base.eff_priced < origin.hub_shadow - 1e-6
        ):
            return _AttackCandidate(
                origin.planet,
                base.rec,
                base.total_res,
                base.flight_s,
                base.rph,
                False,
                base.hold_tut,
                base.ships,
                weighted_res=base.weighted_res,
                priced_rph=base.eff_priced,
                hold_hub_slot_cost=(base.eff_priced, origin.hub_shadow),
            )
        return _AttackCandidate(
            origin.planet,
            base.rec,
            base.total_res,
            base.flight_s,
            base.rph,
            base.can_exec,
            base.hold_tut,
            base.ships,
            large=base.large,
            undefended=base.undefended,
            weighted_res=base.weighted_res,
            priced_rph=base.eff_priced,
        )
