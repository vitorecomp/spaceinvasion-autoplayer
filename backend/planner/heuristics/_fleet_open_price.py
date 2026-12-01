"""Heuristic-layer `open_price` gating adapters shared by raid, spy, and Hub-loan planners."""

from __future__ import annotations

from collections.abc import Mapping
import math
from typing import TYPE_CHECKING

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import estimate_resource_per_hour
from backend.combat.simulator import RaidRecommendation
from backend.combat.target_discovery import expected_target_loot, min_flight_times_seconds
from backend.core._open_price_missions import (
    evaluate_attack_open_price,
    evaluate_spy_open_price,
    gate_transport_action_open_price,
)
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.core.open_price import OpenPriceVerdict
from backend.core.page_cost import should_skip_discovery_probe_by_view_price
from backend.core.target_blocks import is_discovery_scan_fresh
from backend.planner._eta_helpers import format_duration
from backend.planner.heuristics._common import _parse_gal_sys_pos, _safe_strategy_float, _safe_strategy_int
from backend.planner.heuristics._fleet_context import _FleetContext
from backend.planner.heuristics._fleet_open_price_fast import (
    _OpenPriceFastContext,
    build_open_price_fast_context,
    compute_respy_expected_plunder,
    estimate_regenerated_spacia_stock,
    eval_attack_open_price_hold_fast,
    eval_spy_open_price_fast,
)
from backend.planner.heuristics._transport_format import format_loan_action

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_spy_respy import _SpyContextMeta


def resolve_attack_open_price_hold(
    state: GameState,
    ctx: _FleetContext,
    origin: PlanetState,
    rec: RaidRecommendation,
    ships: Mapping[str, int],
) -> str | None:
    """Return `open_price` hold reason when expected `ATTACK` plunder fails threshold, else `None`."""
    miner_spec = _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0)
    cargo_cap = fleet_cargo_capacity(ships, miner_spec_level=miner_spec) if ships else 0
    verdict = evaluate_attack_open_price(
        state,
        planet_id=origin.planet_id,
        plunder_res=rec.combat.expected_loot,
        cargo_cap=cargo_cap if cargo_cap > 0 else None,
        is_tutorial=ctx.tutorial_fight_pending,
        now_ts=ctx.ref_now,
        hostile_locked_pids=ctx.hostile_locked_pids,
    )
    if verdict.allowed or not verdict.hold_reason:
        return None
    return verdict.hold_reason


def resolve_spy_open_price_verdict(
    raw: Mapping[str, object],
    ctx: _FleetContext,
    *,
    plunder_pct: int,
    is_respy: bool,
    spied_res: Resources | None = None,
    res: Resources | None = None,
    is_spacia: bool | None = None,
    coords: str = "",
    spied_ts: float | None = None,
    spacia_prior: int | None = None,
    spacia_refill_rph: Mapping[str, float] | None = None,
) -> OpenPriceVerdict:
    """Evaluate a prospective `SPY` probe launch against `open_price`."""
    probe_pid = ctx.pools.probe_planet.planet_id if ctx.pools.probe_planet is not None else 0
    avg_loot = raw.get("avg_attack_loot")
    exp_plunder: Resources | None = None
    if is_respy and res is not None and spied_res is not None:
        exp_plunder = compute_respy_expected_plunder(
            raw,
            plunder_pct=plunder_pct,
            spied_res=spied_res,
            res=res,
            ref_now=ctx.ref_now,
            spied_ts=spied_ts,
            is_spacia=is_spacia,
            coords=coords,
            own_raids_by_coords=ctx.own_raids,
            spacia_refill_rph=spacia_refill_rph,
            spacia_prior=spacia_prior,
            raid_targets=ctx.raid_targets,
            stats_sources=ctx.stats_sources,
        )
    return evaluate_spy_open_price(
        ctx.state,
        planet_id=probe_pid,
        is_respy=is_respy,
        target_plunder_res=exp_plunder,
        target_avg_loot=avg_loot if isinstance(avg_loot, Mapping) else None,
        is_tutorial=ctx.tutorial_spy_pending,
        now_ts=ctx.ref_now,
        hostile_locked_pids=ctx.hostile_locked_pids,
    )


def resolve_respy_open_price_verdict(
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
    """Evaluate stale re-spy `open_price` via fast or slow path using shared Spacia refill estimation."""
    if meta.open_price_ctx is not None:
        pid = ctx.pools.probe_planet.planet_id if ctx.pools.probe_planet is not None else 0
        return eval_spy_open_price_fast(
            meta.open_price_ctx,
            probe_pid=pid,
            raw=raw,
            plunder_pct=meta.plunder_pct,
            is_respy=True,
            spied_res=spied_res,
            res=res,
            is_spacia=is_spacia,
            coords=coords,
            spied_ts=spied_ts,
        )
    return resolve_spy_open_price_verdict(
        raw,
        ctx,
        plunder_pct=meta.plunder_pct,
        is_respy=True,
        spied_res=spied_res,
        res=res,
        is_spacia=is_spacia,
        coords=coords,
        spied_ts=spied_ts,
        spacia_prior=meta.spacia_prior,
        spacia_refill_rph=meta.spacia_refill_rph,
    )


def format_discovery_spy_ev_note(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    *,
    stale_intel: bool,
    has_attack_origins: bool,
    raid_rt_seconds: float,
    op_verdict: OpenPriceVerdict | None,
) -> tuple[str, float]:
    """Return `(reason_suffix, unlocked_ev_rph)` when a first-seen raid `SPY` clears active `open_price`."""
    if (
        stale_intel
        or ctx.tutorial_spy_pending
        or not bool(getattr(cfg, "allow_raids", False))
        or not has_attack_origins
        or raid_rt_seconds <= 0.0
        or op_verdict is None
        or not op_verdict.active
        or not op_verdict.allowed
        or op_verdict.exempt
    ):
        return "", 0.0
    net_ev_wtd = float(op_verdict.value_wtd) - float(op_verdict.open_price_wtd)
    if not math.isfinite(net_ev_wtd) or net_ev_wtd <= 0.0:
        return "", 0.0
    rt_h = max(1.0 / 3_600.0, float(raid_rt_seconds) / 3_600.0)
    ev_rph = round(net_ev_wtd / rt_h)
    if ev_rph <= 0:
        return "", 0.0
    return f" (ev ~{round(net_ev_wtd):,} · {format_duration(raid_rt_seconds)} raid · {ev_rph:,} res/h)", float(ev_rph)


def evaluate_discovery_spy_with_ev(
    raw: Mapping[str, object],
    norm_coords: str,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    meta: _SpyContextMeta,
    *,
    precomputed_rt_s: float | None = None,
) -> tuple[OpenPriceVerdict, str, float] | None:
    """Check discovery freshness/view-price and return `(verdict, ev_note, rank_rph)` when eligible."""
    max_scan_age_h = max(0, _safe_strategy_int(getattr(cfg, "discovery_max_scan_age_hours", 24), 24))
    s_gal, s_sys, _ = _parse_gal_sys_pos(norm_coords)
    raw_scan_ts = _safe_strategy_float(raw.get("last_scanned_ts"), 0.0)
    eff_scan_ts = raw_scan_ts if raw_scan_ts > 0.0 else ctx.scanned_map.get(f"{s_gal:02d}:{s_sys:03d}", 0.0)
    if not ctx.tutorial_spy_pending and not is_discovery_scan_fresh(
        eff_scan_ts, max_age_hours=max_scan_age_h, now_ts=ctx.ref_now
    ):
        return None
    exp_loot = expected_target_loot(
        raw,
        spacia_prior_loot=meta.spacia_prior,
        yellow_prior_loot=meta.yellow_prior,
        plunder_percent=meta.plunder_pct,
    )
    if should_skip_discovery_probe_by_view_price(
        expected_loot=exp_loot,
        view_price_res=meta.view_price_res,
        spy_via_galaxy_bar=meta.spy_via_galaxy_bar,
        is_tutorial=ctx.tutorial_spy_pending,
    ):
        return None
    if precomputed_rt_s is not None:
        rt_s = precomputed_rt_s
    else:
        _, rt_s = min_flight_times_seconds(
            meta.raid_origins, norm_coords, ships=meta.ref_raid_ships, researches=ctx.state.researches
        )
    if meta.open_price_ctx is not None:
        probe_pid = ctx.pools.probe_planet.planet_id if ctx.pools.probe_planet is not None else 0
        op_verdict = eval_spy_open_price_fast(
            meta.open_price_ctx, probe_pid=probe_pid, raw=raw, plunder_pct=meta.plunder_pct, is_respy=False
        )
    else:
        op_verdict = resolve_spy_open_price_verdict(raw, ctx, plunder_pct=meta.plunder_pct, is_respy=False)
    ev_note, ev_rph = format_discovery_spy_ev_note(
        cfg,
        ctx,
        stale_intel=False,
        has_attack_origins=bool(meta.attack_origins),
        raid_rt_seconds=rt_s,
        op_verdict=op_verdict,
    )
    score_rph = ev_rph if ev_rph > 0.0 else estimate_resource_per_hour(exp_loot, rt_s)
    return op_verdict, ev_note, score_rph


def format_and_gate_hub_loan(
    state: GameState,
    hub: PlanetState,
    *,
    dest: PlanetState,
    step_label: str,
    wait_hours: float,
    infinite_wait: bool,
    cargo: Resources,
    chosen_ships: Mapping[str, int],
    flight_s: float,
    rem_ships: dict[str, int],
    rem_surp: list[int],
    reserve_starbases: int,
    prefix: str,
    now_ts: float | None = None,
) -> PlannedAction:
    """Build, `open_price`-gate, and deduct pools for an executable `P1 TRANSPORT` hub loan."""
    act = format_loan_action(
        state,
        hub,
        dest=dest,
        step_label=step_label,
        wait_hours=wait_hours,
        infinite_wait=infinite_wait,
        cargo=cargo,
        chosen_ships=chosen_ships,
        flight_s=flight_s,
        reserve_starbases=reserve_starbases,
        prefix=prefix,
    )
    act = gate_transport_action_open_price(state, act, cargo, now_ts=now_ts)
    if not act.executable_now:
        return act
    for sk, qty in chosen_ships.items():
        if (left := max(0, rem_ships.get(sk, 0) - qty)) > 0:
            rem_ships[sk] = left
        else:
            rem_ships.pop(sk, None)
    for idx_r, rk in enumerate(("pig_iron", "metal", "kryptonite", "spice")):
        rem_surp[idx_r] = max(0, rem_surp[idx_r] - getattr(cargo, rk))
    return act


__all__ = [
    "_OpenPriceFastContext",
    "build_open_price_fast_context",
    "compute_respy_expected_plunder",
    "estimate_regenerated_spacia_stock",
    "eval_attack_open_price_hold_fast",
    "eval_spy_open_price_fast",
    "evaluate_discovery_spy_with_ev",
    "format_and_gate_hub_loan",
    "format_discovery_spy_ev_note",
    "resolve_attack_open_price_hold",
    "resolve_respy_open_price_verdict",
    "resolve_spy_open_price_verdict",
]
