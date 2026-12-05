"""Dedicated `[RK]` raid-colony `b7`/`b10` staging target emitter (strictly excluding forbidden buildings)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol, runtime_checkable

from backend.combat.specs import (
    raid_colony_allowance_for_specs,
    raid_colony_allowance_from_internal_specs,
)
from backend.core import catalog as game_data
from backend.core.coercion import coerce_int
from backend.core.model import (
    RAID_COLONY_FORBIDDEN_BUILDINGS,
    is_building_allowed_on_planet_type,
    normalize_planet_type,
)
from backend.planner.config_optimizer._protocols import PlanetLike
from backend.planner.config_optimizer.catalog_math import catalog_top_level
from backend.planner.config_optimizer.tech_graph import building_upgrade_cost_spice_eq

RK_STAGING_BUILDING_KEYS: tuple[str, str] = ("b7", "b10")
RK_DEFAULT_B7_TARGET: int = 12
RK_DEFAULT_B10_TARGET: int = 12
RK_MIN_STAGING_B7: int = 10


@runtime_checkable
class _HasSpecsLike(Protocol):
    @property
    def specs(self) -> object: ...


@runtime_checkable
class _HasRaidStatsLike(Protocol):
    @property
    def raid_stats(self) -> object: ...


@runtime_checkable
class _HasPlanetsLike(Protocol):
    @property
    def planets(self) -> object: ...


def is_raid_colony_planet(planet: PlanetLike) -> bool:
    """Return True when ``planet`` is an owned raid colony (``planet_type == 'raid'`` or ``[rk]`` name marker)."""
    if normalize_planet_type(planet.planet_type) == "raid":
        return True
    return "[rk]" in str(planet.name or "").strip().lower()


def resolve_raid_colony_allowance(state: object | None) -> int | None:
    """Resolve Fleeter raid-colony cap (``0..3``) from ``state.specs`` or ``state.raid_stats['internal_specs']``."""
    if state is None:
        return None
    specs = state.specs if isinstance(state, _HasSpecsLike) else None
    if isinstance(specs, Mapping):
        allowance = raid_colony_allowance_for_specs(specs)
        if allowance is not None:
            return allowance
    rs = state.raid_stats if isinstance(state, _HasRaidStatsLike) else None
    if isinstance(rs, Mapping):
        raw_is = rs.get("internal_specs")
        if isinstance(raw_is, Mapping):
            allowance = raid_colony_allowance_from_internal_specs(raw_is)
            if allowance is not None:
                return allowance
            raw_tiers = raw_is.get("tiers")
            if isinstance(raw_tiers, Mapping):
                return raid_colony_allowance_for_specs(raw_tiers)
    return None


def _building_display_name(bkey: str) -> str:
    bid = int(bkey[1:])
    info = game_data.BUILDING_BY_ID.get(bid)
    if isinstance(info, Mapping) and info.get("name"):
        return str(info["name"])
    return bkey


def _plan_rk_b7_b10_levels(
    cur_b7: int,
    cur_b10: int,
    *,
    fields_max: int,
    other_used_fields: int,
) -> tuple[int, int]:
    """Select legal ``(b7, b10)`` staging targets honoring current floors and ``fields_max`` when known."""
    top_b7 = catalog_top_level("b7")
    top_b10 = catalog_top_level("b10")
    want_b7 = min(top_b7, max(cur_b7, RK_DEFAULT_B7_TARGET))
    want_b10 = min(top_b10, max(cur_b10, RK_DEFAULT_B10_TARGET))
    if fields_max <= 0:
        return want_b7, want_b10

    avail = max(cur_b7 + cur_b10, int(fields_max) - max(0, int(other_used_fields)))
    if want_b7 + want_b10 <= avail:
        return want_b7, want_b10

    # Fit within smaller [RK] field caps: keep b7 >= 10 when possible and prioritize b10 fleet slots.
    floor_b7 = min(top_b7, max(cur_b7, min(RK_MIN_STAGING_B7, avail - cur_b10)))
    tgt_b10 = min(top_b10, max(cur_b10, min(RK_DEFAULT_B10_TARGET, avail - floor_b7)))
    tgt_b7 = min(top_b7, max(cur_b7, min(RK_DEFAULT_B7_TARGET, avail - tgt_b10)))
    return tgt_b7, tgt_b10


def _build_rk_target_record(
    *,
    slot_index: int,
    planet_id: int,
    coords: str,
    name: str,
    status: str,
    fields_max: int,
    built_buildings: Mapping[str, int],
    allowance: int | None,
) -> dict[str, object]:
    cur_b7 = max(0, coerce_int(built_buildings.get("b7", 0), 0))
    cur_b10 = max(0, coerce_int(built_buildings.get("b10", 0), 0))
    other_used = sum(
        max(0, coerce_int(lvl, 0)) for bk, lvl in built_buildings.items() if bk not in RK_STAGING_BUILDING_KEYS
    )
    tgt_b7, tgt_b10 = _plan_rk_b7_b10_levels(cur_b7, cur_b10, fields_max=fields_max, other_used_fields=other_used)
    chosen = {"b7": tgt_b7, "b10": tgt_b10}
    built_pair = {"b7": cur_b7, "b10": cur_b10}

    building_rows: list[dict[str, object]] = []
    upgrade_total = 0.0
    cum_total = 0.0
    for bkey in RK_STAGING_BUILDING_KEYS:
        bid = int(bkey[1:])
        if bid in RAID_COLONY_FORBIDDEN_BUILDINGS or not is_building_allowed_on_planet_type("raid", bid):
            continue
        b_cur = built_pair[bkey]
        b_tgt = chosen[bkey]
        up_sp = round(building_upgrade_cost_spice_eq(bkey, b_cur, b_tgt), 2)
        cum_sp = round(building_upgrade_cost_spice_eq(bkey, 0, b_tgt), 2)
        upgrade_total += up_sp
        cum_total += cum_sp
        building_rows.append(
            {
                "key": bkey,
                "name": _building_display_name(bkey),
                "built_level": b_cur,
                "target_level": b_tgt,
                "levels_to_build": max(0, b_tgt - b_cur),
                "upgrade_cost_spice_eq": up_sp,
                "cumulative_cost_spice_eq": cum_sp,
            }
        )

    return {
        "slot_index": int(slot_index),
        "planet_id": int(planet_id),
        "coords": str(coords),
        "name": str(name or coords),
        "planet_type": "raid",
        "status": status,
        "fields_max": int(max(0, fields_max)),
        "raid_colony_allowance": allowance,
        "built_buildings": built_pair,
        "target_buildings": {row["key"]: row["target_level"] for row in building_rows},
        "current_fleet_slots": 1 + cur_b10,
        "target_fleet_slots": 1 + tgt_b10,
        "upgrade_cost_spice_eq": round(upgrade_total, 2),
        "cumulative_cost_spice_eq": round(cum_total, 2),
        "buildings": building_rows,
    }


def build_raid_colony_targets(state: object | None) -> list[dict[str, object]]:
    """Build legal ``b7``/``b10`` staging targets for owned ``[RK]`` colonies and open Fleeter ``[RK]`` slots."""
    if state is None:
        return []
    raw_planets = state.planets if isinstance(state, _HasPlanetsLike) else None
    planets: Sequence[PlanetLike] = raw_planets if isinstance(raw_planets, Sequence) else ()
    owned_rk = [p for p in planets if is_raid_colony_planet(p)]
    allowance = resolve_raid_colony_allowance(state)
    if not owned_rk and (allowance is None or allowance <= 0):
        return []

    targets: list[dict[str, object]] = []
    for idx, planet in enumerate(owned_rk, start=1):
        blds = {str(k): max(0, coerce_int(v, 0)) for k, v in (planet.buildings or {}).items()}
        targets.append(
            _build_rk_target_record(
                slot_index=idx,
                planet_id=int(planet.planet_id),
                coords=str(planet.coords or ""),
                name=str(planet.name or planet.coords or f"[RK] Slot {idx}"),
                status="colonized",
                fields_max=max(0, coerce_int(planet.fields_max, 0)),
                built_buildings=blds,
                allowance=allowance,
            )
        )

    if allowance is not None and allowance > len(owned_rk):
        for slot_idx in range(len(owned_rk) + 1, allowance + 1):
            targets.append(
                _build_rk_target_record(
                    slot_index=slot_idx,
                    planet_id=-slot_idx,
                    coords=f"RK_SLOT:{slot_idx:02d}",
                    name=f"[RK] Planned Raid Colony {slot_idx}",
                    status="available_slot",
                    fields_max=0,
                    built_buildings={},
                    allowance=allowance,
                )
            )
    return targets


def attach_raid_colony_targets(result: dict[str, object], state: object | None) -> None:
    """Attach additive ``raid_colony_targets`` onto an optimizer result when ``[RK]`` planets or slots exist."""
    targets = build_raid_colony_targets(state)
    if targets:
        result["raid_colony_targets"] = targets


__all__ = [
    "RK_DEFAULT_B7_TARGET",
    "RK_DEFAULT_B10_TARGET",
    "RK_STAGING_BUILDING_KEYS",
    "attach_raid_colony_targets",
    "build_raid_colony_targets",
    "is_raid_colony_planet",
    "resolve_raid_colony_allowance",
]
