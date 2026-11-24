"""Multi-resource and legacy P1 unblock trade planner for the Merchant Assistant."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction

from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, PlannedAction
from backend.parsing.trade import TRADE_RES_KEY_TO_ID, TRADE_RES_LABELS, encode_merchant_target_id
from backend.planner._merchant_inflow import (
    ALL_RESOURCE_KEYS,
    action_queue_free_within_horizon,
    cap_give_for_storage,
    compute_queue_busy_remaining,
    give_needed_for_receive,
    res_amount,
    resources_for_key,
    spice_value,
    spice_value_fraction,
)

_LEGACY_UNBLOCK_TARGET_KEYS: tuple[str, ...] = ("metal", "kryptonite", "spice")


def _format_action_label(act: PlannedAction) -> str:
    name = str(act.target_name or act.kind).strip()
    if act.target_level is not None and act.target_level > 0 and act.kind in ("BUILD", "WAIT_RESOURCES", "RESEARCH"):
        return f"{name} {act.target_level}"
    return name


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
    storage_cap_ratio: float,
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
            storage_cap_ratio=storage_cap_ratio,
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
        from_label, to_label = TRADE_RES_LABELS[from_id], TRADE_RES_LABELS[to_id]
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


def emit_unblock_trades(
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
    max_trades: int,
    unblock_min_give: int,
    storage_cap_ratio: float,
) -> list[PlannedAction]:
    """Emit P1 unblock trades (multi-resource with 10-min queue gate, or legacy Pig-iron-only)."""
    actions: list[PlannedAction] = []
    min_unblock_spice = spice_value_fraction("pig_iron", unblock_min_give, rates)
    spice_reserve = max(0, int(cfg.merchant_spice_reserve))
    build_rem, res_rem, ship_rem = compute_queue_busy_remaining(state, ref_ts=now_ts) if multi_source else ({}, 0.0, {})
    target_keys = ALL_RESOURCE_KEYS if multi_source else _LEGACY_UNBLOCK_TARGET_KEYS

    for planet in planets:
        if len(actions) >= max_trades:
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
            if len(actions) >= max_trades or not any(spare_by_key.values()):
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
                if len(actions) >= max_trades or not any(spare_by_key.values()):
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
                    storage_cap_ratio=storage_cap_ratio,
                )
                if trade is not None:
                    actions.append(trade)
    return actions
