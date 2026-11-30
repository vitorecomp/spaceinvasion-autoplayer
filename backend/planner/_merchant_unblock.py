"""Multi-resource and legacy P1 unblock trade planner for the Merchant Assistant."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction

from backend.core.config import StrategyConfig
from backend.core.escape_fuel import compute_planet_escape_fuel_floor
from backend.core.merchant_status import MERCHANT_OVER_CAP_PROBE_TAG
from backend.core.model import GameState, PlanetState, PlannedAction
from backend.parsing.trade import (
    TRADE_RES_KEY_TO_ID,
    TRADE_RES_LABELS,
    encode_merchant_target_id,
    expected_trade_receive,
)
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
    forbid_pig_to_metal: bool = False,
    prefer_non_pig_sources: bool = False,
) -> PlannedAction | None:
    if missing_amt <= 0:
        return None
    if multi_source:
        sources = sorted(
            [
                k
                for k in ALL_RESOURCE_KEYS
                if k != to_key
                and spare_by_key.get(k, 0) > 0
                and not (forbid_pig_to_metal and k == "pig_iron" and to_key == "metal")
            ],
            key=lambda k: (
                1 if (prefer_non_pig_sources and k == "pig_iron") else 0,
                -spice_value(k, float(spare_by_key[k]), rates),
                TRADE_RES_KEY_TO_ID[k],
            ),
        )
    else:
        sources = (
            ["pig_iron"]
            if to_key != "pig_iron"
            and spare_by_key.get("pig_iron", 0) > 0
            and not (forbid_pig_to_metal and to_key == "metal")
            else []
        )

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


def _stage_unblock_step(
    planet: PlanetState,
    *,
    act: PlannedAction,
    target_keys: tuple[str, ...],
    spare_by_key: dict[str, int],
    virtual_stock: dict[str, int],
    rates: Mapping[str, float],
    min_unblock_spice: Fraction,
    multi_source: bool,
    storage_cap_ratio: float,
    max_step_trades: int,
    forbid_pig_to_metal: bool = False,
    prefer_non_pig_sources: bool = False,
) -> tuple[list[PlannedAction], dict[str, int], dict[str, int]] | None:
    """Stage all missing-resource legs for `act`; commit only if EVERY leg resolves within `max_step_trades`."""
    remaining_missing = {k: res_amount(act.missing, k) for k in ALL_RESOURCE_KEYS}
    ordered_targets = sorted(
        [k for k in target_keys if remaining_missing[k] > 0],
        key=lambda k: (-spice_value(k, float(remaining_missing[k]), rates), TRADE_RES_KEY_TO_ID[k]),
    )
    if not ordered_targets or len(ordered_targets) > max_step_trades:
        return None
    tmp_spare = dict(spare_by_key)
    tmp_vstock = dict(virtual_stock)
    tmp_rem = dict(remaining_missing)
    act_label = _format_action_label(act)
    step_trades: list[PlannedAction] = []
    for to_key in ordered_targets:
        if len(step_trades) >= max_step_trades or not any(tmp_spare.values()):
            return None
        trade = _unblock_single_leg(
            planet,
            act_label=act_label,
            to_key=to_key,
            missing_amt=tmp_rem[to_key],
            remaining_missing=tmp_rem,
            spare_by_key=tmp_spare,
            virtual_stock=tmp_vstock,
            rates=rates,
            min_unblock_spice=min_unblock_spice,
            multi_source=multi_source,
            storage_cap_ratio=storage_cap_ratio,
            forbid_pig_to_metal=forbid_pig_to_metal,
            prefer_non_pig_sources=prefer_non_pig_sources,
        )
        if trade is None:
            return None
        step_trades.append(trade)
    if any(v > 0 for v in tmp_rem.values()):
        return None
    return step_trades, tmp_spare, tmp_vstock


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
    forbid_pig_to_metal: bool = False,
    rank_mode: bool = False,
) -> list[PlannedAction]:
    """Emit P1 unblock trades only when every missing leg of the waiting step is covered in the plan."""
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
        spice_floor = (
            max(spice_reserve, compute_planet_escape_fuel_floor(state, planet, cfg, now_ts=now_ts).floor_spice)
            if rank_mode
            else (spice_reserve if (multi_source and is_hub) else 0)
        )
        floors = {
            "pig_iron": 0,
            "metal": 0,
            "kryptonite": 0,
            "spice": spice_floor,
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
            staged = _stage_unblock_step(
                planet,
                act=act,
                target_keys=target_keys,
                spare_by_key=spare_by_key,
                virtual_stock=virtual_stocks[pid],
                rates=rates,
                min_unblock_spice=min_unblock_spice,
                multi_source=multi_source,
                storage_cap_ratio=storage_cap_ratio,
                max_step_trades=max_trades - len(actions),
                forbid_pig_to_metal=forbid_pig_to_metal,
                prefer_non_pig_sources=rank_mode,
            )
            if staged is None:
                continue
            step_trades, spare_by_key, next_vstock = staged
            virtual_stocks[pid].update(next_vstock)
            actions.extend(step_trades)
    return actions


def build_over_cap_probe_action(
    planets: Sequence[PlanetState],
    cfg: StrategyConfig,
    *,
    p01_needs: Mapping[int, Mapping[str, int]],
    rates: Mapping[str, float],
    virtual_stocks: dict[int, dict[str, int]],
    hold_all: bool,
) -> PlannedAction | None:
    """Emit one small P1 probe when a resource already sits at/above storage cap and over-cap support is unprobed."""
    floors = {
        "pig_iron": max(0, int(cfg.merchant_pig_floor)),
        "metal": 0,
        "kryptonite": 0,
        "spice": max(0, int(cfg.merchant_spice_reserve)),
    }
    for planet in planets:
        pid = int(planet.planet_id)
        vstock = virtual_stocks.get(pid, {})
        needs = p01_needs.get(pid, {})
        over_cap_keys = [
            k
            for k in ALL_RESOURCE_KEYS
            if res_amount(planet.storage, k) > 0 and vstock.get(k, 0) >= res_amount(planet.storage, k)
        ]
        if not over_cap_keys:
            continue
        donors = sorted(
            [
                k
                for k in ALL_RESOURCE_KEYS
                if k not in over_cap_keys
                and (k != "pig_iron" or not hold_all)
                and (vstock.get(k, 0) - max(0, int(needs.get(k, 0))) - floors[k]) > 0
            ],
            key=lambda k: (0 if k != "spice" else 1, -vstock.get(k, 0), TRADE_RES_KEY_TO_ID[k]),
        )
        for to_key in over_cap_keys:
            to_id = TRADE_RES_KEY_TO_ID[to_key]
            for from_key in donors:
                from_id = TRADE_RES_KEY_TO_ID[from_key]
                avail = vstock[from_key] - max(0, int(needs.get(from_key, 0))) - floors[from_key]
                want_give = give_needed_for_receive(500, float(rates[from_key]), float(rates[to_key]))
                give_amt = want_give if avail >= want_give else avail
                recv_amt = expected_trade_receive(give_amt, from_id, to_id, rates) if give_amt > 0 else 0
                if give_amt <= 0 or recv_amt < 50:
                    continue
                vstock[from_key] = max(0, vstock[from_key] - give_amt)
                vstock[to_key] += recv_amt
                flab, tlab = TRADE_RES_LABELS[from_id], TRADE_RES_LABELS[to_id]
                return PlannedAction(
                    priority="P1",
                    kind="MERCHANT_TRADE",
                    planet_id=pid,
                    planet_coords=planet.coords,
                    target_id=encode_merchant_target_id(from_id, to_id),
                    target_name=f"{flab} -> {tlab} {MERCHANT_OVER_CAP_PROBE_TAG}",
                    target_level=give_amt,
                    cost=resources_for_key(from_key, give_amt),
                    reason=f"Merchant: {give_amt:,} {flab} -> {recv_amt:,} {tlab} at [{planet.coords}] {MERCHANT_OVER_CAP_PROBE_TAG}",
                    executable_now=True,
                )
    return None
