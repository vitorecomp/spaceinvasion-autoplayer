"""Simulator-side just-in-time Research lab (`b8`) scheduling and wakeup helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol

from backend.core.coercion import coerce_finite_float
from backend.planner.ai._lab_jit import (
    LAB_JIT_BUFFER_HOURS,
    LAB_JIT_LEAD_HOURS,
    extract_quiet_hours_utc,
    pull_before_quiet_hours,
)
from backend.planner.ai._sim_queries import SimMutableState
from backend.planner.ai._sim_types import SimProblemData, SimulatorView, Vec4
from backend.planner.ai._types import PATH_NEVER

_JIT_EPS_HOURS: float = 1e-6


class _SimJitRuntimeLike(Protocol):
    """Minimal shared runtime state on both `SimulatorView` and `SimMutableState`."""

    clock: float
    queue_step: list[int]
    queue_end: list[float]
    next_step: list[int]
    stock: list[float]
    rate_on: Vec4
    rate_off: Vec4

    def duration(self, step: int) -> float: ...


def _gather_hours_for_need(need: Sequence[float], eff_rates: Sequence[float], *, cap: float) -> float:
    gather_h = 0.0
    for pos in range(4):
        amt = float(need[pos])
        if amt <= 1e-6:
            continue
        rate = float(eff_rates[pos])
        if rate > 1e-9:
            gather_h = max(gather_h, amt / rate)
        else:
            return cap
    return min(cap, gather_h)


def _compute_sim_lab_jit_windows(
    sim: _SimJitRuntimeLike,
    *,
    problem: Mapping[str, object],
    research_queue: int,
    lab_planet: int,
    build_chains: Sequence[Mapping[str, int]],
    chain_steps: Sequence[Sequence[int]],
    cost: Sequence[Vec4],
    buffer_hours: float = LAB_JIT_BUFFER_HOURS,
    lead_hours: float = LAB_JIT_LEAD_HOURS,
) -> tuple[float, float] | None:
    if lab_planet < 0 or research_queue < 0 or sim.queue_step[research_queue] == -1:
        return None
    res_end_h = float(sim.queue_end[research_queue])
    if res_end_h <= sim.clock + 1e-9:
        return None
    b8_chain = build_chains[lab_planet].get("b8")
    if b8_chain is None:
        return None
    pos, c_steps = sim.next_step[b8_chain], chain_steps[b8_chain]
    if pos >= len(c_steps):
        return None
    rem_steps = c_steps[pos:]
    durs = [max(0.0, float(sim.duration(s))) for s in rem_steps]
    eff_rates = [max(float(sim.rate_on[i]), float(sim.rate_off[i]), 0.0) for i in range(4)]
    eff_lead = max(0.0, float(lead_hours))

    if len(rem_steps) == 1:
        chain_span_h = durs[0]
    else:
        avail = [max(0.0, float(sim.stock[i]) - float(cost[rem_steps[0]][i])) for i in range(4)]
        chain_span_h = durs[-1]
        for idx in range(len(rem_steps) - 1):
            nxt_cost = cost[rem_steps[idx + 1]]
            need = [max(0.0, float(nxt_cost[i]) - avail[i]) for i in range(4)]
            avail = [max(0.0, avail[i] - float(nxt_cost[i])) for i in range(4)]
            chain_span_h += max(durs[idx], _gather_hours_for_need(need, eff_rates, cap=eff_lead))

    raw_start_h = max(0.0, res_end_h - chain_span_h - max(0.0, float(buffer_hours)))
    snap_ts = max(0.0, coerce_finite_float(problem.get("live_snapshot_ts"), 0.0))
    quiet_utc = extract_quiet_hours_utc(problem)
    if snap_ts > 0.0 and quiet_utc and raw_start_h > 0.0:
        adj_ts = pull_before_quiet_hours(snap_ts + raw_start_h * 3600.0, quiet_utc)
        jit_start_h = max(0.0, (adj_ts - snap_ts) / 3600.0)
    else:
        jit_start_h = raw_start_h

    if jit_start_h <= _JIT_EPS_HOURS:
        return (0.0, 0.0)

    c0 = cost[rem_steps[0]]
    need0 = [
        float(c0[i]) if (eff_rates[i] > 1e-9 or float(sim.stock[i]) < float(c0[i]) - 1e-6) else 0.0 for i in range(4)
    ]
    gather0_h = _gather_hours_for_need(need0, eff_rates, cap=eff_lead)
    travel_h = max(0.0, coerce_finite_float(problem.get("max_transport_travel_seconds"), 0.0)) / 3600.0
    return (max(0.0, jit_start_h - min(eff_lead, gather0_h + travel_h)), jit_start_h)


def _windows_from_data_sim(data: SimProblemData, sim: SimMutableState) -> tuple[float, float] | None:
    return _compute_sim_lab_jit_windows(
        sim,
        problem=data.problem,
        research_queue=data.research_queue,
        lab_planet=data.lab_planet,
        build_chains=data.chains.build_chains,
        chain_steps=data.chains.chain_steps,
        cost=data.cost,
    )


def lab_jit_windows(
    sim: SimulatorView,
    planet: int,
    *,
    buffer_hours: float = LAB_JIT_BUFFER_HOURS,
    lead_hours: float = LAB_JIT_LEAD_HOURS,
) -> tuple[float, float] | None:
    """Return `(jit_reserve_h, jit_start_h)` for `sim.lab_planet`'s `b8` chain while research runs."""
    if planet != sim.lab_planet or planet < 0:
        return None
    return _compute_sim_lab_jit_windows(
        sim,
        problem=sim.problem,
        research_queue=sim.research_queue,
        lab_planet=sim.lab_planet,
        build_chains=sim.build_chains,
        chain_steps=sim.chain_steps,
        cost=sim.cost,
        buffer_hours=buffer_hours,
        lead_hours=lead_hours,
    )


def is_lab_step_jit_deferred(sim: SimulatorView, step: int) -> bool:
    """Return True when `step` is the Hub's `b8` upgrade and `sim.clock` precedes its JIT reserve window."""
    if sim.kind[step] != "build" or sim.key[step] != "b8" or sim.step_planet[step] != sim.lab_planet:
        return False
    win = lab_jit_windows(sim, sim.lab_planet)
    return win is not None and sim.clock < win[0] - _JIT_EPS_HOURS


def lab_build_blocked_by_jit_deadline(sim: SimulatorView, planet: int, key: str, step: int) -> bool:
    """Return True when starting a non-`b8` build on `lab_planet` would overrun an imminent `b8` JIT start."""
    if planet != sim.lab_planet or key in ("b8", "b7"):
        return False
    win = lab_jit_windows(sim, planet)
    if win is None or win[1] <= _JIT_EPS_HOURS:
        return False
    b8_chain = sim.build_chains[planet].get("b8")
    if b8_chain is None or sim.next_step[b8_chain] >= len(sim.chain_steps[b8_chain]):
        return False
    if sim.blockers(sim.chain_steps[b8_chain][sim.next_step[b8_chain]]):
        return False
    return sim.clock + max(0.0, float(sim.duration(step))) > win[1] + 0.5 * LAB_JIT_BUFFER_HOURS


def lab_jit_start_delay_hours(data: SimProblemData, sim: SimMutableState, step: int) -> float:
    """Return positive hours `step` (`lab_planet` `b8`) must wait before starting (reserving only until then)."""
    if data.kind[step] != "build" or data.key[step] != "b8" or data.step_planet[step] != data.lab_planet:
        return 0.0
    win = _windows_from_data_sim(data, sim)
    return (win[1] - sim.clock) if (win is not None and win[1] > sim.clock + _JIT_EPS_HOURS) else 0.0


def next_lab_jit_wakeup_hours(data: SimProblemData, sim: SimMutableState) -> float:
    """Return hours until the next Hub `b8` JIT boundary (`jit_reserve_h` or `jit_start_h`), or `PATH_NEVER`."""
    win = _windows_from_data_sim(data, sim)
    if win is None:
        return PATH_NEVER
    jit_reserve_h, jit_start_h = win
    if sim.clock < jit_reserve_h - _JIT_EPS_HOURS:
        return max(1e-9, jit_reserve_h - sim.clock)
    if sim.clock < jit_start_h - _JIT_EPS_HOURS:
        return max(1e-9, jit_start_h - sim.clock)
    return PATH_NEVER


def has_unstarted_lab_step(data: SimProblemData, sim: SimMutableState) -> bool:
    """Return True iff `data.lab_planet` has at least one unstarted `b8` step remaining."""
    if data.lab_planet < 0:
        return False
    b8_chain = data.chains.build_chains[data.lab_planet].get("b8")
    return b8_chain is not None and sim.next_step[b8_chain] < len(data.chains.chain_steps[b8_chain])


__all__ = [
    "has_unstarted_lab_step",
    "is_lab_step_jit_deferred",
    "lab_build_blocked_by_jit_deadline",
    "lab_jit_start_delay_hours",
    "lab_jit_windows",
    "next_lab_jit_wakeup_hours",
]
