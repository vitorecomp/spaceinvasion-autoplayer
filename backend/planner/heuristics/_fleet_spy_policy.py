"""Spy target selection, system-view grouping, 1h view cap, quiet hours, and >=50% never-spied budget."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import (
    MAX_RAID_OUTBOUND_SECONDS,
    estimate_fleet_flight_seconds,
    estimate_resource_per_hour,
    normalize_coords,
)
from backend.combat.raid_fleet import (
    capped_target_cargo_floor,
    select_raid_fleet,
    too_small_for_capped_target,
)
from backend.combat.raid_risk import raid_risk_reason
from backend.combat.simulator import CombatReport, score_raid_target
from backend.combat.slot_yardstick import extract_recycle_median_rph_48h
from backend.combat.specs import plunder_percent_for_specs
from backend.combat.target_discovery import (
    apply_discovery_cap_and_quiet,
    compute_unspied_loot_priors,
    expected_target_loot,
    is_in_quiet_hours_utc,
    min_flight_times_seconds,
    order_discovery_targets_by_system,
    order_spy_system_clusters_with_budget,
    raid_origins_and_reference_ships,
)
from backend.core.config import StrategyConfig
from backend.core.model import Resources
from backend.core.page_cost import extract_attack_page_cost_params, should_hold_attack_by_page_cost
from backend.core.raid_ships import RAID_CARGO_HULL_KEYS
from backend.planner.heuristics._cargo_helpers import _in_flight_ship_counts
from backend.planner.heuristics._common import (
    _parse_gal_sys_pos,
    _safe_strategy_float,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._fleet_context import _FleetContext, _TargetSlot
from backend.planner.heuristics._types import _COMBAT_AND_RAID_SHIP_KEYS, PlannedAction

_SpySortKey = tuple[int, int, float, str]
# (hold_rank, gal, sys, s10_rt_s, exp_rph, norm_coords, action)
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


def _build_spy_context_meta(cfg: StrategyConfig, ctx: _FleetContext) -> _SpyContextMeta:
    plunder_pct = plunder_percent_for_specs(getattr(ctx.state, "specs", None))
    spacia_prior, yellow_prior = compute_unspied_loot_priors(ctx.raid_targets, plunder_percent=plunder_pct)
    raid_origins, ref_raid_ships = raid_origins_and_reference_ships(ctx.state)
    allow_sb = bool(getattr(cfg, "starbases_fly_missions", False))
    hulls = dict.fromkeys(RAID_CARGO_HULL_KEYS, 0)
    attack_origins: list[tuple[str, dict[str, int]]] = []
    for p_atk, ships in ctx.pools.attack_planets:
        norm_p = normalize_coords(_safe_strategy_str(p_atk.coords))
        if norm_p and ships:
            attack_origins.append((norm_p, dict(ships)))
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
    _pc_on, _pc_price, _est_atk, pc_thresh = extract_attack_page_cost_params(ctx.state, cfg)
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
        safety_margin=margin if margin > 0.0 else 1.4,
        page_cost_threshold=pc_thresh,
        recycle_floor_48h=extract_recycle_median_rph_48h(ctx.state),
    )


def _best_respy_rph_for_report(
    norm_coords: str,
    slot: _TargetSlot,
    report: CombatReport,
    is_spacia: bool,
    status_color: str,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    meta: _SpyContextMeta,
) -> float | None:
    allow_sb = bool(getattr(cfg, "starbases_fly_missions", False))
    capped = is_spacia or (status_color != "yellow")
    best_rph: float | None = None
    for orig_coords, avail_ships in meta.attack_origins:
        ships = select_raid_fleet(
            avail_ships,
            report,
            orig_coords,
            norm_coords,
            researches=ctx.state.researches,
            plunder_percent=meta.plunder_pct,
            allow_starbases=allow_sb,
        )
        if not ships:
            continue
        out_s = estimate_fleet_flight_seconds(
            orig_coords, norm_coords, ships, researches=ctx.state.researches, round_trip=False
        )
        if out_s > MAX_RAID_OUTBOUND_SECONDS + 1e-6:
            continue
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
            continue
        if (
            capped
            and too_small_for_capped_target(ships, report, meta.capped_floor, plunder_percent=meta.plunder_pct)
            and ctx.bash_tracker.attacks_last_24h(norm_coords, timestamp=ctx.ref_now) > 0
        ):
            continue
        total_res = max(0, int(rec.total_plunder_resources))
        if total_res <= 0:
            loot = rec.combat.expected_loot
            total_res = max(0, loot.pig_iron) + max(0, loot.metal) + max(0, loot.kryptonite) + max(0, loot.spice)
        if should_hold_attack_by_page_cost(
            expected_loot=total_res, threshold_res=meta.page_cost_threshold, has_known_stock=True, is_tutorial=False
        ):
            continue
        rt_s = float(rec.flight_seconds or 0.0) or round(2.0 * out_s, 2)
        rph = estimate_resource_per_hour(total_res, rt_s)
        if meta.min_rph > 0.0 and rph < meta.min_rph - 1e-6:
            continue
        if meta.recycle_floor_48h > 0.0 and rph < meta.recycle_floor_48h - 1e-6:
            continue
        best_rph = rph if best_rph is None else max(best_rph, rph)
    return best_rph


def _should_respy_stale_target(
    raw: Mapping[str, object],
    norm_coords: str,
    slot: _TargetSlot,
    spied_ts: float,
    spied_res: Resources,
    res: Resources,
    clean_fleet: dict[str, int],
    clean_defense: dict[str, int],
    is_spacia: bool,
    status_color: str,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    meta: _SpyContextMeta,
) -> float | None:
    """Return max expected RPH when raid rule would attack next cycle if fresh, else None."""
    if not cfg.allow_raids or not meta.attack_origins or ctx.tutorial_fight_pending or ctx.tutorial_escape_pending:
        return None
    if res.is_zero() and not spied_res.is_zero():
        return None
    if raw.get("ships") is False or raw.get("report_ships") is False or bool(raw.get("probe_shot_down", False)):
        if not clean_fleet and not clean_defense:
            return None
    if raid_risk_reason(
        last_battle_lost=bool(raw.get("last_battle_lost", False)),
        last_battle_ts=_safe_strategy_float(raw.get("last_battle_ts"), 0.0),
        last_battle_date=_safe_strategy_str(raw.get("last_battle_date")),
        last_battle_met_defence=bool(raw.get("last_battle_met_defence", False)),
        defence_hidden=raw.get("ships") is False or raw.get("report_ships") is False,
        last_spy_ts=spied_ts,
        shows_defence=bool(clean_fleet or clean_defense),
    ):
        return None
    report = CombatReport(
        target_coords=norm_coords,
        owner=slot.owner,
        resources=res,
        fleet=clean_fleet,
        defense=clean_defense,
        is_spacia=is_spacia,
    )
    return _best_respy_rph_for_report(norm_coords, slot, report, is_spacia, status_color, cfg, ctx, meta)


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
) -> None:
    probe_planet = ctx.pools.probe_planet
    if probe_planet is None:
        return
    t_gal, t_sys, _ = _parse_gal_sys_pos(norm_coords)
    max_spy_slots = ctx.max_slots_for(probe_planet)
    used_spy = ctx.used_slots_for(probe_planet)
    s10_flight_s = estimate_fleet_flight_seconds(
        probe_planet.coords,
        norm_coords,
        {"s10": 1},
        researches=ctx.state.researches,
        round_trip=True,
    )
    can_exec_spy = bool(cfg.allow_galaxy_scan and ctx.pools.has_probes and used_spy < max_spy_slots)
    spy_reason = (
        f"{'Tutorial spy: ' if ctx.tutorial_spy_pending else ''}Send Spy probe (s10) to scout {tag} {coords}"
        + (" (refresh stale intel)" if (stale_intel and not ctx.tutorial_spy_pending) else " before raiding")
    )
    if ctx.pools.designated_missing_probes:
        spy_reason += " [Hold: No Spy probes (s10) stationed on designated spy colony]"
    elif used_spy >= max_spy_slots:
        spy_reason += f" [Hold: Fleet slots full ({used_spy}/{max_spy_slots} in flight)]"
    elif not cfg.allow_galaxy_scan:
        spy_reason += " [Hold: allow_galaxy_scan=false in Config]"
    target_list.append(
        (
            0 if can_exec_spy else 1,
            t_gal,
            t_sys,
            s10_flight_s,
            exp_rph,
            norm_coords,
            PlannedAction(
                priority="P1",
                kind="SPY",
                planet_id=probe_planet.planet_id,
                planet_coords=_safe_strategy_str(probe_planet.coords),
                target_id=10,
                target_level=1,
                target_name=target_label,
                reason=spy_reason,
                executable_now=can_exec_spy,
            ),
        )
    )


def _extract_spy_budget_counts(stats_sources: Sequence[Mapping[str, object]]) -> tuple[int, int, int]:
    for src in stats_sources:
        raw_budget = src.get("spy_budget_24h")
        if isinstance(raw_budget, Mapping):
            return (
                max(0, _safe_strategy_int(raw_budget.get("unspied", raw_budget.get("unspied_24h", 0)), 0)),
                max(0, _safe_strategy_int(raw_budget.get("respy", raw_budget.get("respy_24h", 0)), 0)),
                max(0, _safe_strategy_int(raw_budget.get("discovery_spies_1h", 0), 0)),
            )
    return 0, 0, 0


def _merge_spy_actions_with_budget(
    unspied_spies: list[_RawSpyEntry],
    respy_spies: list[_RawSpyEntry],
    ctx: _FleetContext,
    cfg: StrategyConfig,
) -> list[tuple[_SpySortKey, PlannedAction]]:
    recent_u, recent_r, spies_used_1h = _extract_spy_budget_counts(ctx.stats_sources)
    spies_cap = max(0, _safe_strategy_int(getattr(cfg, "discovery_spies_per_hour", 10), 10))
    quiet_active = is_in_quiet_hours_utc(ctx.ref_now, _safe_strategy_str(getattr(cfg, "operator_quiet_hours_utc", "")))
    by_system_unspied = order_discovery_targets_by_system(unspied_spies)
    unspied_exec, unspied_hold = apply_discovery_cap_and_quiet(
        by_system_unspied,
        spies_used_1h=spies_used_1h,
        spies_cap=spies_cap,
        quiet_active=quiet_active,
        tutorial_spy_pending=ctx.tutorial_spy_pending,
    )
    respy_exec = sorted((x for x in respy_spies if x[0] == 0), key=lambda x: (-x[4], x[3], x[5]))
    respy_hold = sorted((x for x in respy_spies if x[0] != 0), key=lambda x: (-x[4], x[3], x[5]))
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
    if norm_coords in ctx.in_flight_spy_coords:
        return is_unspied_or_tut
    if not ctx.tutorial_spy_pending and meta.raid_origins:
        out_s, _ = min_flight_times_seconds(
            meta.raid_origins, norm_coords, ships=meta.ref_raid_ships, researches=ctx.state.researches
        )
        if out_s > MAX_RAID_OUTBOUND_SECONDS + 1e-6:
            return is_unspied_or_tut
    if is_unspied_or_tut:
        exp_loot = expected_target_loot(
            raw,
            spacia_prior_loot=meta.spacia_prior,
            yellow_prior_loot=meta.yellow_prior,
            plunder_percent=meta.plunder_pct,
        )
        _, rt_s = min_flight_times_seconds(
            meta.raid_origins, norm_coords, ships=meta.ref_raid_ships, researches=ctx.state.researches
        )
        exp_rph = estimate_resource_per_hour(exp_loot, rt_s)
        _enqueue_raid_spy_action(coords, norm_coords, tag, target_label, False, exp_rph, cfg, ctx, unspied_spies)
        return True
    if stale_intel:
        respy_rph = _should_respy_stale_target(
            raw,
            norm_coords,
            slot,
            spied_ts,
            spied_res,
            res,
            clean_fleet,
            clean_defense,
            is_spacia,
            status_color,
            cfg,
            ctx,
            meta,
        )
        if respy_rph is not None:
            _enqueue_raid_spy_action(coords, norm_coords, tag, target_label, True, respy_rph, cfg, ctx, respy_spies)
    return False
