"""Pure Merchant Assistant planner rule (P1 unblock + P2 bulk Metal/Kryptonite split)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction
import math
import time

from backend.combat._points_helpers import estimate_hourly_economy, estimate_planet_hourly_economy
from backend.core.config import StrategyConfig
from backend.core.merchant_status import (
    MERCHANT_FINAL_SWEEP_MIN_TRADE,
    is_merchant_expired,
    is_merchant_final_sweep,
    is_merchant_in_cooldown,
)
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.parsing.trade import (
    DEFAULT_TRADE_RATES,
    TRADE_RES_ID_TO_KEY,
    TRADE_RES_KEY_TO_ID,
    TRADE_RES_LABELS,
    encode_merchant_target_id,
    expected_trade_receive,
)

MERCHANT_MAX_TRADES_PER_CYCLE: int = 6
MERCHANT_UNBLOCK_MIN_GIVE: int = 20_000
MERCHANT_UNBLOCK_LONG_WAIT_SECONDS: float = 600.0
MERCHANT_STORAGE_CAP_RATIO: float = 0.95
_UNBLOCK_TARGET_KEYS: tuple[str, ...] = ("metal", "kryptonite", "spice")


def _res_amount(bundle: Resources, key: str) -> int:
    mapping = {
        "pig_iron": bundle.pig_iron,
        "metal": bundle.metal,
        "kryptonite": bundle.kryptonite,
        "spice": bundle.spice,
    }
    return max(0, int(mapping.get(key, 0)))


def _resources_for_key(key: str, amount: int) -> Resources:
    amt = max(0, int(amount))
    if key == "pig_iron":
        return Resources(pig_iron=amt)
    if key == "metal":
        return Resources(metal=amt)
    if key == "kryptonite":
        return Resources(kryptonite=amt)
    return Resources(spice=amt) if key == "spice" else Resources()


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


def _pig_needed_for_receive(missing_amt: int, m_from: float, m_to: float) -> int:
    if missing_amt <= 0 or m_from <= 0.0 or m_to <= 0.0:
        return 0
    ratio = Fraction(str(m_from)) / Fraction(str(m_to))
    return max(1, math.ceil(Fraction(missing_amt) * ratio) + 1)


def _cap_give_for_storage(
    give_pig: int,
    *,
    to_id: int,
    current_stock: int,
    storage_cap: int,
    rates: Mapping[str, float],
) -> tuple[int, int]:
    """Clamp `give_pig` so received units never push `to_id` above 95% of known storage."""
    if give_pig <= 0:
        return 0, 0
    recv = expected_trade_receive(give_pig, 1, to_id, rates)
    if recv <= 0:
        return 0, 0
    if storage_cap <= 0:
        return give_pig, recv
    limit = math.floor(float(storage_cap) * MERCHANT_STORAGE_CAP_RATIO)
    headroom = max(0, limit - max(0, int(current_stock)))
    if headroom <= 0:
        return 0, 0
    if recv <= headroom:
        return give_pig, recv
    to_key = TRADE_RES_ID_TO_KEY[to_id]
    m_from = float(rates.get("pig_iron", DEFAULT_TRADE_RATES["pig_iron"]))
    m_to = float(rates.get(to_key, DEFAULT_TRADE_RATES[to_key]))
    if m_from <= 0.0 or m_to <= 0.0:
        return 0, 0
    capped_give = min(give_pig, math.floor(Fraction(headroom) * Fraction(str(m_from)) / Fraction(str(m_to))))
    while capped_give > 0 and expected_trade_receive(capped_give, 1, to_id, rates) > headroom:
        capped_give -= 1
    if capped_give <= 0:
        return 0, 0
    capped_recv = expected_trade_receive(capped_give, 1, to_id, rates)
    return (capped_give, capped_recv) if capped_recv > 0 else (0, 0)


def compute_merchant_bulk_metal_pig(
    m0: float,
    k0: float,
    convertible_pig: float,
    rates: Mapping[str, float] | None = None,
) -> float:
    """Compute Pig iron `x*` routed to Metal in P2 bulk trades (`P - x*` goes to Kryptonite)."""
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
) -> tuple[dict[int, int], dict[int, list[PlannedAction]]]:
    p01_pig_need: dict[int, int] = {}
    p01_actions_by_pid: dict[int, list[PlannedAction]] = {}
    for act in existing_plan:
        if act.priority not in ("P0", "P1"):
            continue
        if act.kind in ("MERCHANT_TRADE", "TRANSPORT"):
            continue
        pid = int(act.planet_id)
        if pid <= 0:
            continue
        p01_pig_need[pid] = p01_pig_need.get(pid, 0) + max(0, int(act.cost.pig_iron))
        p01_actions_by_pid.setdefault(pid, []).append(act)
    return p01_pig_need, p01_actions_by_pid


def _action_wait_exceeds_limit(
    state: GameState,
    planet: PlanetState,
    act: PlannedAction,
    econ_cache: dict[int, Mapping[str, object]],
) -> bool:
    if act.wait_seconds is not None and not isinstance(act.wait_seconds, bool) and math.isfinite(act.wait_seconds):
        return float(act.wait_seconds) > MERCHANT_UNBLOCK_LONG_WAIT_SECONDS
    pid = int(planet.planet_id)
    econ = econ_cache.get(pid)
    if econ is None:
        econ = estimate_planet_hourly_economy(state, planet)
        econ_cache[pid] = econ
    max_wait_s = 0.0
    for rkey, rate_key in (
        ("pig_iron", "pig_iron_per_hr"),
        ("metal", "metal_per_hr"),
        ("kryptonite", "kryptonite_per_hr"),
        ("spice", "spice_per_hr"),
    ):
        miss = _res_amount(act.missing, rkey)
        if miss <= 0:
            continue
        raw_rate = econ.get(rate_key, 0.0)
        rate_hr = float(raw_rate) if isinstance(raw_rate, (int, float)) and not isinstance(raw_rate, bool) else 0.0
        if not math.isfinite(rate_hr) or rate_hr <= 0.0:
            return True
        max_wait_s = max(max_wait_s, (float(miss) / rate_hr) * 3600.0)
    return max_wait_s > MERCHANT_UNBLOCK_LONG_WAIT_SECONDS


def _emit_unblock_trades(
    state: GameState,
    planets: Sequence[PlanetState],
    *,
    p01_pig_need: Mapping[int, int],
    p01_actions_by_pid: Mapping[int, list[PlannedAction]],
    rates: Mapping[str, float],
    remaining_pig: dict[int, int],
    virtual_stocks: dict[int, dict[str, int]],
) -> list[PlannedAction]:
    actions: list[PlannedAction] = []
    econ_cache: dict[int, Mapping[str, object]] = {}
    m_pig = float(rates["pig_iron"])
    for planet in planets:
        if len(actions) >= MERCHANT_MAX_TRADES_PER_CYCLE:
            return actions
        pid = int(planet.planet_id)
        p01_acts = p01_actions_by_pid.get(pid)
        if not p01_acts:
            continue
        spare_pig = max(0, remaining_pig.get(pid, 0) - p01_pig_need.get(pid, 0))
        if spare_pig <= 0:
            continue
        for act in p01_acts:
            if len(actions) >= MERCHANT_MAX_TRADES_PER_CYCLE or spare_pig <= 0:
                break
            act_label = _format_action_label(act)
            long_wait: bool | None = None
            for to_key in _UNBLOCK_TARGET_KEYS:
                if len(actions) >= MERCHANT_MAX_TRADES_PER_CYCLE or spare_pig <= 0:
                    break
                missing_amt = _res_amount(act.missing, to_key)
                if missing_amt <= 0:
                    continue
                to_id = TRADE_RES_KEY_TO_ID[to_key]
                want_pig = _pig_needed_for_receive(missing_amt, m_pig, float(rates[to_key]))
                give_pig, recv_amt = _cap_give_for_storage(
                    min(want_pig, spare_pig),
                    to_id=to_id,
                    current_stock=virtual_stocks[pid][to_key],
                    storage_cap=_res_amount(planet.storage, to_key),
                    rates=rates,
                )
                if give_pig <= 0 or recv_amt <= 0:
                    continue
                if give_pig < MERCHANT_UNBLOCK_MIN_GIVE:
                    if long_wait is None:
                        long_wait = _action_wait_exceeds_limit(state, planet, act, econ_cache)
                    if not long_wait:
                        continue
                to_label = TRADE_RES_LABELS[to_id]
                spare_pig -= give_pig
                remaining_pig[pid] = max(0, remaining_pig[pid] - give_pig)
                virtual_stocks[pid][to_key] += recv_amt
                actions.append(
                    PlannedAction(
                        priority="P1",
                        kind="MERCHANT_TRADE",
                        planet_id=pid,
                        planet_coords=planet.coords,
                        target_id=encode_merchant_target_id(1, to_id),
                        target_name=f"Pig iron -> {to_label} ({act_label})",
                        target_level=give_pig,
                        cost=_resources_for_key("pig_iron", give_pig),
                        reason=f"Merchant: {give_pig:,} Pig iron -> {recv_amt:,} {to_label} at [{planet.coords}] for {act_label}",
                        executable_now=True,
                    )
                )
    return actions


def _emit_bulk_trades(
    state: GameState,
    planets: Sequence[PlanetState],
    cfg: StrategyConfig,
    *,
    p01_pig_need: Mapping[int, int],
    rates: Mapping[str, float],
    remaining_pig: dict[int, int],
    virtual_stocks: dict[int, dict[str, int]],
    final_sweep: bool,
) -> list[PlannedAction]:
    actions: list[PlannedAction] = []
    pig_floor, cfg_min = max(0, int(cfg.merchant_pig_floor)), max(1, int(cfg.merchant_min_trade))
    eff_min_trade = min(cfg_min, MERCHANT_FINAL_SWEEP_MIN_TRADE) if final_sweep else cfg_min

    eligible = [
        (planet, spare)
        for planet in planets
        if (
            spare := max(
                0,
                remaining_pig.get(int(planet.planet_id), 0) - (p01_pig_need.get(int(planet.planet_id), 0) + pig_floor),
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
        if len(actions) >= MERCHANT_MAX_TRADES_PER_CYCLE:
            return actions
        pid = int(planet.planet_id)
        pig_to_metal = round(spare * metal_share)
        legs = (
            (2, "metal", pig_to_metal, metal_share * 100.0),
            (3, "kryptonite", max(0, spare - pig_to_metal), krypt_share * 100.0),
        )
        for to_id, to_key, raw_give, pct in legs:
            if len(actions) >= MERCHANT_MAX_TRADES_PER_CYCLE:
                return actions
            if raw_give <= 0:
                continue
            give_pig, recv_amt = _cap_give_for_storage(
                raw_give,
                to_id=to_id,
                current_stock=virtual_stocks[pid][to_key],
                storage_cap=_res_amount(planet.storage, to_key),
                rates=rates,
            )
            if give_pig <= 0 or recv_amt <= 0:
                continue
            to_label = TRADE_RES_LABELS[to_id]
            remaining_pig[pid] = max(0, remaining_pig[pid] - give_pig)
            virtual_stocks[pid][to_key] += recv_amt
            actions.append(
                PlannedAction(
                    priority="P2",
                    kind="MERCHANT_TRADE",
                    planet_id=pid,
                    planet_coords=planet.coords,
                    target_id=encode_merchant_target_id(1, to_id),
                    target_name=f"Pig iron -> {to_label} (bulk)",
                    target_level=give_pig,
                    cost=_resources_for_key("pig_iron", give_pig),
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
    """Emit P1 unblock (up to 6) and P2 bulk (up to 6) `MERCHANT_TRADE` actions when active."""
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
    p01_pig_need, p01_actions_by_pid = _collect_p01_needs(existing_plan)
    remaining_pig = {int(p.planet_id): max(0, int(p.resources.pig_iron)) for p in state.planets}
    virtual_stocks = {
        int(p.planet_id): {
            "pig_iron": max(0, int(p.resources.pig_iron)),
            "metal": max(0, int(p.resources.metal)),
            "kryptonite": max(0, int(p.resources.kryptonite)),
            "spice": max(0, int(p.resources.spice)),
        }
        for p in state.planets
    }

    unblock_actions = _emit_unblock_trades(
        state,
        planets,
        p01_pig_need=p01_pig_need,
        p01_actions_by_pid=p01_actions_by_pid,
        rates=rates,
        remaining_pig=remaining_pig,
        virtual_stocks=virtual_stocks,
    )
    bulk_actions = _emit_bulk_trades(
        state,
        planets,
        cfg,
        p01_pig_need=p01_pig_need,
        rates=rates,
        remaining_pig=remaining_pig,
        virtual_stocks=virtual_stocks,
        final_sweep=is_merchant_final_sweep(merchant_status, now_ts=eff_now),
    )
    return [*unblock_actions, *bulk_actions]


__all__ = [
    "MERCHANT_MAX_TRADES_PER_CYCLE",
    "MERCHANT_STORAGE_CAP_RATIO",
    "MERCHANT_UNBLOCK_LONG_WAIT_SECONDS",
    "MERCHANT_UNBLOCK_MIN_GIVE",
    "compute_merchant_bulk_metal_pig",
    "plan_merchant_actions",
]
