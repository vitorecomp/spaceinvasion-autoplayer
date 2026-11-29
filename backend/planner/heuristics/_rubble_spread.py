"""Rubblefields dynamic Hub recycler surplus spread to colonies by free slot-hours (`recycler-spread`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import estimate_fleet_flight_seconds, estimate_resource_per_hour, normalize_coords
from backend.combat.slot_yardstick import SlotYardstickSnapshot
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text
from backend.core.event_rules import resolve_rubblefields_event_state
from backend.core.hostile_alerts import effective_non_escape_slots
from backend.core.hub_drain import HUB_SURPLUS_DRAIN_MIN_S11
from backend.core.model import GameState, PlanetState, classify_queue_mission, is_in_flight_fleet_job
from backend.planner._starbase_counts import select_hub_planet
from backend.planner.heuristics._common import _parse_gal_sys_pos, _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._fleet_slot_limits import fleet_slot_limit
from backend.planner.heuristics._rubble_fleet_avail import effective_recycler_reserve
from backend.planner.heuristics._station_rules import donor_keep_min_s11, planet_rec_count, round_trip_inflight_s11

DEFAULT_RUBBLE_SPREAD_WAVE_S11: int = 150
RUBBLE_SPREAD_COOLDOWN_SECONDS: float = 3600.0
OWN_DEBRIS_PRIORITY_MIN: int = 1_000_000
NON_MEGA_FIELD_MIN_RES: int = 500_000
NON_MEGA_FIELD_MAX_RES: int = 6_000_000
RUBBLE_SPREAD_WAVE_MIN: int = 20
RUBBLE_SPREAD_WAVE_MAX: int = 200


def _target_debris_total(raw: Mapping[str, object]) -> int:
    return sum(
        max(0, _safe_strategy_int(raw.get(k, 0), 0))
        for k in ("debris_pig_iron", "debris_metal", "debris_kryptonite", "debris_spice")
    )


def _extract_galaxy_num(coords: str) -> int | None:
    parsed = _parse_gal_sys_pos(coords)
    return parsed[0] if parsed is not None else None


def own_planet_debris_by_pid(state: GameState) -> dict[int, int]:
    """Return known orbital debris total on each owned non-raid planet (`raid_targets` + galaxy cache)."""
    coords_to_pids: dict[str, list[int]] = {}
    for p in state.planets or ():
        nc = normalize_coords(_safe_strategy_str(p.coords))
        if nc:
            coords_to_pids.setdefault(nc, []).append(int(p.planet_id))
    out: dict[int, int] = {}
    for raw in state.raid_targets or ():
        if not isinstance(raw, Mapping):
            continue
        nc = normalize_coords(_safe_strategy_str(raw.get("coords", "")))
        if nc not in coords_to_pids:
            continue
        deb = _target_debris_total(raw)
        if deb > 0:
            for pid in coords_to_pids[nc]:
                out[pid] = max(out.get(pid, 0), deb)
    rs = getattr(state, "raid_stats", None)
    raw_meta = rs.get("galaxy_debris_amounts") if isinstance(rs, Mapping) else None
    if isinstance(raw_meta, Mapping):
        for raw_c, raw_val in raw_meta.items():
            nc = normalize_coords(_safe_strategy_str(raw_c))
            if nc not in coords_to_pids:
                continue
            deb = (
                _target_debris_total(raw_val)
                if isinstance(raw_val, Mapping)
                else max(0, _safe_strategy_int(raw_val, 0))
            )
            if deb > 0:
                for pid in coords_to_pids[nc]:
                    out[pid] = max(out.get(pid, 0), deb)
    return out


def _has_yardstick_ready_debris(state: GameState, *, r_hi: float) -> bool:
    miner_spec = max(0, _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0))
    donors = [p for p in (state.planets or ()) if planet_rec_count(p) >= 4]
    if not donors:
        return False
    for raw in state.raid_targets or ():
        if not isinstance(raw, Mapping):
            continue
        deb = _target_debris_total(raw)
        if deb < NON_MEGA_FIELD_MIN_RES:
            continue
        nc = normalize_coords(_safe_strategy_str(raw.get("coords", "")))
        if not nc:
            continue
        for p in donors:
            qty = min(planet_rec_count(p), DEFAULT_RUBBLE_SPREAD_WAVE_S11)
            cap = fleet_cargo_capacity({"s11": qty}, miner_spec_level=miner_spec)
            rt_s = estimate_fleet_flight_seconds(
                p.coords, nc, {"s11": qty}, researches=state.researches, round_trip=True
            )
            if estimate_resource_per_hour(min(deb, cap), rt_s) >= r_hi:
                return True
    return False


def is_rubble_spread_active(
    state: GameState,
    cfg: StrategyConfig,
    *,
    ready_rubble: Mapping[int, float] | None = None,
    yardstick: SlotYardstickSnapshot | None = None,
    own_debris: Mapping[int, int] | None = None,
    now_ts: float | None = None,
) -> bool:
    """Return True during Rubblefields event week or when the yardstick sees ready high-yield rubble."""
    ev = resolve_rubblefields_event_state(state, cfg, now_ts=now_ts)
    if bool(ev.get("active")):
        return True
    if not bool(getattr(cfg, "slot_yardstick_enabled", True)):
        return False
    r_hi = yardstick.empire.R_hi if yardstick is not None else None
    if r_hi is None or r_hi <= 0.0:
        return False
    own_map = own_debris if own_debris is not None else own_planet_debris_by_pid(state)
    if bool(ready_rubble) or any(amt >= OWN_DEBRIS_PRIORITY_MIN for amt in own_map.values()):
        return True
    return _has_yardstick_ready_debris(state, r_hi=r_hi)


def resolve_rubble_spread_target_s11(state: GameState, *, hub_planet: PlanetState | None = None) -> int:
    """Return 1-wave `s11` target per colony from non-mega Gal-2 `raid_targets` (~140-150 fallback 150)."""
    miner_spec = max(0, _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0))
    per_s11_cap = max(1, fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_spec))
    hub = hub_planet or select_hub_planet(state)
    hub_gal = _extract_galaxy_num(_safe_strategy_str(hub.coords)) if hub is not None else None
    own_coords = {normalize_coords(_safe_strategy_str(p.coords)) for p in (state.planets or ())}
    same_gal_sizes: list[int] = []
    any_gal_sizes: list[int] = []
    for raw in state.raid_targets or ():
        if not isinstance(raw, Mapping):
            continue
        nc = normalize_coords(_safe_strategy_str(raw.get("coords", "")))
        if not nc or nc in own_coords:
            continue
        deb = _target_debris_total(raw)
        if not (NON_MEGA_FIELD_MIN_RES <= deb <= NON_MEGA_FIELD_MAX_RES):
            continue
        any_gal_sizes.append(deb)
        if hub_gal is not None and _extract_galaxy_num(nc) == hub_gal:
            same_gal_sizes.append(deb)
    chosen = same_gal_sizes or any_gal_sizes
    if not chosen:
        return DEFAULT_RUBBLE_SPREAD_WAVE_S11
    raw_wave = math.ceil(max(chosen) / per_s11_cap)
    return max(RUBBLE_SPREAD_WAVE_MIN, min(RUBBLE_SPREAD_WAVE_MAX, raw_wave))


def _in_flight_non_escape_slots(state: GameState, planet: PlanetState, *, exclude_recycle: bool = False) -> int:
    norm_p = normalize_coords(_safe_strategy_str(planet.coords))
    if not norm_p:
        return 0
    active = next((p for p in (state.planets or ()) if p.planet_id == getattr(state, "active_planet_id", None)), None)
    active_c = normalize_coords(_safe_strategy_str(active.coords)) if active is not None else ""
    count = 0
    for q in state.active_queues or ():
        if not is_in_flight_fleet_job(q) or bool(getattr(q, "hostile", False)):
            continue
        orig = normalize_coords(_safe_strategy_str(getattr(q, "origin_coords", ""))) or active_c
        if not orig:
            orig = extract_coords_from_text(_safe_strategy_str(getattr(q, "name", "")))
        if orig != norm_p:
            continue
        mission = classify_queue_mission(q)
        if mission == "ESCAPE_FLIGHT":
            continue
        if exclude_recycle and mission == "RECYCLE":
            continue
        count += 1
    return count


def _non_escape_slots(state: GameState, planet: PlanetState, cfg: StrategyConfig) -> int:
    colony_res = max(0, _safe_strategy_int(getattr(cfg, "colony_escape_reserved_slots", 1), 1))
    return effective_non_escape_slots(
        fleet_slot_limit(state, planet),
        planet,
        state=state,
        colony_reserved=colony_res,
    )


def colony_free_slot_hours(
    state: GameState,
    planet: PlanetState,
    cfg: StrategyConfig,
    *,
    yardstick: SlotYardstickSnapshot | None = None,
) -> float:
    """Estimate free non-escape, non-spy slot-hours per hour available on `planet`."""
    non_escape = _non_escape_slots(state, planet, cfg)
    col_m = yardstick.colonies.get(int(planet.planet_id)) if yardstick is not None else None
    if col_m is not None and (col_m.L_hi > 0.0 or col_m.hi_launches_24h > 0):
        spy_res = max(0, int(col_m.reserved_spy_slots))
        used_hi = max(0.0, float(col_m.L_hi))
    else:
        spy_res = (
            min(non_escape, max(0, _safe_strategy_int(getattr(cfg, "reserved_spy_slots", 0), 0)))
            if bool(getattr(cfg, "allow_galaxy_scan", False))
            else 0
        )
        used_hi = float(_in_flight_non_escape_slots(state, planet, exclude_recycle=False))
    return max(0.0, float(max(0, non_escape - spy_res)) - used_hi)


def colony_actual_free_slots(
    state: GameState,
    planet: PlanetState,
    cfg: StrategyConfig,
    *,
    yardstick: SlotYardstickSnapshot | None = None,
) -> int:
    """Return actual currently free non-escape, non-spy fleet slots on `planet`."""
    non_escape = _non_escape_slots(state, planet, cfg)
    col_m = yardstick.colonies.get(int(planet.planet_id)) if yardstick is not None else None
    if col_m is not None and (col_m.L_hi > 0.0 or col_m.hi_launches_24h > 0):
        spy_res = max(0, int(col_m.reserved_spy_slots))
    else:
        spy_res = (
            min(non_escape, max(0, _safe_strategy_int(getattr(cfg, "reserved_spy_slots", 0), 0)))
            if bool(getattr(cfg, "allow_galaxy_scan", False))
            else 0
        )
    used_now = _in_flight_non_escape_slots(state, planet, exclude_recycle=False)
    return max(0, non_escape - spy_res - used_now)


def colony_station_s11_goal(
    state: GameState,
    planet: PlanetState,
    cfg: StrategyConfig,
    *,
    target_wave: int,
    yardstick: SlotYardstickSnapshot | None = None,
) -> int:
    """Return multi-slot `s11` target (`dest_free_slots * wave`, `0` when destination has 0 free slots)."""
    actual_free = colony_actual_free_slots(state, planet, cfg, yardstick=yardstick)
    if actual_free <= 0:
        return 0
    fsh = colony_free_slot_hours(state, planet, cfg, yardstick=yardstick)
    slot_cap = max(1, min(actual_free, max(1, int(math.floor(fsh + 1e-6)))))
    return slot_cap * max(1, int(target_wave))


def resolve_hub_spread_keep_owned_s11(
    state: GameState,
    hub: PlanetState,
    cfg: StrategyConfig,
    *,
    target_wave: int,
    yardstick: SlotYardstickSnapshot | None = None,
    own_debris_amount: int = 0,
) -> int:
    """Compute owned `s11` Hub retains dynamically; `0` above own debris when saturated (`<= 1` free slot) & `>= 100` idle."""
    non_escape = _non_escape_slots(state, hub, cfg)
    col_m = yardstick.colonies.get(int(hub.planet_id)) if yardstick is not None else None
    if col_m is not None and (col_m.L_hi > 0.0 or col_m.hi_launches_24h > 0):
        spy_res = max(0, int(col_m.reserved_spy_slots))
        non_harvest_slots = max(0.0, float(col_m.L_hi))
    else:
        spy_res = (
            min(non_escape, max(0, _safe_strategy_int(getattr(cfg, "reserved_spy_slots", 0), 0)))
            if bool(getattr(cfg, "allow_galaxy_scan", False))
            else 0
        )
        non_harvest_slots = float(_in_flight_non_escape_slots(state, hub, exclude_recycle=True))
    used_all = _in_flight_non_escape_slots(state, hub, exclude_recycle=False)
    actual_free_now = max(0, non_escape - spy_res - used_all)
    actual_free_non_rec = max(0, non_escape - spy_res - _in_flight_non_escape_slots(state, hub, exclude_recycle=True))
    docked_hub = planet_rec_count(hub)
    if docked_hub >= HUB_SURPLUS_DRAIN_MIN_S11 and own_debris_amount < OWN_DEBRIS_PRIORITY_MIN and actual_free_now <= 1:
        return 0
    avail_slots = max(1, non_escape - spy_res)
    harvest_slots = max(1, min(avail_slots, math.ceil(max(1.0, float(avail_slots) - non_harvest_slots))))
    if docked_hub >= HUB_SURPLUS_DRAIN_MIN_S11 and actual_free_non_rec > 0:
        harvest_slots = min(harvest_slots, actual_free_non_rec)
    return harvest_slots * max(1, int(target_wave))


def compute_spread_keep_by_pid(
    state: GameState,
    donors: Sequence[PlanetState],
    cfg: StrategyConfig,
    *,
    hub: PlanetState | None,
    target_wave: int,
    ready_rubble: Mapping[int, float],
    own_debris: Mapping[int, int],
    yardstick: SlotYardstickSnapshot | None,
    now_ts: float | None,
) -> dict[int, int]:
    """Compute per-donor docked `s11` retention floors during `recycler-spread` / `hub-drain`."""
    hub_pid = int(hub.planet_id) if hub is not None else None
    keep_by_pid: dict[int, int] = {}
    for d in donors:
        inflight_d = round_trip_inflight_s11(state, d)
        resv_d = effective_recycler_reserve(state, cfg, d.planet_id, ready_rph_by_pid=ready_rubble, now_ts=now_ts)
        if hub_pid is not None and d.planet_id == hub_pid:
            own_hub_deb = max(0, int(own_debris.get(hub_pid, 0)))
            owned_keep = resolve_hub_spread_keep_owned_s11(
                state, d, cfg, target_wave=target_wave, yardstick=yardstick, own_debris_amount=own_hub_deb
            )
            if owned_keep <= 0:
                keep_by_pid[d.planet_id] = 0
            else:
                keep_by_pid[d.planet_id] = max(resv_d, max(2, owned_keep - inflight_d))
        elif own_debris.get(d.planet_id, 0) >= OWN_DEBRIS_PRIORITY_MIN or ready_rubble.get(d.planet_id, 0.0) > 0.0:
            keep_by_pid[d.planet_id] = planet_rec_count(d)
        else:
            keep_by_pid[d.planet_id] = max(resv_d, donor_keep_min_s11(state, d), max(2, target_wave - inflight_d))
    return keep_by_pid


__all__ = [
    "DEFAULT_RUBBLE_SPREAD_WAVE_S11",
    "OWN_DEBRIS_PRIORITY_MIN",
    "RUBBLE_SPREAD_COOLDOWN_SECONDS",
    "colony_actual_free_slots",
    "colony_free_slot_hours",
    "colony_station_s11_goal",
    "compute_spread_keep_by_pid",
    "is_rubble_spread_active",
    "own_planet_debris_by_pid",
    "resolve_hub_spread_keep_owned_s11",
    "resolve_rubble_spread_target_s11",
]
