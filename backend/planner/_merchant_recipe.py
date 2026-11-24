"""Starbase recipe-balance math, 10-minute queue horizon checks, and Merchant storage helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction
import math
import re

from backend.core import catalog
from backend.core.coercion import coerce_finite_float
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.merchant_status import MERCHANT_FINAL_SWEEP_MIN_TRADE
from backend.core.model import GameState, PlanetState, PlannedAction, QueueJob, Resources, normalize_planet_type
from backend.parsing.trade import (
    DEFAULT_TRADE_RATES,
    TRADE_RES_ID_TO_KEY,
    TRADE_RES_KEY_TO_ID,
    TRADE_RES_LABELS,
    encode_merchant_target_id,
    expected_trade_receive,
)
from backend.planner._starbase_counts import (
    STARBASE_SHIP_SLUG,
    WEAPONS_FACTORY_ID,
    cfg_int,
    resources_from_dict,
    select_hub_planet,
)

ALL_RESOURCE_KEYS: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice")
RECIPE_RESOURCE_KEYS: tuple[str, ...] = ("metal", "kryptonite", "spice")
MERCHANT_UNBLOCK_QUEUE_HORIZON_SECONDS: float = 600.0
_FALLBACK_STARBASE_RECIPE: dict[str, int] = {"metal": 3_000_000, "kryptonite": 2_000_000, "spice": 500_000}
_SHIPYARD_QUEUE_CATEGORIES: frozenset[str] = frozenset({"ship", "shipyard", "weapons factory", "weapons_factory"})
_DAYS_TIMER_RE = re.compile(r"(?:(\d+)\s*d\s*)?(\d{1,3}):(\d{2}):(\d{2})", re.IGNORECASE | re.ASCII)
_SHORT_TIMER_RE = re.compile(r"^\s*(\d{1,3}):(\d{2})\s*$", re.ASCII)


def res_amount(bundle: Resources, key: str) -> int:
    """Return the non-negative resource amount for `key` from a `Resources` bundle."""
    mapping = {
        "pig_iron": bundle.pig_iron,
        "metal": bundle.metal,
        "kryptonite": bundle.kryptonite,
        "spice": bundle.spice,
    }
    return max(0, int(mapping.get(key, 0)))


def resources_for_key(key: str, amount: int) -> Resources:
    """Build a single-resource `Resources` bundle for `key`."""
    amt = max(0, int(amount))
    if key == "pig_iron":
        return Resources(pig_iron=amt)
    if key == "metal":
        return Resources(metal=amt)
    if key == "kryptonite":
        return Resources(kryptonite=amt)
    return Resources(spice=amt) if key == "spice" else Resources()


def spice_value(key: str, amount: float, rates: Mapping[str, float]) -> float:
    """Convert `amount` of resource `key` into Spice-value equivalent at `rates`."""
    if amount <= 0.0 or not math.isfinite(amount):
        return 0.0
    m_key = float(rates.get(key, DEFAULT_TRADE_RATES[key]))
    m_spice = float(rates.get("spice", DEFAULT_TRADE_RATES["spice"]))
    if m_key <= 0.0 or m_spice <= 0.0:
        return 0.0
    return float(amount) * (m_spice / m_key)


def spice_value_fraction(key: str, amount: int, rates: Mapping[str, float]) -> Fraction:
    """Return exact rational Spice-value equivalent for integer `amount` of resource `key`."""
    if amount <= 0:
        return Fraction(0)
    m_key = float(rates.get(key, DEFAULT_TRADE_RATES[key]))
    m_spice = float(rates.get("spice", DEFAULT_TRADE_RATES["spice"]))
    if m_key <= 0.0 or m_spice <= 0.0:
        return Fraction(0)
    return Fraction(amount) * Fraction(str(m_spice)) / Fraction(str(m_key))


def give_needed_for_receive(missing_amt: int, m_from: float, m_to: float) -> int:
    """Return give units needed to guarantee receiving at least `missing_amt` (+1 safety margin)."""
    if missing_amt <= 0 or m_from <= 0.0 or m_to <= 0.0:
        return 0
    ratio = Fraction(str(m_from)) / Fraction(str(m_to))
    return max(1, math.ceil(Fraction(missing_amt) * ratio) + 1)


def give_for_target_receive(want_recv: int, m_from: float, m_to: float) -> int:
    """Return give units matching `want_recv` as closely as possible without overshooting a target."""
    if want_recv <= 0 or m_from <= 0.0 or m_to <= 0.0:
        return 0
    ratio = Fraction(str(m_from)) / Fraction(str(m_to))
    return max(1, round(Fraction(want_recv) * ratio))


def cap_give_for_storage(
    give_amt: int,
    *,
    from_id: int,
    to_id: int,
    current_stock: int,
    storage_cap: int,
    rates: Mapping[str, float],
    storage_cap_ratio: float = 0.95,
) -> tuple[int, int]:
    """Clamp `give_amt` of `from_id` so received units never push `to_id` above 95% of known storage."""
    if give_amt <= 0 or from_id == to_id:
        return 0, 0
    recv = expected_trade_receive(give_amt, from_id, to_id, rates)
    if recv <= 0:
        return 0, 0
    if storage_cap <= 0:
        return give_amt, recv
    limit = math.floor(float(storage_cap) * storage_cap_ratio)
    headroom = max(0, limit - max(0, int(current_stock)))
    if headroom <= 0:
        return 0, 0
    if recv <= headroom:
        return give_amt, recv
    from_key = TRADE_RES_ID_TO_KEY[from_id]
    to_key = TRADE_RES_ID_TO_KEY[to_id]
    m_from = float(rates.get(from_key, DEFAULT_TRADE_RATES[from_key]))
    m_to = float(rates.get(to_key, DEFAULT_TRADE_RATES[to_key]))
    if m_from <= 0.0 or m_to <= 0.0:
        return 0, 0
    capped_give = min(give_amt, math.floor(Fraction(headroom) * Fraction(str(m_from)) / Fraction(str(m_to))))
    while capped_give > 0 and expected_trade_receive(capped_give, from_id, to_id, rates) > headroom:
        capped_give -= 1
    if capped_give <= 0:
        return 0, 0
    capped_recv = expected_trade_receive(capped_give, from_id, to_id, rates)
    return (capped_give, capped_recv) if capped_recv > 0 else (0, 0)


def starbase_recipe_cost() -> dict[str, int]:
    """Return Imperial starbase (`s16`) recipe cost for Metal, Kryptonite, and Spice from the catalog."""
    raw = (catalog.SHIPS.get(STARBASE_SHIP_SLUG) or {}).get("base_cost", {})
    cost = resources_from_dict(raw)
    recipe = {key: res_amount(cost, key) for key in RECIPE_RESOURCE_KEYS}
    if all(recipe[key] > 0 for key in RECIPE_RESOURCE_KEYS):
        return recipe
    return dict(_FALLBACK_STARBASE_RECIPE)


def recipe_balance_planet_ids(state: GameState, cfg: StrategyConfig) -> tuple[int | None, set[int]]:
    """Return `(hub_pid, recipe_pids)` covering the hub and any normal planet with a qualified starbase shipyard."""
    hub = select_hub_planet(state)
    hub_pid = int(hub.planet_id) if hub is not None else None
    min_wf = cfg_int(cfg, "starbase_min_weapons_factory_level", 13, min_val=1)
    recipe_pids: set[int] = set()
    if hub_pid is not None:
        recipe_pids.add(hub_pid)
    for planet in state.planets:
        if (
            normalize_planet_type(planet.planet_type) == "normal"
            and planet.building_level(WEAPONS_FACTORY_ID) >= min_wf
        ):
            recipe_pids.add(int(planet.planet_id))
    return hub_pid, recipe_pids


def _is_shipyard_job(job: QueueJob) -> bool:
    cat = str(job.category or "").strip().lower()
    comb = f"{job.name} {job.detail}".lower()
    if "hostile" in comb or "enemy" in comb or "feind" in comb:
        return False
    return cat in _SHIPYARD_QUEUE_CATEGORIES or (
        cat == "fleet" and str(job.detail or "").strip().lower().startswith(("shipyard", "weapons factory"))
    )


def queue_remaining_seconds(job: QueueJob, *, ref_ts: float) -> float:
    """Resolve remaining seconds on `job`; returns `inf` when an active job omits timer metadata."""
    if job.finish_ts is not None:
        fin = coerce_finite_float(job.finish_ts, 0.0)
        if fin > 0.0 and ref_ts > 0.0:
            return max(0.0, fin - ref_ts)
    if job.remaining_seconds is not None:
        rem = coerce_finite_float(job.remaining_seconds, -1.0)
        if rem >= 0.0:
            return rem
    rem_txt = str(job.remaining_text or "").strip()
    if rem_txt:
        if m_full := _DAYS_TIMER_RE.search(rem_txt):
            days = int(m_full.group(1) or 0)
            return float(days * 86400 + int(m_full.group(2)) * 3600 + int(m_full.group(3)) * 60 + int(m_full.group(4)))
        if m_short := _SHORT_TIMER_RE.match(rem_txt):
            return float(int(m_short.group(1)) * 60 + int(m_short.group(2)))
    return float("inf")


def compute_queue_busy_remaining(
    state: GameState,
    *,
    ref_ts: float,
) -> tuple[dict[int, float], float, dict[int, float]]:
    """Return `(build_rem_by_pid, research_rem_s, shipyard_rem_by_pid)` from `state.active_queues`."""
    eff_ts = ref_ts if ref_ts > 0.0 else coerce_finite_float(state.timestamp, 0.0)
    by_coords: dict[str, int] = {}
    for planet in state.planets:
        norm_c = normalize_coords(planet.coords)
        if norm_c:
            by_coords[norm_c] = int(planet.planet_id)
    active_p = state.active_planet()
    active_pid = int(active_p.planet_id) if active_p is not None else None

    build_rem: dict[int, float] = {}
    shipyard_rem: dict[int, float] = {}
    research_rem = 0.0
    for job in state.active_queues:
        cat = str(job.category or "").strip().lower()
        is_build = cat == "building"
        is_res = cat == "research"
        is_ship = _is_shipyard_job(job)
        if not (is_build or is_res or is_ship):
            continue
        rem_s = queue_remaining_seconds(job, ref_ts=eff_ts)
        if rem_s <= 0.0:
            continue
        if is_res:
            research_rem = max(research_rem, rem_s)
            continue
        orig_c = normalize_coords(job.origin_coords)
        pid = by_coords.get(orig_c) if orig_c else active_pid
        if pid is None:
            continue
        if is_build:
            build_rem[pid] = max(build_rem.get(pid, 0.0), rem_s)
        elif is_ship:
            shipyard_rem[pid] = max(shipyard_rem.get(pid, 0.0), rem_s)
    return build_rem, research_rem, shipyard_rem


def action_queue_free_within_horizon(
    act: PlannedAction,
    *,
    build_rem_by_pid: Mapping[int, float],
    research_rem_s: float,
    shipyard_rem_by_pid: Mapping[int, float],
    horizon_s: float = MERCHANT_UNBLOCK_QUEUE_HORIZON_SECONDS,
) -> bool:
    """Return True when the builder/lab/shipyard needed by `act` is free now or within `horizon_s`."""
    pid = int(act.planet_id)
    if act.kind == "RESEARCH":
        return research_rem_s <= horizon_s
    if act.kind == "BUILD_SHIP":
        return shipyard_rem_by_pid.get(pid, 0.0) <= horizon_s
    if act.kind in ("BUILD", "WAIT_RESOURCES", "DEMOLISH_BUILDING"):
        return build_rem_by_pid.get(pid, 0.0) <= horizon_s
    return True


def _match_recipe_candidates(
    planet: PlanetState,
    *,
    surplus: dict[str, float],
    deficit: dict[str, float],
    sim_stock: dict[str, int],
    sim_conv: dict[str, int],
    rates: Mapping[str, float],
    min_trade_spice: Fraction,
    max_trades: int,
    storage_cap_ratio: float,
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
            avail_give = min(math.floor(surplus[from_key]), sim_conv[from_key], sim_stock[from_key])
            want_recv = math.floor(deficit[to_key])
            if avail_give <= 0 or want_recv <= 0:
                continue
            from_id = TRADE_RES_KEY_TO_ID[from_key]
            need_give = give_for_target_receive(want_recv, float(rates[from_key]), float(rates[to_key]))
            raw_give = min(avail_give, need_give)
            give_amt, recv_amt = cap_give_for_storage(
                raw_give,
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
            sim_stock[from_key] = max(0, sim_stock[from_key] - give_amt)
            sim_stock[to_key] += recv_amt
            sim_conv[from_key] = max(0, sim_conv[from_key] - give_amt)
            sim_conv[to_key] += recv_amt
            candidates.append((from_id, to_id, from_key, to_key, give_amt, recv_amt))
    return candidates


def _plan_planet_recipe_balance(
    planet: PlanetState,
    cfg: StrategyConfig,
    *,
    recipe: Mapping[str, int],
    p01_need: Mapping[str, int],
    rates: Mapping[str, float],
    virtual_stock: dict[str, int],
    final_sweep: bool,
    max_trades: int,
    storage_cap_ratio: float,
) -> list[PlannedAction]:
    if max_trades <= 0:
        return []
    pig_floor = max(0, int(cfg.merchant_pig_floor))
    spice_reserve = max(0, int(cfg.merchant_spice_reserve))
    cfg_min = max(1, int(cfg.merchant_min_trade))
    eff_min_pig = min(cfg_min, MERCHANT_FINAL_SWEEP_MIN_TRADE) if final_sweep else cfg_min
    min_trade_spice = spice_value_fraction("pig_iron", eff_min_pig, rates)

    floors = {"pig_iron": pig_floor, "metal": 0, "kryptonite": 0, "spice": spice_reserve}
    conv = {
        k: max(0, int(virtual_stock.get(k, 0)) - max(0, int(p01_need.get(k, 0))) - floors[k]) for k in ALL_RESOURCE_KEYS
    }
    n_before = min(conv[k] / float(recipe[k]) for k in RECIPE_RESOURCE_KEYS)
    v_recipe = sum(spice_value(k, float(recipe[k]), rates) for k in RECIPE_RESOURCE_KEYS)
    total_v = sum(spice_value(k, float(conv[k]), rates) for k in ALL_RESOURCE_KEYS)
    if v_recipe <= 0.0 or total_v <= 0.0:
        return []
    n_star = total_v / v_recipe
    if (n_star - n_before) + 1e-9 < 1.0:
        return []

    targets = {"pig_iron": 0.0, **{k: float(recipe[k]) * n_star for k in RECIPE_RESOURCE_KEYS}}
    surplus = {k: max(0.0, float(conv[k]) - targets[k]) for k in ALL_RESOURCE_KEYS}
    deficit = {k: max(0.0, targets[k] - float(conv[k])) for k in RECIPE_RESOURCE_KEYS}

    sim_stock = dict(virtual_stock)
    sim_conv = dict(conv)
    candidates = _match_recipe_candidates(
        planet,
        surplus=surplus,
        deficit=deficit,
        sim_stock=sim_stock,
        sim_conv=sim_conv,
        rates=rates,
        min_trade_spice=min_trade_spice,
        max_trades=max_trades,
        storage_cap_ratio=storage_cap_ratio,
    )
    n_after = min(sim_conv[k] / float(recipe[k]) for k in RECIPE_RESOURCE_KEYS)
    if not candidates or (n_after - n_before) + 1e-9 < 1.0:
        return []

    virtual_stock.update(sim_stock)
    sweep_tag = ", final sweep" if final_sweep else ""
    prio = "P1" if final_sweep else "P2"
    pid = int(planet.planet_id)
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
    planets: Sequence[PlanetState],
    cfg: StrategyConfig,
    *,
    recipe_pids: set[int],
    hub_pid: int | None,
    p01_needs: Mapping[int, Mapping[str, int]],
    rates: Mapping[str, float],
    virtual_stocks: dict[int, dict[str, int]],
    final_sweep: bool,
    max_trades: int,
    storage_cap_ratio: float = 0.95,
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
                planet,
                cfg,
                recipe=recipe,
                p01_need=p01_needs.get(pid, {}),
                rates=rates,
                virtual_stock=virtual_stocks[pid],
                final_sweep=final_sweep,
                max_trades=remaining,
                storage_cap_ratio=storage_cap_ratio,
            )
        )
    return actions
