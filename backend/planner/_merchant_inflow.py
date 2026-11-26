"""Merchant resource math, 24h net inflow (production + won raid loot), shipyard capacity, and queue horizon."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction
import math
import re

from backend.combat._points_helpers import estimate_planet_hourly_economy, safe_speedup_factor
from backend.core.catalog import building_level_stats
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.model import GameState, PlanetState, PlannedAction, QueueJob, Resources, normalize_planet_type
from backend.parsing.trade import DEFAULT_TRADE_RATES, TRADE_RES_ID_TO_KEY, expected_trade_receive
from backend.planner._starbase_capacity import starbase_shipyard_rate_per_day
from backend.planner._starbase_counts import WEAPONS_FACTORY_ID, cfg_int

ALL_RESOURCE_KEYS: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice")
RECIPE_RESOURCE_KEYS: tuple[str, ...] = ("metal", "kryptonite", "spice")
MERCHANT_UNBLOCK_QUEUE_HORIZON_SECONDS: float = 600.0
_MICROSYSTEM_ID: int = 17
_FUSION_PLANT_ID: int = 5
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
    if storage_cap <= 0 or not math.isfinite(storage_cap_ratio):
        return give_amt, recv
    limit = math.floor(float(storage_cap) * storage_cap_ratio)
    headroom = max(0, limit - max(0, int(current_stock)))
    if headroom <= 0:
        return 0, 0
    if recv <= headroom:
        return give_amt, recv
    from_key, to_key = TRADE_RES_ID_TO_KEY[from_id], TRADE_RES_ID_TO_KEY[to_id]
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


def _fusion_rate_pct(planet: PlanetState) -> int:
    rates = planet.economy_rates if isinstance(planet.economy_rates, Mapping) else {}
    return max(0, min(100, int(coerce_finite_float(rates.get("resource5", 100), 100.0))))


def planet_net_production_24h(state: GameState, planet: PlanetState) -> dict[str, float]:
    """Return 24-hour net mine production at `planet` (net of Blast furnace Pig burn & Fusion Spice burn)."""
    econ = estimate_planet_hourly_economy(state, planet)
    pig_hr = coerce_finite_float(econ.get("pig_iron_per_hr"), 0.0)
    metal_hr = max(0.0, coerce_finite_float(econ.get("metal_per_hr"), 0.0))
    krypt_hr = max(0.0, coerce_finite_float(econ.get("kryptonite_per_hr"), 0.0))
    spice_gross_hr = max(0.0, coerce_finite_float(econ.get("spice_per_hr"), 0.0))
    b5_lvl = planet.building_level(_FUSION_PLANT_ID)
    spice_burn_hr = (
        max(0.0, coerce_finite_float(building_level_stats(_FUSION_PLANT_ID, b5_lvl).get("spice_used"), 0.0))
        * (_fusion_rate_pct(planet) / 100.0)
        if b5_lvl > 0
        else 0.0
    )
    return {
        "pig_iron": 24.0 * pig_hr,
        "metal": 24.0 * metal_hr,
        "kryptonite": 24.0 * krypt_hr,
        "spice": 24.0 * (spice_gross_hr - spice_burn_hr),
    }


def _yardstick_planet_raid_share(state: GameState, planet: PlanetState) -> float:
    rs = state.raid_stats if isinstance(state.raid_stats, Mapping) else {}
    raw_hist = rs.get("slot_yardstick_history")
    by_planet = raw_hist.get("by_planet") if isinstance(raw_hist, Mapping) else None
    if not isinstance(by_planet, Mapping) or not by_planet:
        return 1.0 if len(state.planets) == 1 else 0.0

    def _bucket(p: PlanetState) -> Mapping[str, object] | None:
        raw_b = by_planet.get(str(int(p.planet_id)))
        if isinstance(raw_b, Mapping):
            return raw_b
        nc = normalize_coords(p.coords)
        raw_c = by_planet.get(nc) if nc else None
        return raw_c if isinstance(raw_c, Mapping) else None

    for key in ("raid_r_hi_count", "hi_count_24h"):
        weights = {
            int(p.planet_id): max(0.0, coerce_finite_float(b.get(key), 0.0)) if (b := _bucket(p)) is not None else 0.0
            for p in state.planets
        }
        total_w = sum(weights.values())
        if total_w > 0.0:
            return weights.get(int(planet.planet_id), 0.0) / total_w
    return 1.0 if len(state.planets) == 1 else 0.0


def planet_won_raid_loot_24h(state: GameState, planet: PlanetState, *, ref_ts: float) -> dict[str, float]:
    """Return trailing-24h won raid loot attributed to `planet` from `battle_reports` / yardstick telemetry."""
    zero = {k: 0.0 for k in ALL_RESOURCE_KEYS}
    rs = state.raid_stats if isinstance(state.raid_stats, Mapping) else {}
    raw_reports = rs.get("battle_reports")
    if not isinstance(raw_reports, Sequence) or isinstance(raw_reports, (str, bytes)):
        return zero
    eff_now = ref_ts if ref_ts > 0.0 else coerce_finite_float(state.timestamp, 0.0)
    if eff_now <= 0.0:
        return zero
    cutoff, skew_max = eff_now - 86_400.0, eff_now + 60.0
    pid, p_coords = int(planet.planet_id), normalize_coords(planet.coords)

    direct = {k: 0.0 for k in ALL_RESOURCE_KEYS}
    unmatched = {k: 0.0 for k in ALL_RESOURCE_KEYS}
    for row in raw_reports:
        if not isinstance(row, Mapping):
            continue
        ts = coerce_finite_float(row.get("ts", row.get("ingested_ts")), 0.0)
        if ts <= 0.0 or ts < cutoff or ts > skew_max:
            continue
        won_val = row.get("won")
        is_win = bool(won_val) if won_val is not None else str(row.get("outcome") or "").strip().lower() == "win"
        if not is_win:
            continue
        raw_loot = row.get("loot")
        lmap: Mapping[str, object] = raw_loot if isinstance(raw_loot, Mapping) else row
        orig_pid = coerce_int(row.get("origin_planet_id", row.get("planet_id", 0)), 0)
        orig_coords = normalize_coords(str(row.get("origin_coords") or row.get("planet_coords") or ""))
        if orig_pid > 0 or orig_coords:
            if not (
                (orig_pid > 0 and orig_pid == pid) or (bool(orig_coords) and bool(p_coords) and orig_coords == p_coords)
            ):
                continue
            target = direct
        else:
            target = unmatched
        for rk in ALL_RESOURCE_KEYS:
            target[rk] += max(0.0, coerce_finite_float(lmap.get(rk), 0.0))

    if any(v > 0.0 for v in unmatched.values()):
        share = _yardstick_planet_raid_share(state, planet)
        if share > 0.0:
            for rk in ALL_RESOURCE_KEYS:
                direct[rk] += unmatched[rk] * share
    return direct


def planet_net_inflow_24h(state: GameState, planet: PlanetState, *, ref_ts: float) -> dict[str, float]:
    """Return total 24-hour net resource inflow at `planet` (`24h net production + 24h won raid loot`)."""
    prod = planet_net_production_24h(state, planet)
    loot = planet_won_raid_loot_24h(state, planet, ref_ts=ref_ts)
    return {rk: prod[rk] + loot[rk] for rk in ALL_RESOURCE_KEYS}


def planet_shipyard_starbase_capacity_per_day(
    state: GameState,
    planet: PlanetState,
    cfg: StrategyConfig,
    *,
    hub_pid: int | None,
) -> float:
    """Return 24h starbase shipyard capacity (`s16/day`): empire total at the hub, own rate on colonies."""
    min_wf = cfg_int(cfg, "starbase_min_weapons_factory_level", 13, min_val=1)
    speedup = safe_speedup_factor(state.speedup_factor)
    own_rate = starbase_shipyard_rate_per_day(
        planet.building_level(WEAPONS_FACTORY_ID), planet.building_level(_MICROSYSTEM_ID), speedup, min_wf=min_wf
    )
    if hub_pid is not None and int(planet.planet_id) == hub_pid:
        empire_rate = sum(
            starbase_shipyard_rate_per_day(
                p.building_level(WEAPONS_FACTORY_ID), p.building_level(_MICROSYSTEM_ID), speedup, min_wf=min_wf
            )
            for p in state.planets
            if normalize_planet_type(p.planet_type) == "normal"
        )
        return empire_rate if empire_rate > 0.0 else own_rate
    return own_rate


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
    by_coords = {nc: int(p.planet_id) for p in state.planets if (nc := normalize_coords(p.coords))}
    active_p = state.active_planet()
    active_pid = int(active_p.planet_id) if active_p is not None else None

    build_rem: dict[int, float] = {}
    shipyard_rem: dict[int, float] = {}
    research_rem = 0.0
    for job in state.active_queues:
        cat = str(job.category or "").strip().lower()
        is_build, is_res, is_ship = cat == "building", cat == "research", _is_shipyard_job(job)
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


def waterfill_target_n(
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
