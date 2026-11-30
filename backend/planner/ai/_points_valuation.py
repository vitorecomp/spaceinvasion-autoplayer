"""Plan-time `points` valuation (`1:1:1:w_spice`) and smelting-loss accounting for `economy_focus='rank'`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.core.coercion import coerce_finite_float
from backend.core.merchant_status import is_merchant_window_closed
from backend.planner.ai._event_horizon import sim_effective_horizon_hours
from backend.planner.ai._sim_types import SimulatorView, Vec4
from backend.planner.ai._slot_sat_helpers import b10_slot_gain_vec

POINTS_VALUATION_MODE: str = "points"
POINTS_MERCHANT_SPICE_TO_PIG: float = 6.0
POINTS_TAIL_RANK_FLOOR: float = 1e-12
RANK_DEFAULT_GA_GENERATIONS: int = 3
RANK_DEFAULT_GA_POPULATION_SIZE: int = 6


def normalize_sim_valuation(value: object, *, default: str = "merchant") -> str:
    """Normalize internal simulator valuation mode to `'merchant'`, `'starbase'`, or `'points'`."""
    raw = str(value or "").strip().lower()
    if raw in ("merchant", "starbase", POINTS_VALUATION_MODE):
        return raw
    return default


def extract_merchant_active_hours(
    params: Mapping[str, object] | None,
    *,
    now_ts: float | None = None,
    horizon_hours: float = 8736.0,
) -> float:
    """Return remaining convertible Merchant window hours in the plan horizon (`0.0` when inactive)."""
    if not isinstance(params, Mapping):
        return 0.0
    explicit = params.get("rank_merchant_active_hours")
    if explicit is not None and not isinstance(explicit, bool):
        val = coerce_finite_float(explicit, 0.0)
        return max(0.0, val) if math.isfinite(val) else 0.0
    raw_ms = params.get("merchant_status")
    if not isinstance(raw_ms, Mapping) or not bool(raw_ms.get("active")):
        return 0.0
    ref_now = coerce_finite_float(now_ts, 0.0) if now_ts is not None else 0.0
    if ref_now > 0.0 and is_merchant_window_closed(raw_ms, now_ts=ref_now):
        return 0.0
    if bool(raw_ms.get("permanent")):
        return max(1.0, float(horizon_hours))
    rem_s = coerce_finite_float(raw_ms.get("remaining_seconds"), -1.0)
    if rem_s > 0.0:
        return rem_s / 3600.0
    for key in ("ends_ts_estimate", "explicit_ends_ts", "expires_at"):
        exp_ts = coerce_finite_float(raw_ms.get(key), 0.0)
        if exp_ts > 0.0 and ref_now > 0.0 and exp_ts > ref_now:
            return (exp_ts - ref_now) / 3600.0
    started = coerce_finite_float(raw_ms.get("started_ts"), coerce_finite_float(raw_ms.get("first_seen_ts"), 0.0))
    dur_s = coerce_finite_float(raw_ms.get("duration_seconds"), 0.0)
    if started > 0.0 and dur_s > 0.0 and ref_now > 0.0 and (started + dur_s) > ref_now:
        return ((started + dur_s) - ref_now) / 3600.0
    return 0.0


def points_price_weights(*, merchant_active_hours: float = 0.0, horizon_hours: float = 8736.0) -> Vec4:
    """Return `(1, 1, 1, w_spice)` PMK point weights (`w_spice = 0` unless Merchant is active in horizon)."""
    active_h = max(0.0, float(merchant_active_hours))
    h_hours = max(1.0, float(horizon_hours))
    if active_h <= 0.0 or not math.isfinite(active_h):
        return (1.0, 1.0, 1.0, 0.0)
    w_spice = round(POINTS_MERCHANT_SPICE_TO_PIG * min(1.0, active_h / h_hours), 6)
    return (1.0, 1.0, 1.0, w_spice)


def points_planet_gain(
    sim: SimulatorView,
    planet: int,
    changes: Mapping[str, int],
    *,
    before_totals: Sequence[float],
    after_totals: Sequence[float],
    build_delay_hours: float = 0.0,
) -> Vec4:
    """Compute unsmelted PMK hourly gain (`b2` gives `0` gain because `2 Pig -> 1 Metal` loses `1` PMK)."""
    if not sim.founded[planet]:
        return (0.0, 0.0, 0.0, 0.0)
    pw0 = min(1.0, before_totals[6] / before_totals[7]) if before_totals[7] > 0.0 else 1.0
    pw1 = min(1.0, after_totals[6] / after_totals[7]) if after_totals[7] > 0.0 else 1.0
    d_pig = after_totals[0] * pw1 - before_totals[0] * pw0
    d_kry = after_totals[2] * pw1 - before_totals[2] * pw0
    d_spice = (after_totals[3] * pw1 - after_totals[5]) - (before_totals[3] * pw0 - before_totals[5])
    b10_atk = (
        b10_slot_gain_vec(
            sim.problem,
            planet,
            sim.levels[planet].get("b10", 0),
            int(changes["b10"]),
            slot_attack=sim.slot_attack,
            fixed_cc=sim.fleet_command_center_level,
            horizon_hours=sim_effective_horizon_hours(sim),
            clock_hours=sim.clock,
            build_delay_hours=build_delay_hours,
        )
        if "b10" in changes
        else (0.0, 0.0, 0.0, 0.0)
    )
    keep = sim.keep
    return (
        keep[0] * (d_pig + b10_atk[0]),
        keep[1] * b10_atk[1],
        keep[2] * (d_kry + b10_atk[2]),
        keep[3] * (d_spice + b10_atk[3]),
    )


def points_research_gain(
    planet_count: int,
    founded: Sequence[bool],
    before_totals: Sequence[Sequence[float]],
    after_totals: Sequence[Sequence[float]],
    keep: Vec4,
) -> Vec4:
    """Compute empire-wide unsmelted PMK hourly gain for `r1`/`r2` without subtracting idle `b2` smelting."""
    d_pig = d_kry = d_spice = 0.0
    for p in range(planet_count):
        if not founded[p]:
            continue
        t0, t1 = before_totals[p], after_totals[p]
        pw0 = min(1.0, t0[6] / t0[7]) if t0[7] > 0.0 else 1.0
        pw1 = min(1.0, t1[6] / t1[7]) if t1[7] > 0.0 else 1.0
        d_pig += t1[0] * pw1 - t0[0] * pw0
        d_kry += t1[2] * pw1 - t0[2] * pw0
        d_spice += (t1[3] * pw1 - t1[5]) - (t0[3] * pw0 - t0[5])
    return (keep[0] * d_pig, 0.0, keep[2] * d_kry, keep[3] * d_spice)


def points_colony_output(raw_out: Sequence[float]) -> tuple[float, float, float, float]:
    """Return unsmelted colony hourly output `(mined_pig, 0.0, kry, spice)` for points valuation."""
    return float(raw_out[0]), 0.0, float(raw_out[3]), float(raw_out[4])


def points_weekly_mine_rates(
    planet_count: int,
    founded: Sequence[bool],
    outputs: Sequence[tuple[float, ...]],
    keep: Vec4,
    *,
    smelting: bool,
) -> tuple[float, float, float, float]:
    """Return hourly net mine rates honoring actual smelting state (`-1` PMK per Metal smelted)."""
    g0 = g1 = g2 = g3 = 0.0
    for planet in range(planet_count):
        if not founded[planet]:
            continue
        made = outputs[planet]
        if smelting:
            g0 += made[1]
            g1 += made[2]
        else:
            g0 += made[0]
        g2 += made[3]
        g3 += made[4]
    return keep[0] * g0, keep[1] * g1, keep[2] * g2, keep[3] * g3


def resolve_runner_valuation_weights(
    val_mode: str,
    sb_weights: Vec4,
    merchant_weights: Vec4,
    params: Mapping[str, object] | None,
    *,
    now_ts: float | None = None,
    horizon_hours: float = 8736.0,
) -> Vec4:
    """Resolve simulator valuation weights for `'starbase'`, `'points'`, or `'merchant'`."""
    if val_mode == POINTS_VALUATION_MODE:
        return points_price_weights(
            merchant_active_hours=extract_merchant_active_hours(params, now_ts=now_ts, horizon_hours=horizon_hours),
            horizon_hours=horizon_hours,
        )
    return sb_weights if val_mode == "starbase" else merchant_weights


_POINTS_GROWTH_BLDG_KEYS: tuple[str, ...] = ("b1", "b3")


def planet_has_pending_growth_steps(sim: SimulatorView, planet: int) -> bool:
    """Return True while `planet` still has unstarted PMK-mine CO target steps (`b1`, `b3`, or `b4` if Spice valued)."""
    if not (0 <= planet < sim.planet_count):
        return False
    check_keys = (*_POINTS_GROWTH_BLDG_KEYS, "b4") if sim.price_weights[3] > 0.0 else _POINTS_GROWTH_BLDG_KEYS
    for bkey in check_keys:
        chain = sim.build_chains[planet].get(bkey)
        if chain is not None and sim.next_step[chain] < len(sim.chain_steps[chain]):
            return True
    for s_chain in sim.ship_chains[planet]:
        pos = sim.next_step[s_chain]
        if pos < len(sim.chain_steps[s_chain]) and sim.key[sim.chain_steps[s_chain][pos]] == "s9":
            return True
    return False


def empire_has_pending_growth_steps(sim: SimulatorView) -> bool:
    """Return True while any founded planet still has unstarted PMK-mine CO target steps."""
    return any(planet_has_pending_growth_steps(sim, p) for p in range(sim.planet_count) if sim.founded[p])


def points_tail_rank(sim: SimulatorView, step: int, *, price: float, duration_hours: float) -> float:
    """Positive tail priority for non-growth CO targets (`b2`, `b4`, etc.) once empire mine goals finish."""
    if sim.valuation_mode != POINTS_VALUATION_MODE or sim.is_payback_extra[step]:
        return 0.0
    if empire_has_pending_growth_steps(sim):
        return 0.0
    if sim.run_limit_hours < 1e29:
        future_w = sim.remaining_discounted_hours(sim.clock + max(0.0, duration_hours))
        if sim.remaining_discounted_hours(sim.clock) > 0.0 and future_w <= 0.0:
            return 0.0
        total_w = sim.suffix_discounted_hours[0]
        rem_share = (future_w / total_w) if total_w > 0.0 else 1.0
    else:
        rem_share = 1.0
    return POINTS_TAIL_RANK_FLOOR * rem_share / max(1.0, float(price))


def planet_delta_raw_gain(bef: Sequence[float], aft: Sequence[float], keep: Vec4) -> Vec4:
    """Compute raw per-planet net hourly production delta between ``bef`` and ``aft`` totals."""
    pw0 = min(1.0, bef[6] / bef[7]) if bef[7] > 0.0 else 1.0
    pw1 = min(1.0, aft[6] / aft[7]) if aft[7] > 0.0 else 1.0
    sm0, sm1 = min(bef[1] * pw0, 0.5 * bef[0] * pw0), min(aft[1] * pw1, 0.5 * aft[0] * pw1)
    return (
        keep[0] * ((aft[0] * pw1 - 2.0 * sm1) - (bef[0] * pw0 - 2.0 * sm0)),
        keep[1] * (sm1 - sm0),
        keep[2] * (aft[2] * pw1 - bef[2] * pw0),
        keep[3] * ((aft[3] * pw1 - aft[5]) - (bef[3] * pw0 - bef[5])),
    )


def empire_smelt_and_raw_deltas(
    planet_count: int,
    founded: Sequence[bool],
    before_totals: Sequence[Sequence[float]],
    after_totals: Sequence[Sequence[float]],
    pig_stock: float,
    keep: Vec4,
    *,
    starbase_mode: bool,
) -> Vec4:
    """Compute empire-wide hourly net production delta for research steps under Starbase or Merchant mode."""
    before_cap = before_mined = after_cap = after_mined = 0.0
    before_left = after_left = d_metal_local = d_kry = d_spice = 0.0
    for p in range(planet_count):
        if not founded[p]:
            continue
        t0, t1 = before_totals[p], after_totals[p]
        pw0 = min(1.0, t0[6] / t0[7]) if t0[7] > 0.0 else 1.0
        pw1 = min(1.0, t1[6] / t1[7]) if t1[7] > 0.0 else 1.0
        m0, m1 = t0[0] * pw0, t1[0] * pw1
        c0, c1 = t0[1] * pw0, t1[1] * pw1
        before_mined += m0
        after_mined += m1
        before_cap += c0
        after_cap += c1
        sm0, sm1 = min(c0, 0.5 * m0), min(c1, 0.5 * m1)
        before_left += m0 - 2.0 * sm0
        after_left += m1 - 2.0 * sm1
        d_metal_local += sm1 - sm0
        d_kry += t1[2] * pw1 - t0[2] * pw0
        d_spice += (t1[3] * pw1 - t1[5]) - (t0[3] * pw0 - t0[5])
    if starbase_mode:
        idle_pig = max(0.0, pig_stock) / 24.0
        d_metal = min(after_cap, 0.5 * (after_mined + idle_pig)) - min(before_cap, 0.5 * (before_mined + idle_pig))
        surplus = before_mined + idle_pig - 2.0 * before_cap
        d_pig = (after_mined - before_mined) - 2.0 * d_metal if surplus > 0.0 else after_left - before_left
    else:
        d_metal, d_pig = d_metal_local, after_left - before_left
    return (keep[0] * d_pig, keep[1] * d_metal, keep[2] * d_kry, keep[3] * d_spice)


__all__ = [
    "POINTS_MERCHANT_SPICE_TO_PIG",
    "POINTS_TAIL_RANK_FLOOR",
    "POINTS_VALUATION_MODE",
    "RANK_DEFAULT_GA_GENERATIONS",
    "RANK_DEFAULT_GA_POPULATION_SIZE",
    "empire_smelt_and_raw_deltas",
    "extract_merchant_active_hours",
    "normalize_sim_valuation",
    "planet_delta_raw_gain",
    "points_colony_output",
    "points_planet_gain",
    "points_price_weights",
    "points_research_gain",
    "points_tail_rank",
    "points_weekly_mine_rates",
    "resolve_runner_valuation_weights",
]
