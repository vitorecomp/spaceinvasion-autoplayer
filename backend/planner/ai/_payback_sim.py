"""Simulation-side helpers for AI-Planner Starbase valuation, payback gating, and step metadata."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import math

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.planner.ai._end_date import effective_payback_window_hours
from backend.planner.ai._payback import (
    PAYBACK_EXPAND_BLDG_KEYS,
    PAYBACK_GATED_KEYS,
    coerce_price_vector,
    compute_problem_starbase_prices,
    empire_pig_iron_surplus_hr,
    normalize_planner_valuation,
    starbase_adjusted_planet_gain,
    step_passes_payback,
    step_payback_days_for_report,
)
from backend.planner.ai._sim_types import (
    AcceleratorOptionLike,
    Blocker,
    SimulatorView,
    Vec4,
    int_mapping,
    vec4_from_object,
)
from backend.planner.ai._slot_sat_helpers import build_payback_is_econ_flags
from backend.planner.ai._types import PATH_MINE_KEYS
from backend.planner.ai.problem import planet_hourly_output


def build_sim_payback_setup(
    problem: Mapping[str, object],
    steps: Sequence[Mapping[str, object]],
    kind: Sequence[str],
    step_planet: Sequence[int],
    planet_count: int,
    merchant_rates: Vec4,
    *,
    valuation_mode: str,
    payback_window_hours: float,
    starbase_prices: Vec4 | None,
) -> tuple[str, Vec4, float, list[bool], list[bool], list[bool], list[Vec4], list[int], int]:
    """Compute pre-indexed Starbase valuation and payback tables for ``SimProblemData``."""
    step_keys = [str(s.get("key") or "") for s in steps]
    val_mode = normalize_planner_valuation(valuation_mode, default="merchant")
    pb_hours = max(0.0, coerce_finite_float(payback_window_hours, 0.0)) if val_mode == "starbase" else 0.0
    if val_mode == "starbase":
        price_w = (
            coerce_price_vector(starbase_prices)
            or compute_problem_starbase_prices(problem, payback_window_hours=pb_hours)[0]
        )
    else:
        price_w = merchant_rates
    pb_econ_bldg = [
        k_i == "build" and s_k in PAYBACK_EXPAND_BLDG_KEYS for k_i, s_k in zip(kind, step_keys, strict=True)
    ]
    cap_gain = [vec4_from_object(s.get("starbase_capacity_gain")) for s in steps]
    is_econ = build_payback_is_econ_flags(
        problem, steps, step_planet, step_keys, cap_gain, PAYBACK_GATED_KEYS, planet_count
    )
    is_extra = [bool(s.get("is_payback_extra", False)) for s in steps]
    non_econ_res = [0] * planet_count
    if pb_hours > 0.0:
        for k_i, p_i, is_eb, is_ec in zip(kind, step_planet, pb_econ_bldg, is_econ, strict=True):
            if k_i == "build" and 0 <= p_i < planet_count and not is_eb and not is_ec:
                non_econ_res[p_i] += 1
    req_target_count = sum(1 for k_i, ex in zip(kind, is_extra, strict=True) if k_i != "demolish" and not ex)
    return val_mode, price_w, pb_hours, pb_econ_bldg, is_econ, is_extra, cap_gain, non_econ_res, req_target_count


def _empire_smelt_and_raw_deltas(
    planet_count: int,
    founded: Sequence[bool],
    before_totals: Sequence[Sequence[float]],
    after_totals: Sequence[Sequence[float]],
    pig_stock: float,
    keep: Vec4,
    *,
    starbase_mode: bool,
) -> Vec4:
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
        sm0 = min(c0, 0.5 * m0)
        sm1 = min(c1, 0.5 * m1)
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
        d_metal = d_metal_local
        d_pig = after_left - before_left
    return (keep[0] * d_pig, keep[1] * d_metal, keep[2] * d_kry, keep[3] * d_spice)


def starbase_research_gain(
    sim: SimulatorView,
    outputs: Sequence[tuple[float, ...]],
    after_totals: Sequence[Sequence[float]],
) -> Vec4:
    """Compute empire net gain for ``r1``/``r2`` without crediting fake local Metal smelting."""
    _ = outputs
    return _empire_smelt_and_raw_deltas(
        sim.planet_count, sim.founded, sim.totals, after_totals, sim.stock[0], sim.keep, starbase_mode=True
    )


def eval_research_gain(sim: SimulatorView, key: str, cache: dict[str, tuple[int, Vec4]]) -> Vec4:
    """Compute and cache empire-wide hourly net production gain for the next level of ``r1`` or ``r2``."""
    token = sim.supply_version
    cached = cache.get(key)
    if cached is not None and cached[0] == token:
        return cached[1]
    mining = sim.research["r1"] + (1 if key == "r1" else 0)
    energy = sim.research["r2"] + (1 if key == "r2" else 0)
    after_totals = [
        sim.planet_totals(planet, sim.levels[planet], sim.solar[planet], mining, energy)
        for planet in range(sim.planet_count)
    ]
    gain = _empire_smelt_and_raw_deltas(
        sim.planet_count,
        sim.founded,
        sim.totals,
        after_totals,
        sim.stock[0],
        sim.keep,
        starbase_mode=(sim.valuation_mode == "starbase"),
    )
    cache[key] = (token, gain)
    return gain


def starbase_colony_output(
    sim: SimulatorView, totals: Sequence[float], raw_out: Sequence[float]
) -> tuple[float, float, float, float]:
    """Adjust colony output under Starbase mode for empire-level Pig availability."""
    if sim.valuation_mode != "starbase":
        return float(raw_out[1]), float(raw_out[2]), float(raw_out[3]), float(raw_out[4])
    surplus = empire_pig_iron_surplus_hr(sim)
    pwr = min(1.0, totals[6] / totals[7]) if totals[7] > 0.0 else 1.0
    b2_cap = totals[1] * pwr
    metal_hr = min(b2_cap, max(0.0, 0.5 * (totals[0] * pwr + max(0.0, surplus))))
    return float(raw_out[1]), float(metal_hr), float(raw_out[3]), float(raw_out[4])


def colony_passes_payback(sim: SimulatorView, colony_hours: float, best_rate: float) -> bool:
    """Return True if a candidate colony meets the configured order-time payback window."""
    if sim.payback_window_hours <= 0.0:
        return True
    eff_w = effective_payback_window_hours(
        sim.payback_window_hours, horizon_hours=sim.horizon_hours, clock=sim.clock, has_end_date=sim.has_end_date
    )
    if eff_w <= 0.0 or best_rate <= 0.0:
        return False
    return max(0.0, float(colony_hours)) + 1.0 / best_rate <= eff_w


def remaining_stopped_by_payback(sim: SimulatorView) -> bool:
    """Return True when only payback-rejected economy or optional expanded steps remain unstarted."""
    if sim.unstarted_targets == 0 and not sim.heap:
        return True
    if sim.payback_window_hours <= 0.0 or sim.heap or sim.reserved >= 0:
        return False
    rejected_colonies = {
        p_idx
        for p_idx, c_step in enumerate(sim.colonize_step)
        if 0 <= p_idx < len(sim.founded) and not sim.founded[p_idx] and c_step >= 0
    }
    return all(
        sim.started[s]
        or sim.kind[s] == "demolish"
        or (sim.is_economy_step[s] and not sim.is_teleporter_prereq[s])
        or sim.is_payback_extra[s]
        or (sim.has_end_date and not sim.is_teleporter_exempt[s])
        or sim.kind[s] == "colonize"
        or (0 <= sim.step_planet[s] and sim.step_planet[s] in rejected_colonies)
        for s in range(len(sim.steps))
    )


def evaluate_offer_with_payback(
    sim: SimulatorView,
    step: int,
    gain: Sequence[float],
    cost: Sequence[float],
    enablers: dict[int, list[Blocker]],
    *,
    added: float,
    price: float,
    urgent: float,
    own_hours: float,
    other_hours: float,
    income_value: float,
    accelerators: Sequence[AcceleratorOptionLike],
    rank_fn: Callable[[SimulatorView, float, float, float, float, float], float],
) -> tuple[bool, float, float, dict[int, list[Blocker]]]:
    """Rank an offer (with optional accelerator bundles) and enforce the Starbase payback cutoff."""
    rank = rank_fn(sim, added, price, urgent, own_hours + other_hours, income_value)
    cur_dur = own_hours + other_hours
    if own_hours > 0.0 and added > 0.0 and not (sim.accelerator_payback_enabled and sim.payback_window_hours > 0.0):
        for acc in accelerators:
            if acc.step in enablers:
                continue
            acc_dur = own_hours / acc.faster + other_hours + acc.needs_hours
            faster_rank = rank_fn(sim, added, price + acc.needs_price, urgent, acc_dur, income_value)
            if faster_rank > rank:
                if sim.payback_window_hours > 0.0 and sim.is_economy_step[step]:
                    acc_cost = list(cost)
                    for n_s in acc.needs:
                        nc = sim.cost[n_s]
                        for pos in range(4):
                            acc_cost[pos] += nc[pos]
                    if not step_passes_payback(sim, step, duration_hours=acc_dur, cost=acc_cost, gain=gain)[0]:
                        continue
                    cost = acc_cost
                rank = faster_rank
                price += acc.needs_price
                other_hours += acc.needs_hours
                own_hours /= acc.faster
                cur_dur = own_hours + other_hours
                enablers = {**enablers, **acc.needs}
    passes, pb_h = step_passes_payback(sim, step, duration_hours=cur_dur, cost=cost, gain=gain)
    if not passes:
        sim.payback_rejected[step] = pb_h
        return False, rank, price, enablers
    sim.payback_rejected.pop(step, None)
    if rank > 0.0 and pb_h is not None and math.isfinite(pb_h):
        pb_d = round(pb_h / 24.0, 2)
        sim.step_offer_payback_days[step] = pb_d
        for en_s in enablers:
            prev_e = sim.step_enabler_payback_days.get(en_s)
            if prev_e is None or pb_d < prev_e:
                sim.step_enabler_payback_days[en_s] = pb_d
    return rank > 0.0, rank, price, enablers


def _planet_delta_raw_gain(bef: Sequence[float], aft: Sequence[float], keep: Vec4) -> Vec4:
    pw0 = min(1.0, bef[6] / bef[7]) if bef[7] > 0.0 else 1.0
    pw1 = min(1.0, aft[6] / aft[7]) if aft[7] > 0.0 else 1.0
    sm0, sm1 = min(bef[1] * pw0, 0.5 * bef[0] * pw0), min(aft[1] * pw1, 0.5 * aft[0] * pw1)
    return (
        keep[0] * ((aft[0] * pw1 - 2.0 * sm1) - (bef[0] * pw0 - 2.0 * sm0)),
        keep[1] * (sm1 - sm0),
        keep[2] * (aft[2] * pw1 - bef[2] * pw0),
        keep[3] * ((aft[3] * pw1 - aft[5]) - (bef[3] * pw0 - bef[5])),
    )


def build_steps_payback_days(
    simulator: SimulatorView,
    order: Sequence[int],
    starts: Sequence[float | None],
    ends: Sequence[float | None],
) -> dict[int, float | None]:
    """Compute order-time ``payback_days`` per planned step by replaying state transitions across ``order``."""
    planets, keep, price_w, val_mode, steps = (
        simulator.planets,
        simulator.keep,
        simulator.price_weights,
        simulator.valuation_mode,
        simulator.steps,
    )
    levels = [int_mapping(p.get("levels")) for p in planets]
    solar = [coerce_int(p.get("solar_cells"), 0) + coerce_int(p.get("queued_solar_cells"), 0) for p in planets]
    founded = [bool(p.get("founded")) for p in planets]
    res = int_mapping(simulator.problem.get("research_levels"))
    pig_stock = sum(
        max(0.0, coerce_finite_float(raw_r[0], 0.0))
        for i, p in enumerate(planets)
        if founded[i] and isinstance((raw_r := p.get("resources")), Sequence) and len(raw_r) >= 1
    )
    totals = [
        simulator.planet_totals(i, levels[i], solar[i], res.get("r1", 0), res.get("r2", 0)) for i in range(len(planets))
    ]
    out: dict[int, float | None] = {}
    for s_id in order:
        st = steps[s_id]
        kind, key, lvl_to = str(st.get("kind") or ""), str(st.get("key") or ""), coerce_int(st.get("level_to"), 0)
        p_idx = coerce_int(st.get("planet"), -1)
        dur_hr = max(0.0, float(ends[s_id] or 0.0) - float(starts[s_id] or 0.0))
        gain: Vec4 = (0.0, 0.0, 0.0, 0.0)
        if kind == "colonize" and 0 <= p_idx < len(planets):
            founded[p_idx] = True
        elif kind == "build" and 0 <= p_idx < len(planets) and key in (*PATH_MINE_KEYS, "b5", "b6"):
            aft = simulator.planet_totals(
                p_idx, {**levels[p_idx], key: lvl_to}, solar[p_idx], res.get("r1", 0), res.get("r2", 0)
            )
            bef = totals[p_idx]
            raw_g = _planet_delta_raw_gain(bef, aft, keep)
            gain = (
                starbase_adjusted_planet_gain(
                    simulator, p_idx, {key: lvl_to}, raw_gain=raw_g, before_totals=bef, after_totals=aft
                )
                if val_mode == "starbase"
                else raw_g
            )
            levels[p_idx][key], totals[p_idx] = lvl_to, aft
        elif kind == "research" and key in ("r1", "r2"):
            r1, r2 = res.get("r1", 0) + (1 if key == "r1" else 0), res.get("r2", 0) + (1 if key == "r2" else 0)
            after_t = [simulator.planet_totals(i, levels[i], solar[i], r1, r2) for i in range(len(planets))]
            gain = _empire_smelt_and_raw_deltas(
                len(planets), founded, totals, after_t, pig_stock, keep, starbase_mode=(val_mode == "starbase")
            )
            res[key], totals = lvl_to, after_t
        elif kind == "build" and 0 <= p_idx < len(planets):
            levels[p_idx][key] = lvl_to
            cap_g = simulator.step_capacity_gain[s_id]
            if any(x > 0.0 for x in cap_g):
                gain = cap_g
        elif kind == "ships" and key == "s9" and 0 <= p_idx < len(planets):
            bef = totals[p_idx]
            solar[p_idx] += lvl_to
            aft = simulator.planet_totals(p_idx, levels[p_idx], solar[p_idx], res.get("r1", 0), res.get("r2", 0))
            raw_g = _planet_delta_raw_gain(bef, aft, keep)
            gain = (
                starbase_adjusted_planet_gain(simulator, p_idx, {}, raw_gain=raw_g, before_totals=bef, after_totals=aft)
                if val_mode == "starbase"
                else raw_g
            )
            totals[p_idx] = aft
        replay_pb = step_payback_days_for_report(
            price_weights=price_w, cost=simulator.cost[s_id], gain=gain, duration_hours=dur_hr
        )
        if simulator.is_economy_step[s_id]:
            offer_pb = simulator.step_offer_payback_days.get(s_id)
            out[s_id] = (
                offer_pb
                if offer_pb is not None
                else (replay_pb if replay_pb is not None else simulator.step_enabler_payback_days.get(s_id))
            )
        else:
            out[s_id] = replay_pb
    return out


def flow_building_gain_and_energy(
    sim: SimulatorView,
    planet: int,
    key: str,
    level: int,
    energy_steps_fn: Callable[[SimulatorView, int, Sequence[float]], list[int]],
) -> tuple[Vec4, list[int] | None]:
    """Compute Starbase-adjusted production gain and optional energy enablers for a flow building."""
    totals = sim.changed_totals(planet, {key: level})
    after = planet_hourly_output(totals)
    before = sim.output[planet]
    raw_gain: Vec4 = (
        sim.keep[0] * (after[1] - before[1]),
        sim.keep[1] * (after[2] - before[2]),
        sim.keep[2] * (after[3] - before[3]),
        sim.keep[3] * (after[4] - before[4]),
    )
    gain = (
        starbase_adjusted_planet_gain(
            sim, planet, {key: level}, raw_gain=raw_gain, before_totals=sim.totals[planet], after_totals=totals
        )
        if sim.valuation_mode == "starbase"
        else raw_gain
    )
    return gain, (energy_steps_fn(sim, planet, totals) if key in PATH_MINE_KEYS else None)


__all__ = [
    "build_sim_payback_setup",
    "build_steps_payback_days",
    "colony_passes_payback",
    "eval_research_gain",
    "evaluate_offer_with_payback",
    "flow_building_gain_and_energy",
    "remaining_stopped_by_payback",
    "starbase_colony_output",
    "starbase_research_gain",
]
