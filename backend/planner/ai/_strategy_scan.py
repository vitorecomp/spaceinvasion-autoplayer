"""Building-chain proposal scanner helper extracted from `PathStrategy` to keep modules <= 400 LOC."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core.coercion import coerce_int
from backend.planner.ai._accel_eval import offer_accelerator_step
from backend.planner.ai._event_horizon import sim_effective_horizon_hours
from backend.planner.ai._payback_sim import flow_building_gain_and_energy
from backend.planner.ai._points_valuation import POINTS_VALUATION_MODE
from backend.planner.ai._sim_lab_jit import lab_build_blocked_by_jit_deadline, lab_jit_windows
from backend.planner.ai._sim_types import PriorityKey, Proposal, SimulatorView, Vec4
from backend.planner.ai._slot_sat_helpers import b10_slot_gain_vec
from backend.planner.ai._solar_eval import is_backfill_b5_blocked_by_solar
from backend.planner.ai._strategy_eval import AcceleratorOption, energy_steps, offer_step
from backend.planner.ai._types import PATH_ACCELERATOR_KEYS, PATH_FLOW_BUILDING_KEYS


def _planet_reserved_b10(sim: SimulatorView, planet: int) -> int:
    raw_planets = sim.problem.get("planets")
    if not isinstance(raw_planets, Sequence) or not (0 <= planet < len(raw_planets)):
        return 0
    pp = raw_planets[planet]
    if not isinstance(pp, Mapping):
        return 0
    rf = pp.get("reserved_floors")
    df = pp.get("demolish_floors")
    return max(
        coerce_int(rf.get("b10"), 0) if isinstance(rf, Mapping) else 0,
        coerce_int(df.get("b10"), 0) if isinstance(df, Mapping) else 0,
    )


def _offer_b10_slot_step(
    sim: SimulatorView,
    planet: int,
    step: int,
    level: int,
    *,
    urgent: float,
    values: Vec4,
    income_value: float,
    accelerators: Sequence[AcceleratorOption],
    entries: list[Proposal],
    requests: dict[int, PriorityKey],
) -> None:
    raw_gain = b10_slot_gain_vec(
        sim.problem,
        planet,
        sim.levels[planet].get("b10", 0),
        level,
        slot_attack=sim.slot_attack,
        fixed_cc=sim.fleet_command_center_level,
        horizon_hours=sim_effective_horizon_hours(sim),
        clock_hours=sim.clock,
        build_delay_hours=sim.duration(step),
    )
    eff_urgent = (
        max(urgent, 1.0) if (level <= _planet_reserved_b10(sim, planet) and not sim.is_economy_step[step]) else urgent
    )
    if any(x > 0.0 for x in raw_gain):
        slot_gain: Vec4 = tuple(sim.keep[i] * raw_gain[i] for i in range(4))  # type: ignore[assignment]
        offer_step(
            sim,
            step,
            slot_gain,
            eff_urgent,
            entries,
            requests,
            values=values,
            income_value=income_value,
            bundle_planet=planet,
            accelerators=accelerators,
        )
    elif eff_urgent > 0.0:
        offer_step(
            sim, step, (0.0, 0.0, 0.0, 0.0), eff_urgent, entries, requests, values=values, income_value=income_value
        )


def _offer_capacity_goal(
    sim: SimulatorView,
    chain: int,
    position: int,
    *,
    urgent: float,
    entries: list[Proposal],
    requests: dict[int, PriorityKey],
    values: Vec4,
    income_value: float,
) -> bool:
    c_steps = sim.chain_steps[chain]
    for cap_idx in range(position, len(c_steps)):
        goal_step = c_steps[cap_idx]
        cap_g = sim.step_capacity_gain[goal_step]
        if any(x > 0.0 for x in cap_g):
            chain_tail = c_steps[position:cap_idx]
            offer_step(
                sim,
                goal_step,
                cap_g,
                urgent,
                entries,
                requests,
                values=values,
                income_value=income_value,
                extra_enablers=chain_tail or None,
            )
            return True
    return False


def _offer_b8_lab_step(
    sim: SimulatorView,
    planet: int,
    step: int,
    level: int,
    *,
    urgent: float,
    research_needs_speed: bool,
    speed_weight: float,
    values: Vec4,
    income_value: float,
    entries: list[Proposal],
    requests: dict[int, PriorityKey],
) -> None:
    nothing: Vec4 = (0.0, 0.0, 0.0, 0.0)
    jit_win = lab_jit_windows(sim, planet)
    if jit_win is not None:
        jit_reserve_h, jit_start_h = jit_win
        if sim.clock < jit_reserve_h - 1e-6:
            return
        if jit_start_h > 1e-6:
            b8_urg = max(urgent, speed_weight / (level + 1.0), 1.0)
            offer_step(sim, step, nothing, b8_urg, entries, requests, values=values, income_value=income_value)
            return
    if research_needs_speed:
        offer_step(
            sim,
            step,
            nothing,
            max(urgent, speed_weight / (level + 1.0)),
            entries,
            requests,
            values=values,
            income_value=income_value,
        )
    elif urgent > 0.0 or (sim.valuation_mode == POINTS_VALUATION_MODE and not sim.is_payback_extra[step]):
        offer_step(sim, step, nothing, urgent, entries, requests, values=values, income_value=income_value)


def scan_building_chain(
    sim: SimulatorView,
    planet: int,
    key: str,
    chain: int,
    *,
    urgent: float,
    needs_speed: bool,
    research_needs_speed: bool,
    speed_weight: float,
    values: Vec4,
    income_value: float,
    accelerators: Sequence[AcceleratorOption],
    entries: list[Proposal],
    requests: dict[int, PriorityKey],
) -> None:
    """Evaluate next unstarted step (or starbase-capacity goal bundle) of building `chain` on `planet`."""
    position = sim.next_step[chain]
    if position >= len(sim.chain_steps[chain]):
        return
    step = sim.chain_steps[chain][position]
    level = sim.level_to[step]
    if lab_build_blocked_by_jit_deadline(sim, planet, key, step):
        return
    nothing: Vec4 = (0.0, 0.0, 0.0, 0.0)
    if _offer_capacity_goal(
        sim,
        chain,
        position,
        urgent=urgent,
        entries=entries,
        requests=requests,
        values=values,
        income_value=income_value,
    ):
        return
    if key in PATH_FLOW_BUILDING_KEYS:
        if is_backfill_b5_blocked_by_solar(sim, planet, key, level):
            return
        gain, extra = flow_building_gain_and_energy(sim, planet, key, level, energy_steps)
        offer_step(
            sim,
            step,
            gain,
            urgent,
            entries,
            requests,
            values=values,
            income_value=income_value,
            extra_enablers=extra,
            bundle_planet=planet,
            accelerators=accelerators,
        )
    elif key == "b10" and sim.fleet_command_center_level is None:
        _offer_b10_slot_step(
            sim,
            planet,
            step,
            level,
            urgent=urgent,
            values=values,
            income_value=income_value,
            accelerators=accelerators,
            entries=entries,
            requests=requests,
        )
    elif key in PATH_ACCELERATOR_KEYS:
        offer_accelerator_step(
            sim,
            planet,
            key,
            step,
            level=level,
            urgent=urgent,
            needs_speed=needs_speed,
            speed_weight=speed_weight,
            entries=entries,
            requests=requests,
            values=values,
            income_value=income_value,
        )
    elif key == "b8":
        _offer_b8_lab_step(
            sim,
            planet,
            step,
            level,
            urgent=urgent,
            research_needs_speed=research_needs_speed,
            speed_weight=speed_weight,
            values=values,
            income_value=income_value,
            entries=entries,
            requests=requests,
        )
    elif urgent > 0.0 or (sim.valuation_mode == POINTS_VALUATION_MODE and not sim.is_payback_extra[step]):
        offer_step(sim, step, nothing, urgent, entries, requests, values=values, income_value=income_value)
