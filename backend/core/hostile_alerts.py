"""Shared hostile-alert classification, target resolution, escape timing, and starbase slot helpers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import math
import re

from backend.core._model_types import FleetAlert, GameState, PlanetState, Resources
from backend.core.coercion import coerce_int
from backend.core.coords import normalize_coords

STARBASE_SHIP_KEY: str = "s16"
ESCAPE_IMMEDIATE_WINDOW_SECONDS: float = 3600.0
ESCAPE_DEFERRED_LEAD_SECONDS: float = 1200.0
HOSTILE_WATCH_META_KEY: str = "hostile_watch_first_rem_by_key"
_SPY_MISSIONS: frozenset[str] = frozenset({"SPY", "SPIONAGE", "SPIO", "SPYING"})
_RECYCLE_MISSIONS: frozenset[str] = frozenset({"RECYCLE", "RECYCLING", "RECY"})
_TRANSPORT_MISSIONS: frozenset[str] = frozenset({"TRANSPORT", "TRAN"})
_STATION_MISSIONS: frozenset[str] = frozenset({"STATION", "STATIONING", "STAT"})
HARMLESS_ENEMY_MISSIONS: frozenset[str] = frozenset({"SPY", "RECYCLE", "TRANSPORT", "STATION"})
_BRACKETED_COORD_RE: re.Pattern[str] = re.compile(r"\[(\d{1,2}:\d{1,3}:\d{1,2})\]", re.ASCII)


def normalize_alert_mission(raw_mission: object) -> str:
    """Normalize an incoming alert mission label into a canonical token."""
    raw_u = str(raw_mission or "").strip().upper()
    if raw_u in _SPY_MISSIONS:
        return "SPY"
    if raw_u in _RECYCLE_MISSIONS:
        return "RECYCLE"
    if raw_u in _TRANSPORT_MISSIONS:
        return "TRANSPORT"
    if raw_u in _STATION_MISSIONS:
        return "STATION"
    return raw_u or "ATTACK"


def is_enemy_spy_alert(alert: FleetAlert) -> bool:
    """Return True when ``alert`` is a hostile/enemy espionage mission rather than an attack."""
    return normalize_alert_mission(alert.mission) == "SPY"


def is_harmless_enemy_alert(alert: FleetAlert) -> bool:
    """Return True when ``alert`` is a harmless non-attack enemy mission (`SPY`/`RECYCLE`/`TRANSPORT`/`STATION`)."""
    return normalize_alert_mission(alert.mission) in HARMLESS_ENEMY_MISSIONS


def is_hostile_attack_alert(alert: FleetAlert) -> bool:
    """Return True when ``alert`` represents an incoming non-harmless hostile fleet (unknown counts as attack)."""
    if is_harmless_enemy_alert(alert):
        return False
    return bool(alert.hostile) or str(alert.source or "").strip().lower() == "fadata"


def starbase_count(planet: PlanetState | None) -> int:
    """Return non-negative number of Imperial starbases (``s16``) docked on ``planet``."""
    if planet is None:
        return 0
    return max(0, coerce_int((planet.ships or {}).get(STARBASE_SHIP_KEY, 0), 0))


def planet_has_docked_starbases(planet: PlanetState | None) -> bool:
    """Return True when ``planet`` currently has at least one docked Imperial starbase (``s16``)."""
    return starbase_count(planet) > 0


def empire_has_starbases(state: GameState | None) -> bool:
    """Return True when any planet in ``state`` currently holds docked Imperial starbases."""
    return bool(state is not None and any(planet_has_docked_starbases(p) for p in state.planets))


def escape_reserved_slots_for_planet(planet: PlanetState | None) -> int:
    """Reserve one fleet slot for emergency escape whenever ``planet`` holds docked starbases."""
    return 1 if planet_has_docked_starbases(planet) else 0


def effective_non_escape_slots(physical_slots: int, planet: PlanetState | None) -> int:
    """Return usable fleet slots for non-escape missions after reserving 1 starbase escape slot."""
    return max(0, int(physical_slots) - escape_reserved_slots_for_planet(planet))


def resolve_starbase_hub_planet_id(state: GameState) -> int | None:
    """Return preferred hub planet ID (highest Research lab, else most docked ``s16``)."""
    planets = list(state.planets or ())
    if not planets:
        return None
    normal = [p for p in planets if str(p.planet_type or "").lower() not in ("raid", "asteroid")]
    candidates = normal or planets
    best = max(
        candidates,
        key=lambda p: (
            max(0, coerce_int(p.building_level(8), 0)),
            starbase_count(p),
            -int(p.planet_id),
        ),
    )
    return int(best.planet_id)


def order_escape_planets(
    planets: Iterable[PlanetState],
    *,
    hub_planet_id: int | None = None,
) -> list[PlanetState]:
    """Order threatened planets with the starbase hub first, then starbase colonies, then the rest."""
    seen: set[int] = set()
    unique: list[PlanetState] = []
    for p in planets:
        if p.planet_id not in seen:
            seen.add(p.planet_id)
            unique.append(p)
    unique.sort(
        key=lambda p: (
            0 if (hub_planet_id is not None and int(p.planet_id) == int(hub_planet_id)) else 1,
            0 if planet_has_docked_starbases(p) else 1,
            -starbase_count(p),
            int(p.planet_id),
        )
    )
    return unique


def resolve_alert_target_planets(
    state: GameState,
    alert: FleetAlert,
    *,
    hub_planet_id: int | None = None,
) -> list[PlanetState]:
    """Return ordered planets threatened by ``alert`` (exact match, else starbase planets then rest)."""
    if not state.planets:
        return []
    eff_hub = hub_planet_id if hub_planet_id is not None else resolve_starbase_hub_planet_id(state)
    norm_dest = normalize_coords(str(alert.target_coords or "").strip())
    if not norm_dest and (m_sum := _BRACKETED_COORD_RE.search(str(alert.summary or ""))):
        norm_dest = normalize_coords(m_sum.group(1))
    if norm_dest:
        matched = [p for p in state.planets if normalize_coords(str(p.coords or "")) == norm_dest]
        if matched:
            return order_escape_planets(matched, hub_planet_id=eff_hub)
    starbase_planets = [p for p in state.planets if planet_has_docked_starbases(p)]
    other_planets = [p for p in state.planets if not planet_has_docked_starbases(p)]
    return order_escape_planets(starbase_planets, hub_planet_id=eff_hub) + order_escape_planets(
        other_planets, hub_planet_id=eff_hub
    )


def alert_remaining_seconds(alert: FleetAlert, *, now_ts: float | None = None) -> float | None:
    """Return seconds remaining until arrival using ``arrival_ts`` against ``now_ts`` or ``remaining_seconds``."""
    arr = alert.arrival_ts
    if (
        isinstance(arr, (int, float))
        and not isinstance(arr, bool)
        and math.isfinite(arr)
        and arr > 0.0
        and isinstance(now_ts, (int, float))
        and not isinstance(now_ts, bool)
        and math.isfinite(now_ts)
        and now_ts > 0.0
    ):
        return max(0.0, float(arr) - float(now_ts))
    rem = alert.remaining_seconds
    if isinstance(rem, (int, float)) and not isinstance(rem, bool) and math.isfinite(rem) and rem >= 0.0:
        return float(rem)
    return None


def alert_watch_key(alert: FleetAlert) -> str:
    """Return a stable identifier for tracking first-seen lead time and phone alert repeats."""
    if alert.row_id is not None and int(alert.row_id) > 0:
        return f"row:{int(alert.row_id)}"
    mission = normalize_alert_mission(alert.mission)
    attacker = str(alert.attacker or "").strip().lower()
    dest = normalize_coords(str(alert.target_coords or "")) or str(alert.target_name or "").strip().lower()
    summary = str(alert.summary or "").strip().lower()[:120]
    return f"{mission}|{attacker}|{dest or summary}"


def should_launch_escape_now(
    alert: FleetAlert,
    *,
    now_ts: float,
    first_seen_remaining_s: float | None = None,
) -> bool:
    """Return True when an escape flight must launch now (<=60m or unknown at spot, else <=20m)."""
    rem_s = alert_remaining_seconds(alert, now_ts=now_ts)
    if rem_s is None:
        return True
    if first_seen_remaining_s is not None and first_seen_remaining_s > ESCAPE_IMMEDIATE_WINDOW_SECONDS:
        return rem_s <= ESCAPE_DEFERRED_LEAD_SECONDS
    return rem_s <= ESCAPE_IMMEDIATE_WINDOW_SECONDS


def extract_watch_first_seen_map(state: GameState) -> Mapping[str, float]:
    """Read optional persisted first-seen remaining seconds map from ``state.raid_stats``."""
    rs = getattr(state, "raid_stats", None)
    raw = rs.get(HOSTILE_WATCH_META_KEY) if isinstance(rs, Mapping) else None
    return raw if isinstance(raw, Mapping) else {}


def plan_ready_escape_targets(
    state: GameState,
    *,
    now_ts: float,
    first_seen_map: Mapping[str, float] | None = None,
) -> tuple[list[tuple[PlanetState, FleetAlert, bool]], bool]:
    """Return ordered `(planet, primary_alert, launch_now)` targets and whether any attack alert exists."""
    seen_map = first_seen_map if first_seen_map is not None else extract_watch_first_seen_map(state)
    hub_id = resolve_starbase_hub_planet_id(state)
    by_pid: dict[int, tuple[PlanetState, FleetAlert, bool]] = {}
    has_any_attack = False
    for alert in state.fleet_alerts or ():
        if not is_hostile_attack_alert(alert):
            continue
        has_any_attack = True
        wkey = alert_watch_key(alert)
        raw_first = seen_map.get(wkey)
        first_rem = (
            float(raw_first)
            if isinstance(raw_first, (int, float)) and not isinstance(raw_first, bool) and math.isfinite(raw_first)
            else None
        )
        launch_now = should_launch_escape_now(alert, now_ts=now_ts, first_seen_remaining_s=first_rem)
        for planet in resolve_alert_target_planets(state, alert, hub_planet_id=hub_id):
            prev = by_pid.get(planet.planet_id)
            if prev is None or (launch_now and not prev[2]):
                by_pid[planet.planet_id] = (planet, alert, launch_now)
    ordered_planets = order_escape_planets([v[0] for v in by_pid.values()], hub_planet_id=hub_id)
    return [by_pid[p.planet_id] for p in ordered_planets], has_any_attack


def pick_escape_destination(state: GameState, origin: PlanetState, *, prefer_hub: bool = False) -> str:
    """Pick the destination coordinate for an Escape Flight from ``origin``."""
    others: Sequence[PlanetState] = [p for p in state.planets if p.planet_id != origin.planet_id and p.coords]
    if not others:
        return str(origin.coords or "")
    if prefer_hub:
        hub_id = resolve_starbase_hub_planet_id(state)
        hub_match = next((p for p in others if hub_id is not None and p.planet_id == hub_id), None)
        if hub_match is not None:
            return str(hub_match.coords or "")
    return str(others[0].coords or origin.coords or "")


def pack_escape_cargo(
    resources: Resources,
    capacity: int,
    *,
    fuel_reserve_spice: int = 500,
) -> Resources:
    """Pack escape-flight cargo up to ``capacity`` while keeping fuel Spice headroom.

    Loads in priority order: Metal -> Kryptonite -> Spice -> Pig iron.
    """
    cap = max(0, coerce_int(capacity, 0))
    fuel_reserve = max(0, coerce_int(fuel_reserve_spice, 0))
    res_metal = max(0, coerce_int(resources.metal, 0))
    res_kryp = max(0, coerce_int(resources.kryptonite, 0))
    res_spice = max(0, coerce_int(resources.spice, 0))
    res_pig = max(0, coerce_int(resources.pig_iron, 0))
    avail_spice = max(0, res_spice - fuel_reserve)

    rem = max(0, cap - fuel_reserve)
    take_metal = min(res_metal, rem)
    rem -= take_metal
    take_kryp = min(res_kryp, rem)
    rem -= take_kryp
    take_spice = min(avail_spice, rem)
    rem -= take_spice
    take_pig = min(res_pig, rem)
    return Resources(
        pig_iron=take_pig,
        metal=take_metal,
        kryptonite=take_kryp,
        spice=take_spice,
    )
