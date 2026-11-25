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
    cap_give_for_storage,
    give_for_target_receive,
    planet_net_inflow_24h,
    planet_shipyard_starbase_capacity_per_day,
    res_amount,
    resources_for_key,
    spice_value,
    spice_value_fraction,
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

RECIPE_RESOURCE_KEYS: tuple[str, ...] = ("metal", "kryptonite", "spice")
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


def _waterfill_target_n(
    eff: Mapping[str, float],
    active_sinks: Sequence[str],
    recipe: Mapping[str, int],
    rates: Mapping[str, float],
    *,
    avail_spice_val: float,
    max_n: float,
) -> float:
    """Return highest payable starbase level `N <= max_n` reachable by lifting `active_sinks` with `avail_spice_val`."""
    if not active_sinks or avail_spice_val <= 0.0:
        return min(eff[k] / float(recipe[k]) for k in RECIPE_RESOURCE_KEYS)
    levels = sorted((eff[k] / float(recipe[k]), k) for k in active_sinks)
    cur_n = levels[0][0]
    if cur_n >= max_n:
        return max_n
    rem_v, active_v_per_n, idx = avail_spice_val, 0.0, 0
    while idx < len(levels):
        while idx < len(levels) and levels[idx][0] <= cur_n + 1e-12:
            sink_k = levels[idx][1]
            active_v_per_n += spice_value(sink_k, float(recipe[sink_k]), rates)
            idx += 1
        next_n = min(max_n, levels[idx][0]) if idx < len(levels) else max_n
        if next_n <= cur_n or active_v_per_n <= 0.0:
            cur_n = next_n
            if cur_n >= max_n:
                return max_n
            continue
        step_v = (next_n - cur_n) * active_v_per_n
        if rem_v + 1e-9 >= step_v:
            rem_v, cur_n = max(0.0, rem_v - step_v), next_n
            if cur_n >= max_n:
                return max_n
        else:
            return cur_n + (rem_v / active_v_per_n)
    return min(cur_n, max_n)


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
    pig_weights: PriceVec4 | None = None,
) -> list[PlannedAction]:
    if max_trades <= 0:
        return []
    hold_all, hold_metal = merchant_pig_hold_rates(pig_weights, rates)
    cfg_min = max(1, int(cfg.merchant_min_trade))
    eff_min_pig = min(cfg_min, MERCHANT_FINAL_SWEEP_MIN_TRADE) if final_sweep else cfg_min
    min_trade_spice = spice_value_fraction("pig_iron", eff_min_pig, rates)
    conv = _convertible_recipe_stock(cfg, virtual_stock, p01_need, hold_all=hold_all)
    inflow_24h = planet_net_inflow_24h(state, planet, ref_ts=now_ts)
    eff = {k: max(0.0, float(conv[k]) + inflow_24h[k]) for k in ALL_RESOURCE_KEYS}
    n_before = min(eff[k] / float(recipe[k]) for k in RECIPE_RESOURCE_KEYS)
    v_recipe = sum(spice_value(k, float(recipe[k]), rates) for k in RECIPE_RESOURCE_KEYS)
    total_v = sum(spice_value(k, eff[k], rates) for k in ALL_RESOURCE_KEYS)
    if v_recipe <= 0.0 or total_v <= 0.0:
        return []
    n_star = total_v / v_recipe
    if (n_star - n_before) + 1e-9 < 1.0:
        return []

    targets = {"pig_iron": 0.0, **{k: float(recipe[k]) * n_star for k in RECIPE_RESOURCE_KEYS}}
    surplus = {k: max(0.0, float(conv[k]) - targets[k]) for k in ALL_RESOURCE_KEYS}
    v_avail = sum(spice_value(k, surplus[k], rates) for k in ALL_RESOURCE_KEYS)
    if v_avail <= 0.0:
        return []

    cap_rate = planet_shipyard_starbase_capacity_per_day(state, planet, cfg, hub_pid=hub_pid)
    inflow_covered = {
        k for k in RECIPE_RESOURCE_KEYS if cap_rate > 0.0 and inflow_24h[k] >= cap_rate * float(recipe[k])
    }
    has_non_mk_source = any(surplus[k] > 0.0 for k in ALL_RESOURCE_KEYS if k not in _MK_SOURCE_KEYS)
    active_sinks = [
        k for k in RECIPE_RESOURCE_KEYS if eff[k] < targets[k] and (has_non_mk_source or k not in inflow_covered)
    ]
    n_goal = _waterfill_target_n(eff, active_sinks, recipe, rates, avail_spice_val=v_avail, max_n=n_star)
    if (n_goal - n_before) + 1e-9 < 1.0:
        return []

    deficit = {
        k: max(0.0, float(recipe[k]) * n_goal - eff[k]) if k in active_sinks else 0.0 for k in RECIPE_RESOURCE_KEYS
    }
    sim_stock, sim_conv, sim_eff = dict(virtual_stock), dict(conv), dict(eff)
    candidates = _match_recipe_candidates(
        planet,
        surplus=surplus,
        deficit=deficit,
        sim_stock=sim_stock,
        sim_conv=sim_conv,
        sim_eff=sim_eff,
        inflow_covered_sinks=inflow_covered,
        rates=rates,
        min_trade_spice=min_trade_spice,
        max_trades=max_trades,
        storage_cap_ratio=storage_cap_ratio,
        hold_metal=hold_metal,
    )
    n_after = min(sim_eff[k] / float(recipe[k]) for k in RECIPE_RESOURCE_KEYS)
    if not candidates or (n_after - n_before) + 1e-9 < 1.0:
        return []

    virtual_stock.update(sim_stock)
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
                f"at [{planet.coords}] (recipe balance: {n_before:.1f} -> {n_after:.1f} starbases payable{sweep_tag})"
            ),
            executable_now=True,
        )
        for from_id, to_id, from_key, _to_key, give_amt, recv_amt in candidates
    ]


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
                pig_weights=pig_weights,
            )
        )
    return actions
