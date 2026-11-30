"""Causal simulator evaluation for `b17` and `b7` builder-speed + shipyard-ledger payback."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import weakref

from backend.planner._accelerator_payback import evaluate_accelerator_builder_payback
from backend.planner.ai._end_date import effective_payback_window_hours
from backend.planner.ai._event_horizon import sim_effective_horizon_hours
from backend.planner.ai._payback import (
    empire_pig_iron_surplus_hr,
    starbase_adjusted_planet_gain,
    step_passes_payback,
)
from backend.planner.ai._points_valuation import POINTS_VALUATION_MODE, points_planet_gain
from backend.planner.ai._sim_types import Blocker, PriorityKey, Proposal, SimulatorView, Vec4
from backend.planner.ai._slot_sat_helpers import b10_slot_gain_vec
from backend.planner.ai._strategy_eval import collect_enablers, offer_step, value_of
from backend.planner.ai._types import PATH_FLOW_BUILDING_KEYS, PATH_MINE_KEYS
from backend.planner.ai.problem import planet_hourly_output
from backend.planner.config_optimizer import building_time_divisor

_ZERO4: Vec4 = (0.0, 0.0, 0.0, 0.0)
_ACCEL_VIAB_CACHE: weakref.WeakKeyDictionary[object, dict[object, list[tuple[float, Vec4, float]]]] = (
    weakref.WeakKeyDictionary()
)


def _dot(weights: Vec4, vec: SequenceLike4) -> float:
    return weights[0] * vec[0] + weights[1] * vec[1] + weights[2] * vec[2] + weights[3] * vec[3]


SequenceLike4 = tuple[float, float, float, float]


def _swap_level_flow(
    totals: list[float],
    ck: str,
    old_lvl: int,
    new_lvl: int,
    flow_fn: Callable[[str, int], tuple[float, ...]],
) -> None:
    if ck not in PATH_FLOW_BUILDING_KEYS or old_lvl == new_lvl:
        return
    if old_lvl > 0:
        old_f = flow_fn(ck, old_lvl)
        for pos, fv in enumerate(old_f):
            totals[pos] -= fv
    if new_lvl > 0:
        new_f = flow_fn(ck, new_lvl)
        for pos, fv in enumerate(new_f):
            totals[pos] += fv


def _eval_coupled_candidate(
    sim: SimulatorView,
    planet: int,
    ck: str,
    step: int,
    *,
    cur_lvl: int,
    cur_b5: int,
    before_t: list[float],
    b5_pos: int,
    b5_steps: Sequence[int],
    flow_fn: Callable[[str, int], tuple[float, ...]],
    dur_fn: Callable[[int], float],
    pig_surplus: float | None,
) -> tuple[float, int, int, int, float, Vec4, float, list[float]] | None:
    """Evaluate next `ck` step with required `b5` energy enabler steps bundled."""
    lvl_s = sim.level_to[step]
    after_t = list(before_t)
    _swap_level_flow(after_t, ck, cur_lvl, lvl_s, flow_fn)
    next_b5_pos = b5_pos
    next_b5_lvl = cur_b5
    dur_h = dur_fn(step)
    cost_acc = list(sim.cost[step])
    while after_t[7] > after_t[6] and next_b5_pos < len(b5_steps):
        s5 = b5_steps[next_b5_pos]
        s5_lvl = sim.level_to[s5]
        _swap_level_flow(after_t, "b5", next_b5_lvl, s5_lvl, flow_fn)
        next_b5_lvl = s5_lvl
        dur_h += dur_fn(s5)
        for idx in range(4):
            cost_acc[idx] += sim.cost[s5][idx]
        next_b5_pos += 1
    raw_gain = _step_raw_gain(sim, planet, ck, lvl_s, before_t, after_t, build_delay_hours=dur_h)
    if ck != "b10" and sim.valuation_mode == POINTS_VALUATION_MODE:
        adj_gain = points_planet_gain(
            sim, planet, {ck: lvl_s}, before_totals=before_t, after_totals=after_t, build_delay_hours=dur_h
        )
    elif ck != "b10" and sim.valuation_mode == "starbase":
        adj_gain = starbase_adjusted_planet_gain(
            sim,
            planet,
            {ck: lvl_s},
            raw_gain=raw_gain,
            before_totals=before_t,
            after_totals=after_t,
            pig_surplus=pig_surplus,
        )
    else:
        adj_gain = raw_gain
    cost_tup: Vec4 = (cost_acc[0], cost_acc[1], cost_acc[2], cost_acc[3])
    passes, _pb = step_passes_payback(sim, step, duration_hours=dur_h, cost=cost_tup, gain=adj_gain)
    added_w = _dot(sim.price_weights, adj_gain)
    if not passes or added_w <= 0.0:
        return None
    cost_w = _dot(sim.price_weights, cost_tup)
    return cost_w / added_w, lvl_s, next_b5_lvl, next_b5_pos, dur_h, adj_gain, cost_w, after_t


def _run_coupled_cursor(
    sim: SimulatorView,
    planet: int,
    *,
    scale: float,
    pig_surplus: float | None,
) -> list[tuple[float, Vec4, float]]:
    r1, r2 = sim.research.get("r1", 0), sim.research.get("r2", 0)
    temp, solar = sim.temperature[planet], sim.solar[planet]
    b5_chain = sim.build_chains[planet].get("b5")
    b5_pos = sim.next_step[b5_chain] if b5_chain is not None else 0
    b5_steps: Sequence[int] = sim.chain_steps[b5_chain] if b5_chain is not None else ()
    cursors: dict[str, int] = {}
    for c_key in (*PATH_MINE_KEYS, "b10"):
        chain = sim.build_chains[planet].get(c_key)
        if chain is not None and sim.next_step[chain] < len(sim.chain_steps[chain]):
            cursors[c_key] = sim.next_step[chain]

    flow_cache: dict[tuple[str, int], tuple[float, ...]] = {}
    dur_cache: dict[int, float] = {}

    def _flow(ck: str, lvl: int) -> tuple[float, ...]:
        res = flow_cache.get((ck, lvl))
        if res is None:
            res = flow_cache[(ck, lvl)] = sim.level_flows(ck, lvl, temp, r1, r2)
        return res

    def _dur(step: int) -> float:
        d = dur_cache.get(step)
        if d is None:
            d = dur_cache[step] = float(sim.duration(step)) * scale
        return d

    lvls = dict(sim.levels[planet])
    cur_t = list(sim.planet_totals(planet, lvls, solar, r1, r2))
    viable: list[tuple[float, Vec4, float]] = []
    while cursors:
        best: tuple[float, str, int, int, int, float, Vec4, float, list[float]] | None = None
        for c_key, pos in list(cursors.items()):
            chain = sim.build_chains[planet][c_key]
            step = sim.chain_steps[chain][pos]
            cand = _eval_coupled_candidate(
                sim,
                planet,
                c_key,
                step,
                cur_lvl=lvls.get(c_key, 0),
                cur_b5=lvls.get("b5", 0),
                before_t=cur_t,
                b5_pos=b5_pos,
                b5_steps=b5_steps,
                flow_fn=_flow,
                dur_fn=_dur,
                pig_surplus=pig_surplus,
            )
            if cand is None:
                cursors.pop(c_key)
                continue
            roi, next_lvl, next_b5_lvl, next_b5_pos, dur_h, adj_gain, cost_w, after_t = cand
            if best is None or roi < best[0]:
                best = (roi, c_key, next_lvl, next_b5_lvl, next_b5_pos, dur_h, adj_gain, cost_w, after_t)
        if best is None:
            break
        _, best_key, next_lvl, next_b5_lvl, b5_pos, dur_h, adj_gain, cost_w, cur_t = best
        lvls[best_key] = next_lvl
        if b5_steps and next_b5_lvl > lvls.get("b5", 0):
            lvls["b5"] = next_b5_lvl
        viable.append((dur_h, adj_gain, cost_w))
        cursors[best_key] += 1
        chain = sim.build_chains[planet][best_key]
        if cursors[best_key] >= len(sim.chain_steps[chain]):
            cursors.pop(best_key)
    return viable


def _collect_viable_planet_steps(
    sim: SimulatorView,
    planet: int,
    *,
    key: str,
    level_to: int,
) -> list[tuple[float, Vec4, float]]:
    """Collect remaining energy-coupled viable economy steps `(dur_h, gain_vec, cost_w)` on `planet`."""
    cur_b7 = sim.levels[planet].get("b7", 0)
    cur_b17 = sim.levels[planet].get("b17", 0)
    pre_b7 = max(cur_b7, level_to - 1) if key == "b7" else cur_b7
    pre_b17 = max(cur_b17, level_to - 1) if key == "b17" else cur_b17
    scale = float(building_time_divisor(cur_b7, cur_b17, sim.speedup)) / float(
        building_time_divisor(pre_b7, pre_b17, sim.speedup)
    )
    pig_surplus = empire_pig_iron_surplus_hr(sim) if sim.valuation_mode == "starbase" else None
    pl_lvls = sim.levels[planet]
    b_chains = sim.build_chains[planet]
    chain_sig = tuple(
        (c_key, pl_lvls.get(c_key, 0), sim.next_step[b_chains[c_key]])
        for c_key in (*PATH_MINE_KEYS, "b5", "b10")
        if c_key in b_chains
    )
    cache_key = (
        planet,
        scale,
        cur_b7,
        cur_b17,
        sim.research.get("r1", 0),
        sim.research.get("r2", 0),
        sim.solar[planet],
        pig_surplus,
        sim.payback_window_hours,
        sim.price_weights,
        chain_sig,
    )
    sim_cache: dict[object, list[tuple[float, Vec4, float]]] | None
    try:
        sim_cache = _ACCEL_VIAB_CACHE.get(sim)
        if sim_cache is None:
            sim_cache = {}
            _ACCEL_VIAB_CACHE[sim] = sim_cache
    except TypeError:
        sim_cache = None
    if sim_cache is not None and cache_key in sim_cache:
        return sim_cache[cache_key]
    viable = _run_coupled_cursor(sim, planet, scale=scale, pig_surplus=pig_surplus)
    if sim_cache is not None:
        sim_cache[cache_key] = viable
    return viable


def _step_raw_gain(
    sim: SimulatorView,
    planet: int,
    c_key: str,
    lvl_to: int,
    before_t: list[float],
    after_t: list[float],
    *,
    build_delay_hours: float = 0.0,
) -> Vec4:
    keep = sim.keep
    if c_key == "b10":
        if sim.fleet_command_center_level is not None:
            return _ZERO4
        atk = b10_slot_gain_vec(
            sim.problem,
            planet,
            lvl_to - 1,
            lvl_to,
            slot_attack=sim.slot_attack,
            fixed_cc=sim.fleet_command_center_level,
            horizon_hours=sim_effective_horizon_hours(sim),
            clock_hours=sim.clock,
            build_delay_hours=build_delay_hours,
        )
        return (keep[0] * atk[0], keep[1] * atk[1], keep[2] * atk[2], keep[3] * atk[3])
    out0 = planet_hourly_output(before_t)
    out1 = planet_hourly_output(after_t)
    return (
        keep[0] * (out1[1] - out0[1]),
        keep[1] * (out1[2] - out0[2]),
        keep[2] * (out1[3] - out0[3]),
        keep[3] * (out1[4] - out0[4]),
    )


def compute_step_accelerator_gain(
    sim: SimulatorView,
    planet: int,
    key: str,
    step: int,
    *,
    acc_hours: float,
    acc_price: float,
) -> Vec4:
    """Compute equivalent hourly Starbase gain for `b17` or `b7` at `sim.clock`."""
    level_to = max(1, sim.level_to[step])
    faster = 2.0 if key == "b17" else (float(level_to) + 1.0) / float(level_to)
    shipyard_hr_vec = sim.step_shipyard_gain[step] if key == "b17" else _ZERO4
    viable_steps = _collect_viable_planet_steps(sim, planet, key=key, level_to=level_to)
    if not viable_steps and not any(x > 0.0 for x in shipyard_hr_vec):
        return _ZERO4
    rate_vec = sim.rate_on if sim.smelting else sim.rate_off
    n_founded = max(1, sum(1 for flag in sim.founded if flag))
    share_rate_w = _dot(sim.price_weights, rate_vec) / float(n_founded)
    stock_share_w = sum(sim.price_weights[i] * max(0.0, float(sim.stock[i])) for i in range(4)) / float(n_founded)
    return evaluate_accelerator_builder_payback(
        viable_steps,
        faster=faster,
        acc_hours=acc_hours,
        acc_price=acc_price,
        price_weights=sim.price_weights,
        window_hours=effective_payback_window_hours(
            sim.payback_window_hours, horizon_hours=sim.horizon_hours, clock=sim.clock, has_end_date=sim.has_end_date
        ),
        share_rate_w=share_rate_w,
        stock_share_w=stock_share_w,
        shipyard_hr_vec=shipyard_hr_vec,
    )


def offer_accelerator_step(
    sim: SimulatorView,
    planet: int,
    key: str,
    step: int,
    *,
    level: int,
    urgent: float,
    needs_speed: bool,
    speed_weight: float,
    entries: list[Proposal],
    requests: dict[int, PriorityKey],
    values: Vec4,
    income_value: float,
) -> None:
    """Evaluate `b17`/`b7` with measured payback (or legacy `speed_weight` when disabled/Merchant)."""
    if not (sim.accelerator_payback_enabled and sim.payback_window_hours > 0.0):
        saves = speed_weight * (0.5 if key == "b17" else 1.0 / (level + 1.0))
        speed_urgent = max(urgent, saves if needs_speed else 0.0)
        if speed_urgent > 0.0:
            offer_step(sim, step, _ZERO4, speed_urgent, entries, requests, values=values, income_value=income_value)
        return
    blockers = sim.blockers(step)
    enablers: dict[int, list[Blocker]] = {}
    if blockers:
        collect_enablers(sim, blockers, enablers, values)
    if sim.is_payback_extra[step] and any(b[0] == "field" for b in blockers):
        return
    if blockers and not enablers:
        return
    queue = sim.queue[step]
    acc_hours = float(sim.duration(step)) + sum(float(sim.duration(en)) for en in enablers if sim.queue[en] == queue)
    total_cost = [sim.cost[step][pos] + sum(sim.cost[en][pos] for en in enablers) for pos in range(4)]
    acc_price = value_of(sim.price_weights, total_cost)
    acc_gain = compute_step_accelerator_gain(sim, planet, key, step, acc_hours=acc_hours, acc_price=acc_price)
    if sim.is_teleporter_exempt[step]:
        eff_gain = (
            acc_gain if any(x > 0.0 for x in acc_gain) else (sim.step_shipyard_gain[step] if key == "b17" else _ZERO4)
        )
        offer_step(sim, step, eff_gain, urgent, entries, requests, values=values, income_value=income_value)
        return
    offer_step(sim, step, acc_gain, 0.0, entries, requests, values=values, income_value=income_value)


__all__ = ["compute_step_accelerator_gain", "offer_accelerator_step"]
