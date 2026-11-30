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
from backend.core.config import StrategyConfig
from backend.core.model import Resources
from backend.core.page_cost import should_hold_attack_candidate
from backend.core.spy_hygiene import (
    check_hostile_target_precheck,
    check_spy_probe_hygiene,
    extract_recent_spy_launch_map,
    soft_spy_budget_24h,
)
from backend.planner.heuristics._common import _parse_gal_sys_pos, _safe_strategy_int
from backend.planner.heuristics._fleet_context import _FleetContext, _TargetSlot
from backend.planner.heuristics._fleet_open_price_fast import _OpenPriceFastContext
from backend.planner.heuristics._fleet_raid_rules import is_stage0_enabled, is_stage0_yellow_target
from backend.planner.heuristics._fleet_respy_fast import _RespyFastTables, best_respy_rph_fast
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


def _eval_respy_origin_slow(
    orig_coords: str,
    avail_ships: Mapping[str, int],
    slot: _TargetSlot,
    report: CombatReport,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    meta: _SpyContextMeta,
    *,
    stage0_yellow: bool,
    allow_sb: bool,
    capped: bool,
    eff_threshold: float,
) -> float | None:
    norm_coords, is_spacia, status_color = slot.coords, slot.is_spacia, slot.status_color
    cand_pool = {"s3": max(0, _safe_strategy_int(avail_ships.get("s3", 0), 0))} if stage0_yellow else avail_ships
    ships = select_raid_fleet(
        cand_pool,
        report,
        orig_coords,
        norm_coords,
        researches=ctx.state.researches,
        plunder_percent=meta.plunder_pct,
        allow_starbases=False if stage0_yellow else allow_sb,
    )
    if not ships:
        return None
    out_s = estimate_fleet_flight_seconds(
        orig_coords, norm_coords, ships, researches=ctx.state.researches, round_trip=False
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
    )
    if rec is None or not rec.combat.safe_to_attack:
        return None
    if (
        capped
        and too_small_for_capped_target(ships, report, meta.capped_floor, plunder_percent=meta.plunder_pct)
        and ctx.bash_tracker.attacks_last_24h(norm_coords, timestamp=ctx.ref_now) > 0
    ):
        return None
    total_res = max(0, int(rec.total_plunder_resources))
    if total_res <= 0:
        loot = rec.combat.expected_loot
        total_res = max(0, loot.pig_iron) + max(0, loot.metal) + max(0, loot.kryptonite) + max(0, loot.spice)
    fuel_spice = estimate_escape_fuel_spice(
        ships, origin_coords=orig_coords, dest_coords=norm_coords, researches=ctx.state.researches
    )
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
    rt_s = float(rec.flight_seconds or 0.0) or round(2.0 * out_s, 2)
    rph = estimate_resource_per_hour(total_res, rt_s)
    if meta.min_rph > 0.0 and rph < meta.min_rph - 1e-6:
        return None
    if (
        not stage0_yellow
        and meta.recycle_floor_48h > 0.0
        and rph < meta.recycle_floor_48h - 1e-6
        and _respy_competes_with_harvest(ctx, meta, orig_coords, ships, rph)
    ):
        return None
    return rph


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
    latest_own_ts = max((r.launched_ts for r in ctx.own_raids.get(slot.coords, ())), default=0.0)
    stale_h = max(4.0, (ctx.ref_now - max(float(spied_ts), float(latest_own_ts))) / 3600.0)
    r_cur, r_sp = report.resources, spied_res
    cur_tot = max(0, r_cur.pig_iron) + max(0, r_cur.metal) + max(0, r_cur.kryptonite) + max(0, r_cur.spice)
    sp_tot = float(max(0, r_sp.pig_iron) + max(0, r_sp.metal) + max(0, r_sp.kryptonite) + max(0, r_sp.spice))
    plunder_ratio = max(0.01, float(meta.plunder_pct) / 100.0)
    grown_tot = (
        (float(meta.spacia_prior) / plunder_ratio) * min(1.0, stale_h / 24.0)
        if meta.spacia_prior > 0
        else (sp_tot * min(1.0, stale_h / 24.0) if report.resources.is_zero() else 0.0)
    )
    if grown_tot <= float(cur_tot):
        return report
    each = max(1, int(round(grown_tot / 4.0)))
    return replace(report, resources=Resources(pig_iron=each, metal=each, kryptonite=each, spice=each))


def _best_respy_rph_for_report(
    slot: _TargetSlot,
    report: CombatReport,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    meta: _SpyContextMeta,
) -> float | None:
    if meta.fast_tables is not None:
        return best_respy_rph_fast(
            slot, report, cfg, ctx, meta, meta.fast_tables, respy_competes_fn=_respy_competes_with_harvest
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
    capped = is_spacia or status_color != "yellow"
    eff_threshold = (
        meta.page_cost_threshold
        if meta.page_cost_threshold > 0.0
        else (meta.page_price_res if (stage0_yellow and meta.page_cost_enabled) else 0.0)
    )
    best_rph: float | None = None
    for orig_coords, avail_ships in meta.attack_origins:
        rph = _eval_respy_origin_slow(
            orig_coords,
            avail_ships,
            slot,
            report,
            cfg,
            ctx,
            meta,
            stage0_yellow=stage0_yellow,
            allow_sb=allow_sb,
            capped=capped,
            eff_threshold=eff_threshold,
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
    report = _respy_eval_report(
        slot,
        CombatReport(
            target_coords=slot.coords,
            owner=slot.owner,
            resources=res,
            fleet=clean_fleet,
            defense=clean_defense,
            is_spacia=slot.is_spacia,
        ),
        meta,
        ctx,
        spied_ts=spied_ts,
        spied_res=spied_res,
    )
    return _best_respy_rph_for_report(slot, report, cfg, ctx, meta)


def apply_respy_budget_and_quiet(
    respy_exec: list[_RawSpyEntry],
    respy_hold: list[_RawSpyEntry],
    *,
    quiet_active: bool,
    quiet_window: str,
    tutorial_spy_pending: bool,
    recent_u: int,
    recent_r: int,
    planned_unspied_exec: int,
    raids_24h: int,
) -> tuple[list[_RawSpyEntry], list[_RawSpyEntry]]:
    """Apply operator quiet hours and soft 24h `SPY` cap to `respy_spies`."""
    if not respy_exec:
        return respy_exec, respy_hold
    held_extra: list[_RawSpyEntry] = []
    if quiet_active and not tutorial_spy_pending:
        suffix = f" [Hold: Quiet hours UTC ({quiet_window or 'active'})]"
        for hold, tag, prio, s10_s, score, nc, act in respy_exec:
            held_act = replace(act, executable_now=False, reason=f"{act.reason}{suffix}")
            held_extra.append((1 if hold == 0 else hold, tag, prio, s10_s, score, nc, held_act))
        return [], sorted([*respy_hold, *held_extra], key=lambda x: (-x[4], x[3], x[5]))
    soft_cap = soft_spy_budget_24h(raids_24h)
    used_before = max(0, recent_u) + max(0, recent_r) + max(0, planned_unspied_exec)
    rem_slots = max(0, soft_cap - used_before)
    if len(respy_exec) <= rem_slots:
        return respy_exec, respy_hold
    kept = respy_exec[:rem_slots]
    used_total = used_before + len(kept)
    suffix = f" [Hold: Soft 24h SPY budget ({used_total}/{soft_cap} for {raids_24h} raids)]"
    for hold, tag, prio, s10_s, score, nc, act in respy_exec[rem_slots:]:
        held_act = replace(act, executable_now=False, reason=f"{act.reason}{suffix}")
        held_extra.append((1 if hold == 0 else hold, tag, prio, s10_s, score, nc, held_act))
    return kept, sorted([*respy_hold, *held_extra], key=lambda x: (-x[4], x[3], x[5]))


def is_occupied_spy_blocked_by_hygiene(
    raw: Mapping[str, object],
    norm_coords: str,
    slot: _TargetSlot,
    *,
    spied_ts: float,
    is_spacia: bool,
    status_color: str,
    ctx: _FleetContext,
    recent_launches: Mapping[str, float] | None = None,
) -> bool:
    """Return True if an occupied target should not emit a `SPY` action due to hygiene or eligibility rules."""
    eff_recent = recent_launches if recent_launches is not None else extract_recent_spy_launch_map(ctx.stats_sources)
    if (
        check_spy_probe_hygiene(
            coords=norm_coords,
            in_flight=(norm_coords in ctx.in_flight_spy_coords),
            last_spied_ts=spied_ts,
            last_spy_launch_ts=eff_recent.get(norm_coords, 0.0),
            now_ts=ctx.ref_now,
        )
        is not None
    ):
        return True
    if ctx.tutorial_spy_pending:
        return False
    tgt_inactive = bool(raw.get("is_inactive", False) or status_color == "yellow")
    raw_pts = raw.get("points")
    tgt_pts = _safe_strategy_int(raw_pts, -1) if raw_pts is not None else None
    if tgt_pts is not None and tgt_pts < 0:
        tgt_pts = None
    if (
        check_hostile_target_precheck(
            kind="SPY",
            target_coords=norm_coords,
            own_newbie_protection=bool(ctx.state.newbie_protection),
            own_points=ctx.state.account_points,
            target_status_color=status_color,
            target_is_inactive=tgt_inactive,
            target_is_spacia=is_spacia,
            target_points=tgt_pts,
            target_owner=slot.owner,
            target_planet_name=slot.name,
        )
        is not None
    ):
        return True
    return not ctx.bash_tracker.can_attack(
        norm_coords, is_inactive=tgt_inactive, is_spacia=is_spacia, timestamp=ctx.ref_now
    )
