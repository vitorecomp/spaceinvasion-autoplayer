"""Stale target re-spy evaluation using attack payback, page-cost, and yellow view-price rules."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from backend.combat.flight import (
    MAX_RAID_OUTBOUND_SECONDS,
    estimate_fleet_flight_seconds,
    estimate_resource_per_hour,
)
from backend.combat.raid_fleet import select_raid_fleet, too_small_for_capped_target
from backend.combat.raid_risk import raid_risk_reason
from backend.combat.simulator import CombatReport, score_raid_target
from backend.core.config import StrategyConfig
from backend.core.model import Resources
from backend.core.page_cost import should_hold_attack_candidate
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_str
from backend.planner.heuristics._fleet_context import _FleetContext, _TargetSlot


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


def _best_respy_rph_for_report(
    slot: _TargetSlot,
    report: CombatReport,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    meta: _SpyContextMeta,
) -> float | None:
    norm_coords, is_spacia, status_color = slot.coords, slot.is_spacia, slot.status_color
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
        if (
            should_hold_attack_candidate(
                expected_loot=total_res,
                page_threshold=meta.page_cost_threshold,
                view_price_res=meta.view_price_res,
                is_spacia=is_spacia,
                status_color=status_color,
            )
            > 0.0
        ):
            continue
        rt_s = float(rec.flight_seconds or 0.0) or round(2.0 * out_s, 2)
        rph = estimate_resource_per_hour(total_res, rt_s)
        if (meta.min_rph > 0.0 and rph < meta.min_rph - 1e-6) or (
            meta.recycle_floor_48h > 0.0 and rph < meta.recycle_floor_48h - 1e-6
        ):
            continue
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
        target_coords=slot.coords,
        owner=slot.owner,
        resources=res,
        fleet=clean_fleet,
        defense=clean_defense,
        is_spacia=slot.is_spacia,
    )
    return _best_respy_rph_for_report(slot, report, cfg, ctx, meta)
