"""Pure candidate evaluation, enabler collection, demolition, and colony payback helpers for ``PathStrategy``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from backend.core import catalog as game_data
from backend.planner.ai._payback import starbase_adjusted_planet_gain
from backend.planner.ai._payback_sim import (
    eval_research_gain,
    evaluate_offer_with_payback,
    starbase_colony_output,
)
from backend.planner.ai._sim_types import (
    Blocker,
    PriorityKey,
    Proposal,
    SimulatorView,
    Vec4,
    int_mapping,
    mapping_or_empty,
)
from backend.planner.ai._slot_sat_helpers import b10_slot_gain_vec
from backend.planner.ai._solar_eval import collect_bundle_changes, fill_payback_solar_cells, select_energy_cover_steps
from backend.planner.ai._starbase_payback_value import step_effective_cost_value
from backend.planner.ai._types import PATH_ACCELERATOR_KEYS, PATH_MINE_KEYS, PATH_NEVER
from backend.planner.ai.problem import planet_hourly_output
from backend.planner.config_optimizer import RESOURCE_KEYS, WAREHOUSE_KEYS, full_cost

ColonyCacheKey = tuple[int, tuple[tuple[str, int], ...], tuple[tuple[str, int], ...]]


@dataclass(slots=True)
class StrategyView:
    """Cached per-owner proposals and dirty flags for either normal or forced scan mode."""

    entries: list[list[Proposal]]
    requests: list[dict[int, PriorityKey]]
    dirty: set[int]
    ranked: list[Proposal] | None


@dataclass(slots=True)
class AcceleratorOption:
    """Pre-evaluated Development center (``b7``) or Microsystems (``b17``) speedup bundle."""

    step: int
    needs: dict[int, list[Blocker]]
    faster: float
    needs_price: float
    needs_hours: float


def value_of(values: Vec4, amounts: Sequence[float]) -> float:
    """Return weighted resource value across Pig iron, Metal, Kryptonite, and Spice."""
    return values[0] * amounts[0] + values[1] * amounts[1] + values[2] * amounts[2] + values[3] * amounts[3]


def planet_gain(sim: SimulatorView, planet: int, changes: Mapping[str, int], *, extra_solar: int = 0) -> Vec4:
    """Compute net hourly resource gain from applying ``changes`` (plus optional ``extra_solar``) on ``planet``."""
    if extra_solar > 0:
        merged = dict(sim.levels[planet])
        for k, v in changes.items():
            merged[k] = int(v)
        after_totals = sim.planet_totals(
            planet, merged, sim.solar[planet] + extra_solar, sim.research["r1"], sim.research["r2"]
        )
    else:
        after_totals = sim.changed_totals(planet, changes)
    after = planet_hourly_output(after_totals)
    before = sim.output[planet]
    keep = sim.keep
    b10_atk = (
        b10_slot_gain_vec(
            sim.problem,
            planet,
            sim.levels[planet].get("b10", 0),
            int(changes["b10"]),
            slot_attack=sim.slot_attack,
            fixed_cc=sim.fleet_command_center_level,
        )
        if "b10" in changes
        else (0.0, 0.0, 0.0, 0.0)
    )
    raw_gain: Vec4 = (
        keep[0] * (after[1] - before[1] + b10_atk[0]),
        keep[1] * (after[2] - before[2] + b10_atk[1]),
        keep[2] * (after[3] - before[3] + b10_atk[2]),
        keep[3] * (after[4] - before[4] + b10_atk[3]),
    )
    return (
        starbase_adjusted_planet_gain(
            sim, planet, changes, raw_gain=raw_gain, before_totals=sim.totals[planet], after_totals=after_totals
        )
        if sim.valuation_mode == "starbase"
        else raw_gain
    )


def rank_candidate(
    sim: SimulatorView, added: float, price: float, urgent: float, hours: float, income_value: float
) -> float:
    """Score a candidate by discounted NPV payback rate and critical-path urgency."""
    if price <= 0.0:
        return PATH_NEVER if (added > 0.0 or urgent > 0.0) else 0.0
    if sim.run_limit_hours < PATH_NEVER:
        now_window = sim.remaining_discounted_hours(sim.clock)
        future_window = sim.remaining_discounted_hours(sim.clock + hours)
        if now_window > 0.0 and future_window <= 0.0:
            return 0.0
        window_factor = (future_window / now_window) if now_window > 0.0 else 1.0
        total_window = sim.suffix_discounted_hours[0]
        rem_share = (future_window / total_window) if total_window > 0.0 else 1.0
    else:
        window_factor = rem_share = 1.0
    rank = (added * window_factor) / (price + added * hours) if added > 0.0 else 0.0
    if urgent > 0.0:
        rank = max(rank, urgent * rem_share * income_value / price)
    return rank


def choose_demolition(sim: SimulatorView, planet: int, values: Vec4) -> int:
    """Choose the next planned demolition step on an out-of-fields planet whose output loss costs least."""
    if sim.fields_used[planet] < sim.fields_max[planet]:
        return -1
    best_step = -1
    best_key: tuple[int, float, int] = (2, PATH_NEVER, 0)
    for chain in sim.demolish_chains[planet]:
        position = sim.next_step[chain]
        if position >= len(sim.chain_steps[chain]):
            continue
        step = sim.chain_steps[chain][position]
        bkey = sim.key[step]
        new_lvl = sim.level_to[step]
        energy_penalty = 0
        loss = 0.0
        if sim.founded[planet]:
            after_totals = sim.changed_totals(planet, {bkey: new_lvl})
            if bkey in ("b5", "b6") and after_totals[7] > after_totals[6] + 1e-9:
                energy_penalty = 1
            loss = -value_of(values, planet_gain(sim, planet, {bkey: new_lvl}))
        cand_key = (energy_penalty, loss, step)
        if cand_key < best_key:
            best_step, best_key = step, cand_key
    return best_step


def collect_enablers(
    sim: SimulatorView, blockers: Sequence[Blocker], enablers: dict[int, list[Blocker]], values: Vec4
) -> None:
    """Recursively collect causal prerequisite, storage, colony, and field-freeing steps."""
    added: list[int] = []
    for blocker in blockers:
        reason = blocker[0]
        candidates: list[int] = []
        if reason == "colony":
            step = sim.colonize_step[blocker[1]]
            if step >= 0 and not sim.started[step]:
                candidates.append(step)
        elif reason == "field":
            planet = blocker[1]
            if sim.fields_used[planet] >= sim.fields_max[planet]:
                running = sim.queue_step[planet]
                if not (running >= 0 and sim.kind[running] == "demolish"):
                    step = choose_demolition(sim, planet, values)
                    if step >= 0:
                        candidates.append(step)
        elif len(blocker) == 4:
            if reason == "level":
                owner = blocker[1]
                req_key = str(blocker[2])
                level = blocker[3]
                chain = sim.research_chains.get(req_key) if owner < 0 else sim.build_chains[owner].get(req_key)
            else:
                owner = blocker[1]
                pos = int(blocker[2])
                level = blocker[3]
                chain = sim.build_chains[owner].get(WAREHOUSE_KEYS[pos])
            if chain is not None:
                for step in sim.chain_steps[chain][sim.next_step[chain] :]:
                    if sim.level_to[step] > level:
                        break
                    candidates.append(step)
        for step in candidates:
            if step not in enablers:
                enablers[step] = sim.blockers(step)
                added.append(step)
    for step in added:
        if enablers[step] and len(enablers) < 400:
            collect_enablers(sim, enablers[step], enablers, values)


def energy_steps(sim: SimulatorView, planet: int, totals: Sequence[float]) -> list[int]:
    """Return planned Fusion plant (``b5``) and/or Solar cell (``s9``) steps covering energy deficit."""
    energy_produced, energy_used = totals[6], totals[7]
    if energy_used <= energy_produced + 1e-9:
        return []
    can_b5_field = (
        sim.payback_window_hours <= 0.0
        or sim.fields_used[planet] + sim.non_econ_reserved_remaining[planet] < sim.fields_max[planet]
    )
    return select_energy_cover_steps(
        sim, planet, energy_produced=energy_produced, energy_used=energy_used, can_b5_field=can_b5_field
    )


def compute_research_gain(sim: SimulatorView, key: str, cache: dict[str, tuple[int, Vec4]]) -> Vec4:
    """Compute empire-wide hourly net production gain for the next level of ``r1`` or ``r2``."""
    return eval_research_gain(sim, key, cache)


def compute_colony_payback(
    sim: SimulatorView,
    planet: int,
    values: Vec4,
    cache: dict[ColonyCacheKey, float],
    depth: int = 25,
) -> float:
    """Estimate peak cumulative payback ratio of founding ``planet`` and upgrading its mines."""
    target = int_mapping(sim.planets[planet].get("target_levels"))
    missing_s9 = max(0, int_mapping(mapping_or_empty(sim.planets[planet].get("missing_ships"))).get("s9", 0))
    tok_target = {**target, "_s9": missing_s9} if missing_s9 > 0 else target
    token: ColonyCacheKey = (
        sim.temperature[planet],
        tuple(sorted(tok_target.items())),
        tuple(sorted(sim.levels[planet].items())),
    )
    cached = cache.get(token)
    if cached is not None:
        return cached
    mining, energy = sim.research["r1"], sim.research["r2"]
    solar, keep, fixed_cc = sim.solar[planet], sim.keep, sim.fleet_command_center_level
    cell_e = game_data.solar_cell_energy_per_unit(sim.temperature[planet], energy) if missing_s9 > 0 else 0.0
    s9_cost = game_data.solar_cell_cost()
    s9_price = sum(values[pos] * float(s9_cost.get(resource, 0)) for pos, resource in enumerate(RESOURCE_KEYS))

    def supply_value(levels: Mapping[str, int], solar_cnt: int = solar) -> float:
        totals = sim.planet_totals(planet, levels, solar_cnt, mining, energy)
        out4 = starbase_colony_output(sim, totals, planet_hourly_output(totals))
        if sim.problem.get("planet_slot_attack") is not None:
            atk4 = b10_slot_gain_vec(
                sim.problem,
                planet,
                0,
                levels.get("b10", 0),
                slot_attack=sim.slot_attack,
                fixed_cc=fixed_cc,
            )
            return sum(values[pos] * keep[pos] * (out4[pos] + atk4[pos]) for pos in range(4))
        slots = 1 + (levels.get("b10", 0) if fixed_cc is None else fixed_cc)
        return sum(values[pos] * keep[pos] * (out4[pos] + slots * sim.slot_attack[pos]) for pos in range(4))

    def level_price(bkey: str, level: int) -> float:
        cost = full_cost(game_data.building_cost(int(bkey[1:]), level))
        return sum(values[pos] * float(cost[resource]) for pos, resource in enumerate(RESOURCE_KEYS))

    levels = dict(sim.levels[planet])
    solar_cur = solar
    solar_max = solar + missing_s9
    ship = sim.colonize_step[planet]
    spent = value_of(values, sim.cost[ship]) if ship >= 0 else 0.0
    current = supply_value(levels, solar_cur)
    added = current
    best = (added / spent) if spent > 0.0 else 0.0
    for _ in range(depth):
        choice: tuple[float, dict[str, int], int, float, float] | None = None
        for bkey in PATH_MINE_KEYS:
            level = levels.get(bkey, 0) + 1
            if level > target.get(bkey, 0):
                continue
            trial = dict(levels)
            trial[bkey] = level
            trial_solar = solar_cur
            price = level_price(bkey, level)
            while True:
                totals = sim.planet_totals(planet, trial, trial_solar, mining, energy)
                fusion = trial.get("b5", 0) + 1
                if totals[7] <= totals[6] + 1e-9 or fusion > target.get("b5", 0):
                    break
                trial["b5"] = fusion
                price += level_price("b5", fusion)
            if cell_e > 0.0 and target.get("b9", 0) >= 1 and trial_solar < solar_max:
                totals = sim.planet_totals(planet, trial, trial_solar, mining, energy)
                trial_solar, added_s9_price = fill_payback_solar_cells(
                    totals[6],
                    totals[7],
                    cell_e=cell_e,
                    trial_solar=trial_solar,
                    solar_max=solar_max,
                    s9_price=s9_price,
                )
                price += added_s9_price
            val = supply_value(trial, trial_solar) - current
            ratio = val / price if price > 0.0 else 0.0
            if val > 0.0 and (choice is None or ratio > choice[0]):
                choice = (ratio, trial, trial_solar, val, price)
        if choice is None:
            break
        _, levels, solar_cur, val, price = choice
        current += val
        added += val
        spent += price
        if spent > 0.0:
            best = max(best, added / spent)
    cache[token] = best
    return best


def planet_accelerators(sim: SimulatorView, planet: int, values: Vec4) -> list[AcceleratorOption]:
    """Collect candidate ``b7`` and ``b17`` accelerator options for ``planet``."""
    accelerators: list[AcceleratorOption] = []
    for key in PATH_ACCELERATOR_KEYS:
        chain = sim.build_chains[planet].get(key)
        if chain is None or sim.next_step[chain] >= len(sim.chain_steps[chain]):
            continue
        step = sim.chain_steps[chain][sim.next_step[chain]]
        needs: dict[int, list[Blocker]] = {step: sim.blockers(step)}
        if needs[step]:
            collect_enablers(sim, needs[step], needs, values)
        level = sim.level_to[step]
        accelerators.append(
            AcceleratorOption(
                step=step,
                needs=needs,
                faster=2.0 if key == "b17" else (level + 1.0) / level,
                needs_price=sum(value_of(values, sim.cost[need]) for need in needs),
                needs_hours=sum(sim.duration(need) for need in needs if sim.queue[need] == planet),
            )
        )
    return accelerators


def offer_step(
    sim: SimulatorView,
    step: int,
    gain: Sequence[float],
    urgent: float,
    entries: list[Proposal],
    requests: dict[int, PriorityKey],
    *,
    values: Vec4,
    income_value: float,
    extra_enablers: Sequence[int] | None = None,
    bundle_planet: int = -1,
    accelerators: Sequence[AcceleratorOption] = (),
) -> None:
    """Evaluate ``step`` (with enablers and optional accelerator bundles) and emit entry or requests."""
    blockers = sim.blockers(step)
    enablers: dict[int, list[Blocker]] = {}
    if blockers:
        collect_enablers(sim, blockers, enablers, values)
    for extra in extra_enablers or ():
        if extra not in enablers:
            enablers[extra] = sim.blockers(extra)
            if enablers[extra]:
                collect_enablers(sim, enablers[extra], enablers, values)
    if sim.is_payback_extra[step] and any(b[0] == "field" for b in blockers):
        return
    if blockers and not enablers:
        return
    cost = [sim.cost[step][pos] + sum(sim.cost[en][pos] for en in enablers) for pos in range(4)]
    if enablers and bundle_planet >= 0:
        changes, extra_solar = collect_bundle_changes(sim, step, enablers, bundle_planet)
        gain = planet_gain(sim, bundle_planet, changes, extra_solar=extra_solar)
    added = value_of(values, gain)
    own_hours = other_hours = 0.0
    if added > 0.0 or urgent > 0.0 or (sim.payback_window_hours > 0.0 and sim.is_economy_step[step]):
        own_hours = sim.duration(step)
        queue = sim.queue[step]
        other_hours = sum(sim.duration(enabler) for enabler in enablers if sim.queue[enabler] == queue)
    price = step_effective_cost_value(sim, step, cost, values)
    ok, rank, price, enablers = evaluate_offer_with_payback(
        sim,
        step,
        gain,
        cost,
        enablers,
        added=added,
        price=price,
        urgent=urgent,
        own_hours=own_hours,
        other_hours=other_hours,
        income_value=income_value,
        accelerators=accelerators,
        rank_fn=rank_candidate,
    )
    if not ok:
        return
    if not enablers:
        entries.append(((rank, -price, -step), step))
        return
    for enabler, enabler_blockers in enablers.items():
        if not enabler_blockers and sim.is_next_of_its_chain(enabler):
            priority: PriorityKey = (rank, -price, -enabler)
            if enabler not in requests or priority > requests[enabler]:
                requests[enabler] = priority
