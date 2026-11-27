"""Long-horizon dynamic rollout Starbase weights and discounted net-Starbases GA objective."""

from __future__ import annotations

from collections.abc import Sequence
import math

from backend.planner._late_game_policy import (
    LATE_GAME_GAMMA,
    LATE_GAME_TAU_HOURS,
)
from backend.planner._starbase_prices import STARBASE_RECIPE
from backend.planner.ai._sim_types import SimulatorView, Vec4
from backend.planner.ai._types import PATH_HOURS_PER_WEEK


def _log_blend(anchor: float, target: float, anchor_weight: float) -> float:
    aa, bb = max(1e-5, float(anchor)), max(1e-5, float(target))
    return math.exp(anchor_weight * math.log(aa) + (1.0 - anchor_weight) * math.log(bb))


def compute_dynamic_horizon_weights(
    sim: SimulatorView,
    t0_prices: Vec4,
    *,
    gamma: float = LATE_GAME_GAMMA,
    tau_hours: float = LATE_GAME_TAU_HOURS,
) -> Vec4:
    """Evolve Starbase weights across a multi-month rollout without a third static price.

    - Anchors ``(w_1, w_2, w_3)`` to ``t0_prices[1:4]`` (``value-plan``) at ``t = 0`` and log-blends
      by ``exp(-clock / tau_hours)`` into the rollout's own ``gamma = 3`` net-for-Starbases bottleneck.
    - Applies the same ``gamma = 3`` scarcity curve to Pig iron against ``build_pig_rate + 2 * b2_cap``
      so surplus Pig collapses ``w_0``, restoring honest ``(w_M - 2*w_0)`` payback to Blast furnaces.
    """
    mined_pig = b2_cap = kry_hr = spice_hr = 0.0
    for planet in range(sim.planet_count):
        if not sim.founded[planet]:
            continue
        t = sim.totals[planet]
        pwr = min(1.0, t[6] / t[7]) if t[7] > 0.0 else 1.0
        mined_pig += t[0] * pwr
        b2_cap += t[1] * pwr
        kry_hr += t[2] * pwr
        spice_hr += t[3] * pwr - t[5]

    atk = sim.attack_now
    rem_h = max(PATH_HOURS_PER_WEEK, min(720.0, max(0.0, sim.horizon_hours - sim.clock)))
    h_need = sim.horizon_need
    build_pig_rate = min(mined_pig * 0.9, max(0.0, h_need[0]) / rem_h) if h_need[0] > 0.0 else 0.0
    build_m_rate = max(0.0, h_need[1]) / rem_h
    build_k_rate = max(0.0, h_need[2]) / rem_h
    build_s_rate = max(0.0, h_need[3]) / rem_h

    pig_supply = mined_pig + atk[0] + max(0.0, sim.stock[0]) / 24.0
    pig_after_builds = max(0.0, pig_supply - build_pig_rate)
    eff_metal_hr = min(b2_cap, 0.5 * pig_after_builds) + atk[1]
    eff_kry_hr = kry_hr + atk[2]
    eff_spice_hr = max(0.0, spice_hr) + atk[3]

    net_m = max(0.15 * max(eff_metal_hr, 1.0), eff_metal_hr - build_m_rate)
    net_k = max(0.15 * max(eff_kry_hr, 1.0), eff_kry_hr - build_k_rate)
    net_s = max(0.15 * max(eff_spice_hr, 1.0), eff_spice_hr - build_s_rate)

    u_m = net_m / float(STARBASE_RECIPE[1])
    u_k = net_k / float(STARBASE_RECIPE[2])
    u_s = net_s / float(STARBASE_RECIPE[3])
    u_bind = max(1e-12, min(u_m, u_k, u_s))
    w1_r = 1.0 * (max(1.0, u_m / u_bind) ** (-gamma))
    w2_r = 1.5 * (max(1.0, u_k / u_bind) ** (-gamma))
    w3_r = 6.0 * (max(1.0, u_s / u_bind) ** (-gamma))
    top_r = max(w1_r, w2_r, w3_r, 1e-12)
    w1_r, w2_r, w3_r = w1_r / top_r, w2_r / top_r, w3_r / top_r

    b0 = math.exp(-max(0.0, sim.clock) / max(1.0, float(tau_hours)))
    w1 = _log_blend(t0_prices[1], w1_r, b0)
    w2 = _log_blend(t0_prices[2], w2_r, b0)
    w3 = _log_blend(t0_prices[3], w3_r, b0)
    top = max(w1, w2, w3, 1e-12)
    w1, w2, w3 = w1 / top, w2 / top, w3 / top

    pig_demand = max(1.0, build_pig_rate + 2.0 * b2_cap)
    pig_ratio = pig_supply / pig_demand
    w0_rollout = 0.5 * w1 * (max(1.0, pig_ratio) ** (-gamma))
    if pig_ratio <= 1.05:
        w0 = b0 * min(t0_prices[0], 0.49 * max(w1, w2)) + (1.0 - b0) * w0_rollout
    else:
        w0 = w0_rollout
    if pig_ratio > 1.02:
        w0 = min(w0, 0.45 * w1)
    return (round(w0, 6), round(w1, 6), round(w2, 6), round(w3, 6))


def accrue_weekly_starbase_flows(
    weekly_flows: list[list[float]],
    *,
    totals: Sequence[Sequence[float]],
    founded: Sequence[bool],
    attack_now: Vec4,
    start_hour: float,
    end_hour: float,
    reward_weeks: int,
) -> None:
    """Accumulate empire hourly Pig mining, furnace cap, loot, Kry, and Spice into weekly buckets."""
    mined_pig = b2_cap = kry_hr = spice_hr = 0.0
    for planet, is_founded in enumerate(founded):
        if not is_founded:
            continue
        t = totals[planet]
        pwr = min(1.0, t[6] / t[7]) if t[7] > 0.0 else 1.0
        mined_pig += t[0] * pwr
        b2_cap += t[1] * pwr
        kry_hr += t[2] * pwr
        spice_hr += t[3] * pwr - t[5]

    pig_rate = mined_pig + attack_now[0]
    metal_loot_rate = attack_now[1]
    kry_rate = kry_hr + attack_now[2]
    spice_rate = max(0.0, spice_hr + attack_now[3])

    week = int(start_hour // PATH_HOURS_PER_WEEK)
    cursor = start_hour
    while cursor < end_hour and week < reward_weeks:
        boundary = min(end_hour, (week + 1) * PATH_HOURS_PER_WEEK)
        span = boundary - cursor
        if span > 0.0:
            row = weekly_flows[week]
            row[0] += pig_rate * span
            row[1] += b2_cap * span
            row[2] += metal_loot_rate * span
            row[3] += kry_rate * span
            row[4] += spice_rate * span
        cursor = boundary
        week += 1


def compute_discounted_net_starbases(
    *,
    weekly_flows: Sequence[Sequence[float]],
    weekly_build_cost: Sequence[Sequence[float]],
    initial_stock: Vec4,
    week_weights: Sequence[float],
) -> tuple[float, float]:
    """Score a rollout on discounted net Starbases (unsmelted Pig = 0 SB, build costs subtracted).

    Returns ``(discounted_net_starbases, total_net_starbases)``.
    """
    n_weeks = min(len(week_weights), len(weekly_flows), len(weekly_build_cost))
    s0, s1, s2, s3 = (
        max(0.0, float(initial_stock[0])),
        max(0.0, float(initial_stock[1])),
        max(0.0, float(initial_stock[2])),
        max(0.0, float(initial_stock[3])),
    )
    rec_m, rec_k, rec_s = float(STARBASE_RECIPE[1]), float(STARBASE_RECIPE[2]), float(STARBASE_RECIPE[3])
    disc_sb = 0.0
    total_sb = 0.0
    for week in range(n_weeks):
        flow = weekly_flows[week]
        cost = weekly_build_cost[week]
        pig_in, b2_cap, met_loot, kry_in, sp_in = flow[0], flow[1], flow[2], flow[3], flow[4]
        s0 += pig_in - cost[0]
        next_cost = weekly_build_cost[week + 1] if week + 1 < n_weeks else (0.0, 0.0, 0.0, 0.0)
        # Keep ~24h lookahead of next week's build spend before smelting or sinking into Starbases.
        smelt = min(b2_cap, 0.5 * max(0.0, s0 - next_cost[0] / 7.0))
        if smelt > 0.0:
            s0 -= 2.0 * smelt
        s1 += met_loot + smelt - cost[1]
        s2 += kry_in - cost[2]
        s3 += sp_in - cost[3]
        avail_m = max(0.0, s1 - next_cost[1] / 7.0)
        avail_k = max(0.0, s2 - next_cost[2] / 7.0)
        avail_s = max(0.0, s3 - next_cost[3] / 7.0)
        sb_w = min(avail_m / rec_m, avail_k / rec_k, avail_s / rec_s)
        if sb_w > 0.0:
            s1 -= sb_w * rec_m
            s2 -= sb_w * rec_k
            s3 -= sb_w * rec_s
            total_sb += sb_w
            disc_sb += float(week_weights[week]) * sb_w
    return disc_sb, total_sb


__all__ = [
    "accrue_weekly_starbase_flows",
    "compute_discounted_net_starbases",
    "compute_dynamic_horizon_weights",
]
