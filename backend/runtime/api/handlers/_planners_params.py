"""Typed parameter dataclasses for non-browser planner and combat simulator `@command` handlers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

from backend.runtime.api.validation import FieldBounds


class _UnsetType:
    """Deterministic sentinel distinguishing omitted JSON keys from explicit `null`."""

    def __repr__(self) -> str:
        return "UNSET"


_UNSET: Final[_UnsetType] = _UnsetType()


@dataclass(frozen=True)
class PlannerJobsStatusParams:
    """Parameters for inspecting background Config Optimizer and AI-Planner jobs."""


@dataclass(frozen=True)
class ConfigOptimizerGetParams:
    """Parameters for reading active Config Optimizer state and recent run history."""

    limit: int = field(default=20, metadata={"bounds": FieldBounds(min_val=1, max_val=200)})


@dataclass(frozen=True)
class ConfigOptimizerSetSpecializationsParams:
    """Parameters for locking or clearing per-planet Config Optimizer specializations."""

    planet_specializations: object = None
    replace: object = False


@dataclass(frozen=True)
class ConfigOptimizerUpdatePlanetParams:
    """Parameters for manually overriding target buildings on a single Config Optimizer planet."""

    target_buildings: object = None
    slot: int | None = field(default=None, metadata={"bounds": FieldBounds(min_val=1, max_val=100)})
    planet_id: int | None = field(default=None, metadata={"bounds": FieldBounds(min_val=-1000, max_val=2**63 - 1)})
    coords: object = None
    fields_max_override: int | None = field(default=None, metadata={"bounds": FieldBounds(min_val=1, max_val=2000)})
    locked_specialization: object = None
    planet_name: object = None
    lock_for_ga: object = False
    auto_warehouses: object = False
    auto_replan_ai: object = True


@dataclass(frozen=True)
class ConfigOptimizerYearlyProjectionParams:
    """Parameters for computing multi-year ships/week ramp projection from active Config Optimizer."""

    horizon_years: object = 5


@dataclass(frozen=True)
class ConfigOptimizerRunParams:
    """Parameters for starting or synchronously running a Config Optimizer job."""

    params: object = None
    auto_replan_ai: object = True
    sync: object = False
    trigger_source: object = "manual"


@dataclass(frozen=True)
class ConfigOptimizerActivateRunParams:
    """Parameters for previewing (`dry_run=True` default) or activating a stored Config Optimizer run."""

    run_id: int = field(metadata={"bounds": FieldBounds(min_val=1, max_val=2**63 - 1)})
    dry_run: bool = True
    auto_replan_ai: bool = True
    sync: bool = False
    trigger_source: object = "manual_rollback"


@dataclass(frozen=True)
class AiPlannerGetParams:
    """Parameters for querying active AI-Planner timeline, graph, and adaptive execution status."""

    window_size: int = field(default=40, metadata={"bounds": FieldBounds(min_val=5, max_val=200)})
    week: int | None = field(default=None, metadata={"bounds": FieldBounds(min_val=1, max_val=520)})
    planet_id: object = None
    page: int = field(default=1, metadata={"bounds": FieldBounds(min_val=1, max_val=100_000)})
    page_size: int = field(default=50, metadata={"bounds": FieldBounds(min_val=5, max_val=500)})
    search: object = ""
    limit: int = field(default=20, metadata={"bounds": FieldBounds(min_val=1, max_val=200)})


@dataclass(frozen=True)
class AiPlannerRunParams:
    """Parameters for starting or synchronously running an AI-Planner job."""

    params: object = None
    sync: object = False
    refresh: object = False
    auto_run_config_if_missing: object = True
    trigger_source: object = "manual"


@dataclass(frozen=True)
class ResolveFieldConflictParams:
    """Parameters for resolving a pending field-capacity conflict (`demolish` or `keep_reserve`)."""

    conflict_key: object = None
    decision: object = None
    action: object = None
    sync: object = False
    candidate_building_key: object = None
    building_key: object = None


@dataclass(frozen=True)
class FleetPlannerGetParams:
    """Parameters for evaluating the Fleet & Attack Planner graph and spare ship budget."""

    config: object = None


@dataclass(frozen=True)
class SimulateCombatParams:
    """Parameters for running the 1:1 zero-rapidfire SpaceInvasion combat simulator."""

    attacker_ships: object = None
    defender_ships: object = None
    defender_defense: object = None
    defender_researches: object = None
    target_resources: object = None
    target_coords: object = None
    safety_margin: object = _UNSET


__all__ = [
    "_UNSET",
    "_UnsetType",
    "AiPlannerGetParams",
    "AiPlannerRunParams",
    "ConfigOptimizerActivateRunParams",
    "ConfigOptimizerGetParams",
    "ConfigOptimizerRunParams",
    "ConfigOptimizerSetSpecializationsParams",
    "ConfigOptimizerUpdatePlanetParams",
    "ConfigOptimizerYearlyProjectionParams",
    "FleetPlannerGetParams",
    "PlannerJobsStatusParams",
    "ResolveFieldConflictParams",
    "SimulateCombatParams",
]
