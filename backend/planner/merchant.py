"""Pure Merchant Assistant planner rule (multi-resource P1 unblock, hub starbase recipe balance, colony bulk)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction
import math
import time

from backend.combat._points_helpers import estimate_hourly_economy
from backend.core.config import StrategyConfig
from backend.core.merchant_status import (
    MERCHANT_FINAL_SWEEP_MIN_TRADE,
    is_merchant_expired,
    is_merchant_final_sweep,
    is_merchant_in_cooldown,
)
from backend.core.model import GameState, PlanetState, PlannedAction
from backend.parsing.trade import (
    DEFAULT_TRADE_RATES,
    TRADE_RES_KEY_TO_ID,
    TRADE_RES_LABELS,
    encode_merchant_target_id,
)
from backend.planner._merchant_recipe import (
    ALL_RESOURCE_KEYS,
    MERCHANT_UNBLOCK_QUEUE_HORIZON_SECONDS,
    action_queue_free_within_horizon,
    cap_give_for_storage,
    compute_queue_busy_remaining,
    emit_recipe_balance_trades,
    give_needed_for_receive,
    recipe_balance_planet_ids,
    res_amount,
    resources_for_key,
    spice_value,
    spice_value_fraction,
)

MERCHANT_MAX_TRADES_PER_CYCLE: int = 6
MERCHANT_UNBLOCK_MIN_GIVE: int = 20_000
MERCHANT_STORAGE_CAP_RATIO: float = 0.95
_LEGACY_UNBLOCK_TARGET_KEYS: tuple[str, ...] = ("metal", "kryptonite", "spice")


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


def _format_action_label(act: PlannedAction) -> str:
    name = str(act.target_name or act.kind).strip()
    if act.target_level is not None and act.target_level > 0 and act.kind in ("BUILD", "WAIT_RESOURCES", "RESEARCH"):
        return f"{name} {act.target_level}"
    return name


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
    r_m = m_met / m_pig
    r_k = m_kryp / m_pig
    denom = 2.0 * r_m + 3.0 * r_k
    if denom <= 0.0:
        return 0.0
    numer = 3.0 * (float(k0) + r_k * float(convertible_pig)) - 2.0 * float(m0)
    raw = numer / denom
    return max(0.0, min(float(convertible_pig), raw))


def _collect_p01_needs(
    existing_plan: Sequence[PlannedAction],
) -> tuple[dict[int, dict[str, int]], dict[int, list[PlannedAction]]]:
    p01_needs: dict[int, dict[str, int]] = {}
    p01_actions_by_pid: dict[int, list[PlannedAction]] = {}
    for act in existing_plan:
        if act.priority not in ("P0", "P1"):
            continue
        if act.kind in ("MERCHANT_TRADE", "TRANSPORT"):
            continue
        pid = int(act.planet_id)
        if pid <= 0:
            continue
        bucket = p01_needs.setdefault(pid, {k: 0 for k in ALL_RESOURCE_KEYS})
        for key in ALL_RESOURCE_KEYS:
            bucket[key] += res_amount(act.cost, key)
        p01_actions_by_pid.setdefault(pid, []).append(act)
    return p01_needs, p01_actions_by_pid


def _unblock_single_leg(
    planet: PlanetState,
    *,
    act_label: str,
    to_key: str,
    missing_amt: int,
    remaining_missing: dict[str, int],
    spare_by_key: dict[str, int],
    virtual_stock: dict[str, int],
    rates: Mapping[str, float],
    min_unblock_spice: Fraction,
    multi_source: bool,
) -> PlannedAction | None:
    if missing_amt <= 0:
        return None
    if multi_source:
        sources = sorted(
            [k for k in ALL_RESOURCE_KEYS if k != to_key and spare_by_key.get(k, 0) > 0],
            key=lambda k: (-spice_value(k, float(spare_by_key[k]), rates), TRADE_RES_KEY_TO_ID[k]),
        )
    else:
        sources = ["pig_iron"] if to_key != "pig_iron" and spare_by_key.get("pig_iron", 0) > 0 else []

    to_id = TRADE_RES_KEY_TO_ID[to_key]
    m_to = float(rates[to_key])
    for from_key in sources:
        avail_spare = spare_by_key.get(from_key, 0)
        want_give = give_needed_for_receive(missing_amt, float(rates[from_key]), m_to)
        if want_give <= 0 or avail_spare < want_give:
            continue
        from_id = TRADE_RES_KEY_TO_ID[from_key]
        give_amt, recv_amt = cap_give_for_storage(
            want_give,
            from_id=from_id,
            to_id=to_id,
            current_stock=virtual_stock[to_key],
            storage_cap=res_amount(planet.storage, to_key),
            rates=rates,
            storage_cap_ratio=MERCHANT_STORAGE_CAP_RATIO,
        )
        if give_amt <= 0 or recv_amt < missing_amt:
            continue
        other_missing = any(remaining_missing[k] > 0 for k in ALL_RESOURCE_KEYS if k != to_key)
        if spice_value_fraction(from_key, give_amt, rates) < min_unblock_spice and other_missing:
            continue
        spare_by_key[from_key] = max(0, avail_spare - give_amt)
        virtual_stock[from_key] = max(0, virtual_stock[from_key] - give_amt)
        virtual_stock[to_key] += recv_amt
        remaining_missing[to_key] = 0
        from_label = TRADE_RES_LABELS[from_id]
        to_label = TRADE_RES_LABELS[to_id]
        return PlannedAction(
            priority="P1",
            kind="MERCHANT_TRADE",
            planet_id=int(planet.planet_id),
            planet_coords=planet.coords,
            target_id=encode_merchant_target_id(from_id, to_id),
            target_name=f"{from_label} -> {to_label} ({act_label})",
            target_level=give_amt,
            cost=resources_for_key(from_key, give_amt),
            reason=f"Merchant: {give_amt:,} {from_label} -> {recv_amt:,} {to_label} at [{planet.coords}] for {act_label}",
            executable_now=True,
        )
    return None


def _emit_unblock_trades(
    state: GameState,
    planets: Sequence[PlanetState],
    cfg: StrategyConfig,
    *,
    hub_pid: int | None,
    p01_needs: Mapping[int, Mapping[str, int]],
    p01_actions_by_pid: Mapping[int, list[PlannedAction]],
    rates: Mapping[str, float],
    virtual_stocks: dict[int, dict[str, int]],
    now_ts: float,
    multi_source: bool,
) -> list[PlannedAction]:
    actions: list[PlannedAction] = []
    min_unblock_spice = spice_value_fraction("pig_iron", MERCHANT_UNBLOCK_MIN_GIVE, rates)
    spice_reserve = max(0, int(cfg.merchant_spice_reserve))
    build_rem, res_rem, ship_rem = compute_queue_busy_remaining(state, ref_ts=now_ts) if multi_source else ({}, 0.0, {})
    target_keys = ALL_RESOURCE_KEYS if multi_source else _LEGACY_UNBLOCK_TARGET_KEYS

    for planet in planets:
        if len(actions) >= MERCHANT_MAX_TRADES_PER_CYCLE:
            return actions
        pid = int(planet.planet_id)
        p01_acts = p01_actions_by_pid.get(pid)
        if not p01_acts:
            continue
        p_needs = p01_needs.get(pid, {})
        is_hub = hub_pid is not None and pid == hub_pid
        floors = {
            "pig_iron": 0,
            "metal": 0,
            "kryptonite": 0,
            "spice": spice_reserve if (multi_source and is_hub) else 0,
        }
        spare_by_key = {
            k: max(0, int(virtual_stocks[pid][k]) - max(0, int(p_needs.get(k, 0))) - floors[k])
            for k in ALL_RESOURCE_KEYS
        }
        if not any(spare_by_key.values()):
            continue
        for act in p01_acts:
            if len(actions) >= MERCHANT_MAX_TRADES_PER_CYCLE or not any(spare_by_key.values()):
                break
            if multi_source and not action_queue_free_within_horizon(
                act,
                build_rem_by_pid=build_rem,
                research_rem_s=res_rem,
                shipyard_rem_by_pid=ship_rem,
            ):
                continue
            act_label = _format_action_label(act)
            remaining_missing = {k: res_amount(act.missing, k) for k in ALL_RESOURCE_KEYS}
            ordered_targets = sorted(
                [k for k in target_keys if remaining_missing[k] > 0],
                key=lambda k: (-spice_value(k, float(remaining_missing[k]), rates), TRADE_RES_KEY_TO_ID[k]),
            )
            for to_key in ordered_targets:
                if len(actions) >= MERCHANT_MAX_TRADES_PER_CYCLE or not any(spare_by_key.values()):
                    break
                trade = _unblock_single_leg(
                    planet,
                    act_label=act_label,
                    to_key=to_key,
                    missing_amt=remaining_missing[to_key],
                    remaining_missing=remaining_missing,
                    spare_by_key=spare_by_key,
                    virtual_stock=virtual_stocks[pid],
                    rates=rates,
                    min_unblock_spice=min_unblock_spice,
                    multi_source=multi_source,
                )
                if trade is not None:
                    actions.append(trade)
    return actions


def _emit_bulk_trades(
    state: GameState,
    planets: Sequence[PlanetState],
    cfg: StrategyConfig,
    *,
    p01_needs: Mapping[int, Mapping[str, int]],
    rates: Mapping[str, float],
    virtual_stocks: dict[int, dict[str, int]],
    final_sweep: bool,
    max_trades: int,
) -> list[PlannedAction]:
    actions: list[PlannedAction] = []
    if max_trades <= 0:
        return actions
    pig_floor, cfg_min = max(0, int(cfg.merchant_pig_floor)), max(1, int(cfg.merchant_min_trade))
    eff_min_trade = min(cfg_min, MERCHANT_FINAL_SWEEP_MIN_TRADE) if final_sweep else cfg_min

    eligible = [
        (planet, spare)
        for planet in planets
        if (
            spare := max(
                0,
                virtual_stocks.get(int(planet.planet_id), {}).get("pig_iron", 0)
                - (p01_needs.get(int(planet.planet_id), {}).get("pig_iron", 0) + pig_floor),
            )
        )
        >= eff_min_trade
    ]
    total_p = sum(spare for _, spare in eligible)
    if total_p <= 0:
        return actions

    hourly = estimate_hourly_economy(state)
    m_stock = sum(
        virtual_stocks.get(int(p.planet_id), {}).get("metal", max(0, int(p.resources.metal))) for p in state.planets
    )
    k_stock = sum(
        virtual_stocks.get(int(p.planet_id), {}).get("kryptonite", max(0, int(p.resources.kryptonite)))
        for p in state.planets
    )
    m0 = float(m_stock) + 24.0 * max(0.0, float(hourly.get("metal_per_hr", 0.0)))
    k0 = float(k_stock) + 24.0 * max(0.0, float(hourly.get("kryptonite_per_hr", 0.0)))
    metal_share = max(0.0, min(1.0, compute_merchant_bulk_metal_pig(m0, k0, float(total_p), rates) / float(total_p)))
    krypt_share = 1.0 - metal_share

    eligible.sort(key=lambda item: (-item[1], int(item[0].planet_id)))
    sweep_tag = ", final sweep" if final_sweep else ""
    for planet, spare in eligible:
        if len(actions) >= max_trades:
            return actions
        pid = int(planet.planet_id)
        pig_to_metal = round(spare * metal_share)
        legs = (
            (2, "metal", pig_to_metal, metal_share * 100.0),
            (3, "kryptonite", max(0, spare - pig_to_metal), krypt_share * 100.0),
        )
        for to_id, to_key, raw_give, pct in legs:
            if len(actions) >= max_trades:
                return actions
            if raw_give <= 0:
                continue
            give_pig, recv_amt = cap_give_for_storage(
                raw_give,
                from_id=1,
                to_id=to_id,
                current_stock=virtual_stocks[pid][to_key],
                storage_cap=res_amount(planet.storage, to_key),
                rates=rates,
                storage_cap_ratio=MERCHANT_STORAGE_CAP_RATIO,
            )
            if give_pig <= 0 or recv_amt <= 0:
                continue
            to_label = TRADE_RES_LABELS[to_id]
            virtual_stocks[pid]["pig_iron"] = max(0, virtual_stocks[pid]["pig_iron"] - give_pig)
            virtual_stocks[pid][to_key] += recv_amt
            actions.append(
                PlannedAction(
                    priority="P1" if final_sweep else "P2",
                    kind="MERCHANT_TRADE",
                    planet_id=pid,
                    planet_coords=planet.coords,
                    target_id=encode_merchant_target_id(1, to_id),
                    target_name=f"Pig iron -> {to_label} (bulk)",
                    target_level=give_pig,
                    cost=resources_for_key("pig_iron", give_pig),
                    reason=f"Merchant: {give_pig:,} Pig iron -> {recv_amt:,} {to_label} at [{planet.coords}] (bulk {pct:.1f}%{sweep_tag})",
                    executable_now=True,
                )
            )
    return actions


def plan_merchant_actions(
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    merchant_status: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Emit P1 unblock (up to 6) and hub recipe-balance / colony bulk (up to 6) `MERCHANT_TRADE` actions."""
    if (
        not bool(cfg.merchant_auto)
        or not isinstance(merchant_status, Mapping)
        or not bool(merchant_status.get("active"))
    ):
        return []
    eff_now = float(now_ts) if isinstance(now_ts, (int, float)) and math.isfinite(float(now_ts)) else time.time()
    if is_merchant_in_cooldown(merchant_status, now_ts=eff_now) or is_merchant_expired(merchant_status, now_ts=eff_now):
        return []

    active = state.active_planet()
    planets = list(state.planets) if cfg.allow_multi_planet else ([active] if active is not None else [])
    if active is not None and cfg.allow_multi_planet:
        planets.sort(key=lambda p: (0 if p.planet_id == active.planet_id else 1, int(p.planet_id)))
    if not planets:
        return []

    rates = _resolve_rates(merchant_status)
    p01_needs, p01_actions_by_pid = _collect_p01_needs(existing_plan)
    virtual_stocks = {
        int(p.planet_id): {
            "pig_iron": max(0, int(p.resources.pig_iron)),
            "metal": max(0, int(p.resources.metal)),
            "kryptonite": max(0, int(p.resources.kryptonite)),
            "spice": max(0, int(p.resources.spice)),
        }
        for p in state.planets
    }

    use_recipe = bool(cfg.merchant_recipe_balance)
    hub_pid, recipe_pids = recipe_balance_planet_ids(state, cfg) if use_recipe else (None, set())
    final_sweep = is_merchant_final_sweep(merchant_status, now_ts=eff_now)

    unblock_actions = _emit_unblock_trades(
        state,
        planets,
        cfg,
        hub_pid=hub_pid,
        p01_needs=p01_needs,
        p01_actions_by_pid=p01_actions_by_pid,
        rates=rates,
        virtual_stocks=virtual_stocks,
        now_ts=eff_now,
        multi_source=use_recipe,
    )
    recipe_actions = (
        emit_recipe_balance_trades(
            planets,
            cfg,
            recipe_pids=recipe_pids,
            hub_pid=hub_pid,
            p01_needs=p01_needs,
            rates=rates,
            virtual_stocks=virtual_stocks,
            final_sweep=final_sweep,
            max_trades=MERCHANT_MAX_TRADES_PER_CYCLE,
            storage_cap_ratio=MERCHANT_STORAGE_CAP_RATIO,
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
        rates=rates,
        virtual_stocks=virtual_stocks,
        final_sweep=final_sweep,
        max_trades=max(0, MERCHANT_MAX_TRADES_PER_CYCLE - len(recipe_actions)),
    )
    return [*unblock_actions, *recipe_actions, *bulk_actions]


__all__ = [
    "MERCHANT_MAX_TRADES_PER_CYCLE",
    "MERCHANT_STORAGE_CAP_RATIO",
    "MERCHANT_UNBLOCK_MIN_GIVE",
    "MERCHANT_UNBLOCK_QUEUE_HORIZON_SECONDS",
    "compute_merchant_bulk_metal_pig",
    "plan_merchant_actions",
]
