"""Spy target selection, system-view grouping, 1h view cap, quiet hours, and >=50% never-spied budget."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import MAX_RAID_OUTBOUND_SECONDS, estimate_fleet_flight_seconds, normalize_coords
from backend.combat.harvest_floor import ReadyHarvestDemand
from backend.combat.raid_fleet import capped_target_cargo_floor
from backend.combat.scanner import resolve_home_galaxy
from backend.combat.slot_yardstick import extract_recycle_median_rph_48h
from backend.combat.spacia_cadence import extract_spacia_refill_map
from backend.combat.specs import plunder_percent_for_specs
from backend.combat.target_discovery import (
    apply_discovery_cap_and_quiet,
    compute_unspied_loot_priors,
    is_in_quiet_hours_utc,
    min_flight_times_seconds,
    order_discovery_targets_by_system,
    order_spy_system_clusters_with_budget,
    raid_origins_and_reference_ships,
)
from backend.core.config import StrategyConfig
from backend.core.model import Resources
from backend.core.open_price import OpenPriceVerdict, has_open_price_hold_marker
from backend.core.page_cost import enforcement_view_price_res, extract_attack_page_cost_params
from backend.core.raid_ships import RAID_CARGO_HULL_KEYS
from backend.core.spy_hygiene import extract_raids_24h, extract_recent_spy_launch_map
from backend.core.standing_save_slots import append_standing_save_relaunch_hold
from backend.planner.heuristics._cargo_helpers import _in_flight_ship_counts
from backend.planner.heuristics._common import (
    _parse_gal_sys_pos,
    _safe_strategy_float,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._fleet_context import _FleetContext, _TargetSlot
from backend.planner.heuristics._fleet_open_price import (
    evaluate_discovery_spy_with_ev,
    resolve_respy_open_price_verdict,
)
from backend.planner.heuristics._fleet_open_price_fast import build_open_price_fast_context
from backend.planner.heuristics._fleet_respy_fast import build_respy_fast_tables
from backend.planner.heuristics._fleet_respy_math import (
    extract_discovery_refusal_state as _extract_discovery_refusal_state,
)
from backend.planner.heuristics._fleet_respy_math import (
    extract_spy_budget_counts as _extract_spy_budget_counts,
)
from backend.planner.heuristics._fleet_respy_math import (
    min_flight_times_from_parts,
    s10_rt_seconds_fast,
)
from backend.planner.heuristics._fleet_spy_respy import (
    _should_respy_stale_target,
    apply_respy_budget_and_quiet,
    is_occupied_spy_blocked_by_hygiene,
)
from backend.planner.heuristics._fleet_spy_respy import (
    _SpyContextMeta as _SpyContextMeta,
)
from backend.planner.heuristics._types import _COMBAT_AND_RAID_SHIP_KEYS, PlannedAction

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_slots import _SlotReservations

_SpySortKey = tuple[int, int, float, str]
# (hold_rank, gal, sys, s10_rt_s, exp_rph, norm_coords, action)
_RawSpyEntry = tuple[int, int, int, float, float, str, PlannedAction]


def _build_spy_context_meta(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    *,
    slots: _SlotReservations | None = None,
    harvest_demand: ReadyHarvestDemand | None = None,
) -> _SpyContextMeta:
    plunder_pct = plunder_percent_for_specs(getattr(ctx.state, "specs", None))
    spacia_prior, yellow_prior = compute_unspied_loot_priors(ctx.raid_targets, plunder_percent=plunder_pct)
    raid_origins, ref_raid_ships = raid_origins_and_reference_ships(ctx.state)
    allow_sb = bool(getattr(cfg, "starbases_fly_missions", False))
    hulls = dict.fromkeys(RAID_CARGO_HULL_KEYS, 0)
    attack_origins: list[tuple[str, dict[str, int]]] = []
    origin_pids_by_coords: dict[str, int] = {}
    for p_atk, ships in ctx.pools.attack_planets:
        norm_p = normalize_coords(_safe_strategy_str(p_atk.coords))
        if norm_p and ships:
            attack_origins.append((norm_p, dict(ships)))
            origin_pids_by_coords[norm_p] = p_atk.planet_id
        for k in RAID_CARGO_HULL_KEYS:
            hulls[k] += max(0, ships.get(k, 0))
    in_flight = _in_flight_ship_counts(ctx.state).get("empire_in_flight")
    if isinstance(in_flight, Mapping):
        for k in RAID_CARGO_HULL_KEYS:
            hulls[k] += max(0, _safe_strategy_int(in_flight.get(k, 0), 0))
        if not attack_origins:
            inf_atk = {
                k: cnt
                for k in _COMBAT_AND_RAID_SHIP_KEYS
                if (allow_sb or k != "s16") and (cnt := max(0, _safe_strategy_int(in_flight.get(k, 0), 0))) > 0
            }
            if inf_atk:
                attack_origins.append((normalize_coords(_safe_strategy_str(ctx.pools.origin.coords)), inf_atk))
    margin = _safe_strategy_float(getattr(cfg, "combat_safety_margin", 1.4), 1.4)
    eff_margin = margin if margin > 0.0 else 1.4
    pc_on, pc_price, _est_atk, pc_thresh = extract_attack_page_cost_params(ctx.state, cfg)
    probe_c = _safe_strategy_str(ctx.pools.probe_planet.coords) if ctx.pools.probe_planet is not None else ""
    fast_tables = build_respy_fast_tables(
        ctx.state,
        cfg,
        attack_origins=attack_origins,
        raid_origins=raid_origins,
        ref_raid_ships=ref_raid_ships,
        probe_coords=probe_c,
        plunder_pct=plunder_pct,
        safety_margin=eff_margin,
    )
    spacia_refill = extract_spacia_refill_map(ctx.stats_sources)
    eff_refill = spacia_refill if spacia_refill is not None else {}
    op_ctx = build_open_price_fast_context(
        ctx.state,
        ctx,
        night_pricing=bool(getattr(cfg, "open_price_night_pricing", False)),
        spacia_prior=spacia_prior,
        spacia_refill_rph=eff_refill,
    )
    return _SpyContextMeta(
        plunder_pct=plunder_pct,
        spacia_prior=spacia_prior,
        yellow_prior=yellow_prior,
        raid_origins=raid_origins,
        ref_raid_ships=ref_raid_ships,
        attack_origins=attack_origins,
        capped_floor=capped_target_cargo_floor(fleet_cargo_capacity({k: v for k, v in hulls.items() if v > 0})),
        min_loot=max(0.0, _safe_strategy_float(getattr(cfg, "raid_min_loot_spice_eq", 1500.0), 1500.0)),
        min_rph=max(0.0, _safe_strategy_float(getattr(cfg, "attack_min_res_per_hour", 0.0), 0.0)),
        safety_margin=eff_margin,
        page_cost_threshold=pc_thresh,
        recycle_floor_48h=extract_recycle_median_rph_48h(ctx.state),
        view_price_res=enforcement_view_price_res(ctx.state, cfg=cfg, now_ts=ctx.ref_now)[0],
        spy_via_galaxy_bar=bool(getattr(cfg, "spy_via_galaxy_bar", False)),
        origin_pids_by_coords=origin_pids_by_coords,
        slots=slots,
        harvest_demand=harvest_demand,
        page_cost_enabled=bool(pc_on),
        page_price_res=float(pc_price),
        home_galaxy=resolve_home_galaxy(ctx.state),
        fast_tables=fast_tables,
        open_price_ctx=op_ctx,
        recent_spy_launches=extract_recent_spy_launch_map(ctx.stats_sources),
        spacia_refill_rph=eff_refill,
    )


def _enqueue_raid_spy_action(
    coords: str,
    norm_coords: str,
    tag: str,
    target_label: str,
    stale_intel: bool,
    exp_rph: float,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    target_list: list[_RawSpyEntry],
    *,
    open_price_verdict: OpenPriceVerdict | None = None,
    ev_note: str = "",
    s10_flight_s_override: float | None = None,
) -> None:
    probe_planet = ctx.pools.probe_planet
    if probe_planet is None:
        return
    t_gal, t_sys, _ = _parse_gal_sys_pos(norm_coords)
    max_spy_slots = ctx.max_slots_for(probe_planet)
    save_res = ctx.save_res_for(probe_planet)
    max_non_save_spy = max(0, max_spy_slots - save_res)
    used_spy = ctx.used_slots_for(probe_planet)
    s10_flight_s = (
        s10_flight_s_override
        if s10_flight_s_override is not None
        else estimate_fleet_flight_seconds(
            probe_planet.coords, norm_coords, {"s10": 1}, researches=ctx.state.researches, round_trip=True
        )
    )
    open_blocked = bool(open_price_verdict is not None and not open_price_verdict.allowed)
    can_exec_spy = bool(
        cfg.allow_galaxy_scan and ctx.pools.has_probes and used_spy < max_non_save_spy and not open_blocked
    )
    spy_reason = (
        f"{'Tutorial spy: ' if ctx.tutorial_spy_pending else ''}Send Spy probe (s10) to scout {tag} {coords}"
        + (" (refresh stale intel)" if (stale_intel and not ctx.tutorial_spy_pending) else f" before raiding{ev_note}")
    )
    if ctx.pools.designated_missing_probes:
        spy_reason += " [Hold: No Spy probes (s10) stationed on designated spy colony]"
    elif used_spy >= max_spy_slots:
        spy_reason += f" [Hold: Fleet slots full ({used_spy}/{max_spy_slots} in flight)]"
    elif save_res > 0 and used_spy >= max_non_save_spy:
        spy_reason = append_standing_save_relaunch_hold(spy_reason, used_spy, max_spy_slots, save_res)
    elif not cfg.allow_galaxy_scan:
        spy_reason += " [Hold: allow_galaxy_scan=false in Config]"
    if open_blocked and open_price_verdict is not None and open_price_verdict.hold_reason:
        spy_reason += f" {open_price_verdict.hold_reason}"
    act = PlannedAction(
        priority="P1",
        kind="SPY",
        planet_id=probe_planet.planet_id,
        planet_coords=_safe_strategy_str(probe_planet.coords),
        target_id=10,
        target_level=1,
        target_name=target_label,
        reason=spy_reason,
        executable_now=can_exec_spy,
    )
    target_list.append((0 if can_exec_spy else 1, t_gal, t_sys, s10_flight_s, exp_rph, norm_coords, act))


def _merge_spy_actions_with_budget(
    unspied_spies: list[_RawSpyEntry],
    respy_spies: list[_RawSpyEntry],
    ctx: _FleetContext,
    cfg: StrategyConfig,
) -> list[tuple[_SpySortKey, PlannedAction]]:
    recent_u, recent_r, spies_used_1h = _extract_spy_budget_counts(ctx.stats_sources)
    paused_ref, paused_until_ts, ref_streak = _extract_discovery_refusal_state(ctx.stats_sources, ref_now=ctx.ref_now)
    spies_cap = max(0, _safe_strategy_int(getattr(cfg, "discovery_spies_per_hour", 10), 10))
    quiet_window = _safe_strategy_str(getattr(cfg, "operator_quiet_hours_utc", ""))
    quiet_active = (not bool(getattr(cfg, "full_boost_enabled", False))) and is_in_quiet_hours_utc(
        ctx.ref_now, quiet_window
    )
    by_system_unspied = order_discovery_targets_by_system(unspied_spies)
    unspied_exec, unspied_hold = apply_discovery_cap_and_quiet(
        by_system_unspied,
        spies_used_1h=spies_used_1h,
        spies_cap=spies_cap,
        quiet_active=quiet_active,
        tutorial_spy_pending=ctx.tutorial_spy_pending,
        paused_refusals=paused_ref,
        paused_until_ts=paused_until_ts,
        consecutive_refusals=ref_streak,
    )
    respy_exec_raw = sorted((x for x in respy_spies if x[0] == 0), key=lambda x: (-x[4], x[3], x[5]))
    respy_hold_raw = sorted((x for x in respy_spies if x[0] != 0), key=lambda x: (-x[4], x[3], x[5]))
    raids_24h = extract_raids_24h(ctx.stats_sources, ref_now=ctx.ref_now)
    respy_exec, respy_hold = apply_respy_budget_and_quiet(
        respy_exec_raw,
        respy_hold_raw,
        quiet_active=quiet_active,
        quiet_window=quiet_window,
        tutorial_spy_pending=ctx.tutorial_spy_pending,
        recent_u=recent_u,
        recent_r=recent_r,
        planned_unspied_exec=len(unspied_exec),
        raids_24h=raids_24h,
    )
    exec_triples = order_spy_system_clusters_with_budget(
        [(*x[:6], (x[3], x[5], x[6])) for x in unspied_exec],
        [(x[3], x[5], x[6]) for x in respy_exec],
        recent_unspied_24h=recent_u,
        recent_respy_24h=recent_r,
    )
    hold_triples = order_spy_system_clusters_with_budget(
        [(*x[:6], (x[3], x[5], x[6])) for x in unspied_hold],
        [(x[3], x[5], x[6]) for x in respy_hold],
        recent_unspied_24h=recent_u,
        recent_respy_24h=recent_r,
    )
    return [
        ((0 if act.executable_now else 1, idx, s10_s, nc), act)
        for idx, (s10_s, nc, act) in enumerate(exec_triples + hold_triples)
    ]


def _resolve_respy_open_price(
    raw: Mapping[str, object],
    ctx: _FleetContext,
    meta: _SpyContextMeta,
    spied_res: Resources,
    res: Resources,
    *,
    is_spacia: bool | None = None,
    coords: str = "",
    spied_ts: float | None = None,
) -> OpenPriceVerdict:
    return resolve_respy_open_price_verdict(
        raw, ctx, meta, spied_res, res, is_spacia=is_spacia, coords=coords, spied_ts=spied_ts
    )


def _handle_occupied_spy(
    raw: Mapping[str, object],
    coords: str,
    norm_coords: str,
    slot: _TargetSlot,
    tag: str,
    target_label: str,
    spied_ts: float,
    spied_res: Resources,
    res: Resources,
    clean_fleet: dict[str, int],
    clean_defense: dict[str, int],
    has_intel: bool,
    stale_intel: bool,
    is_spacia: bool,
    status_color: str,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    meta: _SpyContextMeta,
    unspied_spies: list[_RawSpyEntry],
    respy_spies: list[_RawSpyEntry],
) -> bool:
    """Consider queueing SPY for an eligible occupied target; return True if target should skip raiding."""
    is_unspied_or_tut = bool(ctx.tutorial_spy_pending or not has_intel)
    if is_occupied_spy_blocked_by_hygiene(
        raw,
        norm_coords,
        slot,
        spied_ts=spied_ts,
        is_spacia=is_spacia,
        status_color=status_color,
        ctx=ctx,
        recent_launches=meta.recent_spy_launches,
    ):
        return is_unspied_or_tut
    ft = meta.fast_tables
    pre_rt_s: float | None = None
    if not ctx.tutorial_spy_pending and meta.raid_origins:
        if ft is not None and ft.raid_origin_parts:
            out_s, pre_rt_s = min_flight_times_from_parts(
                ft.raid_origin_parts, norm_coords, sqrt_speed=ft.ref_raid_sqrt_speed
            )
        else:
            out_s, pre_rt_s = min_flight_times_seconds(
                meta.raid_origins, norm_coords, ships=meta.ref_raid_ships, researches=ctx.state.researches
            )
        if out_s > MAX_RAID_OUTBOUND_SECONDS + 1e-6:
            return is_unspied_or_tut
    s10_rt = (
        s10_rt_seconds_fast(ft.probe_origin_parts, norm_coords, s10_sqrt_speed=ft.s10_sqrt_speed)
        if (ft is not None and ctx.pools.probe_planet is not None)
        else None
    )
    if is_unspied_or_tut:
        disc_res = evaluate_discovery_spy_with_ev(raw, norm_coords, cfg, ctx, meta, precomputed_rt_s=pre_rt_s)
        if disc_res is not None:
            op_verdict, ev_note, exp_rph_score = disc_res
            _enqueue_raid_spy_action(
                coords,
                norm_coords,
                tag,
                target_label,
                False,
                exp_rph_score,
                cfg,
                ctx,
                unspied_spies,
                open_price_verdict=op_verdict,
                ev_note=ev_note,
                s10_flight_s_override=s10_rt,
            )
        return True
    if stale_intel:
        respy_rph = _should_respy_stale_target(
            raw, slot, spied_ts, spied_res, res, clean_fleet, clean_defense, cfg, ctx, meta
        )
        if respy_rph is not None:
            op_verdict = _resolve_respy_open_price(
                raw, ctx, meta, spied_res, res, is_spacia=is_spacia, coords=norm_coords, spied_ts=spied_ts
            )
            _enqueue_raid_spy_action(
                coords,
                norm_coords,
                tag,
                target_label,
                True,
                respy_rph,
                cfg,
                ctx,
                respy_spies,
                open_price_verdict=op_verdict,
                s10_flight_s_override=s10_rt,
            )
    return False


def _spy_demand_planet_ids(
    cfg: StrategyConfig,
    spy_actions: Sequence[tuple[object, PlannedAction]],
    colony_spy_actions: Sequence[tuple[object, PlannedAction]],
) -> set[int]:
    """Colonies needing the reserved Spy slot (only probes permitted by scan/colonize flags)."""
    raid_scout_ok = bool(cfg.allow_galaxy_scan)
    colony_probe_ok = bool(cfg.allow_galaxy_scan or cfg.allow_colonize)
    return {
        sa.planet_id
        for _, sa in spy_actions
        if sa.executable_now or (raid_scout_ok and not has_open_price_hold_marker(sa.reason))
    } | {sa.planet_id for _, sa in colony_spy_actions if sa.executable_now or colony_probe_ok}
