"""Canonical domain models, ``PlannedAction``, and pure empire/queue predicates (Phase 2.1)."""

from __future__ import annotations

from collections.abc import Mapping
import dataclasses
from dataclasses import dataclass
import re

from backend.core._inflight import count_in_flight_ships_by_planet, parse_ship_counts_text
from backend.core._model_codec import game_state_from_dict, game_state_to_dict
from backend.core._model_helpers import (
    ASTEROID_ALLOWED_BUILDINGS,
    BUILDING_ID_BY_NAME,
    RAID_COLONY_FORBIDDEN_BUILDINGS,
    is_asteroid_planet,
    is_building_allowed_on_planet_type,
    is_raid_planet,
    normalize_planet_type,
    safe_state_str,
)
from backend.core._model_types import (
    BuildingOffer,
    DefenseOffer,
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    QueueJob,
    ResearchOffer,
    Resources,
    ShipOffer,
    SpeedBonusStatus,
    SpeedBonusTier,
    TutorialStatus,
    TutorialTask,
    UnitOffer,
)
from backend.core.coercion import coerce_int, safe_key
from backend.core.coords import extract_coords_from_text

_COORD_TRIPLE_RE = re.compile(r"(\d{1,2}):(\d{1,3}):(\d{1,2})", re.ASCII)
_MISSION_PREFIX_RE = re.compile(r"^\s*([A-Za-zÀ-ÿ][A-Za-zÀ-ÿ -]*?)\s*(?:→|↩|->|<-|\[|\(|\d|$)")
_SPY_QUEUE_MARKERS: tuple[str, ...] = ("spy", "spio", "espionage", "probe")
_COLONIZE_TOKENS: tuple[str, ...] = ("coloniz", "koloni", "siedel")
_RAID_COLONIZE_MARKERS: tuple[str, ...] = (
    "colonize-rk",
    "colonize_rk",
    "raid-colony",
    "raid colony",
    "raidkolonie",
    "raid-kolonie",
    "[rk]",
)
_RECYCLE_TOKENS: tuple[str, ...] = ("recycl", "rubble", "debris", "harvest", "abbau", "trümmer", "truemmer")


def _classify_mission_text(text: str) -> str:
    txt = text.lower()
    if any(tok in txt for tok in _RECYCLE_TOKENS):
        return "RECYCLE"
    if "alien" in txt:
        return "ALIEN_ATTACK"
    if "attack" in txt or "angriff" in txt:
        return "ATTACK"
    if "transport" in txt:
        return "TRANSPORT"
    if "station" in txt:
        return "STATION"
    if any(tok in txt for tok in _SPY_QUEUE_MARKERS):
        return "SPY"
    if any(tok in txt for tok in _COLONIZE_TOKENS):
        return "COLONIZE"
    if "escape" in txt or "save" in txt:
        return "ESCAPE_FLIGHT"
    return "OTHER"


def classify_queue_mission(job: QueueJob | Mapping[str, object] | None) -> str:
    """Classify a fleet ``QueueJob`` by mission name first, falling back to ``detail`` only for ``OTHER``."""
    if job is None:
        return "OTHER"
    if isinstance(job, Mapping):
        raw_name = job.get("name")
        raw_detail = job.get("detail")
    else:
        raw_name = job.name
        raw_detail = job.detail
    name = safe_state_str(raw_name)
    pre_m = _MISSION_PREFIX_RE.match(name)
    by_name = _classify_mission_text(pre_m.group(1) if pre_m is not None else name)
    if by_name != "OTHER":
        return by_name
    return _classify_mission_text(safe_state_str(raw_detail))


@dataclass(frozen=True)
class PlannedAction:
    """Single recommended or blocked empire action produced by the planner."""

    priority: str
    kind: str
    planet_id: int
    planet_coords: str
    target_name: str
    reason: str
    target_id: int | None = None
    target_level: int | None = None
    cost: Resources = Resources()
    missing: Resources = Resources()
    executable_now: bool = False
    action_href: str | None = None
    wait_hours: float | None = 0.0
    wait_seconds: float | None = 0.0
    wait_eta: str = "Ready"
    duration_seconds: float = 0.0
    duration_text: str = "Instant"
    total_hours: float | None = 0.0
    total_seconds: float | None = 0.0
    total_eta: str = "Ready"
    eta_bottleneck: str | None = None
    manual_queue_id: int | None = None
    manual_sort_rank: int | None = None


def planned_action_to_dict(action: PlannedAction) -> dict[str, object]:
    """Serialize a ``PlannedAction`` into a plain JSON-safe dictionary."""
    return {str(k): v for k, v in dataclasses.asdict(action).items()}


def is_in_flight_fleet_job(job: QueueJob) -> bool:
    """Return True when ``job`` represents an in-flight/returning fleet (excluding shipyard builds)."""
    if job.category != "fleet":
        return False
    return not safe_state_str(job.detail).strip().lower().startswith(("shipyard", "weapons factory"))


def is_in_flight_spy_job(job: QueueJob) -> bool:
    """Return True when an in-flight fleet ``QueueJob`` represents a SPY / espionage probe mission."""
    return is_in_flight_fleet_job(job) and classify_queue_mission(job) == "SPY"


FLEET_SLOTS_FILLED_KEY: str = "fleet_slots_filled"


def count_parsed_in_flight_fleets_for_planet(state: GameState, planet: PlanetState | None) -> int:
    """Count active in-flight fleet ``QueueJob`` rows attributed to ``planet``."""
    norm_p = extract_coords_from_text(planet.coords if planet is not None else "")
    count = 0
    for q in state.active_queues:
        if not is_in_flight_fleet_job(q):
            continue
        q_orig = extract_coords_from_text(q.origin_coords)
        if not (q_orig and norm_p) or q_orig == norm_p:
            count += 1
    return count


def count_in_flight_fleets_for_planet(state: GameState, planet: PlanetState | None) -> int:
    """Count active in-flight fleet slots occupied on ``planet`` (floored by live fleet-page observation)."""
    parsed = count_parsed_in_flight_fleets_for_planet(state, planet)
    if planet is None or not isinstance(rs := state.raid_stats, Mapping):
        return parsed
    raw_filled = rs.get(FLEET_SLOTS_FILLED_KEY)
    if isinstance(raw_filled, Mapping):
        obs_val = coerce_int(raw_filled.get(str(int(planet.planet_id))), -1)
        if obs_val >= 0:
            return max(parsed, obs_val)
    return parsed


def count_in_flight_spy_fleets_for_planet(state: GameState, planet: PlanetState | None) -> int:
    """Count active in-flight SPY probe fleet slots currently occupied on ``planet``."""
    norm_p = extract_coords_from_text(planet.coords if planet is not None else "")
    count = 0
    for q in state.active_queues:
        if not is_in_flight_spy_job(q):
            continue
        q_orig = extract_coords_from_text(q.origin_coords)
        if not (q_orig and norm_p) or q_orig == norm_p:
            count += 1
    return count


def has_in_flight_fleet_from_planet(state: GameState, planet: PlanetState | None) -> bool:
    """Return True when ``planet`` has an active in-flight or returning fleet."""
    return count_in_flight_fleets_for_planet(state, planet) > 0


def is_raid_colony_action(action: PlannedAction | None) -> bool:
    """Return True when ``action`` targets a ``COLONIZE-RK`` raid colony rather than a normal colony."""
    if action is None or action.kind not in ("COLONIZE", "COLONIZE_INSPECT"):
        return False
    combined = f"{safe_state_str(action.target_name)} {safe_state_str(action.reason)}".lower()
    return any(tok in combined for tok in _RAID_COLONIZE_MARKERS)


def _has_return_marker(text: str) -> bool:
    low = text.lower()
    return "return" in low or "rück" in low or "rueck" in low or "↩" in text


def _extract_valid_coords(text: str) -> set[str]:
    out: set[str] = set()
    for m in _COORD_TRIPLE_RE.finditer(text):
        g, s, p = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= g <= 14 and 1 <= s <= 400 and 1 <= p <= 16:
            out.add(f"{g:02d}:{s:03d}:{p:02d}")
    return out


def is_in_flight_raid_colonize_job(job: QueueJob) -> bool:
    """Return True when an outbound in-flight fleet ``QueueJob`` is founding a raid colony."""
    if not is_in_flight_fleet_job(job):
        return False
    combined = f"{safe_state_str(job.name)} {safe_state_str(job.detail)}"
    if _has_return_marker(combined):
        return False
    return any(tok in combined.lower() for tok in _RAID_COLONIZE_MARKERS)


def extract_in_flight_raid_colonize_coords(state: GameState) -> set[str]:
    """Return normalized ``GG:SSS:PP`` coordinates of outbound in-flight ``COLONIZE-RK`` missions."""
    out: set[str] = set()
    for q in state.active_queues:
        if is_in_flight_raid_colonize_job(q):
            out.update(_extract_valid_coords(f"{safe_state_str(q.name)} {safe_state_str(q.detail)}"))
    return out


def extract_in_flight_colonize_coords(state: GameState) -> set[str]:
    """Return normalized ``GG:SSS:PP`` coordinates of outbound in-flight normal ``COLONIZE`` missions."""
    out: set[str] = set()
    for q in state.active_queues:
        if (
            not is_in_flight_fleet_job(q)
            or is_in_flight_raid_colonize_job(q)
            or classify_queue_mission(q) != "COLONIZE"
        ):
            continue
        combined = f"{safe_state_str(q.name)} {safe_state_str(q.detail)}"
        if not _has_return_marker(combined):
            out.update(_extract_valid_coords(combined))
    return out


def extract_in_flight_recycle_coords(state: GameState) -> set[str]:
    """Return normalized ``GG:SSS:PP`` target coordinates of in-flight ``RECYCLE`` missions."""
    out: set[str] = set()
    for q in state.active_queues:
        if is_in_flight_fleet_job(q) and classify_queue_mission(q) == "RECYCLE":
            out.update(_extract_valid_coords(f"{safe_state_str(q.name)} {safe_state_str(q.detail)}"))
    return out


def extract_in_flight_recycle_s11_by_coords(state: GameState, *, outbound_only: bool = True) -> dict[str, int]:
    """Return ``{coords: total_s11}`` for in-flight ``RECYCLE`` jobs (``-1`` when ship count is unknown)."""
    out: dict[str, int] = {}
    for q in state.active_queues:
        if not is_in_flight_fleet_job(q) or classify_queue_mission(q) != "RECYCLE":
            continue
        combined = f"{safe_state_str(q.name)} {safe_state_str(q.detail)}"
        if outbound_only and _has_return_marker(combined):
            continue
        s11 = coerce_int(parse_ship_counts_text(safe_state_str(q.detail)).get("s11", 0), 0)
        for nc in _extract_valid_coords(combined):
            out[nc] = -1 if (s11 <= 0 or out.get(nc) == -1) else (out.get(nc, 0) + s11)
    return out


def extract_in_flight_station_dest_coords(state: GameState) -> set[str]:
    """Return normalized destination coordinates of outbound/in-flight ``STATION`` missions."""
    out: set[str] = set()
    for q in state.active_queues:
        if not is_in_flight_fleet_job(q):
            continue
        q_name = safe_state_str(q.name)
        q_low = q_name.lower()
        if not (q_low.startswith("station") or "station →" in q_low or "station ->" in q_low):
            continue
        if norm_c := extract_coords_from_text(q_name):
            out.add(norm_c)
    return out


def extract_in_flight_spy_coords(state: GameState) -> set[str]:
    """Return normalized ``GG:SSS:PP`` target coordinates of in-flight ``SPY`` probe missions."""
    out: set[str] = set()
    for q in state.active_queues:
        if not is_in_flight_spy_job(q):
            continue
        combined = f"{safe_state_str(q.name)} {safe_state_str(q.detail)}"
        for m in _COORD_TRIPLE_RE.finditer(combined):
            g, s, p = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if 1 <= g <= 14 and 1 <= s <= 400 and 1 <= p <= 16:
                out.add(f"{g:02d}:{s:03d}:{p:02d}")
    return out


def homeworld_planet_id(state: GameState) -> int | None:
    """Return the Pos. 1 Homeworld ``planet_id`` (first normal planet in ``state.planets``)."""
    for p in state.planets:
        if normalize_planet_type(p) == "normal" and (pid := coerce_int(p.planet_id, 0)) > 0:
            return pid
    if state.planets and (pid0 := coerce_int(state.planets[0].planet_id, 0)) > 0:
        return pid0
    return None


def count_allocated_normal_planets(state: GameState | None) -> int:
    """Return the count of owned normal colonies (excluding asteroids and raid colonies)."""
    return 0 if state is None else sum(1 for p in state.planets if normalize_planet_type(p) == "normal")


def is_undersized_fresh_colony(
    planet: PlanetState | None, state: GameState | None, min_colony_fields: int = 300
) -> bool:
    """Return True iff ``planet`` is a newly settled secondary normal colony with ``< min_colony_fields`` and zero development."""
    if (
        planet is None
        or state is None
        or normalize_planet_type(planet) != "normal"
        or count_allocated_normal_planets(state) < 2
    ):
        return False
    pid, hw_id = coerce_int(planet.planet_id, 0), homeworld_planet_id(state)
    if pid <= 0 or (hw_id is not None and pid == hw_id):
        return False
    pname_l = safe_state_str(planet.name).strip().lower()
    if "homeworld" in pname_l or "heimatplanet" in pname_l:
        return False
    min_tgt, f_max = max(50, coerce_int(min_colony_fields, 300)), max(0, coerce_int(planet.fields_max, 0))
    if f_max <= 0 or f_max >= min_tgt or max(0, coerce_int(planet.fields_used, 0)) > 0:
        return False
    if sum(max(0, coerce_int(v, 0)) for v in planet.buildings.values()) > 0:
        return False
    if sum(max(0, coerce_int(v, 0)) for k, v in planet.ships.items() if safe_key(k) != "s9") > 0:
        return False
    if sum(max(0, coerce_int(v, 0)) for v in planet.defense.values()) > 0:
        return False
    p_orig, active_pid = extract_coords_from_text(planet.coords), coerce_int(state.active_planet_id, 0)
    for q in state.active_queues:
        if q.category != "building":
            continue
        q_orig = extract_coords_from_text(q.origin_coords)
        if (q_orig and p_orig and q_orig == p_orig) or (not q_orig and pid == active_pid):
            return False
    return True


__all__ = [
    "ASTEROID_ALLOWED_BUILDINGS",
    "BUILDING_ID_BY_NAME",
    "BuildingOffer",
    "DefenseOffer",
    "EnergyBalance",
    "FLEET_SLOTS_FILLED_KEY",
    "FleetAlert",
    "GameState",
    "PlanetState",
    "PlannedAction",
    "QueueJob",
    "RAID_COLONY_FORBIDDEN_BUILDINGS",
    "ResearchOffer",
    "Resources",
    "ShipOffer",
    "SpeedBonusStatus",
    "SpeedBonusTier",
    "TutorialStatus",
    "TutorialTask",
    "UnitOffer",
    "classify_queue_mission",
    "count_allocated_normal_planets",
    "count_in_flight_fleets_for_planet",
    "count_in_flight_ships_by_planet",
    "count_in_flight_spy_fleets_for_planet",
    "count_parsed_in_flight_fleets_for_planet",
    "extract_in_flight_colonize_coords",
    "extract_in_flight_raid_colonize_coords",
    "extract_in_flight_recycle_coords",
    "extract_in_flight_recycle_s11_by_coords",
    "extract_in_flight_spy_coords",
    "extract_in_flight_station_dest_coords",
    "game_state_from_dict",
    "game_state_to_dict",
    "has_in_flight_fleet_from_planet",
    "homeworld_planet_id",
    "is_asteroid_planet",
    "is_building_allowed_on_planet_type",
    "is_in_flight_fleet_job",
    "is_in_flight_raid_colonize_job",
    "is_in_flight_spy_job",
    "is_raid_colony_action",
    "is_raid_planet",
    "is_undersized_fresh_colony",
    "normalize_planet_type",
    "planned_action_to_dict",
]
