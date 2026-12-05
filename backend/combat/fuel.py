"""Combat-layer re-export of canonical `backend.core.escape_fuel` guards."""

from __future__ import annotations

from backend.core.escape_fuel import (
    DEFAULT_ESCAPE_FUEL_LOOKAHEAD_MINUTES,
    DEFAULT_ESCAPE_FUEL_PAD_FLOOR_SPICE,
    ESCAPE_FUEL_LOOKAHEAD_META_KEY,
    ESCAPE_FUEL_PAD_FLOOR_META_KEY,
    ESCAPE_FUEL_PAD_MULTIPLIER,
    RAID_COLONY_ESCAPE_FUEL_PAD_FLOOR_SPICE,
    EscapeFuelFloorBreakdown,
    collect_due_to_land_fleet_cohorts,
    compute_planet_escape_fuel_floor,
    estimate_escape_fuel_spice,
    is_raid_colony_planet,
    resolve_escape_fuel_settings,
    resolve_pad_fuel_floor_spice,
)

__all__ = [
    "DEFAULT_ESCAPE_FUEL_LOOKAHEAD_MINUTES",
    "DEFAULT_ESCAPE_FUEL_PAD_FLOOR_SPICE",
    "ESCAPE_FUEL_LOOKAHEAD_META_KEY",
    "ESCAPE_FUEL_PAD_FLOOR_META_KEY",
    "ESCAPE_FUEL_PAD_MULTIPLIER",
    "RAID_COLONY_ESCAPE_FUEL_PAD_FLOOR_SPICE",
    "EscapeFuelFloorBreakdown",
    "collect_due_to_land_fleet_cohorts",
    "compute_planet_escape_fuel_floor",
    "estimate_escape_fuel_spice",
    "is_raid_colony_planet",
    "resolve_escape_fuel_settings",
    "resolve_pad_fuel_floor_spice",
]
