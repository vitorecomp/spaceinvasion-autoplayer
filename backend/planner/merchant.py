"""Pure Merchant Assistant planner rule (multi-resource P1 unblock, hub starbase recipe balance, colony bulk)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import time

from backend.combat._points_helpers import estimate_hourly_economy
from backend.core.config import StrategyConfig
from backend.core.economy_focus import is_rank_economy_focus
from backend.core.merchant_status import (
    MERCHANT_FINAL_SWEEP_MIN_TRADE,
    is_merchant_final_sweep,
    is_merchant_in_cooldown,
    is_merchant_window_closed,
)
from backend.core.model import GameState, PlanetState, PlannedAction, normalize_planet_type
from backend.parsing.trade import DEFAULT_TRADE_RATES, TRADE_RES_LABELS, encode_merchant_target_id
from backend.planner._merchant_inflow import (
    ALL_RESOURCE_KEYS,
    MERCHANT_UNBLOCK_QUEUE_HORIZON_SECONDS,
    cap_give_for_storage,
    res_amount,
    resources_for_key,
)
from backend.planner._merchant_pig_reserve import PlanetPigKeep, compute_planet_pig_keep
from backend.planner._merchant_rank import emit_rank_rebalance_trades
from backend.planner._merchant_recipe import emit_recipe_balance_trades, recipe_balance_planet_ids
from backend.planner._merchant_unblock import build_over_cap_probe_action, emit_unblock_trades
from backend.planner._starbase_pig_value import extract_ai_pig_metal_weights, merchant_pig_hold_rates
from backend.planner._starbase_prices import PriceVec4

MERCHANT_MAX_TRADES_PER_CYCLE: int = 6
MERCHANT_UNBLOCK_MIN_GIVE: int = 20_000
MERCHANT_STORAGE_CAP_RATIO: float = 0.95


def _resolve_rates(merchant_status: Mapping[str, object] | None) -> dict[str, float]:
    rates = dict(DEFAULT_TRADE_RATES)
    if not isinstance(merchant_status, Mapping):
        return rates
    raw_rates = merchant_status.get("rates")
    if not isinstance(raw_rates, Mapping):
        return rates
    for key in DEFAULT_TRADE_RATES:
        val = raw_rates.get(key)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        fval = float(val)
        if math.isfinite(fval) and fval > 0.0:
            rates[key] = fval
    return rates


def compute_merchant_bulk_metal_pig(
    m0: float,
    k0: float,
    convertible_pig: float,
    rates: Mapping[str, float] | None = None,
) -> float:
    """Compute Pig iron `x*` routed to Metal in colony bulk trades (`P - x*` goes to Kryptonite)."""
    if convertible_pig <= 0.0 or not math.isfinite(convertible_pig):
        return 0.0
    eff_rates = rates if rates is not None else DEFAULT_TRADE_RATES
    m_pig = float(eff_rates.get("pig_iron", DEFAULT_TRADE_RATES["pig_iron"]))
    m_met = float(eff_rates.get("metal", DEFAULT_TRADE_RATES["metal"]))
    m_kryp = float(eff_rates.get("kryptonite", DEFAULT_TRADE_RATES["kryptonite"]))
    if m_pig <= 0.0 or m_met <= 0.0 or m_kryp <= 0.0:
        return 0.0
    r_m, r_k = m_met / m_pig, m_kryp / m_pig
    denom = 2.0 * r_m + 3.0 * r_k
    if denom <= 0.0:
        return 0.0
    raw = (3.0 * (float(k0) + r_k * float(convertible_pig)) - 2.0 * float(m0)) / denom
    return max(0.0, min(float(convertible_pig), raw))


def _collect_p01_needs(
    existing_plan: Sequence[PlannedAction],
) -> tuple[dict[int, dict[str, int]], dict[int, list[PlannedAction]]]:
    p01_needs: dict[int, dict[str, int]] = {}
    p01_actions_by_pid: dict[int, list[PlannedAction]] = {}
    for act in existing_plan:
        if act.priority not in ("P0", "P1") or act.kind in ("MERCHANT_TRADE", "TRANSPORT"):
            continue
        pid = int(act.planet_id)
        if pid <= 0:
            continue
        bucket = p01_needs.setdefault(pid, {k: 0 for k in ALL_RESOURCE_KEYS})
        for key in ALL_RESOURCE_KEYS:
            bucket[key] += res_amount(act.cost, key)
        p01_actions_by_pid.setdefault(pid, []).append(act)
    return p01_needs, p01_actions_by_pid


def _format_kept_tag(keep: PlanetPigKeep) -> str:
    if keep.upcoming_keep > 0:
        return f", kept {keep.total_kept:,} Pig iron ({keep.planned_kept:,} planned + {keep.floor_pig:,} floor)"
    if keep.total_kept > 0:
        return f", kept {keep.total_kept:,} Pig iron"
    return ""


def _build_bulk_trade_action(
    planet: PlanetState,
    *,
    to_id: int,
    to_key: str,
    raw_give: int,
    pct: float,
    sweep_tag: str,
    keep_tag: str,
    final_sweep: bool,
    rates: Mapping[str, float],
    virtual_stocks: dict[int, dict[str, int]],
    storage_cap_ratio: float = MERCHANT_STORAGE_CAP_RATIO,
) -> PlannedAction | None:
    if raw_give <= 0:
        return None
    pid = int(planet.planet_id)
    give_pig, recv_amt = cap_give_for_storage(
        raw_give,
        from_id=1,
        to_id=to_id,
        current_stock=virtual_stocks[pid][to_key],
        storage_cap=res_amount(planet.storage, to_key),
        rates=rates,
        storage_cap_ratio=storage_cap_ratio,
    )
    if give_pig <= 0 or recv_amt <= 0:
        return None
    to_label = TRADE_RES_LABELS[to_id]
    virtual_stocks[pid]["pig_iron"] = max(0, virtual_stocks[pid]["pig_iron"] - give_pig)
    virtual_stocks[pid][to_key] += recv_amt
    return PlannedAction(
        priority="P1" if final_sweep else "P2",
        kind="MERCHANT_TRADE",
        planet_id=pid,
        planet_coords=planet.coords,
        target_id=encode_merchant_target_id(1, to_id),
        target_name=f"Pig iron -> {to_label} (bulk)",
        target_level=give_pig,
        cost=resources_for_key("pig_iron", give_pig),
        reason=f"Merchant: {give_pig:,} Pig iron -> {recv_amt:,} {to_label} at [{planet.coords}] (bulk {pct:.1f}%{sweep_tag}{keep_tag})",
        executable_now=True,
    )


def _emit_bulk_trades(
    state: GameState,
    planets: Sequence[PlanetState],
    cfg: StrategyConfig,
    *,
    p01_needs: Mapping[int, Mapping[str, int]],
    p01_actions_by_pid: Mapping[int, Sequence[PlannedAction]],
    existing_plan: Sequence[PlannedAction],
    ai_plan_result: Mapping[str, object] | None,
    now_ts: float,
    rates: Mapping[str, float],
    virtual_stocks: dict[int, dict[str, int]],
    final_sweep: bool,
    max_trades: int,
    pig_weights: PriceVec4 | None = None,
    storage_cap_ratio: float = MERCHANT_STORAGE_CAP_RATIO,
) -> list[PlannedAction]:
    actions: list[PlannedAction] = []
    hold_all, hold_metal = merchant_pig_hold_rates(pig_weights, rates)
    if max_trades <= 0 or hold_all:
        return actions
    cfg_min = max(1, int(cfg.merchant_min_trade))
    eff_min_trade = min(cfg_min, MERCHANT_FINAL_SWEEP_MIN_TRADE) if final_sweep else cfg_min

    eligible: list[tuple[PlanetState, int, PlanetPigKeep]] = []
    for planet in planets:
        pid = int(planet.planet_id)
        keep = compute_planet_pig_keep(
            state,
            planet,
            cfg,
            p01_pig=p01_needs.get(pid, {}).get("pig_iron", 0),
            p01_actions=p01_actions_by_pid.get(pid, ()),
            existing_plan=existing_plan,
            ai_plan_result=ai_plan_result,
            now_ts=now_ts,
        )
        spare = max(0, virtual_stocks.get(pid, {}).get("pig_iron", 0) - keep.total_kept)
        if spare >= eff_min_trade:
            eligible.append((planet, spare, keep))
    total_p = sum(spare for _, spare, _ in eligible)
    if total_p <= 0:
        return actions

    hourly = estimate_hourly_economy(state)
    non_raid = [p for p in state.planets if normalize_planet_type(p) != "raid"]
    m_stock = sum(
        virtual_stocks.get(int(p.planet_id), {}).get("metal", max(0, int(p.resources.metal))) for p in non_raid
    )
    k_stock = sum(
        virtual_stocks.get(int(p.planet_id), {}).get("kryptonite", max(0, int(p.resources.kryptonite)))
        for p in non_raid
    )
    m0 = float(m_stock) + 24.0 * max(0.0, float(hourly.get("metal_per_hr", 0.0)))
    k0 = float(k_stock) + 24.0 * max(0.0, float(hourly.get("kryptonite_per_hr", 0.0)))
    metal_share = (
        0.0
        if hold_metal
        else max(0.0, min(1.0, compute_merchant_bulk_metal_pig(m0, k0, float(total_p), rates) / float(total_p)))
    )
    krypt_share = 1.0 - metal_share

    eligible.sort(key=lambda item: (-item[1], int(item[0].planet_id)))
    sweep_tag = ", final sweep" if final_sweep else ""
    for planet, spare, keep in eligible:
        if len(actions) >= max_trades:
            return actions
        pid = int(planet.planet_id)
        keep_tag = _format_kept_tag(keep)
        pig_to_metal = round(spare * metal_share)
        legs = (
            (2, "metal", pig_to_metal, metal_share * 100.0),
            (3, "kryptonite", max(0, spare - pig_to_metal), krypt_share * 100.0),
        )
        for to_id, to_key, raw_give, pct in legs:
            if len(actions) >= max_trades:
                return actions
            act = _build_bulk_trade_action(
                planet,
                to_id=to_id,
                to_key=to_key,
                raw_give=raw_give,
                pct=pct,
                sweep_tag=sweep_tag,
                keep_tag=keep_tag,
                final_sweep=final_sweep,
                rates=rates,
                virtual_stocks=virtual_stocks,
                storage_cap_ratio=storage_cap_ratio,
            )
            if act is not None:
                actions.append(act)
    return actions


def _collect_eligible_planets_and_stocks(
    state: GameState,
    cfg: StrategyConfig,
) -> tuple[list[PlanetState], dict[int, dict[str, int]]]:
    active = state.active_planet()
    raw_planets = list(state.planets) if cfg.allow_multi_planet else ([active] if active is not None else [])
    planets = [p for p in raw_planets if normalize_planet_type(p) != "raid"]
    if active is not None and cfg.allow_multi_planet:
        planets.sort(key=lambda p: (0 if p.planet_id == active.planet_id else 1, int(p.planet_id)))
    virtual_stocks = {
        int(p.planet_id): {k: max(0, res_amount(p.resources, k)) for k in ALL_RESOURCE_KEYS}
        for p in state.planets
        if normalize_planet_type(p) != "raid"
    }
    return planets, virtual_stocks


def _emit_post_unblock_trades(
    state: GameState,
    planets: Sequence[PlanetState],
    cfg: StrategyConfig,
    *,
    rank_mode: bool,
    rank_budget: int,
    use_recipe: bool,
    recipe_pids: set[int],
    hub_pid: int | None,
    p01_needs: Mapping[int, Mapping[str, int]],
    p01_actions_by_pid: Mapping[int, Sequence[PlannedAction]],
    existing_plan: Sequence[PlannedAction],
    ai_plan_result: Mapping[str, object] | None,
    now_ts: float,
    rates: Mapping[str, float],
    virtual_stocks: dict[int, dict[str, int]],
    final_sweep: bool,
    ignore_storage_cap: bool,
    cap_ratio: float,
    pig_weights: PriceVec4 | None,
) -> list[PlannedAction]:
    if rank_mode:
        return emit_rank_rebalance_trades(
            state,
            planets,
            cfg,
            hub_pid=hub_pid,
            existing_plan=existing_plan,
            p01_needs=p01_needs,
            rates=rates,
            virtual_stocks=virtual_stocks,
            ai_plan_result=ai_plan_result,
            now_ts=now_ts,
            final_sweep=final_sweep,
            max_trades=rank_budget,
            storage_cap_ratio=cap_ratio,
        )
    recipe_actions = (
        emit_recipe_balance_trades(
            state,
            planets,
            cfg,
            recipe_pids=recipe_pids,
            hub_pid=hub_pid,
            p01_needs=p01_needs,
            rates=rates,
            virtual_stocks=virtual_stocks,
            now_ts=now_ts,
            final_sweep=final_sweep,
            max_trades=MERCHANT_MAX_TRADES_PER_CYCLE,
            storage_cap_ratio=MERCHANT_STORAGE_CAP_RATIO,
            ignore_storage_cap=ignore_storage_cap,
            pig_weights=pig_weights,
        )
        if use_recipe
        else []
    )
    colony_planets = [p for p in planets if int(p.planet_id) not in recipe_pids] if use_recipe else planets
    bulk_actions = _emit_bulk_trades(
        state,
        colony_planets,
        cfg,
        p01_needs=p01_needs,
        p01_actions_by_pid=p01_actions_by_pid,
        existing_plan=existing_plan,
        ai_plan_result=ai_plan_result,
        now_ts=now_ts,
        rates=rates,
        virtual_stocks=virtual_stocks,
        final_sweep=final_sweep,
        max_trades=max(0, MERCHANT_MAX_TRADES_PER_CYCLE - len(recipe_actions)),
        pig_weights=pig_weights,
        storage_cap_ratio=cap_ratio,
    )
    return [*recipe_actions, *bulk_actions]


def plan_merchant_actions(
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    merchant_status: Mapping[str, object] | None = None,
    ai_plan_result: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Emit P1 unblock/probe and Starbase recipe / colony bulk (or `rank` Pig:Kry rebalance) trades."""
    if (
        not bool(cfg.merchant_auto)
        or not isinstance(merchant_status, Mapping)
        or not bool(merchant_status.get("active"))
    ):
        return []
    eff_now = float(now_ts) if isinstance(now_ts, (int, float)) and math.isfinite(float(now_ts)) else time.time()
    if is_merchant_in_cooldown(merchant_status, now_ts=eff_now) or is_merchant_window_closed(
        merchant_status, now_ts=eff_now
    ):
        return []
    planets, virtual_stocks = _collect_eligible_planets_and_stocks(state, cfg)
    if not planets:
        return []
    rates = _resolve_rates(merchant_status)
    p01_needs, p01_actions_by_pid = _collect_p01_needs(existing_plan)
    rank_mode = is_rank_economy_focus(cfg)
    use_recipe = bool(cfg.merchant_recipe_balance) and not rank_mode
    hub_pid, recipe_pids = recipe_balance_planet_ids(state, cfg) if (use_recipe or rank_mode) else (None, set())
    final_sweep = is_merchant_final_sweep(merchant_status, now_ts=eff_now)
    over_cap_honored = merchant_status.get("over_cap_trades_honored")
    ignore_storage_cap = over_cap_honored is True
    cap_ratio = math.inf if ignore_storage_cap else MERCHANT_STORAGE_CAP_RATIO

    unblock_actions = emit_unblock_trades(
        state,
        planets,
        cfg,
        hub_pid=hub_pid,
        p01_needs=p01_needs,
        p01_actions_by_pid=p01_actions_by_pid,
        rates=rates,
        virtual_stocks=virtual_stocks,
        now_ts=eff_now,
        multi_source=use_recipe or rank_mode,
        max_trades=MERCHANT_MAX_TRADES_PER_CYCLE,
        unblock_min_give=MERCHANT_UNBLOCK_MIN_GIVE,
        storage_cap_ratio=cap_ratio,
        forbid_pig_to_metal=rank_mode,
        rank_mode=rank_mode,
    )
    pig_weights = extract_ai_pig_metal_weights(ai_plan_result, cfg)
    hold_all, _ = merchant_pig_hold_rates(pig_weights, rates)
    probe_actions: list[PlannedAction] = []
    if over_cap_honored is None and len(unblock_actions) < MERCHANT_MAX_TRADES_PER_CYCLE:
        probe = build_over_cap_probe_action(
            planets,
            cfg,
            p01_needs=p01_needs,
            rates=rates,
            virtual_stocks=virtual_stocks,
            hold_all=True if rank_mode else hold_all,
        )
        if probe is not None:
            probe_actions.append(probe)

    extra_actions = _emit_post_unblock_trades(
        state,
        planets,
        cfg,
        rank_mode=rank_mode,
        rank_budget=max(0, MERCHANT_MAX_TRADES_PER_CYCLE - len(unblock_actions) - len(probe_actions)),
        use_recipe=use_recipe,
        recipe_pids=recipe_pids,
        hub_pid=hub_pid,
        p01_needs=p01_needs,
        p01_actions_by_pid=p01_actions_by_pid,
        existing_plan=existing_plan,
        ai_plan_result=ai_plan_result,
        now_ts=eff_now,
        rates=rates,
        virtual_stocks=virtual_stocks,
        final_sweep=final_sweep,
        ignore_storage_cap=ignore_storage_cap,
        cap_ratio=cap_ratio,
        pig_weights=pig_weights,
    )
    return [*unblock_actions, *probe_actions, *extra_actions]


__all__ = [
    "MERCHANT_MAX_TRADES_PER_CYCLE",
    "MERCHANT_STORAGE_CAP_RATIO",
    "MERCHANT_UNBLOCK_MIN_GIVE",
    "MERCHANT_UNBLOCK_QUEUE_HORIZON_SECONDS",
    "compute_merchant_bulk_metal_pig",
    "plan_merchant_actions",
]
