"""Shared catalog math and settings resolution for orbital Solar cells (``s9``) vs Fusion plant (``b5``)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
from typing import Protocol, runtime_checkable

from backend.core.catalog.coercion import safe_finite_float, safe_int
from backend.core.catalog.data_ships import SHIPS
from backend.core.catalog.formulas import (
    building_cost,
    building_energy_delta,
    interpolate_temp_value,
    spice_equivalent,
)

_RESOURCE_KEYS_4: tuple[str, str, str, str] = ("pig_iron", "metal", "kryptonite", "spice")


def _weighted_cost(cost: Mapping[str, int], resource_weights: Mapping[str, float]) -> float:
    return sum(
        max(0.0, float(cost.get(rk, 0))) * max(0.0, safe_finite_float(resource_weights.get(rk, 1.0), 1.0))
        for rk in _RESOURCE_KEYS_4
    )


SOLAR_CELL_ID = 9
SOLAR_CELL_KEY = "s9"
SOLAR_CELL_SLUG = "solar-cells"
FUSION_PLANT_ID = 5
FUSION_PLANT_KEY = "b5"
WEAPONS_FACTORY_ID = 9
WEAPONS_FACTORY_KEY = "b9"
ENERGY_TECH_KEY = "r2"
ENERGY_TECH_BONUS_PER_LEVEL = 0.01

VALID_SOLAR_CELLS_MODES: tuple[str, ...] = ("off", "trial", "all")
DEFAULT_SOLAR_CELLS_MODE = "off"
DEFAULT_SOLAR_CELLS_TRIAL_PLANET_ID = 0
DEFAULT_SOLAR_VS_FUSION_COST_RATIO = 0.5
DEFAULT_SOLAR_CELLS_MAX_PER_PLANET = 1000


@runtime_checkable
class SolarConfigLike(Protocol):
    """Typed protocol for strategy/runtime objects carrying solar-cell configuration fields."""

    solar_cells_mode: str
    solar_cells_trial_planet_id: int
    solar_vs_fusion_cost_ratio: float
    solar_cells_max_per_planet: int


@dataclass(frozen=True, slots=True)
class SolarSettings:
    """Normalized solar-cell decision configuration."""

    mode: str = DEFAULT_SOLAR_CELLS_MODE
    trial_planet_id: int = DEFAULT_SOLAR_CELLS_TRIAL_PLANET_ID
    vs_fusion_cost_ratio: float = DEFAULT_SOLAR_VS_FUSION_COST_RATIO
    max_per_planet: int = DEFAULT_SOLAR_CELLS_MAX_PER_PLANET


@dataclass(frozen=True, slots=True)
class SolarVsFusionComparison:
    """Spice-equivalent comparison between orbital Solar cells and the next Fusion plant level."""

    next_fusion_level: int
    energy_tech_level: int
    fusion_energy_delta: float
    fusion_cost_spice_eq: float
    cell_energy: float
    cells_for_fusion: int
    cells_needed: int
    unlock_cost_spice_eq: float
    solar_cost_for_fusion: float
    solar_cost_for_needed: float
    cost_ratio: float
    vs_fusion_cost_ratio: float
    include_weapons_factory_unlock: bool
    solar_wins: bool


def normalize_solar_cells_mode(value: object) -> str:
    """Normalize ``solar_cells_mode`` into ``off``, ``trial``, or ``all``."""
    raw = str(value or DEFAULT_SOLAR_CELLS_MODE).strip().lower()
    if raw in VALID_SOLAR_CELLS_MODES:
        return raw
    return DEFAULT_SOLAR_CELLS_MODE


def resolve_solar_params(source: object = None, **overrides: object) -> SolarSettings:
    """Extract and clamp solar-cell settings from a config object, mapping, or overrides."""
    mode = DEFAULT_SOLAR_CELLS_MODE
    trial_planet_id = DEFAULT_SOLAR_CELLS_TRIAL_PLANET_ID
    ratio = DEFAULT_SOLAR_VS_FUSION_COST_RATIO
    max_per_planet = DEFAULT_SOLAR_CELLS_MAX_PER_PLANET

    if isinstance(source, SolarSettings):
        mode = source.mode
        trial_planet_id = source.trial_planet_id
        ratio = source.vs_fusion_cost_ratio
        max_per_planet = source.max_per_planet
    elif isinstance(source, Mapping):
        if "solar_cells_mode" in source:
            mode = normalize_solar_cells_mode(source.get("solar_cells_mode"))
        if "solar_cells_trial_planet_id" in source:
            trial_planet_id = safe_int(source.get("solar_cells_trial_planet_id"), trial_planet_id)
        if "solar_vs_fusion_cost_ratio" in source:
            ratio = safe_finite_float(source.get("solar_vs_fusion_cost_ratio"), ratio)
        if "solar_cells_max_per_planet" in source:
            max_per_planet = safe_int(source.get("solar_cells_max_per_planet"), max_per_planet)
    elif isinstance(source, SolarConfigLike):
        mode = normalize_solar_cells_mode(source.solar_cells_mode)
        trial_planet_id = safe_int(source.solar_cells_trial_planet_id, trial_planet_id)
        ratio = safe_finite_float(source.solar_vs_fusion_cost_ratio, ratio)
        max_per_planet = safe_int(source.solar_cells_max_per_planet, max_per_planet)

    if "solar_cells_mode" in overrides:
        mode = normalize_solar_cells_mode(overrides["solar_cells_mode"])
    if "solar_cells_trial_planet_id" in overrides:
        trial_planet_id = safe_int(overrides["solar_cells_trial_planet_id"], trial_planet_id)
    if "solar_vs_fusion_cost_ratio" in overrides:
        ratio = safe_finite_float(overrides["solar_vs_fusion_cost_ratio"], ratio)
    if "solar_cells_max_per_planet" in overrides:
        max_per_planet = safe_int(overrides["solar_cells_max_per_planet"], max_per_planet)

    return SolarSettings(
        mode=normalize_solar_cells_mode(mode),
        trial_planet_id=max(0, int(trial_planet_id)),
        vs_fusion_cost_ratio=max(0.05, min(5.0, float(ratio))),
        max_per_planet=max(0, min(100_000, int(max_per_planet))),
    )


def solar_cells_planet_enabled(settings_or_source: object, planet_id: int) -> bool:
    """Return True when cost-compared solar cells are enabled on ``planet_id``."""
    settings = (
        settings_or_source
        if isinstance(settings_or_source, SolarSettings)
        else resolve_solar_params(settings_or_source)
    )
    if settings.mode == "all":
        return True
    if settings.mode == "trial":
        pid = max(0, safe_int(planet_id, 0))
        return pid > 0 and pid == settings.trial_planet_id
    return False


def solar_cell_cost() -> dict[str, int]:
    """Return per-unit resource cost dictionary for one Solar cell (``s9``)."""
    raw = SHIPS[SOLAR_CELL_SLUG].get("base_cost", {})
    if not isinstance(raw, Mapping):
        return {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0}
    return {
        "pig_iron": max(0, safe_int(raw.get("pig_iron"), 0)),
        "metal": max(0, safe_int(raw.get("metal"), 0)),
        "kryptonite": max(0, safe_int(raw.get("kryptonite"), 0)),
        "spice": max(0, safe_int(raw.get("spice"), 0)),
    }


def solar_cell_spice_eq() -> float:
    """Merchant-weighted Spice-equivalent cost of one Solar cell (``s9``)."""
    return float(spice_equivalent(solar_cell_cost()))


def weapons_factory_unlock_cost() -> dict[str, int]:
    """Resource cost dictionary for Weapons factory level 1 (``b9``)."""
    return building_cost(WEAPONS_FACTORY_ID, 1)


def solar_cell_energy_per_unit(temperature_c: int | float, energy_tech_level: int = 0) -> float:
    """Energy output of one Solar cell at ``temperature_c`` scaled by Energy tech ``r2``."""
    raw_table = SHIPS[SOLAR_CELL_SLUG].get("solar_cell_energy_by_temp", {})
    table: dict[int, int] = (
        {safe_int(k, 0): safe_int(v, 0) for k, v in raw_table.items()} if isinstance(raw_table, Mapping) else {}
    )
    base_energy = float(interpolate_temp_value(table, float(temperature_c)))
    tech_lvl = max(0, min(200, safe_int(energy_tech_level, 0)))
    if tech_lvl == 0:
        return base_energy
    return base_energy * (1.0 + ENERGY_TECH_BONUS_PER_LEVEL * float(tech_lvl))


def compare_solar_vs_fusion(
    temperature_c: int | float,
    current_fusion_level: int,
    energy_tech_level: int = 0,
    *,
    vs_fusion_cost_ratio: float = DEFAULT_SOLAR_VS_FUSION_COST_RATIO,
    include_weapons_factory_unlock: bool = False,
    energy_needed: float | None = None,
    resource_weights: Mapping[str, float] | None = None,
    fusion_extra_cost: float = 0.0,
) -> SolarVsFusionComparison:
    """Compare Solar cells (``s9``) vs next Fusion plant by Merchant Spice-eq (or weighted value when given)."""
    next_fusion_level = max(1, safe_int(current_fusion_level, 0) + 1)
    tech_lvl = max(0, min(200, safe_int(energy_tech_level, 0)))
    energy_mult = 1.0 + ENERGY_TECH_BONUS_PER_LEVEL * float(tech_lvl)
    fusion_energy_delta = float(max(0, building_energy_delta(FUSION_PLANT_ID, next_fusion_level))) * energy_mult
    b5_raw = building_cost(FUSION_PLANT_ID, next_fusion_level)
    wf_raw = weapons_factory_unlock_cost()
    s9_raw = solar_cell_cost()
    extra_f = max(0.0, safe_finite_float(fusion_extra_cost, 0.0))
    if resource_weights is not None:
        fusion_cost = _weighted_cost(b5_raw, resource_weights) + extra_f
        unlock_cost = _weighted_cost(wf_raw, resource_weights) if include_weapons_factory_unlock else 0.0
        unit_cost_val = _weighted_cost(s9_raw, resource_weights)
    else:
        fusion_cost = float(spice_equivalent(b5_raw)) + extra_f
        unlock_cost = float(spice_equivalent(wf_raw)) if include_weapons_factory_unlock else 0.0
        unit_cost_val = solar_cell_spice_eq()
    cell_energy = solar_cell_energy_per_unit(temperature_c, tech_lvl)

    if cell_energy > 0.0 and fusion_energy_delta > 0.0:
        cells_for_fusion = max(1, math.ceil(max(0.0, fusion_energy_delta / cell_energy - 1e-9)))
    else:
        cells_for_fusion = 0

    solar_cost_for_fusion = float(cells_for_fusion) * unit_cost_val + unlock_cost

    if energy_needed is None:
        cells_needed = cells_for_fusion
    else:
        needed_val = max(0.0, safe_finite_float(energy_needed, 0.0))
        if needed_val <= 0.0 or cell_energy <= 0.0:
            cells_needed = 0
        else:
            cells_needed = max(1, math.ceil(max(0.0, needed_val / cell_energy - 1e-9)))
    solar_cost_for_needed = float(cells_needed) * unit_cost_val + unlock_cost

    cost_ratio = solar_cost_for_fusion / fusion_cost if (fusion_cost > 0.0 and cells_for_fusion > 0) else math.inf
    ratio_limit = max(0.0, min(10.0, safe_finite_float(vs_fusion_cost_ratio, DEFAULT_SOLAR_VS_FUSION_COST_RATIO)))
    solar_wins = cell_energy > 0.0 and fusion_energy_delta > 0.0 and fusion_cost > 0.0 and cost_ratio <= ratio_limit
    return SolarVsFusionComparison(
        next_fusion_level=next_fusion_level,
        energy_tech_level=tech_lvl,
        fusion_energy_delta=fusion_energy_delta,
        fusion_cost_spice_eq=fusion_cost,
        cell_energy=cell_energy,
        cells_for_fusion=cells_for_fusion,
        cells_needed=cells_needed,
        unlock_cost_spice_eq=unlock_cost,
        solar_cost_for_fusion=solar_cost_for_fusion,
        solar_cost_for_needed=solar_cost_for_needed,
        cost_ratio=cost_ratio,
        vs_fusion_cost_ratio=ratio_limit,
        include_weapons_factory_unlock=bool(include_weapons_factory_unlock),
        solar_wins=solar_wins,
    )


def solar_crossover_fusion_level(
    temperature_c: int | float,
    energy_tech_level: int = 0,
    *,
    vs_fusion_cost_ratio: float = DEFAULT_SOLAR_VS_FUSION_COST_RATIO,
    include_weapons_factory_unlock: bool = False,
    min_fusion_level: int = 1,
    max_fusion_level: int = 60,
    resource_weights: Mapping[str, float] | None = None,
) -> int | None:
    """Return the first Fusion plant level where Solar cells beat Fusion under ``vs_fusion_cost_ratio``."""
    start = max(1, int(min_fusion_level))
    end = max(start, min(100, int(max_fusion_level)))
    for target_lvl in range(start, end + 1):
        cmp = compare_solar_vs_fusion(
            temperature_c,
            target_lvl - 1,
            energy_tech_level,
            vs_fusion_cost_ratio=vs_fusion_cost_ratio,
            include_weapons_factory_unlock=include_weapons_factory_unlock,
            resource_weights=resource_weights,
        )
        if cmp.solar_wins:
            return target_lvl
    return None


def _fmt_compact_spice(amount: float) -> str:
    val = max(0, round(safe_finite_float(amount, 0.0)))
    if val >= 1_000_000:
        return f"{val / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M"
    if val >= 10_000:
        return f"{round(val / 1_000)}k"
    if val >= 1_000:
        return f"{val / 1_000:.1f}".rstrip("0").rstrip(".") + "k"
    return str(val)


def solar_advantage_reason(
    cmp: SolarVsFusionComparison,
    *,
    cells: int | None = None,
) -> str:
    """Format a concrete Spice-equivalent justification string for ordering Solar cells."""
    count = cmp.cells_needed if cells is None else max(1, int(cells))
    energy_gain = round(float(count) * cmp.cell_energy)
    solar_cost = float(count) * solar_cell_spice_eq() + cmp.unlock_cost_spice_eq
    energy_mult = 1.0 + ENERGY_TECH_BONUS_PER_LEVEL * float(cmp.energy_tech_level)

    fusion_cost = cmp.fusion_cost_spice_eq
    covered_energy = cmp.fusion_energy_delta
    end_lvl = cmp.next_fusion_level
    target_energy = float(count) * cmp.cell_energy
    while covered_energy + 1e-9 < target_energy and end_lvl < 100:
        end_lvl += 1
        fusion_cost += float(spice_equivalent(building_cost(FUSION_PLANT_ID, end_lvl)))
        covered_energy += float(max(0, building_energy_delta(FUSION_PLANT_ID, end_lvl))) * energy_mult

    fusion_label = (
        f"Fusion plant {cmp.next_fusion_level}"
        if end_lvl == cmp.next_fusion_level
        else f"Fusion plant {cmp.next_fusion_level}-{end_lvl}"
    )
    unlock_note = ", incl. b9 1" if cmp.include_weapons_factory_unlock else ""
    unit_word = "Solar cell" if count == 1 else "Solar cells"
    return (
        f"{count} {unit_word} (+{energy_gain:,} energy{unlock_note}) instead of {fusion_label}: "
        f"{_fmt_compact_spice(solar_cost)} vs {_fmt_compact_spice(fusion_cost)} Spice-eq"
    )


def solar_settings_effective_key(raw: object) -> tuple[str, int, float, int]:
    """Return canonical drift-comparison key ignoring disabled trial/ratio/cap parameters."""
    solar = resolve_solar_params(raw)
    if solar.mode == "off":
        return ("off", 0, 0.5, 1000)
    return (
        solar.mode,
        solar.trial_planet_id if solar.mode == "trial" else 0,
        round(float(solar.vs_fusion_cost_ratio), 6),
        int(solar.max_per_planet),
    )
