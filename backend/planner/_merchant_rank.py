"""Merchant Assistant rebalancing planner for `economy_focus='rank'` (Spice/Metal/excess-Kry -> Pig:Kry)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction
import math

from backend.core.coercion import coerce_int
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.escape_fuel import compute_planet_escape_fuel_floor
from backend.core.merchant_status import MERCHANT_FINAL_SWEEP_MIN_TRADE
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.parsing.trade import (
    DEFAULT_TRADE_RATES,
    TRADE_RES_KEY_TO_ID,
    TRADE_RES_LABELS,
    encode_merchant_target_id,
)
from backend.planner._merchant_inflow import (
    cap_give_for_storage,
    res_amount,
    resources_for_key,
    spice_value_fraction,
)
from backend.planner._urplasma_co import compute_hub_research_reserved_total
from backend.planner.economy_focus import (
    add_resources,
    compute_rank_lender_horizon_reserve,
    evaluate_colony_loan_waits,
    planned_hub_loan_reserved_cost,
)

DEFAULT_RANK_PIG_KRY_RATIO: float = 2.16
_MIN_PLAN_PIG_KRY_RATIO: float = 0.5
_MAX_PLAN_PIG_KRY_RATIO: float = 10.0
_COUNTED_PLAN_KINDS: frozenset[str] = frozenset({"BUILD", "RESEARCH", "SHIPS"})


def _step_already_done(
    step: Mapping[str, object],
    by_id: Mapping[int, PlanetState],
    by_coords: Mapping[str, PlanetState],
    researches: Mapping[str, int],
) -> bool:
    kind = str(step.get("kind") or "").strip().upper()
    entity_key = str(step.get("entity_key") or "").strip()
    target_level = coerce_int(step.get("target_level"), 0)
    if not entity_key or target_level <= 0:
        return True
    if kind == "RESEARCH":
        return coerce_int(researches.get(entity_key, 0), 0) >= target_level
    pid = coerce_int(step.get("planet_id"), 0)
    planet = by_id.get(pid) if pid > 0 else None
    if planet is None:
        coords = normalize_coords(str(step.get("planet_coords") or ""))
        planet = by_coords.get(coords) if coords else None
    if planet is None:
        return False
    if kind == "BUILD" and entity_key.startswith("b") and entity_key[1:].isdigit():
        return planet.building_level(int(entity_key[1:])) >= target_level
    if kind == "SHIPS":
        return coerce_int((planet.ships or {}).get(entity_key, 0), 0) >= target_level
    return False


def compute_plan_pig_kry_ratio(
    state: GameState,
    ai_plan_result: Mapping[str, object] | None,
) -> float:
    """Compute remaining non-starbase Pig:Kry ratio from `ai_plan_result['steps']`, fallback `2.16`."""
    if not isinstance(ai_plan_result, Mapping):
        return DEFAULT_RANK_PIG_KRY_RATIO
    raw_steps = ai_plan_result.get("steps")
    if not isinstance(raw_steps, Sequence) or isinstance(raw_steps, (str, bytes)):
        return DEFAULT_RANK_PIG_KRY_RATIO
    by_id = {int(p.planet_id): p for p in (state.planets or ())}
    by_coords = {nc: p for p in (state.planets or ()) if (nc := normalize_coords(str(p.coords or "")))}
    researches = state.researches or {}
    pig_sum = kry_sum = 0.0
    for step in raw_steps:
        if not isinstance(step, Mapping):
            continue
        kind = str(step.get("kind") or "").strip().upper()
        entity_key = str(step.get("entity_key") or "").strip().lower()
        if kind not in _COUNTED_PLAN_KINDS or entity_key == "s16":
            continue
        if _step_already_done(step, by_id, by_coords, researches):
            continue
        raw_cost = step.get("cost")
        if not isinstance(raw_cost, Mapping):
            continue
        pig_sum += max(0.0, float(coerce_int(raw_cost.get("pig_iron"), 0)))
        kry_sum += max(0.0, float(coerce_int(raw_cost.get("kryptonite"), 0)))
    if pig_sum <= 0.0 or kry_sum <= 0.0:
        return DEFAULT_RANK_PIG_KRY_RATIO
    return max(_MIN_PLAN_PIG_KRY_RATIO, min(_MAX_PLAN_PIG_KRY_RATIO, pig_sum / kry_sum))


def _compute_hub_funded_demand(
    state: GameState,
    cfg: StrategyConfig,
    *,
    hub_pid: int | None,
    existing_plan: Sequence[PlannedAction],
    ai_plan_result: Mapping[str, object] | None,
    now_ts: float,
) -> Resources:
    if hub_pid is None or hub_pid <= 0:
        return Resources()
    wait_snap = evaluate_colony_loan_waits(state, existing_plan, cfg, now_ts=now_ts)
    colony_horizon_res = compute_rank_lender_horizon_reserve(wait_snap)
    loan_res = planned_hub_loan_reserved_cost(hub_pid, existing_plan)
    research_res = compute_hub_research_reserved_total(
        state,
        cfg,
        existing_plan=existing_plan,
        now_ts=now_ts,
        plan_result=ai_plan_result,
    )
    return add_resources(colony_horizon_res, loan_res, research_res)


def _emit_rank_trade(
    planet: PlanetState,
    *,
    from_key: str,
    to_key: str,
    want_give: int,
    rates: Mapping[str, float],
    virtual_stock: dict[str, int],
    min_trade_spice: Fraction,
    storage_cap_ratio: float,
    final_sweep: bool,
    tag: str,
) -> PlannedAction | None:
    if want_give <= 0 or from_key == "pig_iron" or from_key == to_key:
        return None
    avail = max(0, int(virtual_stock.get(from_key, 0)))
    raw_give = min(avail, int(want_give))
    if raw_give <= 0:
        return None
    from_id, to_id = TRADE_RES_KEY_TO_ID[from_key], TRADE_RES_KEY_TO_ID[to_key]
    give_amt, recv_amt = cap_give_for_storage(
        raw_give,
        from_id=from_id,
        to_id=to_id,
        current_stock=virtual_stock[to_key],
        storage_cap=res_amount(planet.storage, to_key),
        rates=rates,
        storage_cap_ratio=storage_cap_ratio,
    )
    if give_amt <= 0 or recv_amt <= 0 or spice_value_fraction(from_key, give_amt, rates) < min_trade_spice:
        return None
    virtual_stock[from_key] = max(0, virtual_stock[from_key] - give_amt)
    virtual_stock[to_key] += recv_amt
    flab, tlab = TRADE_RES_LABELS[from_id], TRADE_RES_LABELS[to_id]
    sweep_tag = ", final sweep" if final_sweep else ""
    return PlannedAction(
        priority="P1" if final_sweep else "P2",
        kind="MERCHANT_TRADE",
        planet_id=int(planet.planet_id),
        planet_coords=planet.coords,
        target_id=encode_merchant_target_id(from_id, to_id),
        target_name=f"{flab} -> {tlab} (rank)",
        target_level=give_amt,
        cost=resources_for_key(from_key, give_amt),
        reason=f"Merchant: {give_amt:,} {flab} -> {recv_amt:,} {tlab} at [{planet.coords}] (rank {tag}{sweep_tag})",
        executable_now=True,
    )


def _rebalance_source_into_pk(
    planet: PlanetState,
    *,
    from_key: str,
    surplus_amt: int,
    target_pk: float,
    rates: Mapping[str, float],
    virtual_stock: dict[str, int],
    min_trade_spice: Fraction,
    storage_cap_ratio: float,
    final_sweep: bool,
    remaining_budget: int,
) -> list[PlannedAction]:
    if surplus_amt <= 0 or remaining_budget <= 0:
        return []
    m_from = float(rates.get(from_key, DEFAULT_TRADE_RATES[from_key]))
    m_pig = float(rates.get("pig_iron", DEFAULT_TRADE_RATES["pig_iron"]))
    m_kry = float(rates.get("kryptonite", DEFAULT_TRADE_RATES["kryptonite"]))
    if m_from <= 0.0 or m_pig <= 0.0 or m_kry <= 0.0:
        return []
    r_p, r_k = m_pig / m_from, m_kry / m_from
    denom = r_p + target_pk * r_k
    if denom <= 0.0:
        return []
    p_cur, k_cur = float(virtual_stock["pig_iron"]), float(virtual_stock["kryptonite"])
    raw_x_p = (target_pk * (k_cur + float(surplus_amt) * r_k) - p_cur) / denom
    x_p = max(0, min(surplus_amt, round(raw_x_p)))
    x_k = max(0, surplus_amt - x_p)
    legs = [("pig_iron", x_p), ("kryptonite", x_k)]
    legs.sort(key=lambda item: (-item[1], 0 if item[0] == "pig_iron" else 1))
    out: list[PlannedAction] = []
    rem_surplus = surplus_amt
    tag = f"{target_pk:.2f}:1 P:K"
    for idx, (to_key, want_g) in enumerate(legs):
        if len(out) >= remaining_budget or rem_surplus <= 0:
            break
        # If the primary leg hit storage cap, spill leftover surplus into the second leg.
        give_try = min(rem_surplus, want_g if idx == 0 else rem_surplus)
        if give_try <= 0:
            continue
        act = _emit_rank_trade(
            planet,
            from_key=from_key,
            to_key=to_key,
            want_give=give_try,
            rates=rates,
            virtual_stock=virtual_stock,
            min_trade_spice=min_trade_spice,
            storage_cap_ratio=storage_cap_ratio,
            final_sweep=final_sweep,
            tag=tag,
        )
        if act is not None:
            rem_surplus = max(0, rem_surplus - int(act.target_level or 0))
            out.append(act)
    return out


def emit_rank_rebalance_trades(
    state: GameState,
    planets: Sequence[PlanetState],
    cfg: StrategyConfig,
    *,
    hub_pid: int | None,
    existing_plan: Sequence[PlannedAction],
    p01_needs: Mapping[int, Mapping[str, int]],
    rates: Mapping[str, float],
    virtual_stocks: dict[int, dict[str, int]],
    ai_plan_result: Mapping[str, object] | None,
    now_ts: float,
    final_sweep: bool,
    max_trades: int,
    storage_cap_ratio: float,
) -> list[PlannedAction]:
    """Convert surplus Spice, surplus Metal, and excess Kryptonite (`1 K -> 2 P`) into plan Pig:Kry ratio."""
    if max_trades <= 0 or not planets:
        return []
    target_pk = compute_plan_pig_kry_ratio(state, ai_plan_result)
    cfg_min = max(1, int(cfg.merchant_min_trade))
    eff_min = min(cfg_min, MERCHANT_FINAL_SWEEP_MIN_TRADE) if final_sweep else cfg_min
    min_trade_spice = spice_value_fraction("pig_iron", eff_min, rates)
    hub_demand = _compute_hub_funded_demand(
        state, cfg, hub_pid=hub_pid, existing_plan=existing_plan, ai_plan_result=ai_plan_result, now_ts=now_ts
    )
    spice_res_cfg = max(0, int(cfg.merchant_spice_reserve))
    ordered = sorted(
        planets,
        key=lambda p: (0 if (hub_pid is not None and int(p.planet_id) == hub_pid) else 1, int(p.planet_id)),
    )
    m_pig = float(rates.get("pig_iron", DEFAULT_TRADE_RATES["pig_iron"]))
    m_kry = float(rates.get("kryptonite", DEFAULT_TRADE_RATES["kryptonite"]))
    r_kp = (m_pig / m_kry) if m_kry > 0.0 else 0.0

    actions: list[PlannedAction] = []
    for planet in ordered:
        if len(actions) >= max_trades:
            break
        pid = int(planet.planet_id)
        vstock = virtual_stocks.get(pid)
        if vstock is None:
            continue
        needs = p01_needs.get(pid, {})
        is_hub = hub_pid is not None and pid == hub_pid
        esc_floor = compute_planet_escape_fuel_floor(state, planet, cfg, now_ts=now_ts).floor_spice
        spice_floor = max(spice_res_cfg, esc_floor) + max(0, int(needs.get("spice", 0)))
        metal_floor = max(0, int(needs.get("metal", 0)))
        kry_floor = max(0, int(needs.get("kryptonite", 0)))
        if is_hub:
            spice_floor += max(0, int(hub_demand.spice))
            metal_floor += max(0, int(hub_demand.metal))
            kry_floor += max(0, int(hub_demand.kryptonite))

        for src_key, floor_amt in (("spice", spice_floor), ("metal", metal_floor)):
            if len(actions) >= max_trades:
                break
            surplus = max(0, int(vstock.get(src_key, 0)) - floor_amt)
            if surplus <= 0:
                continue
            actions.extend(
                _rebalance_source_into_pk(
                    planet,
                    from_key=src_key,
                    surplus_amt=surplus,
                    target_pk=target_pk,
                    rates=rates,
                    virtual_stock=vstock,
                    min_trade_spice=min_trade_spice,
                    storage_cap_ratio=storage_cap_ratio,
                    final_sweep=final_sweep,
                    remaining_budget=max_trades - len(actions),
                )
            )

        if len(actions) < max_trades and r_kp > 0.0:
            surplus_k = max(0, int(vstock.get("kryptonite", 0)) - kry_floor)
            p_cur, k_cur = float(vstock["pig_iron"]), float(vstock["kryptonite"])
            if surplus_k > 0 and k_cur > (p_cur / target_pk):
                want_g = min(surplus_k, math.floor((target_pk * k_cur - p_cur) / (target_pk + r_kp)))
                act_kp = _emit_rank_trade(
                    planet,
                    from_key="kryptonite",
                    to_key="pig_iron",
                    want_give=want_g,
                    rates=rates,
                    virtual_stock=vstock,
                    min_trade_spice=min_trade_spice,
                    storage_cap_ratio=storage_cap_ratio,
                    final_sweep=final_sweep,
                    tag=f"excess K->P {target_pk:.2f}:1",
                )
                if act_kp is not None:
                    actions.append(act_kp)
    return actions


__all__ = [
    "DEFAULT_RANK_PIG_KRY_RATIO",
    "compute_plan_pig_kry_ratio",
    "emit_rank_rebalance_trades",
]
