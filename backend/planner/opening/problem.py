"""Opening simulator problem builder wrapping `EmpirePathSimulator` with colonize prereqs and rerolls."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache

from backend.core import catalog
from backend.core.coercion import coerce_int
from backend.planner.ai._problem_steps import (
    _append_step,
    _cost_tuple,
    generate_and_validate_steps,
)
from backend.planner.ai.simulator import EmpirePathSimulator
from backend.planner.config_optimizer.catalog_math import (
    build_monotonic_base_times,
    building_levels_map,
)


@dataclass(frozen=True)
class OpeningColonySpec:
    """Target specification for one colony slot to settle and develop during opening search/replay."""

    coords: str
    temperature_c: int
    fields_max: int
    attempts: float
    target_levels: Mapping[str, int]


@dataclass(frozen=True)
class OpeningProblemSpec:
    """Complete deterministic specification for an opening-window `EmpirePathSimulator` run."""

    speedup_factor: float = 20.0
    start_hour: float = 0.0
    horizon_hours: float = 96.0
    homeworld_coords: str = "02:380:12"
    homeworld_temp_c: int = 24
    homeworld_fields_max: int = 230
    homeworld_start_levels: Mapping[str, int] = field(default_factory=dict)
    homeworld_target_levels: Mapping[str, int] = field(default_factory=dict)
    research_start_levels: Mapping[str, int] = field(default_factory=dict)
    research_target_levels: Mapping[str, int] = field(default_factory=dict)
    start_stock: tuple[float, float, float, float] = (1200.0, 0.0, 800.0, 0.0)
    colonies: tuple[OpeningColonySpec, ...] = ()
    outage_windows_h: tuple[tuple[float, float], ...] = ()
    attack_income: Mapping[str, float] = field(default_factory=dict)
    tutorial_rewards: tuple[tuple[str, tuple[float, float, float, float]], ...] = ()
    hw_ships: Mapping[str, int] = field(default_factory=lambda: {"s1": 20, "s2": 10})
    colony_ships: Mapping[str, int] = field(default_factory=lambda: {"s1": 10})
    colony_founding_base_hours: float = 1.0
    wave_reroll_lag_hours: float = 0.65
    inter_planet_travel_hours: float = 0.65
    local_yard_start_col: int | None = None
    local_yard_colonies: int = 0


@lru_cache(maxsize=64)
def _building_base_times_cached(building_id: int, max_level: int = 35) -> dict[int, float]:
    return build_monotonic_base_times(building_levels_map(building_id), max_level)


def _catalog_base_hours(key: str, lvl: int) -> float:
    if key.startswith("b"):
        times = _building_base_times_cached(int(key[1:]))
        return float(times.get(lvl, 0.0)) / 3600.0
    if key.startswith("r"):
        info = catalog.RESEARCH_BY_ID.get(key)
        raw = (info.get("levels") or {}).get(lvl) if isinstance(info, Mapping) else None
        if isinstance(raw, Mapping):
            return float(raw.get("base_time_s", 0.0) or 0.0) / 3600.0
    return 0.0


def _apply_colonize_and_rerolls(
    steps: list[dict[str, object]],
    spec: OpeningProblemSpec,
    planet_count: int,
) -> None:
    s8_info = catalog.SHIPS["colony-ship"]
    s8_cost = _cost_tuple(s8_info.get("base_cost"))
    s8_base_h = float(s8_info.get("base_build_time_s", 16000.0) or 16000.0) / 3600.0
    yard_limit = max(0, int(spec.local_yard_colonies))
    shipyard_planets = [0] + list(range(1, min(len(spec.colonies), yard_limit) + 1))
    yard_start = int(spec.local_yard_start_col) if spec.local_yard_start_col is not None else len(spec.colonies) + 2

    def _payer_for(col_idx: int) -> int:
        if col_idx >= yard_start and len(shipyard_planets) > 1:
            return shipyard_planets[(col_idx - yard_start) % len(shipyard_planets)]
        return 0

    for step in steps:
        if step["kind"] == "colonize":
            col_idx = coerce_int(step.get("planet"), 1)
            tries = float(spec.colonies[col_idx - 1].attempts)
            payer = _payer_for(col_idx)
            step["base_hours"] = spec.colony_founding_base_hours + max(0.0, tries - 1.0) * spec.wave_reroll_lag_hours
            step["pay_planet"] = payer
            step["requires"] = [(payer, "b9", 4), (-1, "r4", 8)]

    for col_idx, col in enumerate(spec.colonies, start=1):
        extra_rolls = max(0, round(float(col.attempts) - 1.0))
        payer = _payer_for(col_idx)
        for roll_i in range(extra_rolls):
            _append_step(
                steps,
                {
                    "kind": "ships",
                    "planet": payer,
                    "key": f"s8_reroll_{col_idx}",
                    "name": "Colony ship reroll",
                    "level_from": roll_i,
                    "level_to": roll_i + 1,
                    "base_hours": s8_base_h,
                    "queue": planet_count + 1 + payer,
                    "pay_planet": payer,
                    "requires": [(payer, "b9", 4), (-1, "r4", 8)],
                    "chain": ("ships", 0, f"s8_reroll_{col_idx}"),
                },
                s8_cost,
            )


def build_opening_simulator(spec: OpeningProblemSpec) -> tuple[EmpirePathSimulator, dict[str, object]]:
    """Construct an initialized `EmpirePathSimulator` and problem dict from `OpeningProblemSpec`."""
    hw_entry: dict[str, object] = {
        "index": 0,
        "planet_id": 1,
        "coords": spec.homeworld_coords,
        "name": "HW",
        "founded": True,
        "temperature_c": int(spec.homeworld_temp_c),
        "fields_max": int(spec.homeworld_fields_max),
        "levels": {str(k): int(v) for k, v in spec.homeworld_start_levels.items()},
        "target_levels": {str(k): int(v) for k, v in spec.homeworld_target_levels.items()},
        "solar_cells": 0,
        "queued_solar_cells": 0,
        "resources": tuple(float(x) for x in spec.start_stock),
        "ships": {str(k): int(v) for k, v in spec.hw_ships.items()},
    }
    planets: list[dict[str, object]] = [hw_entry]
    for idx, col in enumerate(spec.colonies, start=1):
        planets.append(
            {
                "index": idx,
                "planet_id": -idx,
                "coords": col.coords,
                "name": f"C{idx}",
                "founded": False,
                "temperature_c": int(col.temperature_c),
                "fields_max": int(col.fields_max),
                "levels": {},
                "target_levels": {str(k): int(v) for k, v in col.target_levels.items()},
                "solar_cells": 0,
                "queued_solar_cells": 0,
                "resources": (1200.0, 0.0, 800.0, 0.0),
                "ships": {str(k): int(v) for k, v in spec.colony_ships.items()},
            }
        )

    res_now = {k: int(spec.research_start_levels.get(k, 0)) for k in catalog.RESEARCH_BY_ID}
    res_tgt = {k: int(spec.research_target_levels.get(k, 0)) for k in catalog.RESEARCH_BY_ID}
    steps = generate_and_validate_steps(
        planets,
        research_now=res_now,
        research_target=res_tgt,
        in_progress_b_max={},
        in_progress_r_max={},
        allow_demolition=False,
        demolition_time_factor=0.5,
        colony_founding_hours=spec.colony_founding_base_hours,
        lab_planet=0,
        central_planet=0,
        base_hours=_catalog_base_hours,
        speedup=float(spec.speedup_factor),
    )
    _apply_colonize_and_rerolls(steps, spec, len(planets))

    n_planets = len(planets)
    tr_hours = [
        [float(spec.inter_planet_travel_hours) if i != j else 0.0 for j in range(n_planets)] for i in range(n_planets)
    ]
    dist_units = [[0.0] * n_planets for _ in range(n_planets)]
    problem: dict[str, object] = {
        "speedup_factor": float(spec.speedup_factor),
        "lab_planet": 0,
        "central_planet": 0,
        "planets": planets,
        "steps": steps,
        "research_levels": res_now,
        "research_target": res_tgt,
        "start_stock": tuple(float(x) for x in spec.start_stock),
        "travel_hours": tr_hours,
        "distance_units": dist_units,
    }
    sim = EmpirePathSimulator(
        problem,
        attack_income={str(k): float(v) for k, v in spec.attack_income.items()},
        reward_weeks=1,
        model_transport_travel=True,
        payback_window_hours=0.0,
    )
    return sim, problem
