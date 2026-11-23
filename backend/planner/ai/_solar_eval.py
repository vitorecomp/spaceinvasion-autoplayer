"""Strategy evaluation and bundle solar energy helpers for ``PathStrategy``."""

from __future__ import annotations

from collections.abc import Mapping
import math

from backend.core import catalog as game_data
from backend.planner.ai._sim_types import SimulatorView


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
