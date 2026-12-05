"""Vectorized steady-state empire production model and upgrade cost tables."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import copy

import numpy as np

from backend.core.coercion import coerce_finite_float
from backend.planner.config_optimizer._external_loot import (
    ZERO_EXTERNAL_LOOT,
    ExternalLootRate,
    attach_sim_external_totals,
    compute_external_limit_offset,
    sanitize_external_loot_tuple,
)
from backend.planner.config_optimizer._model_plans import build_planet_plan, build_planet_plans, plan_research_levels
from backend.planner.config_optimizer._pin_clamp import extract_plan_diagnostics, format_overfull_planet_error
from backend.planner.config_optimizer._protocols import as_float_dict, as_int_dict, map_int
from backend.planner.config_optimizer._solar_co import apply_virtual_solar_energy, compute_model_solar_arrays
from backend.planner.config_optimizer.catalog_math import (
    build_planet_flow_tables,
    catalog_top_level,
    full_cost,
    ship_info,
    shipyard_ships_table,
    upgrade_cost_table,
    upgrade_cost_tables,
    warehouse_capacity,
)
from backend.planner.config_optimizer.constants import (
    PRODUCTION_FLOW_KEYS,
    RESOURCE_KEYS,
    WAREHOUSE_KEYS,
    BoolArray,
    FloatArray,
    IntArray,
)
from backend.planner.config_optimizer.tech_graph import same_planet_building_requirements


def _format_model_planet_label(plan: Mapping[str, object]) -> str:
    name, coords = str(plan.get("name") or "").strip(), str(plan.get("coords") or "").strip()
    slot_idx = plan["slot_index"]
    return f"{name} [{coords}] (slot {slot_idx})" if (name and name != coords) else f"{coords} (slot {slot_idx})"


class EmpireProductionModel:
    """Vectorized steady-state empire output model matching ``config_optimizer.ipynb``."""

    def __init__(
        self,
        planet_plans: list[dict[str, object]],
        planet_contexts: list[dict[str, object]],
        *,
        optimized_keys: tuple[str, ...],
        target_ship_key: str,
        month_days: float,
        warehouse_hours: float,
        external_loot_per_hour: ExternalLootRate = ZERO_EXTERNAL_LOOT,
    ) -> None:
        self.optimized_keys: tuple[str, ...] = tuple(optimized_keys)
        self.target_ship_key: str = target_ship_key
        self.external_loot_per_hour: ExternalLootRate = sanitize_external_loot_tuple(external_loot_per_hour)
        self.has_external_loot: bool = any(v > 0.0 for v in self.external_loot_per_hour)
        self.building_index: dict[str, int] = {key: index for index, key in enumerate(self.optimized_keys)}
        self.planet_names: list[str] = [_format_model_planet_label(plan) for plan in planet_plans]
        top_level = self._init_plan_arrays(planet_plans)
        self.flow_tables, self.fixed_flows = build_planet_flow_tables(
            planet_plans, planet_contexts, self.optimized_keys, top_level
        )
        self._init_warehouse_and_ship_tables(planet_plans, planet_contexts, top_level, month_days, warehouse_hours)
        self.external_limit_offset: FloatArray = compute_external_limit_offset(
            self.external_loot_per_hour, self.cost_resources, self.ship_cost, self.hours_per_month
        )
        self.twin_planets: list[int] = self._compute_twin_planets(len(planet_plans))
        self.check_minimum_designs()

    def _init_plan_arrays(self, planet_plans: Sequence[Mapping[str, object]]) -> int:
        self.min_levels: IntArray = np.array(
            [[as_int_dict(plan["min_levels"])[key] for key in self.optimized_keys] for plan in planet_plans],
            dtype=np.int64,
        )
        self.max_levels: IntArray = np.array(
            [[as_int_dict(plan["max_levels"])[key] for key in self.optimized_keys] for plan in planet_plans],
            dtype=np.int64,
        )
        self.built_opt_levels: IntArray = np.array(
            [[as_int_dict(plan["built_levels"])[key] for key in self.optimized_keys] for plan in planet_plans],
            dtype=np.int64,
        )
        self.fields_max: IntArray = np.array([map_int(plan, "fields_max", 0) for plan in planet_plans], dtype=np.int64)
        self.free_fields: IntArray = np.array(
            [map_int(plan, "free_fields", 0) for plan in planet_plans], dtype=np.int64
        )
        first_fixed = as_int_dict(planet_plans[0]["fixed_levels"])
        self.fixed_levels: dict[str, IntArray] = {
            key: np.array([as_int_dict(plan["fixed_levels"])[key] for plan in planet_plans], dtype=np.int64)
            for key in first_fixed
        }
        self.has_virtual_solar, self.solar_b5_floor, self.solar_cap_energy, self.solar_cell_energy = (
            compute_model_solar_arrays(planet_plans)
        )
        self._plan_diag = extract_plan_diagnostics(planet_plans)
        return int(self.max_levels.max()) if self.max_levels.size else 0

    def _init_warehouse_and_ship_tables(
        self,
        planet_plans: Sequence[Mapping[str, object]],
        planet_contexts: Sequence[Mapping[str, object]],
        top_level: int,
        month_days: float,
        warehouse_hours: float,
    ) -> None:
        self.warehouse_hours: float = float(warehouse_hours)
        self.top_warehouse_level: int = min(catalog_top_level(key) for key in WAREHOUSE_KEYS)
        self.warehouse_capacities: FloatArray = np.array(
            [warehouse_capacity(level) for level in range(self.top_warehouse_level + 1)],
            dtype=np.float64,
        )
        self.min_warehouse_levels: IntArray = np.array(
            [[as_int_dict(plan["warehouse_min_levels"])[key] for key in WAREHOUSE_KEYS] for plan in planet_plans],
            dtype=np.int64,
        )
        self.capacity_needed: FloatArray = np.array(
            [[as_float_dict(plan["capacity_needed"])[resource] for resource in RESOURCE_KEYS] for plan in planet_plans],
            dtype=np.float64,
        )
        self.cost_tables: FloatArray = upgrade_cost_tables(planet_plans, self.optimized_keys, top_level)
        self.warehouse_cost_tables: FloatArray = upgrade_cost_tables(
            planet_plans, WAREHOUSE_KEYS, self.top_warehouse_level
        )
        self.central_planet: int = next(
            (planet for planet, plan in enumerate(planet_plans) if bool(plan["is_central_planet"])), -1
        )
        self.central_reserve: FloatArray = np.zeros(len(RESOURCE_KEYS), dtype=np.float64)

        ship = ship_info(self.target_ship_key)
        cost = full_cost(ship.get("base_cost"))
        self.cost_resources: tuple[str, ...] = tuple(r for r in RESOURCE_KEYS if float(cost[r]) > 0.0)
        self.ship_cost: FloatArray = np.array([float(cost[r]) for r in self.cost_resources], dtype=np.float64)
        self.ship_capacity: FloatArray = np.array([float(cost[r]) for r in RESOURCE_KEYS], dtype=np.float64)
        self.limit_names: tuple[str, ...] = (*self.cost_resources, "shipyards")
        self.target_requirements: dict[str, int] = same_planet_building_requirements(self.target_ship_key)
        self.hours_per_month: float = 24.0 * float(month_days)
        b9_arr = self.fixed_levels.get("b9", np.zeros(1, dtype=np.int64))
        b17_arr = self.fixed_levels.get("b17", np.zeros(1, dtype=np.int64))
        factory_levels = max(top_level, int(b9_arr.max())) + 1
        microsystem_levels = max(top_level, int(b17_arr.max())) + 1
        speedup = coerce_finite_float(planet_contexts[0]["speedup_factor"], 1.0)
        base_build_s = coerce_finite_float(ship.get("base_build_time_s"), 1.0)
        self.shipyard_ships: FloatArray = shipyard_ships_table(
            factory_levels,
            microsystem_levels,
            hours_per_month=self.hours_per_month,
            speedup=speedup,
            base_build_s=base_build_s,
        )

    def _compute_twin_planets(self, planet_count: int) -> list[int]:
        signatures = [
            (
                self.flow_tables[:, planet].tobytes(),
                self.fixed_flows[:, planet].tobytes(),
                self.min_levels[planet].tobytes(),
                self.max_levels[planet].tobytes(),
                self.built_opt_levels[planet].tobytes(),
                int(self.free_fields[planet]),
                tuple(int(levels[planet]) for levels in self.fixed_levels.values()),
                self.min_warehouse_levels[planet].tobytes(),
                self.capacity_needed[planet].tobytes(),
                self.cost_tables[planet].tobytes(),
                self.warehouse_cost_tables[planet].tobytes(),
                planet == self.central_planet,
                int(self.solar_b5_floor[planet]),
                float(self.solar_cap_energy[planet]),
            )
            for planet in range(planet_count)
        ]
        return [signatures.index(signature) for signature in signatures]

    def check_minimum_designs(self) -> None:
        """Raise ``ValueError`` if minimum/fixed levels exceed planetary field or warehouse caps."""
        outcome = self.simulate(self.min_levels[None])
        overfull = np.flatnonzero(~outcome["planet_fits"][0])
        if len(overfull) > 0:
            planet = int(overfull[0])
            if bool((outcome["planet_warehouse_levels"][0, planet] > self.top_warehouse_level).any()):
                raise ValueError(
                    f"Planet {self.planet_names[planet]} would need a warehouse beyond level "
                    f"{self.top_warehouse_level}: lower warehouse_hours_of_production"
                )
            fixed_f = int(self.fields_max[planet] - self.free_fields[planet])
            wh_lvls = [int(v) for v in outcome["planet_warehouse_levels"][0, planet].tolist()]
            min_f = int(self.min_levels[planet].sum())
            f_max = int(self.fields_max[planet])
            p_name, diag = self.planet_names[planet], self._plan_diag[planet]
            raise ValueError(format_overfull_planet_error(p_name, f_max, fixed_f, min_f, wh_lvls, diag))

    def with_central_reserve(self, capacity: FloatArray) -> EmpireProductionModel:
        """Return a shallow copy configured with ``capacity`` central reserve buffer."""
        model = copy.copy(self)
        model.central_reserve = np.asarray(capacity, dtype=np.float64)
        model.check_minimum_designs()
        return model

    def planet_index(self, planets: Iterable[int] | None) -> IntArray:
        """Return an index vector of selected planet positions."""
        if planets is None:
            return np.arange(len(self.free_fields), dtype=np.int64)
        return np.asarray(list(planets), dtype=np.int64)

    def building_levels(self, key: str, levels: IntArray, planets: IntArray) -> IntArray:
        """Return the ``(batch, planets)`` level matrix for building ``key``."""
        if key in self.building_index:
            return levels[:, :, self.building_index[key]]
        return np.asarray(np.broadcast_to(self.fixed_levels[key][planets], levels.shape[:2]), dtype=np.int64)

    def warehouse_levels_for(self, capacity: FloatArray) -> IntArray:
        """Vectorized warehouse level lookup matching ``warehouse_level_for``."""
        return np.asarray(np.searchsorted(self.warehouse_capacities, capacity), dtype=np.int64)

    def _solve_warehouses(
        self,
        levels: IntArray,
        planets_idx: IntArray,
        planet_axis: IntArray,
        building_axis: IntArray,
        net_per_hour: FloatArray,
        can_build: BoolArray,
    ) -> IntArray:
        capacity: FloatArray = np.maximum(
            self.warehouse_hours * np.maximum(net_per_hour, 0.0), self.capacity_needed[planets_idx]
        )
        capacity = np.maximum(capacity, self.cost_tables[planet_axis, building_axis, levels].max(axis=2))
        capacity = np.maximum(capacity, np.where(can_build[:, :, None], self.ship_capacity, 0.0))
        capacity = np.maximum(
            capacity, np.where((planets_idx == self.central_planet)[:, None], self.central_reserve, 0.0)
        )
        warehouses: IntArray = np.maximum(self.warehouse_levels_for(capacity), self.min_warehouse_levels[planets_idx])
        warehouse_axis = np.arange(len(WAREHOUSE_KEYS), dtype=np.int64)[None, None, :]
        while True:
            own_cost: FloatArray = self.warehouse_cost_tables[
                planet_axis, warehouse_axis, np.minimum(warehouses, self.top_warehouse_level)
            ].max(axis=2)
            raised: IntArray = np.maximum(warehouses, self.warehouse_levels_for(own_cost))
            if bool((raised == warehouses).all()):
                return warehouses
            warehouses = raised

    def simulate(
        self, levels: IntArray, planets: Iterable[int] | None = None
    ) -> dict[str, FloatArray | IntArray | BoolArray]:
        """Simulate a batch of ``(batch, planets, buildings)`` target level matrices."""
        planets_idx = self.planet_index(planets)
        planet_axis = planets_idx[None, :, None]
        building_axis = np.arange(levels.shape[2], dtype=np.int64)[None, None, :]
        totals: FloatArray = self.fixed_flows[:, None, planets_idx] + self.flow_tables[
            :, planet_axis, building_axis, levels
        ].sum(axis=3)
        flows: dict[str, FloatArray] = dict(zip(PRODUCTION_FLOW_KEYS, totals, strict=True))
        virtual_solar: FloatArray | None = None
        if self.has_virtual_solar:
            flows["energy_produced"], virtual_solar = apply_virtual_solar_energy(
                self, levels, planets_idx, flows["energy_produced"], flows["energy_used"]
            )

        power_ratio: FloatArray = np.ones_like(flows["energy_used"])
        np.divide(flows["energy_produced"], flows["energy_used"], out=power_ratio, where=flows["energy_used"] > 0.0)
        power_ratio = np.minimum(1.0, power_ratio)

        pig_iron_mined: FloatArray = flows["pig_iron"] * power_ratio
        pig_iron_wanted: FloatArray = flows["pig_iron_used"] * power_ratio
        smelting_ratio: FloatArray = np.ones_like(pig_iron_wanted)
        np.divide(pig_iron_mined, pig_iron_wanted, out=smelting_ratio, where=pig_iron_wanted > 0.0)
        smelting_ratio = np.minimum(1.0, smelting_ratio)

        net: dict[str, FloatArray] = {
            "pig_iron": pig_iron_mined - pig_iron_wanted * smelting_ratio,
            "metal": flows["metal"] * power_ratio * smelting_ratio,
            "kryptonite": flows["kryptonite"] * power_ratio,
            "spice": flows["spice"] * power_ratio - flows["spice_used"],
        }
        net_per_hour: FloatArray = np.stack([net[resource] for resource in RESOURCE_KEYS], axis=2)

        can_build: BoolArray = np.ones(levels.shape[:2], dtype=bool)
        for key, required_level in self.target_requirements.items():
            can_build &= self.building_levels(key, levels, planets_idx) >= required_level
        shipyard_ships: FloatArray = np.where(
            can_build,
            self.shipyard_ships[
                self.building_levels("b9", levels, planets_idx),
                self.building_levels("b17", levels, planets_idx),
            ],
            0.0,
        )
        planet_limits: FloatArray = np.stack(
            [
                *(
                    net[resource] * self.hours_per_month / cost
                    for resource, cost in zip(self.cost_resources, self.ship_cost, strict=True)
                ),
                shipyard_ships,
            ],
            axis=2,
        )
        warehouses = self._solve_warehouses(levels, planets_idx, planet_axis, building_axis, net_per_hour, can_build)
        fields_needed: IntArray = np.asarray(levels.sum(axis=2) + warehouses.sum(axis=2), dtype=np.int64)
        planet_fits: BoolArray = np.asarray(
            (fields_needed <= self.free_fields[planets_idx]) & (warehouses <= self.top_warehouse_level).all(axis=2),
            dtype=bool,
        )
        outcome: dict[str, FloatArray | IntArray | BoolArray] = {
            "planet_limits": planet_limits,
            "planet_net_per_hour": net_per_hour,
            "planet_energy_produced": flows["energy_produced"],
            "planet_energy_used": flows["energy_used"],
            "planet_power_ratio": power_ratio,
            "planet_smelting_ratio": smelting_ratio,
            "planet_warehouse_levels": warehouses,
            "planet_fields_needed": fields_needed,
            "planet_fits": planet_fits,
            **({"planet_virtual_solar_energy": virtual_solar} if virtual_solar is not None else {}),
        }
        if self.has_external_loot and planets is None:
            attach_sim_external_totals(
                outcome,
                self.external_loot_per_hour,
                pig_iron_wanted=pig_iron_wanted,
                smelting_ratio=smelting_ratio,
                metal_cap=flows["metal"] * power_ratio,
                net_metal=net["metal"],
                cost_resources=self.cost_resources,
                ship_cost=self.ship_cost,
                hours_per_month=self.hours_per_month,
            )
        return outcome

    def empire_limits(self, outcome: Mapping[str, FloatArray | IntArray | BoolArray]) -> FloatArray:
        """Return ``(batch, limits)`` whole-empire ship limits including any external raid loot."""
        raw = outcome.get("empire_limits")
        if raw is not None:
            return np.asarray(raw, dtype=np.float64)
        return np.asarray(outcome["planet_limits"], dtype=np.float64).sum(axis=1)

    def empire_net_per_hour(self, outcome: Mapping[str, FloatArray | IntArray | BoolArray]) -> FloatArray:
        """Return ``(batch, 4)`` whole-empire net hourly resources including any external raid loot."""
        raw = outcome.get("empire_net_per_hour")
        if raw is not None:
            return np.asarray(raw, dtype=np.float64)
        return np.asarray(outcome["planet_net_per_hour"], dtype=np.float64).sum(axis=1)

    def ships_per_month(self, levels: IntArray) -> FloatArray:
        """Return bottleneck ships-per-month scalar for each batch element."""
        return np.asarray(self.empire_limits(self.simulate(levels)).min(axis=1), dtype=np.float64)

    def in_range(self, levels: IntArray, planets: Iterable[int] | None = None) -> BoolArray:
        """Return boolean mask of batch elements whose levels stay within ``[min_levels, max_levels]``."""
        planets_idx = self.planet_index(planets)
        return np.asarray(
            ((levels >= self.min_levels[planets_idx]) & (levels <= self.max_levels[planets_idx])).all(axis=(1, 2)),
            dtype=bool,
        )

    def is_feasible(self, levels: IntArray, planets: Iterable[int] | None = None) -> BoolArray:
        """Return boolean mask of batch elements that are both in range and fit planet fields/warehouses."""
        planets_idx = self.planet_index(planets)
        inside: IntArray = np.asarray(
            np.clip(levels, self.min_levels[planets_idx], self.max_levels[planets_idx]), dtype=np.int64
        )
        fits = np.asarray(self.simulate(inside, planets_idx)["planet_fits"], dtype=bool)
        return np.asarray(self.in_range(levels, planets_idx) & fits.all(axis=1), dtype=bool)


__all__ = [
    "EmpireProductionModel",
    "build_planet_plan",
    "build_planet_plans",
    "plan_research_levels",
    "upgrade_cost_table",
    "upgrade_cost_tables",
]
