"""Starbase colony-to-hub P2 `STATION` gather planner (s16-only, 2h cooldown, queue-free)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import time
from typing import Protocol, runtime_checkable

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import is_hostile_attack_alert
from backend.core.model import FleetAlert, PlannedAction, Resources, normalize_planet_type
from backend.planner._starbase_counts import (
    BLACK_HOLE_KEY,
    BLACK_HOLE_REQUIRED_LEVEL,
    STARBASE_GATHER_COOLDOWN_S,
    STARBASE_PROGRAM_PREFIX,
    STARBASE_SHIP_KEY,
    WEAPONS_FACTORY_ID,
    _PlanetProto,
    _StateProto,
    cfg_bool,
    cfg_int,
    count_planet_queued_starbases,
    has_outbound_starbase_station,
    planet_has_queued_shipyard,
    program_unlock_active,
    select_hub_planet,
    starbase_counts,
    starbase_station_cooldowns_from_state,
    starbases_ordered_in_ledger,
)


@runtime_checkable
class _FleetAlertsStateProto(Protocol):
    fleet_alerts: Sequence[FleetAlert]


@runtime_checkable
class _GatherTimestampStateProto(Protocol):
    timestamp: float


def _resolve_now_ts(state: object, now_ts: float | None) -> float:
    if now_ts is not None:
        val = coerce_finite_float(now_ts, 0.0)
        if val > 0.0:
            return val
    if isinstance(state, _GatherTimestampStateProto):
        val = coerce_finite_float(state.timestamp, 0.0)
        if val > 0.0:
            return val
    return time.time()


def _cooldown_map(state: object, explicit: Mapping[int, float] | None) -> dict[int, float]:
    merged = starbase_station_cooldowns_from_state(state)
    if isinstance(explicit, Mapping):
        for k, v in explicit.items():
            pid = coerce_int(k, 0)
            ts = coerce_finite_float(v, 0.0)
            if pid > 0 and ts > 0.0 and ts > merged.get(pid, 0.0):
                merged[pid] = ts
    return merged


def _planet_coords_key(planet: _PlanetProto) -> str:
    return normalize_coords(str(planet.coords or "")) or str(planet.coords or "").strip()


def plan_starbase_gather_actions(
    state: _StateProto,
    config: object | None,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
    station_cooldowns: Mapping[int, float] | None = None,
) -> list[PlannedAction]:
    """Emit P2 `STATION` gather actions moving finished `s16` starbases from colonies to the hub."""
    if not program_unlock_active(state, config):
        return []
    if not cfg_bool(config, "starbase_station_to_hub_enabled", True):
        return []
    if not cfg_bool(config, "allow_transport", False) or not cfg_bool(config, "allow_multi_planet", True):
        return []
    r15 = max(0, coerce_int((state.researches or {}).get(BLACK_HOLE_KEY, 0), 0))
    if r15 < BLACK_HOLE_REQUIRED_LEVEL:
        return []
    if isinstance(state, _FleetAlertsStateProto) and any(
        is_hostile_attack_alert(fa) for fa in (state.fleet_alerts or ())
    ):
        return []
    hub = select_hub_planet(state)
    if hub is None:
        return []
    norm_hub = _planet_coords_key(hub)
    if not norm_hub:
        return []

    hub_pid = int(hub.planet_id)
    planned_station_pids = {int(a.planet_id) for a in existing_plan if a.kind == "STATION" and int(a.planet_id) > 0}
    ref_now = _resolve_now_ts(state, now_ts)
    cooldowns = _cooldown_map(state, station_cooldowns)

    out: list[PlannedAction] = []
    for col in state.planets or ():
        if normalize_planet_type(col) != "normal":
            continue
        col_pid = int(col.planet_id)
        if col_pid == hub_pid or col_pid in planned_station_pids:
            continue
        docked_s16 = max(0, coerce_int((col.ships or {}).get(STARBASE_SHIP_KEY, 0), 0))
        if docked_s16 <= 0:
            continue
        if count_planet_queued_starbases(state, col, now_ts=ref_now) > 0:
            continue
        if has_outbound_starbase_station(state, col, hub):
            continue
        last_ts = cooldowns.get(col_pid, 0.0)
        if last_ts > 0.0 and (ref_now - last_ts) < STARBASE_GATHER_COOLDOWN_S:
            continue
        col_coords = _planet_coords_key(col) or str(col.coords or "")
        out.append(
            PlannedAction(
                priority="P2",
                kind="STATION",
                planet_id=col_pid,
                planet_coords=col_coords,
                target_id=hub_pid,
                target_level=docked_s16,
                target_name=f"Station -> {norm_hub} [{docked_s16}x {STARBASE_SHIP_KEY}]",
                cost=Resources(),
                missing=Resources(),
                reason=f"{STARBASE_PROGRAM_PREFIX} gather {docked_s16} Imperial starbase(s) to hub [{norm_hub}]",
                executable_now=True,
            )
        )
    return out


def idle_colony_shipyard_pids(
    state: _StateProto,
    config: object | None,
    *,
    hub_pid: int,
    now_ts: float | None = None,
) -> set[int]:
    """Return IDs of idle `b9 >= min_wf` non-hub colonies eligible to reserve `1x s16` locally."""
    if not cfg_bool(config, "starbase_colony_shipyards_enabled", True):
        return set()
    if not cfg_bool(config, "starbase_sink_enabled", True) or not cfg_bool(config, "allow_shipyard", True):
        return set()
    r15 = max(0, coerce_int((state.researches or {}).get(BLACK_HOLE_KEY, 0), 0))
    if r15 < BLACK_HOLE_REQUIRED_LEVEL:
        return set()
    first_sq = cfg_int(config, "starbase_first_squadron", 3, min_val=0)
    if max(sum(starbase_counts(state, now_ts=now_ts)), starbases_ordered_in_ledger(state, now_ts=now_ts)) < first_sq:
        return set()
    min_wf = cfg_int(config, "starbase_min_weapons_factory_level", 13, min_val=1)
    cols = [
        p
        for p in state.planets or ()
        if int(p.planet_id) != int(hub_pid)
        and normalize_planet_type(p) == "normal"
        and max(0, coerce_int(p.building_level(WEAPONS_FACTORY_ID), 0)) >= min_wf
    ]
    cols.sort(key=lambda p: int(p.planet_id))
    max_ship = cfg_int(config, "starbase_shipyard_max_planets", 0, min_val=0)
    if max_ship > 0:
        cols = cols[: max(0, max_ship - 1)]
    return {int(p.planet_id) for p in cols if not planet_has_queued_shipyard(state, p, now_ts=now_ts)}


__all__ = ["idle_colony_shipyard_pids", "plan_starbase_gather_actions"]
