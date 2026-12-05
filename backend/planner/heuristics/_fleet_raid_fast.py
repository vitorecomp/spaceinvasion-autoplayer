"""Fast memoized raid-pair scorer using precomputed ship, origin, target, and pool tables."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from backend.combat._loot_split import compute_quarter_pass_loot
from backend.combat.flight import estimate_resource_per_hour
from backend.combat.harvest_floor import ReadyHarvestDemand
from backend.combat.raid_fleet import is_large_raid_loot
from backend.core.config import StrategyConfig
from backend.core.coords import flight_time_factor_parts
from backend.core.flight_math import FLIGHT_SECONDS_SCALE
from backend.core.hub_slot_pricing import HUB_DUAL_STANDING_SAVE_PROB, HUB_SLOT_CONGESTION_PROB
from backend.core.page_cost import should_hold_attack_candidate
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext
from backend.planner.heuristics._fleet_open_price import resolve_attack_open_price_hold
from backend.planner.heuristics._fleet_open_price_fast import _OpenPriceFastContext, eval_attack_open_price_hold_fast
from backend.planner.heuristics._fleet_raid_eval import (
    _BasePairScore,
    build_attack_candidate_fast,
    build_raid_recommendation_fast,
    estimate_fuel_fast,
    fleet_stats_fast,
    select_cargo_fleet_fast,
    select_stage0_s3_fleet_fast,
)
from backend.planner.heuristics._fleet_raid_holds import (
    _AttackCandidate,
    _AttackWorkPayload,
    eval_recycle_floor_hold,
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

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_slots import _SlotReservations

_HUB_LOCK_FACTOR: float = HUB_SLOT_CONGESTION_PROB * HUB_DUAL_STANDING_SAVE_PROB


def _eval_pair_page_hold(
    rules: _RaidRules,
    tbl: _RaidShipTable,
    origin: _OriginFastMeta,
    target: _TargetFastMeta,
    ships: Mapping[str, int],
    weighted_res: float,
    *,
    hulls_fuel_factors: tuple[tuple[float, float], ...] | None = None,
) -> tuple[float, float]:
    fuel_spice = estimate_fuel_fast(ships, origin, target, tbl, hulls_fuel_factors=hulls_fuel_factors)
    fuel_cost = _weighted_tuple((0, 0, 0, fuel_spice), tbl.weights) if tbl.weights is not None else float(fuel_spice)
    eff_thresh = (
        rules.page_cost_threshold
        if rules.page_cost_threshold > 0.0
        else (rules.page_price_res if (target.stage0_target and rules.page_cost_enabled) else 0.0)
    )
    page_hold = should_hold_attack_candidate(
        expected_loot=weighted_res,
        page_threshold=eff_thresh,
        view_price_res=rules.view_price_res,
        is_spacia=target.entry.slot.is_spacia,
        status_color=target.entry.slot.status_color,
        has_known_stock=True,
        is_tutorial=False,
        fuel_cost=fuel_cost,
    )
    return page_hold, fuel_cost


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
    open_price_ctx: _OpenPriceFastContext | None = None,
    hulls_fuel_factors: tuple[tuple[float, float], ...] | None = None,
) -> _BasePairScore:
    total_res = max(0, loot_t[0]) + max(0, loot_t[1]) + max(0, loot_t[2]) + max(0, loot_t[3])
    dur_h = flight_s / 3600.0
    if rph <= 0.0:
        eff_priced = 0.0
    elif origin.hub_pricing_active and dur_h > origin.hub_h_ref:
        eff_priced = rph / max(1.0, 1.0 + _HUB_LOCK_FACTOR * ((dur_h - origin.hub_h_ref) / origin.hub_h_ref))
    else:
        eff_priced = rph
    capped_held = bool(
        not target.stage0_target
        and target.capped
        and ctx.pools.has_attack_fleet
        and not ctx.tutorial_fight_pending
        and cap < target.capped_need
        and target.attacks_24h > 0
    )
    page_hold, fuel_cost = (
        _eval_pair_page_hold(rules, tbl, origin, target, ships, weighted_res, hulls_fuel_factors=hulls_fuel_factors)
        if not capped_held and not ctx.tutorial_fight_pending and not target.res_is_zero
        else (0.0, 0.0)
    )
    if capped_held or page_hold > 0.0 or ctx.tutorial_fight_pending or target.res_is_zero:
        open_price_hold = ""
    elif open_price_ctx is not None:
        open_price_hold = eval_attack_open_price_hold_fast(
            open_price_ctx, planet_id=origin.planet_id, loot_t=loot_t, raw_cargo_cap=cap
        )
    else:
        rec, _ = build_raid_recommendation_fast(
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
        open_price_hold = resolve_attack_open_price_hold(ctx.state, ctx, origin.planet, rec, ships) or ""
    hold_esc = bool(ctx.tutorial_escape_pending and not ctx.tutorial_fight_pending)
    can_exec = bool(cfg.allow_raids and ctx.pools.has_attack_fleet and not origin.hold_tut and not hold_esc)
    hub_low = bool(origin.hub_pricing_active and origin.r_hi and origin.r_hi > 0.0 and eff_priced < origin.r_hi - 1e-6)
    large = bool(
        can_exec
        and not target.stage0_target
        and not ctx.tutorial_fight_pending
        and not hub_low
        and is_large_raid_loot(total_res, rules.capped_floor)
    )
    return _BasePairScore(
        atk_power,
        def_power,
        ratio,
        stealth_strike,
        cap,
        loot_t,
        loot_sp_eq,
        dict(ships),
        total_res,
        weighted_res,
        flight_s,
        rph,
        eff_priced,
        can_exec,
        origin.hold_tut,
        capped_held,
        page_hold,
        fuel_cost,
        large,
        bool(target.undefended_base and def_power <= 0.0),
        open_price_hold,
        target.is_spacia,
    )


def _compute_base_pair(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    rules: _RaidRules,
    tbl: _RaidShipTable,
    origin: _OriginFastMeta,
    target: _TargetFastMeta,
    pool: _DockedPoolMeta,
    *,
    open_price_ctx: _OpenPriceFastContext | None = None,
) -> _BasePairScore | None:
    if target.stage0_target and pool.hulls.get("s3", 0) <= 0:
        return None
    factor = flight_time_factor_parts(origin.coords_parts, target.slot_parts)
    inact_m = tbl.inactive_sqrt_mult if (target.is_inactive and not target.is_spacia) else 1.0
    hulls_def = target.def_ship_power + max(0.0, target.def_turret_power - pool.hulls_stealth * 0.5)
    using_all = target.loot <= 0 or hulls_def > 0.0
    if not ctx.tutorial_fight_pending and rules.min_rph > 0.0:
        if target.stage0_target:
            fast_sqrt = tbl.sqrt_speed["s3"]
        elif not using_all:
            if not pool.cargo:
                return None
            fast_sqrt = pool.fastest_cargo_sqrt
        else:
            fast_sqrt = pool.hulls_sqrt_speed
        min_fs = round(max(1.0, 2.0 * (FLIGHT_SECONDS_SCALE * factor / (fast_sqrt * inact_m))), 2)
        if estimate_resource_per_hour(target.max_weighted_res, min_fs) < rules.min_rph - 1e-6:
            return None
    if target.stage0_target:
        ships, atk_p, stl_p, cap, slow_sqrt = select_stage0_s3_fleet_fast(pool, target, factor, tbl)
        def_p = 0.0
    elif using_all:
        ships = pool.hulls
        atk_p, stl_p, cap, slow_sqrt, def_p = (
            pool.hulls_atk_power,
            pool.hulls_stealth,
            pool.hulls_cap,
            pool.hulls_sqrt_speed,
            hulls_def,
        )
    else:
        ships = select_cargo_fleet_fast(pool, target, factor, tbl)
        if not ships and ctx.tutorial_fight_pending:
            ships = pool.hulls
            atk_p, stl_p, cap, slow_sqrt, def_p = (
                pool.hulls_atk_power,
                pool.hulls_stealth,
                pool.hulls_cap,
                pool.hulls_sqrt_speed,
                hulls_def,
            )
        elif ships:
            atk_p, stl_p, cap, slow_sqrt = fleet_stats_fast(ships, tbl)
            def_p = target.def_ship_power + max(0.0, target.def_turret_power - stl_p * 0.5)
        else:
            return None
    if not ships:
        return None
    ratio = (atk_p / def_p) if def_p > 0.0 else (999.0 if atk_p > 0.0 else 0.0)
    if not (atk_p > 0.0 and cap > 0 and ratio >= tbl.safety_margin):
        return None
    loot_t = compute_quarter_pass_loot(target.avail, cap)
    loot_sp_eq = _spice_eq_tuple(loot_t)
    if loot_sp_eq < target.min_loot_req:
        return None
    weighted_res = _weighted_tuple(loot_t, tbl.weights)
    flight_s = round(max(1.0, 2.0 * (FLIGHT_SECONDS_SCALE * factor / (slow_sqrt * inact_m))), 2)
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
        open_price_ctx=open_price_ctx,
        hulls_fuel_factors=pool.hulls_fuel_factors if (ships is pool.hulls) else None,
    )


def cached_raid_payloads(
    ctx: _FleetContext,
    attack_entries: Sequence[_AttackEntry],
    cfg: StrategyConfig,
    resource_weights: Mapping[str, float] | None,
    slots: _SlotReservations | None,
    harvest_demand: ReadyHarvestDemand | None,
) -> list[_AttackWorkPayload] | None:
    """Return shallow-copied cached `plan_raid_pairs` payloads when Call-2 inputs match Call-1."""
    last = ctx.raid_plan_cache.get("last_result")
    if isinstance(last, tuple) and len(last) == 6:
        p_entries, p_cfg, p_weights, p_slots, p_demand, p_payloads = last
        if (
            p_entries is attack_entries
            and p_cfg == cfg
            and p_weights == resource_weights
            and p_slots == slots
            and p_demand == harvest_demand
        ):
            return [_AttackWorkPayload(p.norm_coords, p.tag, p.target_label, list(p.candidates)) for p in p_payloads]
    return None


@dataclass
class _RaidPlanCache:
    entries_ref: Sequence[_AttackEntry]
    cfg: StrategyConfig
    rules: _RaidRules
    tbl: _RaidShipTable
    origins: dict[int, _OriginFastMeta]
    targets: dict[str, _TargetFastMeta]
    open_price_ctx: _OpenPriceFastContext | None = None
    base_cache: dict[tuple[int, str, tuple[tuple[str, int], ...]], _BasePairScore | None] = field(default_factory=dict)

    def _pool_cache_key(
        self, target: _TargetFastMeta, pool: _DockedPoolMeta, tut_fight: bool
    ) -> tuple[tuple[str, int], ...]:
        if target.stage0_target:
            s3_cnt = pool.cargo.get("s3", 0)
            if s3_cnt <= 0:
                return ()
            if target.loot > 0 and (r1 := self.tbl.cargo["s3"]) > 0:
                return (("s3", min(s3_cnt, -(-target.loot // r1))),)
            return (("s3", pool.hulls.get("s3", 0)),)
        if not tut_fight and not target.has_defense and target.loot > 0 and pool.cargo_items:
            loot = target.loot
            return tuple([(k, c if c * r1 <= loot else -(-loot // r1)) for k, c, r1 in pool.cargo_items])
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
        if target is None or (target.stage0_target and pool.hulls.get("s3", 0) <= 0):
            return None
        origin = self.origins[origin_id]
        ckey = (origin_id, target_coords, self._pool_cache_key(target, pool, ctx.tutorial_fight_pending))
        if ckey in self.base_cache:
            base = self.base_cache[ckey]
        else:
            base = _compute_base_pair(
                self.cfg, ctx, self.rules, self.tbl, origin, target, pool, open_price_ctx=self.open_price_ctx
            )
            self.base_cache[ckey] = base
        if base is None:
            return None
        if base.capped_held:
            return build_attack_candidate_fast(origin, base, hold_cargo_floor=self.rules.capped_floor)
        skip_cost = (
            target.stage0_target
            or ctx.tutorial_fight_pending
            or target.res_is_zero
            or (self.rules.full_events_mode and target.is_spacia)
        )
        rec_hold = (
            eval_recycle_floor_hold(
                ctx,
                self.rules,
                origin.planet,
                stage0_target=target.stage0_target,
                res_is_zero=target.res_is_zero,
                rph=base.rph,
                ships=base.ships,
                slots=slots,
                harvest_demand=harvest_demand,
                docked_s11=pool.docked_s11,
                raids_taken=raids_taken,
                low_taken=low_taken,
            )
            if (
                not skip_cost
                and self.rules.recycle_floor_48h > 0.0
                and harvest_demand is not None
                and base.rph < self.rules.recycle_floor_48h - 1e-6
            )
            else 0.0
        )
        if base.page_hold > 0.0 or rec_hold > 0.0:
            return build_attack_candidate_fast(
                origin,
                base,
                hold_page_cost=base.page_hold,
                hold_fuel_cost=base.fuel_cost if base.page_hold > 0.0 else 0.0,
                hold_recycle_floor=rec_hold,
            )
        if base.open_price_hold:
            return build_attack_candidate_fast(origin, base, hold_open_price=base.open_price_hold)
        if not skip_cost and hub_can_hold and base.eff_priced < origin.hub_shadow - 1e-6:
            return build_attack_candidate_fast(origin, base, hold_hub_slot_cost=(base.eff_priced, origin.hub_shadow))
        return build_attack_candidate_fast(
            origin, base, can_exec=base.can_exec, large=base.large, undefended=base.undefended
        )
