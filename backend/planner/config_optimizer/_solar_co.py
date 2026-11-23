"""Config Optimizer virtual orbital Solar cell (``s9``) crossover and seed helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from typing import Protocol, runtime_checkable

import numpy as np

from backend.core.catalog import (
    resolve_solar_params,
    solar_cell_energy_per_unit,
    solar_cells_planet_enabled,
    solar_crossover_fusion_level,
)
from backend.core.coercion import coerce_finite_float
from backend.planner.config_optimizer._protocols import as_int_dict, map_int
from backend.planner.config_optimizer.constants import BoolArray, FloatArray, IntArray

SOLAR_OPT_PARAM_KEYS: tuple[str, ...] = (
    "solar_cells_mode",
    "solar_cells_trial_planet_id",
    "solar_vs_fusion_cost_ratio",
    "solar_cells_max_per_planet",
)


@runtime_checkable
class SolarOptModelLike(Protocol):
    """Minimal production-model interface needed by solar seed & reporting helpers."""

    optimized_keys: tuple[str, ...]
    building_index: dict[str, int]
    free_fields: IntArray
    min_levels: IntArray
    max_levels: IntArray
    fixed_levels: dict[str, IntArray]
    has_virtual_solar: bool
    solar_b5_floor: IntArray
    solar_cap_energy: FloatArray
    solar_cell_energy: FloatArray

    def building_levels(self, key: str, levels: IntArray, planets: IntArray) -> IntArray: ...

    def simulate(
        self, levels: IntArray, planets: Sequence[int] | None = None
    ) -> dict[str, FloatArray | IntArray | BoolArray]: ...


def annotate_planet_plans_solar_config(
    planet_plans: Sequence[dict[str, object]],
    cfg: Mapping[str, object],
    *,
    r2_energy_tech: int,
) -> None:
    """Attach crossover floor and post-crossover virtual ``s9`` energy capacity per planet plan."""
    settings = resolve_solar_params(cfg)
    for plan in planet_plans:
        plan["solar_virtual_enabled"] = False
        plan["solar_crossover_b5_floor"] = 0
        plan["solar_cap_energy"] = 0.0
        plan["solar_cell_energy"] = 0.0
        if settings.mode == "off" or bool(plan.get("manual_pinned")):
            continue
        pid = map_int(plan, "planet_id", 0)
        if not solar_cells_planet_enabled(settings, pid):
            continue

        built = as_int_dict(plan.get("built_levels"))
        fixed = as_int_dict(plan.get("fixed_levels"))
        max_lvl = as_int_dict(plan.get("max_levels"))
        min_lvl = as_int_dict(plan.get("min_levels"))
        built_b9 = built.get("b9", 0)
        b9_reachable = max(built_b9, fixed.get("b9", 0), max_lvl.get("b9", 0)) >= 1
        if not b9_reachable:
            continue

        temp_c = map_int(plan, "temperature_c", 0)
        cell_e = solar_cell_energy_per_unit(temp_c, r2_energy_tech)
        if cell_e <= 0.0:
            continue

        crossover = solar_crossover_fusion_level(
            temp_c,
            r2_energy_tech,
            vs_fusion_cost_ratio=settings.vs_fusion_cost_ratio,
            include_weapons_factory_unlock=(built_b9 < 1),
        )
        if crossover is None:
            continue

        baseline_s9 = map_int(plan, "solar_cells", 0)
        rem_s9 = max(0, settings.max_per_planet - baseline_s9)
        if rem_s9 <= 0:
            continue

        b5_floor = max(built.get("b5", 0), min_lvl.get("b5", 0), crossover - 1)
        plan["solar_virtual_enabled"] = True
        plan["solar_crossover_b5_floor"] = int(b5_floor)
        plan["solar_cap_energy"] = float(rem_s9) * float(cell_e)
        plan["solar_cell_energy"] = float(cell_e)


def compute_model_solar_arrays(
    planet_plans: Sequence[Mapping[str, object]],
) -> tuple[bool, IntArray, FloatArray, FloatArray]:
    """Extract vectorized virtual-solar arrays matching ``planet_plans`` ordering."""
    has_any = any(bool(plan.get("solar_virtual_enabled")) for plan in planet_plans)
    b5_floor = np.array(
        [map_int(plan, "solar_crossover_b5_floor", 0) for plan in planet_plans],
        dtype=np.int64,
    )
    cap_energy = np.array(
        [coerce_finite_float(plan.get("solar_cap_energy"), 0.0) for plan in planet_plans],
        dtype=np.float64,
    )
    cell_energy = np.array(
        [coerce_finite_float(plan.get("solar_cell_energy"), 0.0) for plan in planet_plans],
        dtype=np.float64,
    )
    return has_any, b5_floor, cap_energy, cell_energy


def apply_virtual_solar_energy(
    model: SolarOptModelLike,
    levels: IntArray,
    planets_idx: IntArray,
    energy_produced: FloatArray,
    energy_used: FloatArray,
) -> tuple[FloatArray, FloatArray]:
    """Supply post-crossover virtual ``s9`` energy in ``simulate`` once ``b5`` reaches crossover and ``b9 >= 1``."""
    b5_lvl = model.building_levels("b5", levels, planets_idx)
    b9_lvl = model.building_levels("b9", levels, planets_idx)
    eligible = (
        (model.solar_cap_energy[planets_idx] > 0.0) & (b5_lvl >= model.solar_b5_floor[planets_idx]) & (b9_lvl >= 1)
    )
    deficit = np.maximum(0.0, energy_used - energy_produced)
    virtual_energy: FloatArray = np.asarray(
        np.where(eligible, np.minimum(deficit, model.solar_cap_energy[planets_idx]), 0.0),
        dtype=np.float64,
    )
    return np.asarray(energy_produced + virtual_energy, dtype=np.float64), virtual_energy


def solar_seed_rows(
    model: SolarOptModelLike,
    planet: int,
    lower: IntArray,
    upper: IntArray,
) -> tuple[IntArray, FloatArray] | None:
    """Build feasible crossover seed rows with ``b5 = solar_b5_floor`` and ``b9 >= 1`` for tight planets."""
    if not model.has_virtual_solar or float(model.solar_cap_energy[planet]) <= 0.0:
        return None
    if "b5" not in model.building_index or "b9" not in model.building_index:
        return None
    b5_idx = model.building_index["b5"]
    b9_idx = model.building_index["b9"]
    if int(upper[b9_idx]) < 1:
        return None

    base = lower.copy()
    base[b9_idx] = max(int(base[b9_idx]), 1)
    b5_target = min(int(upper[b5_idx]), max(int(lower[b5_idx]), int(model.solar_b5_floor[planet])))
    base[b5_idx] = b5_target

    free_budget = int(model.free_fields[planet])
    rows: list[IntArray] = [base]
    mine_keys = [k for k in ("b1", "b2", "b3", "b4", "b17") if k in model.building_index]
    mine_idxs = [model.building_index[k] for k in mine_keys]
    for step_lvls in (5, 10, 15, 20, 25, 30):
        cand = base.copy()
        for m_idx in mine_idxs:
            cand[m_idx] = min(int(upper[m_idx]), max(int(lower[m_idx]), int(lower[m_idx]) + step_lvls))
        if int(cand.sum()) <= free_budget:
            rows.append(cand)
        for m_idx in mine_idxs:
            mono = base.copy()
            mono[m_idx] = min(int(upper[m_idx]), max(int(lower[m_idx]), int(lower[m_idx]) + step_lvls))
            if int(mono.sum()) <= free_budget:
                rows.append(mono)

    arr: IntArray = np.asarray(np.unique(np.array(rows, dtype=np.int64), axis=0), dtype=np.int64)
    out = model.simulate(arr[:, None, :], [planet])
    fits = np.asarray(out["planet_fits"], dtype=np.bool_)[:, 0]
    if not bool(fits.any()):
        return None
    limits = np.asarray(out["planet_limits"], dtype=np.float64)[fits, 0]
    return arr[fits], limits


def attach_planned_solar_summary(
    result: Mapping[str, object],
    model: SolarOptModelLike,
    levels: IntArray,
    planet_plans: Sequence[Mapping[str, object]],
) -> None:
    """Attach ``solar_cells`` target counts onto solar-enabled planet records when virtual cells are used."""
    if not model.has_virtual_solar:
        return
    sim = model.simulate(levels[None])
    raw_virt = sim.get("planet_virtual_solar_energy")
    if not isinstance(raw_virt, np.ndarray):
        return
    planets_list = result.get("planets")
    if not isinstance(planets_list, list):
        return
    for idx, (plan, rec) in enumerate(zip(planet_plans, planets_list, strict=True)):
        if not isinstance(rec, dict) or not bool(plan.get("solar_virtual_enabled")):
            continue
        virt_e = float(raw_virt[0, idx])
        cell_e = float(model.solar_cell_energy[idx])
        baseline = map_int(plan, "solar_cells", 0)
        added = math.ceil(max(0.0, virt_e / cell_e - 1e-9)) if (virt_e > 0.0 and cell_e > 0.0) else 0
        rec["solar_cells"] = int(baseline + added)
        prod = rec.get("production")
        if isinstance(prod, dict):
            prod["solar_cells_planned"] = int(baseline + added)
            prod["solar_cells_added"] = int(added)
            prod["solar_crossover_b5_floor"] = int(model.solar_b5_floor[idx])
