"""Stale target re-spy evaluation using attack payback, page-cost, and yellow view-price rules."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from backend.combat.flight import MAX_RAID_OUTBOUND_SECONDS, estimate_fleet_flight_seconds, estimate_resource_per_hour
from backend.combat.fuel import estimate_escape_fuel_spice
from backend.combat.harvest_floor import ReadyHarvestDemand, raid_competes_with_ready_harvest
from backend.combat.raid_fleet import select_raid_fleet, too_small_for_capped_target
from backend.combat.raid_risk import SPY_HIDDEN_COOLDOWN_SECONDS
from backend.combat.simulator import CombatReport, score_raid_target
from backend.combat.spacia_cadence import extract_spacia_refill_map, spacia_multi_attack_supported
from backend.core.config import StrategyConfig
from backend.core.model import Resources
from backend.core.page_cost import should_hold_attack_candidate
from backend.planner.heuristics._common import _parse_gal_sys_pos, _safe_strategy_int
from backend.planner.heuristics._fleet_context import _FleetContext, _TargetSlot
from backend.planner.heuristics._fleet_open_price_fast import (
    _OpenPriceFastContext,
    estimate_regenerated_spacia_stock,
)
from backend.planner.heuristics._fleet_raid_rules import is_stage0_enabled, is_stage0_yellow_target
from backend.planner.heuristics._fleet_respy_fast import _RespyFastTables, best_respy_rph_fast
from backend.planner.heuristics._fleet_spy_hygiene import (
    apply_respy_budget_and_quiet as apply_respy_budget_and_quiet,
)
from backend.planner.heuristics._fleet_spy_hygiene import (
    is_occupied_spy_blocked_by_hygiene as is_occupied_spy_blocked_by_hygiene,
)
from backend.planner.heuristics._types import PlannedAction

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_slots import _SlotReservations

_RawSpyEntry = tuple[int, int, int, float, float, str, PlannedAction]


@dataclass(frozen=True)
class _SpyContextMeta:
    plunder_pct: int
    spacia_prior: int
    yellow_prior: int
    raid_origins: list[str]
    ref_raid_ships: dict[str, int]
    attack_origins: list[tuple[str, dict[str, int]]]
    capped_floor: int
    min_loot: float
    min_rph: float
    safety_margin: float
    page_cost_threshold: float
    recycle_floor_48h: float
    view_price_res: int
    spy_via_galaxy_bar: bool
    origin_pids_by_coords: Mapping[str, int] | None = None
    slots: _SlotReservations | None = None
    harvest_demand: ReadyHarvestDemand | None = None
    page_cost_enabled: bool = True
    page_price_res: float = 0.0
    home_galaxy: int = 1
    fast_tables: _RespyFastTables | None = None
    open_price_ctx: _OpenPriceFastContext | None = None
    recent_spy_launches: Mapping[str, float] | None = None
    spacia_refill_rph: Mapping[str, float] | None = None
    full_events_mode: bool = False


def _respy_competes_with_harvest(
    ctx: _FleetContext,
    meta: _SpyContextMeta,
    orig_coords: str,
    ships: Mapping[str, int],
    rph: float,
) -> bool:
    orig_pid = (meta.origin_pids_by_coords or {}).get(orig_coords)
    if orig_pid is None:
        return False
    orig_planet = ctx.planet_by_id.get(orig_pid)
    if orig_planet is not None and meta.slots is not None:
        free_s = meta.slots.free_harvest_slots(ctx, orig_planet)
        free_low = meta.slots.free_low_slots(ctx, orig_planet)
        is_low = meta.slots.is_low_value_for(orig_planet, kind="ATTACK", priority="P2", rph=rph)
    elif orig_planet is not None:
        free_s = max(0, ctx.max_slots_for(orig_planet) - ctx.used_slots_for(orig_planet))
        free_low, is_low = None, False
    else:
        free_s, free_low, is_low = 0, None, False
    return raid_competes_with_ready_harvest(
        meta.harvest_demand,
        planet_id=orig_pid,
        ships=ships,
        free_slots=free_s,
        free_low_slots=free_low,
        is_low_value=is_low,
    )


def _respy_eval_report(
    slot: _TargetSlot,
    report: CombatReport,
    meta: _SpyContextMeta,
    ctx: _FleetContext,
    *,
    spied_ts: float,
    spied_res: Resources,
) -> CombatReport:
    """Estimate current regenerated Spacia stock when evaluating stale Spacia re-spy value."""
    if not slot.is_spacia:
        return report
    eff_refill = (
        meta.spacia_refill_rph if meta.spacia_refill_rph is not None else extract_spacia_refill_map(ctx.stats_sources)
    )
    regen = estimate_regenerated_spacia_stock(
        is_spacia=True,
        coords=slot.coords,
        cur_res=report.resources,
        spied_res=spied_res,
        spied_ts=spied_ts,
        ref_now=ctx.ref_now,
        own_raids=ctx.own_raids.get(slot.coords, ()),
        spacia_refill_rph=eff_refill,
        spacia_prior=meta.spacia_prior,
        plunder_pct=meta.plunder_pct,
    )
    return report if regen == report.resources else replace(report, resources=regen)


def _respy_cand_passes_floors(
    slot: _TargetSlot,
    rec: object,
    ships: Mapping[str, int],
    ctx: _FleetContext,
    meta: _SpyContextMeta,
    orig_coords: str,
    out_s: float,
    *,
    stage0_yellow: bool,
    atk_24h: int,
    needs_post_battle_probe: bool,
    spacia_refill: Mapping[str, float] | None,
    miner_spec: int,
) -> float | None:
    norm_coords, is_spacia, status_color = slot.coords, slot.is_spacia, slot.status_color
    total_res = max(0, int(rec.total_plunder_resources))  # type: ignore[attr-defined]
    if total_res <= 0:
        loot = rec.combat.expected_loot  # type: ignore[attr-defined]
        total_res = max(0, loot.pig_iron) + max(0, loot.metal) + max(0, loot.kryptonite) + max(0, loot.spice)
    fuel_spice = estimate_escape_fuel_spice(
        ships,
        origin_coords=orig_coords,
        dest_coords=norm_coords,
        researches=ctx.state.researches,
        specs=getattr(ctx.state, "specs", None),
    )
    fallback_th = meta.page_price_res if (stage0_yellow and meta.page_cost_enabled) else 0.0
    eff_threshold = meta.page_cost_threshold if meta.page_cost_threshold > 0.0 else fallback_th
    if (
        should_hold_attack_candidate(
            expected_loot=total_res,
            page_threshold=eff_threshold,
            view_price_res=meta.view_price_res,
            is_spacia=is_spacia,
            status_color=status_color,
            fuel_cost=float(fuel_spice),
        )
        > 0.0
    ):
        return None
    rt_s = float(rec.flight_seconds or 0.0) or round(2.0 * out_s, 2)  # type: ignore[attr-defined]
    if (
        is_spacia
        and not meta.full_events_mode
        and not needs_post_battle_probe
        and not spacia_multi_attack_supported(
            is_spacia=True,
            attacks_24h=atk_24h,
            target_coords=norm_coords,
            spacia_refill_rph=spacia_refill,
            ref_plunder_pct=meta.plunder_pct,
            flight_s=rt_s,
            ships=ships,
            origin_coords=orig_coords,
            researches=ctx.state.researches,
            page_cost_res=meta.view_price_res,
            rph_floor=meta.min_rph,
            miner_spec_level=miner_spec,
        )
    ):
        return None
    rph = estimate_resource_per_hour(total_res, rt_s)
    if meta.min_rph > 0.0 and rph < meta.min_rph - 1e-6:
        return None
    if meta.recycle_floor_48h > 0.0 and rph < meta.recycle_floor_48h - 1e-6 and not stage0_yellow:
        if not (meta.full_events_mode and is_spacia) and _respy_competes_with_harvest(
            ctx, meta, orig_coords, ships, rph
        ):
            return None
    return rph


def _respy_eval_candidate(
    slot: _TargetSlot,
    report: CombatReport,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    meta: _SpyContextMeta,
    orig_coords: str,
    avail_ships: Mapping[str, int],
    *,
    stage0_yellow: bool,
    allow_sb: bool,
    capped: bool,
    atk_24h: int,
    needs_post_battle_probe: bool,
    spacia_refill: Mapping[str, float] | None,
    miner_spec: int,
) -> float | None:
    norm_coords = slot.coords
    specs = getattr(ctx.state, "specs", None)
    is_inact = bool(slot.status_color == "yellow" and not slot.is_spacia)
    cand_pool = {"s3": max(0, _safe_strategy_int(avail_ships.get("s3", 0), 0))} if stage0_yellow else avail_ships
    ships = select_raid_fleet(
        cand_pool,
        report,
        orig_coords,
        norm_coords,
        researches=ctx.state.researches,
        plunder_percent=meta.plunder_pct,
        allow_starbases=False if stage0_yellow else allow_sb,
        specs=specs,
        is_inactive=is_inact,
    )
    if not ships:
        return None
    out_s = estimate_fleet_flight_seconds(
        orig_coords,
        norm_coords,
        ships,
        researches=ctx.state.researches,
        round_trip=False,
        specs=specs,
        is_inactive=is_inact,
    )
    if out_s > MAX_RAID_OUTBOUND_SECONDS + 1e-6:
        return None
    rec = score_raid_target(
        orig_coords,
        slot,
        report,
        ships,
        attacker_researches=ctx.state.researches,
        bash_tracker=ctx.bash_tracker,
        safety_margin=meta.safety_margin,
        min_loot_spice_eq=meta.min_loot,
        allow_pvp_in_az=cfg.allow_pvp_in_az,
        timestamp=ctx.ref_now,
        plunder_percent=meta.plunder_pct,
        specs=specs,
    )
    if rec is None or not rec.combat.safe_to_attack:
        return None
    if (
        capped
        and atk_24h > 0
        and too_small_for_capped_target(ships, report, meta.capped_floor, plunder_percent=meta.plunder_pct)
    ):
        return None
    return _respy_cand_passes_floors(
        slot,
        rec,
        ships,
        ctx,
        meta,
        orig_coords,
        out_s,
        stage0_yellow=stage0_yellow,
        atk_24h=atk_24h,
        needs_post_battle_probe=needs_post_battle_probe,
        spacia_refill=spacia_refill,
        miner_spec=miner_spec,
    )


def _best_respy_rph_for_report(
    slot: _TargetSlot,
    report: CombatReport,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    meta: _SpyContextMeta,
    *,
    spied_ts: float = 0.0,
) -> float | None:
    if meta.fast_tables is not None:
        return best_respy_rph_fast(
            slot,
            report,
            cfg,
            ctx,
            meta,
            meta.fast_tables,
            respy_competes_fn=_respy_competes_with_harvest,
            spied_ts=spied_ts,
        )
    norm_coords, is_spacia, status_color = slot.coords, slot.is_spacia, slot.status_color
    stage0_enabled = is_stage0_enabled(cfg) and not ctx.tutorial_fight_pending
    stage0_yellow = is_stage0_yellow_target(
        is_spacia=is_spacia,
        status_color=status_color,
        coords=norm_coords,
        cfg=cfg,
        home_galaxy=meta.home_galaxy,
        tutorial_fight_pending=ctx.tutorial_fight_pending,
    )
    if (
        stage0_enabled
        and not is_spacia
        and status_color == "yellow"
        and (not stage0_yellow or report.fleet or report.defense)
    ):
        return None
    allow_sb = bool(getattr(cfg, "starbases_fly_missions", False))
    capped = is_spacia or (status_color != "yellow")
    spacia_refill = extract_spacia_refill_map(ctx.stats_sources) if is_spacia else None
    atk_24h = ctx.bash_tracker.attacks_last_24h(norm_coords, timestamp=ctx.ref_now) if capped else 0
    latest_atk_ts = max((r.launched_ts for r in ctx.own_raids.get(norm_coords, ())), default=0.0) if is_spacia else 0.0
    refill_miss = spacia_refill is None or norm_coords not in spacia_refill
    needs_post_battle_probe = is_spacia and atk_24h == 1 and latest_atk_ts > spied_ts and refill_miss
    miner_spec = _safe_strategy_int((getattr(ctx.state, "specs", None) or {}).get("miner", 0), 0)
    best_rph: float | None = None
    for orig_coords, avail_ships in meta.attack_origins:
        rph = _respy_eval_candidate(
            slot,
            report,
            cfg,
            ctx,
            meta,
            orig_coords,
            avail_ships,
            stage0_yellow=stage0_yellow,
            allow_sb=allow_sb,
            capped=capped,
            atk_24h=atk_24h,
            needs_post_battle_probe=needs_post_battle_probe,
            spacia_refill=spacia_refill,
            miner_spec=miner_spec,
        )
        if rph is not None:
            best_rph = rph if best_rph is None else max(best_rph, rph)
    return best_rph


def _should_respy_stale_target(
    raw: Mapping[str, object],
    slot: _TargetSlot,
    spied_ts: float,
    spied_res: Resources,
    res: Resources,
    clean_fleet: dict[str, int],
    clean_defense: dict[str, int],
    cfg: StrategyConfig,
    ctx: _FleetContext,
    meta: _SpyContextMeta,
) -> float | None:
    """Return max expected RPH when raid rule would attack next cycle if fresh, else None."""
    if not cfg.allow_raids or not meta.attack_origins or ctx.tutorial_fight_pending or ctx.tutorial_escape_pending:
        return None
    if slot.is_spacia and any(
        r.loot.is_zero() and (ctx.ref_now - r.launched_ts) < 4 * 3600.0 for r in ctx.own_raids.get(slot.coords, ())
    ):
        return None
    if res.is_zero() and not spied_res.is_zero() and not slot.is_spacia:
        return None
    if is_stage0_enabled(cfg) and not slot.is_spacia and slot.status_color == "yellow":
        t_gal, _, _ = _parse_gal_sys_pos(slot.coords)
        if t_gal != meta.home_galaxy:
            return None
        if clean_fleet or clean_defense:
            return None
    defence_hidden = (
        bool(raw.get("defence_hidden", False))
        or raw.get("ships") is False
        or raw.get("report_ships") is False
        or bool(raw.get("probe_shot_down", False))
    )
    if defence_hidden and not clean_fleet and not clean_defense:
        if spied_ts <= 0.0 or (ctx.ref_now - spied_ts) < SPY_HIDDEN_COOLDOWN_SECONDS:
            return None
    base_rep = CombatReport(
        target_coords=slot.coords,
        owner=slot.owner,
        resources=res,
        fleet=clean_fleet,
        defense=clean_defense,
        is_spacia=slot.is_spacia,
    )
    report = _respy_eval_report(slot, base_rep, meta, ctx, spied_ts=spied_ts, spied_res=spied_res)
    return _best_respy_rph_for_report(slot, report, cfg, ctx, meta, spied_ts=spied_ts)
