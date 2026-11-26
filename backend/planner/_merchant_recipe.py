"""Starbase recipe-balance planner (stock + 24h net inflow, real-stock water-fill, shipyard guard)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction
import math

from backend.core import catalog
from backend.core.config import StrategyConfig
from backend.core.merchant_status import MERCHANT_FINAL_SWEEP_MIN_TRADE
from backend.core.model import GameState, PlanetState, PlannedAction, normalize_planet_type
from backend.parsing.trade import TRADE_RES_KEY_TO_ID, TRADE_RES_LABELS, encode_merchant_target_id
from backend.planner._merchant_inflow import (
    ALL_RESOURCE_KEYS,
    RECIPE_RESOURCE_KEYS,
    cap_give_for_storage,
    give_for_target_receive,
    planet_net_inflow_24h,
    planet_shipyard_starbase_capacity_per_day,
    res_amount,
    resources_for_key,
    spice_value,
    spice_value_fraction,
    waterfill_target_n,
)
from backend.planner._starbase_counts import (
    STARBASE_SHIP_SLUG,
    WEAPONS_FACTORY_ID,
    cfg_int,
    resources_from_dict,
    select_hub_planet,
)
from backend.planner._starbase_pig_value import merchant_pig_hold_rates
from backend.planner._starbase_prices import PriceVec4

_MK_SOURCE_KEYS: frozenset[str] = frozenset({"metal", "kryptonite"})
_FALLBACK_STARBASE_RECIPE: dict[str, int] = {"metal": 3_000_000, "kryptonite": 2_000_000, "spice": 500_000}


def starbase_recipe_cost() -> dict[str, int]:
    """Return Imperial starbase (`s16`) recipe cost for Metal, Kryptonite, and Spice from the catalog."""
    raw = (catalog.SHIPS.get(STARBASE_SHIP_SLUG) or {}).get("base_cost", {})
    cost = resources_from_dict(raw)
    recipe = {key: res_amount(cost, key) for key in RECIPE_RESOURCE_KEYS}
    return recipe if all(recipe[key] > 0 for key in RECIPE_RESOURCE_KEYS) else dict(_FALLBACK_STARBASE_RECIPE)


def recipe_balance_planet_ids(state: GameState, cfg: StrategyConfig) -> tuple[int | None, set[int]]:
    """Return `(hub_pid, recipe_pids)` covering the hub and any normal planet with a qualified starbase shipyard."""
    hub = select_hub_planet(state)
    hub_pid = int(hub.planet_id) if hub is not None else None
    min_wf = cfg_int(cfg, "starbase_min_weapons_factory_level", 13, min_val=1)
    recipe_pids: set[int] = {hub_pid} if hub_pid is not None else set()
    for planet in state.planets:
        if (
            normalize_planet_type(planet.planet_type) == "normal"
            and planet.building_level(WEAPONS_FACTORY_ID) >= min_wf
        ):
            recipe_pids.add(int(planet.planet_id))
    return hub_pid, recipe_pids


def _match_recipe_candidates(
    planet: PlanetState,
    *,
    surplus: dict[str, float],
    deficit: dict[str, float],
    sim_stock: dict[str, int],
    sim_conv: dict[str, int],
    sim_eff: dict[str, float],
    inflow_covered_sinks: set[str],
    rates: Mapping[str, float],
    min_trade_spice: Fraction,
    max_trades: int,
    storage_cap_ratio: float,
    hold_metal: bool = False,
) -> list[tuple[int, int, str, str, int, int]]:
    candidates: list[tuple[int, int, str, str, int, int]] = []
    sinks = sorted(
        [k for k in RECIPE_RESOURCE_KEYS if deficit[k] > 0.0],
        key=lambda k: (-spice_value(k, deficit[k], rates), TRADE_RES_KEY_TO_ID[k]),
    )
    for to_key in sinks:
        if len(candidates) >= max_trades:
            break
        to_id = TRADE_RES_KEY_TO_ID[to_key]
        sources = sorted(
            [k for k in ALL_RESOURCE_KEYS if surplus[k] > 0.0],
            key=lambda k: (-spice_value(k, surplus[k], rates), TRADE_RES_KEY_TO_ID[k]),
        )
        for from_key in sources:
            if len(candidates) >= max_trades or deficit[to_key] <= 0.0:
                break
            if from_key in _MK_SOURCE_KEYS and to_key in inflow_covered_sinks:
                continue
            if hold_metal and from_key == "pig_iron" and to_key == "metal":
                continue
            avail_give = min(math.floor(surplus[from_key]), sim_conv[from_key], sim_stock[from_key])
            want_recv = math.floor(deficit[to_key])
            if avail_give <= 0 or want_recv <= 0:
                continue
            from_id = TRADE_RES_KEY_TO_ID[from_key]
            need_give = give_for_target_receive(want_recv, float(rates[from_key]), float(rates[to_key]))
            give_amt, recv_amt = cap_give_for_storage(
                min(avail_give, need_give),
                from_id=from_id,
                to_id=to_id,
                current_stock=sim_stock[to_key],
                storage_cap=res_amount(planet.storage, to_key),
                rates=rates,
                storage_cap_ratio=storage_cap_ratio,
            )
            if give_amt <= 0 or recv_amt <= 0 or spice_value_fraction(from_key, give_amt, rates) < min_trade_spice:
                continue
            surplus[from_key] = max(0.0, surplus[from_key] - give_amt)
            deficit[to_key] = max(0.0, deficit[to_key] - recv_amt)
            sim_stock[from_key], sim_stock[to_key] = (
                max(0, sim_stock[from_key] - give_amt),
                sim_stock[to_key] + recv_amt,
            )
            sim_conv[from_key], sim_conv[to_key] = max(0, sim_conv[from_key] - give_amt), sim_conv[to_key] + recv_amt
            sim_eff[from_key], sim_eff[to_key] = max(0.0, sim_eff[from_key] - give_amt), sim_eff[to_key] + recv_amt
            candidates.append((from_id, to_id, from_key, to_key, give_amt, recv_amt))
    return candidates


def _convertible_recipe_stock(
    cfg: StrategyConfig,
    virtual_stock: Mapping[str, int],
    p01_need: Mapping[str, int],
    *,
    hold_all: bool,
) -> dict[str, int]:
    pig_floor, spice_reserve = max(0, int(cfg.merchant_pig_floor)), max(0, int(cfg.merchant_spice_reserve))
    floors = {"pig_iron": pig_floor, "metal": 0, "kryptonite": 0, "spice": spice_reserve}
    conv = {
        k: max(0, int(virtual_stock.get(k, 0)) - max(0, int(p01_need.get(k, 0))) - floors[k]) for k in ALL_RESOURCE_KEYS
    }
    if hold_all:
        conv["pig_iron"] = 0
    return conv


def _max_batch_n_by_storage(
    planet: PlanetState,
    *,
    active_sinks: Sequence[str],
    conv: Mapping[str, int],
    p01_need: Mapping[str, int],
    floors: Mapping[str, int],
    recipe: Mapping[str, int],
    storage_cap_ratio: float,
    ignore_storage_cap: bool,
) -> float:
    if ignore_storage_cap or not math.isfinite(storage_cap_ratio):
        return math.inf
    max_n = math.inf
    # Never buy Kryptonite (or any active sink) ahead of paired Metal/Kry warehouse headroom.
    check_keys = set(active_sinks) | (
        {"metal", "kryptonite"} if ("metal" in active_sinks or "kryptonite" in active_sinks) else set()
    )
    for key in check_keys:
        if key not in RECIPE_RESOURCE_KEYS:
            continue
        cap = res_amount(planet.storage, key)
        if cap <= 0:
            continue
        limit = math.floor(float(cap) * storage_cap_ratio)
        max_conv = max(float(conv[key]), float(limit - max(0, int(p01_need.get(key, 0))) - floors.get(key, 0)))
        max_n = min(max_n, max_conv / float(recipe[key]))
    return max_n


def _match_with_optional_last_starbase(
    planet: PlanetState,
    *,
    surplus: dict[str, float],
    deficit: dict[str, float],
    sim_stock: dict[str, int],
    sim_conv: dict[str, int],
    sim_eff: dict[str, float],
    inflow_covered_sinks: set[str],
    rates: Mapping[str, float],
    recipe: Mapping[str, int],
    min_trade_spice: Fraction,
    max_trades: int,
    storage_cap_ratio: float,
    hold_metal: bool,
    n_before: float,
    n_real_before: float,
) -> tuple[list[tuple[int, int, str, str, int, int]], dict[str, int], dict[str, float]]:
    def _run(
        min_sp: Fraction,
    ) -> tuple[list[tuple[int, int, str, str, int, int]], dict[str, int], dict[str, float], float, float]:
        sk, cv, ef = dict(sim_stock), dict(sim_conv), dict(sim_eff)
        cs = _match_recipe_candidates(
            planet,
            surplus=dict(surplus),
            deficit=dict(deficit),
            sim_stock=sk,
            sim_conv=cv,
            sim_eff=ef,
            inflow_covered_sinks=inflow_covered_sinks,
            rates=rates,
            min_trade_spice=min_sp,
            max_trades=max_trades,
            storage_cap_ratio=storage_cap_ratio,
            hold_metal=hold_metal,
        )
        return (
            cs,
            sk,
            ef,
            min(ef[k] / float(recipe[k]) for k in RECIPE_RESOURCE_KEYS),
            min(float(cv[k]) / float(recipe[k]) for k in RECIPE_RESOURCE_KEYS),
        )

    cands, stock_a, eff_a, n_after_a, n_real_after_a = _run(min_trade_spice)
    ok_a = bool(cands) and (
        (n_after_a - n_before) + 1e-9 >= 1.0 or math.floor(n_real_after_a + 1e-9) > math.floor(n_real_before + 1e-9)
    )
    if min_trade_spice > 0:
        cands_b, stock_b, eff_b, _n_b, n_real_after_b = _run(Fraction(0))
        if cands_b and math.floor(n_real_after_b + 1e-9) > math.floor(
            (n_real_after_a if ok_a else n_real_before) + 1e-9
        ):
            return cands_b, stock_b, eff_b
    return (cands, stock_a, eff_a) if ok_a else ([], sim_stock, sim_eff)


def _format_recipe_actions(
    planet: PlanetState,
    *,
    candidates: list[tuple[int, int, str, str, int, int]],
    n_disp_before: float,
    n_after: float,
    final_sweep: bool,
) -> list[PlannedAction]:
    sweep_tag = ", final sweep" if final_sweep else ""
    prio, pid = ("P1" if final_sweep else "P2"), int(planet.planet_id)
    return [
        PlannedAction(
            priority=prio,
            kind="MERCHANT_TRADE",
            planet_id=pid,
            planet_coords=planet.coords,
            target_id=encode_merchant_target_id(from_id, to_id),
            target_name=f"{TRADE_RES_LABELS[from_id]} -> {TRADE_RES_LABELS[to_id]} (recipe)",
            target_level=give_amt,
            cost=resources_for_key(from_key, give_amt),
            reason=(
                f"Merchant: {give_amt:,} {TRADE_RES_LABELS[from_id]} -> {recv_amt:,} {TRADE_RES_LABELS[to_id]} "
                f"at [{planet.coords}] (recipe balance: {n_disp_before:.1f} -> {n_after:.1f} starbases payable{sweep_tag})"
            ),
            executable_now=True,
        )
        for from_id, to_id, from_key, _to_key, give_amt, recv_amt in candidates
    ]


def _resolve_buy_targets(
    state: GameState,
    planet: PlanetState,
    cfg: StrategyConfig,
    *,
    hub_pid: int | None,
    recipe: Mapping[str, int],
    conv: Mapping[str, int],
    inflow_24h: Mapping[str, float],
    rates: Mapping[str, float],
    now_ts: float,
) -> tuple[dict[str, float], float, dict[str, float], set[str], bool, float, float] | None:
    eff = {k: max(0.0, float(conv[k]) + inflow_24h[k]) for k in ALL_RESOURCE_KEYS}
    n_before = min(eff[k] / float(recipe[k]) for k in RECIPE_RESOURCE_KEYS)
    n_real_before = min(float(conv[k]) / float(recipe[k]) for k in RECIPE_RESOURCE_KEYS)
    v_recipe = sum(spice_value(k, float(recipe[k]), rates) for k in RECIPE_RESOURCE_KEYS)
    total_v = sum(spice_value(k, eff[k], rates) for k in ALL_RESOURCE_KEYS)
    if v_recipe <= 0.0 or total_v <= 0.0:
        return None
    n_star = total_v / v_recipe
    if (n_star - n_before) + 1e-9 < 1.0 and math.floor(n_star + 1e-9) <= math.floor(n_real_before + 1e-9):
        return None
    cap_rate = planet_shipyard_starbase_capacity_per_day(state, planet, cfg, hub_pid=hub_pid)
    inflow_covered = {
        k for k in RECIPE_RESOURCE_KEYS if cap_rate > 0.0 and inflow_24h[k] >= cap_rate * float(recipe[k])
    }
    targets_init = {"pig_iron": 0.0, **{k: float(recipe[k]) * n_star for k in RECIPE_RESOURCE_KEYS}}
    has_non_mk = any(
        max(0.0, float(conv[k]) - targets_init[k]) > 0.0 for k in ALL_RESOURCE_KEYS if k not in _MK_SOURCE_KEYS
    )
    buy_eff = {
        k: float(conv[k]) if (has_non_mk and k in _MK_SOURCE_KEYS and k not in inflow_covered) else eff[k]
        for k in ALL_RESOURCE_KEYS
    }
    buy_n_star = sum(spice_value(k, buy_eff[k], rates) for k in ALL_RESOURCE_KEYS) / v_recipe if has_non_mk else n_star
    return buy_eff, buy_n_star, eff, inflow_covered, has_non_mk, n_before, n_real_before


def _plan_planet_recipe_balance(
    state: GameState,
    planet: PlanetState,
    cfg: StrategyConfig,
    *,
    hub_pid: int | None,
    recipe: Mapping[str, int],
    p01_need: Mapping[str, int],
    rates: Mapping[str, float],
    virtual_stock: dict[str, int],
    now_ts: float,
    final_sweep: bool,
    max_trades: int,
    storage_cap_ratio: float,
    ignore_storage_cap: bool = False,
    pig_weights: PriceVec4 | None = None,
) -> list[PlannedAction]:
    if max_trades <= 0:
        return []
    hold_all, hold_metal = merchant_pig_hold_rates(pig_weights, rates)
    cfg_min = max(1, int(cfg.merchant_min_trade))
    min_trade_spice = spice_value_fraction(
        "pig_iron", min(cfg_min, MERCHANT_FINAL_SWEEP_MIN_TRADE) if final_sweep else cfg_min, rates
    )
    floors = {
        "pig_iron": max(0, int(cfg.merchant_pig_floor)),
        "metal": 0,
        "kryptonite": 0,
        "spice": max(0, int(cfg.merchant_spice_reserve)),
    }
    conv = _convertible_recipe_stock(cfg, virtual_stock, p01_need, hold_all=hold_all)
    inflow_24h = planet_net_inflow_24h(state, planet, ref_ts=now_ts)
    resolved = _resolve_buy_targets(
        state, planet, cfg, hub_pid=hub_pid, recipe=recipe, conv=conv, inflow_24h=inflow_24h, rates=rates, now_ts=now_ts
    )
    if resolved is None:
        return []
    buy_eff, buy_n_star, _eff, inflow_covered, has_non_mk, n_before, n_real_before = resolved
    buy_targets = {"pig_iron": 0.0, **{k: float(recipe[k]) * buy_n_star for k in RECIPE_RESOURCE_KEYS}}
    surplus = {k: max(0.0, float(conv[k]) - buy_targets[k]) for k in ALL_RESOURCE_KEYS}
    v_avail = sum(spice_value(k, surplus[k], rates) for k in ALL_RESOURCE_KEYS)
    if v_avail <= 0.0:
        return []
    active_sinks = [
        k for k in RECIPE_RESOURCE_KEYS if buy_eff[k] < buy_targets[k] and (has_non_mk or k not in inflow_covered)
    ]
    max_batch_n = _max_batch_n_by_storage(
        planet,
        active_sinks=active_sinks,
        conv=conv,
        p01_need=p01_need,
        floors=floors,
        recipe=recipe,
        storage_cap_ratio=storage_cap_ratio,
        ignore_storage_cap=ignore_storage_cap,
    )
    n_goal = waterfill_target_n(
        buy_eff, active_sinks, recipe, rates, avail_spice_val=v_avail, max_n=min(buy_n_star, max_batch_n)
    )
    if (n_goal - n_before) + 1e-9 < 1.0 and math.floor(n_goal + 1e-9) <= math.floor(n_real_before + 1e-9):
        return []

    deficit = {
        k: max(0.0, float(recipe[k]) * n_goal - buy_eff[k]) if k in active_sinks else 0.0 for k in RECIPE_RESOURCE_KEYS
    }
    n_disp_before = min(buy_eff[k] / float(recipe[k]) for k in RECIPE_RESOURCE_KEYS)
    candidates, next_stock, next_eff = _match_with_optional_last_starbase(
        planet,
        surplus=surplus,
        deficit=deficit,
        sim_stock=virtual_stock,
        sim_conv=conv,
        sim_eff=buy_eff,
        inflow_covered_sinks=inflow_covered,
        rates=rates,
        recipe=recipe,
        min_trade_spice=min_trade_spice,
        max_trades=max_trades,
        storage_cap_ratio=math.inf if ignore_storage_cap else storage_cap_ratio,
        hold_metal=hold_metal,
        n_before=n_disp_before,
        n_real_before=n_real_before,
    )
    if not candidates:
        return []
    virtual_stock.update(next_stock)
    return _format_recipe_actions(
        planet,
        candidates=candidates,
        n_disp_before=n_disp_before,
        n_after=min(next_eff[k] / float(recipe[k]) for k in RECIPE_RESOURCE_KEYS),
        final_sweep=final_sweep,
    )


def emit_recipe_balance_trades(
    state: GameState,
    planets: Sequence[PlanetState],
    cfg: StrategyConfig,
    *,
    recipe_pids: set[int],
    hub_pid: int | None,
    p01_needs: Mapping[int, Mapping[str, int]],
    rates: Mapping[str, float],
    virtual_stocks: dict[int, dict[str, int]],
    now_ts: float,
    final_sweep: bool,
    max_trades: int,
    storage_cap_ratio: float = 0.95,
    ignore_storage_cap: bool = False,
    pig_weights: PriceVec4 | None = None,
) -> list[PlannedAction]:
    """Emit starbase recipe-balance trades on the hub and qualified starbase shipyards."""
    if not recipe_pids or max_trades <= 0:
        return []
    recipe = starbase_recipe_cost()
    ordered = sorted(
        [p for p in planets if int(p.planet_id) in recipe_pids],
        key=lambda p: (0 if (hub_pid is not None and int(p.planet_id) == hub_pid) else 1, int(p.planet_id)),
    )
    actions: list[PlannedAction] = []
    for planet in ordered:
        remaining = max_trades - len(actions)
        if remaining <= 0:
            break
        pid = int(planet.planet_id)
        actions.extend(
            _plan_planet_recipe_balance(
                state,
                planet,
                cfg,
                hub_pid=hub_pid,
                recipe=recipe,
                p01_need=p01_needs.get(pid, {}),
                rates=rates,
                virtual_stock=virtual_stocks[pid],
                now_ts=now_ts,
                final_sweep=final_sweep,
                max_trades=remaining,
                storage_cap_ratio=storage_cap_ratio,
                ignore_storage_cap=ignore_storage_cap,
                pig_weights=pig_weights,
            )
        )
    return actions
