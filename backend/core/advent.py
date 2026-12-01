"""Pure Advent Calendar state normalization, door eligibility, and warehouse-aware planet selection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import datetime as dt
import time

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.hostile_alerts import resolve_hub_planet_id
from backend.core.model import GameState, PlanetState
from backend.core.redaction import redact_text

ADVENT_META_KEY: str = "advent_calendar_state"
ADVENT_EVENT_KIND: str = "advent_door_opened"
ADVENT_ERROR_COOLDOWN_SECONDS: float = 300.0

_ADVENT_MIN_DOOR: int = 1
_ADVENT_MAX_DOOR: int = 24
_BERLIN_TZ: dt.tzinfo = dt.timezone(dt.timedelta(hours=1))
try:
    from zoneinfo import ZoneInfo

    _BERLIN_TZ = ZoneInfo("Europe/Berlin")
except ImportError:
    pass


def _berlin_year_and_day(now_ts: float | None = None) -> tuple[int, str]:
    eff = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    d_loc = dt.datetime.fromtimestamp(eff, tz=dt.UTC).astimezone(_BERLIN_TZ)
    return int(d_loc.year), d_loc.strftime("%Y-%m-%d")


def _normalize_door_list(raw: object) -> list[int]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    out: set[int] = set()
    for item in raw:
        val = coerce_int(item, 0)
        if _ADVENT_MIN_DOOR <= val <= _ADVENT_MAX_DOOR:
            out.add(val)
    return sorted(out)


def empty_advent_state(*, year: int = 0) -> dict[str, object]:
    """Return a clean initial JSON-safe `advent_calendar_state` meta payload."""
    eff_year = year if year > 0 else _berlin_year_and_day()[0]
    return {
        "season_year": int(eff_year),
        "day_berlin": "",
        "calendar_present": False,
        "visible_doors": [],
        "openable_doors": [],
        "opened_doors": [],
        "header_event_shop_present": False,
        "daily_login_bonus_present": False,
        "last_seen_ts": 0.0,
        "last_opened_door": None,
        "last_opened_day": "",
        "last_opened_ts": 0.0,
        "last_reward_text": "",
        "last_target_planet_id": None,
        "last_target_coords": "",
        "last_error": "",
        "last_error_ts": 0.0,
    }


def normalize_advent_state(raw: object, *, now_ts: float | None = None) -> dict[str, object]:
    """Normalize persisted `advent_calendar_state` meta payload cleanly across years."""
    cur_year, _cur_day = _berlin_year_and_day(now_ts)
    if not isinstance(raw, Mapping):
        return empty_advent_state(year=cur_year)
    rec_year = coerce_int(raw.get("season_year"), 0)
    if rec_year > 0 and rec_year != cur_year:
        return empty_advent_state(year=cur_year)
    raw_last_door = coerce_int(raw.get("last_opened_door"), 0)
    raw_last_pid = coerce_int(raw.get("last_target_planet_id"), 0)
    return {
        "season_year": rec_year if rec_year > 0 else cur_year,
        "day_berlin": str(raw.get("day_berlin") or "").strip()[:16],
        "calendar_present": bool(raw.get("calendar_present", False)),
        "visible_doors": _normalize_door_list(raw.get("visible_doors")),
        "openable_doors": _normalize_door_list(raw.get("openable_doors")),
        "opened_doors": _normalize_door_list(raw.get("opened_doors")),
        "header_event_shop_present": bool(raw.get("header_event_shop_present", False)),
        "daily_login_bonus_present": bool(raw.get("daily_login_bonus_present", False)),
        "last_seen_ts": max(0.0, round(coerce_finite_float(raw.get("last_seen_ts"), 0.0), 3)),
        "last_opened_door": raw_last_door if _ADVENT_MIN_DOOR <= raw_last_door <= _ADVENT_MAX_DOOR else None,
        "last_opened_day": str(raw.get("last_opened_day") or "").strip()[:16],
        "last_opened_ts": max(0.0, round(coerce_finite_float(raw.get("last_opened_ts"), 0.0), 3)),
        "last_reward_text": redact_text(str(raw.get("last_reward_text") or "").strip())[:280],
        "last_target_planet_id": raw_last_pid if raw_last_pid > 0 else None,
        "last_target_coords": str(raw.get("last_target_coords") or "").strip()[:24],
        "last_error": redact_text(str(raw.get("last_error") or "").strip())[:240],
        "last_error_ts": max(0.0, round(coerce_finite_float(raw.get("last_error_ts"), 0.0), 3)),
    }


def next_pending_advent_door(raw_state: Mapping[str, object], *, door: int | None = None) -> int | None:
    """Return the lowest un-opened clickable door (`1..24`), never retrying already-opened doors."""
    opened = set(_normalize_door_list(raw_state.get("opened_doors")))
    openable = [d for d in _normalize_door_list(raw_state.get("openable_doors")) if d not in opened]
    if door is not None:
        return int(door) if (int(door) in openable and int(door) not in opened) else None
    return openable[0] if openable else None


def planet_min_warehouse_headroom(planet: PlanetState) -> int:
    """Return minimum remaining warehouse headroom across all 4 resources on `planet`."""
    return min(
        max(0, int(planet.storage.pig_iron) - int(planet.resources.pig_iron)),
        max(0, int(planet.storage.metal) - int(planet.resources.metal)),
        max(0, int(planet.storage.kryptonite) - int(planet.resources.kryptonite)),
        max(0, int(planet.storage.spice) - int(planet.resources.spice)),
    )


def planet_total_warehouse_headroom(planet: PlanetState) -> int:
    """Return total remaining warehouse headroom across all 4 resources on `planet`."""
    return (
        max(0, int(planet.storage.pig_iron) - int(planet.resources.pig_iron))
        + max(0, int(planet.storage.metal) - int(planet.resources.metal))
        + max(0, int(planet.storage.kryptonite) - int(planet.resources.kryptonite))
        + max(0, int(planet.storage.spice) - int(planet.resources.spice))
    )


def _has_known_storage(planet: PlanetState) -> bool:
    return (
        int(planet.storage.pig_iron) > 0
        or int(planet.storage.metal) > 0
        or int(planet.storage.kryptonite) > 0
        or int(planet.storage.spice) > 0
    )


def select_advent_target_planet_id(state: GameState | None) -> int | None:
    """Prefer the empire Hub (or active normal planet) when it has warehouse headroom, else max headroom planet."""
    if state is None or not state.planets:
        return None
    normal = [p for p in state.planets if str(p.planet_type or "").strip().lower() not in ("raid", "asteroid")]
    candidates = normal or list(state.planets)
    hub_id = resolve_hub_planet_id(state)
    active_id = state.active_planet_id

    if not any(_has_known_storage(p) for p in candidates):
        if hub_id is not None and any(int(p.planet_id) == hub_id for p in candidates):
            return int(hub_id)
        if active_id is not None and any(int(p.planet_id) == int(active_id) for p in candidates):
            return int(active_id)
        return int(candidates[0].planet_id)

    hub_p = next((p for p in candidates if hub_id is not None and int(p.planet_id) == hub_id), None)
    if hub_p is not None and planet_min_warehouse_headroom(hub_p) > 0:
        return int(hub_p.planet_id)

    active_p = next((p for p in candidates if active_id is not None and int(p.planet_id) == int(active_id)), None)
    if active_p is not None and planet_min_warehouse_headroom(active_p) > 0:
        return int(active_p.planet_id)

    best = max(
        candidates,
        key=lambda p: (
            planet_min_warehouse_headroom(p),
            planet_total_warehouse_headroom(p),
            1 if (hub_id is not None and int(p.planet_id) == hub_id) else 0,
            1 if (active_id is not None and int(p.planet_id) == int(active_id)) else 0,
            -int(p.planet_id),
        ),
    )
    return int(best.planet_id)


__all__ = [
    "ADVENT_ERROR_COOLDOWN_SECONDS",
    "ADVENT_EVENT_KIND",
    "ADVENT_META_KEY",
    "empty_advent_state",
    "next_pending_advent_door",
    "normalize_advent_state",
    "planet_min_warehouse_headroom",
    "planet_total_warehouse_headroom",
    "select_advent_target_planet_id",
]
