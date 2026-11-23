"""Strategy evaluation and bundle solar energy helpers for ``PathStrategy``."""

from __future__ import annotations

from collections.abc import Mapping
import math

from backend.core import catalog as game_data
from backend.core.coercion import coerce_int
from backend.planner.ai._sim_types import SimulatorView


def is_backfill_b5_blocked_by_solar(sim: SimulatorView, planet: int, key: str, level: int) -> bool:
    """Defer post-crossover Fusion backfill until all cheaper ``s9`` cells are scheduled."""
    if key != "b5":
        return False
    crossover_b5 = coerce_int(sim.planets[planet].get("solar_crossover_b5"), -1)
    if crossover_b5 < 0 or level <= crossover_b5:
        return False
    return any(
        sim.kind[s] == "ships" and sim.key[s] == game_data.SOLAR_CELL_KEY
        for sc in sim.ship_chains[planet]
        for s in sim.chain_steps[sc][sim.next_step[sc] :]
    )


def append_solar_energy_steps(
    sim: SimulatorView,
    planet: int,
    *,
    energy_used: float,
    covered: float,
    cell_e: float,
    needed: list[int],
) -> list[int]:
    """Append queued ``s9`` chain steps covering remaining deficit above Fusion plant."""
    if cell_e <= 0.0:
        return needed
    for s_chain in sim.ship_chains[planet]:
        for s_step in sim.chain_steps[s_chain][sim.next_step[s_chain] :]:
            if sim.kind[s_step] == "ships" and sim.key[s_step] == game_data.SOLAR_CELL_KEY:
                needed.append(s_step)
                covered += float(sim.level_to[s_step]) * cell_e
                if energy_used <= covered + 1e-9:
                    return needed
    return needed


def fill_payback_solar_cells(
    energy_produced: float,
    energy_used: float,
    *,
    cell_e: float,
    trial_solar: int,
    solar_max: int,
    s9_price: float,
) -> tuple[int, float]:
    """Return ``(updated_solar_count, price_added)`` covering an energy deficit via ``s9``."""
    if energy_used <= energy_produced + 1e-9 or cell_e <= 0.0 or trial_solar >= solar_max:
        return trial_solar, 0.0
    need_s9 = min(solar_max - trial_solar, math.ceil((energy_used - energy_produced) / cell_e - 1e-9))
    if need_s9 <= 0:
        return trial_solar, 0.0
    return trial_solar + need_s9, float(need_s9) * s9_price


def select_energy_cover_steps(
    sim: SimulatorView,
    planet: int,
    *,
    energy_produced: float,
    energy_used: float,
    can_b5_field: bool,
) -> list[int]:
    """Select ``b5`` (up to solar crossover), then ``s9`` cells, then any post-cap ``b5`` backfill."""
    temperature, mining, energy = sim.temperature[planet], sim.research["r1"], sim.research["r2"]
    covered = energy_produced
    needed: list[int] = []
    chain = sim.build_chains[planet].get("b5")
    crossover_b5 = coerce_int(sim.planets[planet].get("solar_crossover_b5"), -1)
    has_s9 = any(
        sim.kind[s] == "ships" and sim.key[s] == game_data.SOLAR_CELL_KEY
        for sc in sim.ship_chains[planet]
        for s in sim.chain_steps[sc][sim.next_step[sc] :]
    )
    split_for_solar = crossover_b5 >= 0 and has_s9
    backfill_b5: list[int] = []
    standing_energy = 0.0
    if can_b5_field and chain is not None and sim.next_step[chain] < len(sim.chain_steps[chain]):
        standing = sim.levels[planet].get("b5", 0)
        standing_energy = sim.level_flows("b5", standing, temperature, mining, energy)[6] if standing > 0 else 0.0
        for step in sim.chain_steps[chain][sim.next_step[chain] :]:
            if split_for_solar and sim.level_to[step] > crossover_b5:
                backfill_b5.append(step)
                continue
            needed.append(step)
            covered = (
                energy_produced
                - standing_energy
                + sim.level_flows("b5", sim.level_to[step], temperature, mining, energy)[6]
            )
            if energy_used <= covered + 1e-9:
                return needed
    cell_e = game_data.solar_cell_energy_per_unit(temperature, energy)
    prev_len = len(needed)
    needed = append_solar_energy_steps(
        sim, planet, energy_used=energy_used, covered=covered, cell_e=cell_e, needed=needed
    )
    if cell_e > 0.0 and len(needed) > prev_len:
        covered += sum(float(sim.level_to[s]) * cell_e for s in needed[prev_len:])
    if energy_used > covered + 1e-9 and backfill_b5:
        b5_base = energy_produced - standing_energy + max(0.0, covered - energy_produced)
        for step in backfill_b5:
            needed.append(step)
            fusion_e = sim.level_flows("b5", sim.level_to[step], temperature, mining, energy)[6]
            if b5_base + fusion_e >= energy_used - 1e-9:
                return needed
    return needed


def collect_bundle_changes(
    sim: SimulatorView,
    step: int,
    enablers: Mapping[int, object],
    bundle_planet: int,
) -> tuple[dict[str, int], int]:
    """Collect building level map and extra ``s9`` count for a bundled step on ``bundle_planet``."""
    changes = {sim.key[step]: sim.level_to[step]} if sim.kind[step] == "build" else {}
    extra_solar = 0
    for enabler in enablers:
        if sim.step_planet[enabler] != bundle_planet:
            continue
        if sim.kind[enabler] == "build":
            changes[sim.key[enabler]] = max(changes.get(sim.key[enabler], 0), sim.level_to[enabler])
        elif sim.kind[enabler] == "ships" and sim.key[enabler] == game_data.SOLAR_CELL_KEY:
            extra_solar += sim.level_to[enabler]
    return changes, extra_solar
