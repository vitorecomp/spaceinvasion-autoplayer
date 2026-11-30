"""Shared hostile-alert classification, target resolution, escape timing, and starbase slot helpers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import math
import re
import time

from backend.core._hostile_slots import (
    DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS as DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS,
)
from backend.core._hostile_slots import (
    effective_non_escape_slots as effective_non_escape_slots,
)
from backend.core._hostile_slots import (
    escape_hold_target_label as escape_hold_target_label,
)
from backend.core._hostile_slots import (
    escape_reserved_slots_for_planet as escape_reserved_slots_for_planet,
)
from backend.core._hostile_slots import (
    hub_has_permanent_escape_reserve as hub_has_permanent_escape_reserve,
)
from backend.core._hostile_slots import (
    resolve_hub_planet_id as resolve_hub_planet_id,
)
from backend.core._model_types import FleetAlert, GameState, PlanetState, Resources
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.coords import normalize_coords

STARBASE_SHIP_KEY: str = "s16"
ESCAPE_IMMEDIATE_WINDOW_SECONDS: float = 3600.0
ESCAPE_DEFERRED_LEAD_SECONDS: float = 1200.0
HOSTILE_IMPACT_LOCK_SECONDS: float = 300.0
ENEMY_SPY_WATCH_SECONDS: float = 7200.0
ENEMY_SPY_WATCH_UNTIL_META_KEY: str = "enemy_spy_watch_until_ts"
HOSTILE_WATCH_META_KEY: str = "hostile_watch_first_rem_by_key"
HOSTILE_IMPACT_COOLDOWN_META_KEY: str = "hostile_impact_cooldown_until_by_pid"
STARBASE_VALUE_WEIGHTS_META_KEY: str = "starbase_value_weights"
DEFAULT_ESCAPE_RESOURCE_ORDER: tuple[str, ...] = ("metal", "kryptonite", "spice", "pig_iron")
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
    return "STATION" if raw_u in _STATION_MISSIONS else (raw_u or "ATTACK")


def is_enemy_spy_alert(alert: FleetAlert) -> bool:
    """Return True when ``alert`` is a hostile/enemy espionage mission rather than an attack."""
    return normalize_alert_mission(alert.mission) == "SPY"


def is_harmless_enemy_alert(alert: FleetAlert) -> bool:
    """Return True when ``alert`` is a harmless non-attack enemy mission (`SPY`/`RECYCLE`/`TRANSPORT`/`STATION`)."""
    return normalize_alert_mission(alert.mission) in HARMLESS_ENEMY_MISSIONS


def is_hostile_attack_alert(alert: FleetAlert) -> bool:
    """Return True when ``alert`` represents an incoming non-harmless hostile fleet (unknown counts as attack)."""
    return not is_harmless_enemy_alert(alert) and (
        bool(alert.hostile) or str(alert.source or "").strip().lower() == "fadata"
    )


def effective_now_ts(state: GameState, *, now_ts: float | None = None) -> float:
    """Resolve effective UNIX timestamp (explicit ``now_ts``, else ``state.timestamp``, else wall time)."""
    if (n_val := coerce_finite_float(now_ts, 0.0)) > 0.0:
        return n_val
    st_val = coerce_finite_float(getattr(state, "timestamp", 0.0), 0.0)
    return st_val if st_val > 0.0 else time.time()


def is_attack_alert_active(alert: FleetAlert, *, now_ts: float) -> bool:
    """Return True when a hostile attack alert has not yet passed its arrival timestamp."""
    if not is_hostile_attack_alert(alert):
        return False
    if (arr := coerce_finite_float(alert.arrival_ts, 0.0)) > 0.0:
        return now_ts < arr
    return True if alert.remaining_seconds is None else coerce_finite_float(alert.remaining_seconds, 0.0) > 0.0


def escape_trigger_info(
    alert: FleetAlert, *, now_ts: float, first_seen_remaining_s: float | None = None
) -> tuple[bool, float | None, float | None]:
    """Return ``(launch_now, remaining_seconds, planned_escape_ts)`` for a hostile attack alert."""
    rem_s = alert_remaining_seconds(alert, now_ts=now_ts)
    launch_now = should_launch_escape_now(alert, now_ts=now_ts, first_seen_remaining_s=first_seen_remaining_s)
    arr = coerce_finite_float(alert.arrival_ts, 0.0)
    eff_arr = arr if arr > 0.0 else (now_ts + rem_s if (rem_s is not None and now_ts > 0.0) else 0.0)
    planned_ts = (
        (now_ts if now_ts > 0.0 else None)
        if launch_now
        else (max(now_ts, eff_arr - ESCAPE_DEFERRED_LEAD_SECONDS) if eff_arr > 0.0 else None)
    )
    return launch_now, rem_s, planned_ts


def coerce_resource_weights(raw: object, *, zero_pig: bool = False) -> dict[str, float] | None:
    """Validate optional resource-value weights keyed by canonical resource names."""
    if not isinstance(raw, Mapping):
        return None
    weights = {rk: max(0.0, coerce_finite_float(raw.get(rk), 0.0)) for rk in DEFAULT_ESCAPE_RESOURCE_ORDER}
    if zero_pig:
        weights["pig_iron"] = 0.0
    return weights if any(v > 0.0 for v in weights.values()) else None


def extract_escape_resource_weights(state: object) -> dict[str, float] | None:
    """Read optional ``starbase_value_weights`` metadata with Pig iron forced to ``0.0``."""
    rs = getattr(state, "raid_stats", None)
    raw = rs.get(STARBASE_VALUE_WEIGHTS_META_KEY) if isinstance(rs, Mapping) else None
    return coerce_resource_weights(raw, zero_pig=True)


def resolve_hostile_locked_planet_ids(
    state: GameState,
    *,
    now_ts: float | None = None,
    impact_cooldowns: Mapping[int, float] | Mapping[str, object] | None = None,
) -> frozenset[int]:
    """Return planet IDs locked from non-escape fleet missions (active attacks + 5m post-impact window)."""
    eff_now = effective_now_ts(state, now_ts=now_ts)
    hub_id: int | None = None
    locked: set[int] = set()
    for alert in state.fleet_alerts or ():
        if not is_hostile_attack_alert(alert):
            continue
        arr = coerce_finite_float(alert.arrival_ts, 0.0)
        if not is_attack_alert_active(alert, now_ts=eff_now) and not (
            arr > 0.0 and eff_now < (arr + HOSTILE_IMPACT_LOCK_SECONDS)
        ):
            continue
        if hub_id is None:
            hub_id = resolve_starbase_hub_planet_id(state)
        locked.update(int(p.planet_id) for p in resolve_alert_target_planets(state, alert, hub_planet_id=hub_id))
    rs = getattr(state, "raid_stats", None)
    raw_cd = (
        impact_cooldowns
        if impact_cooldowns is not None
        else (rs.get(HOSTILE_IMPACT_COOLDOWN_META_KEY) if isinstance(rs, Mapping) else None)
    )
    if isinstance(raw_cd, Mapping):
        for raw_pid, raw_until in raw_cd.items():
            if (pid := coerce_int(raw_pid, 0)) > 0 and coerce_finite_float(raw_until, 0.0) > eff_now:
                locked.add(pid)
    return frozenset(locked)


def merge_hostile_attack_alerts(
    incoming_alerts: Sequence[FleetAlert],
    carried_alerts: Sequence[FleetAlert],
    *,
    fetched_home: bool,
    now_ts: float,
) -> tuple[FleetAlert, ...]:
    """Preserve unexpired attack alerts across partial rebuilds until home confirms clear or arrival passes."""
    incoming = tuple(incoming_alerts or ())
    if fetched_home:
        return incoming
    merged = list(incoming)
    seen: set[tuple[str, str]] = {(alert_watch_key(a), normalize_coords(str(a.target_coords or ""))) for a in merged}
    for pa in carried_alerts or ():
        if not is_attack_alert_active(pa, now_ts=now_ts):
            continue
        sig = (alert_watch_key(pa), normalize_coords(str(pa.target_coords or "")))
        if sig not in seen:
            seen.add(sig)
            merged.append(pa)
    return tuple(merged)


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


def resolve_starbase_hub_planet_id(state: GameState) -> int | None:
    """Return preferred hub planet ID (highest Research lab, else most docked ``s16``)."""
    return resolve_hub_planet_id(state)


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
    if not state.fleet_alerts:
        return [], False
    seen_map = first_seen_map if first_seen_map is not None else extract_watch_first_seen_map(state)
    hub_id = resolve_starbase_hub_planet_id(state)
    by_pid: dict[int, tuple[PlanetState, FleetAlert, bool]] = {}
    has_any_attack = False
    for alert in state.fleet_alerts or ():
        if not is_attack_alert_active(alert, now_ts=now_ts):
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


def pick_escape_destination(
    state: GameState,
    origin: PlanetState,
    *,
    prefer_hub: bool = False,
    exclude_pids: frozenset[int] | set[int] = frozenset(),
) -> str:
    """Pick the destination coordinate for an Escape Flight from ``origin``, avoiding locked planets."""
    others: Sequence[PlanetState] = [p for p in state.planets if p.planet_id != origin.planet_id and p.coords]
    if not others:
        return str(origin.coords or "")
    safe_others = [p for p in others if p.planet_id not in exclude_pids] or list(others)
    if prefer_hub:
        hub_id = resolve_starbase_hub_planet_id(state)
        hub_match = next((p for p in safe_others if hub_id is not None and p.planet_id == hub_id), None)
        if hub_match is not None:
            return str(hub_match.coords or "")
    return str(safe_others[0].coords or origin.coords or "")


def _ordered_escape_resource_keys(resource_weights: Mapping[str, float] | None) -> tuple[str, ...]:
    if not resource_weights:
        return DEFAULT_ESCAPE_RESOURCE_ORDER
    return tuple(
        sorted(
            DEFAULT_ESCAPE_RESOURCE_ORDER,
            key=lambda rkey: (
                1 if rkey == "pig_iron" else 0,
                -max(0.0, float(resource_weights.get(rkey, 0.0))),
                DEFAULT_ESCAPE_RESOURCE_ORDER.index(rkey),
            ),
        )
    )


def pack_escape_cargo(
    resources: Resources,
    capacity: int,
    *,
    fuel_reserve_spice: int = 500,
    pad_fuel_floor_spice: int | None = None,
    resource_weights: object = None,
) -> Resources:
    """Pack escape M/K/S cargo first by ``resource_weights`` (else Metal -> Kryp -> Spice), then leftover Pig."""
    cap = max(0, coerce_int(capacity, 0))
    fuel_reserve = max(0, coerce_int(fuel_reserve_spice, 0))
    raw_spice = max(0, coerce_int(resources.spice, 0))
    if pad_fuel_floor_spice is None:
        avail_spice = max(0, raw_spice - fuel_reserve)
    else:
        pad_floor = max(0, coerce_int(pad_fuel_floor_spice, 0))
        avail_spice = max(0, raw_spice - fuel_reserve - pad_floor)
    avail: dict[str, int] = {
        "metal": max(0, coerce_int(resources.metal, 0)),
        "kryptonite": max(0, coerce_int(resources.kryptonite, 0)),
        "spice": avail_spice,
        "pig_iron": max(0, coerce_int(resources.pig_iron, 0)),
    }
    weights = coerce_resource_weights(resource_weights, zero_pig=True)
    rem = max(0, cap - fuel_reserve)
    takes = {"metal": 0, "kryptonite": 0, "spice": 0, "pig_iron": 0}
    for rkey in _ordered_escape_resource_keys(weights):
        take = min(avail[rkey], rem)
        takes[rkey] = take
        rem -= take
    return Resources(**takes)
