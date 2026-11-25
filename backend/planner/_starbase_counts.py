"""Counting, prerequisite resolution, and status summary helpers for Imperial starbases (`s16`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Protocol, runtime_checkable

from backend.core import catalog
from backend.core._inflight import count_in_flight_ships_by_planet, parse_ship_counts_text
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.coercion import coerce_finite_float, coerce_int, coerce_optional_int
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.model import Resources, normalize_planet_type
from backend.core.planet_limit import should_latch_program_phase
from backend.core.ship_timing import max_ship_order_quantity_before_end
from backend.core.shipyard_ledger import (
    is_shipyard_queue_job,
    queue_job_ship_id_and_count,
    shipyard_job_belongs_to_planet,
    simulate_planet_shipyard_queue,
)
from backend.core.shipyard_ledger import (
    starbases_ordered_in_ledger as starbases_ordered_in_ledger,
)
from backend.planner import research_program

STARBASE_PROGRAM_PREFIX: str = "Starbase program:"
STARBASE_GATHER_COOLDOWN_S: float = 7200.0
STARBASE_SHIP_ID: int = 16
STARBASE_SHIP_KEY: str = "s16"
STARBASE_SHIP_SLUG: str = "imperial-starbase"
WEAPONS_FACTORY_ID: int = 9
BLACK_HOLE_KEY: str = "r15"
BLACK_HOLE_REQUIRED_LEVEL: int = 2
_DEFAULT_MAX_PLANETS: int = 11
_DEFAULT_MIN_WF: int = 13
_DEFAULT_FIRST_SQUADRON: int = 3
_ACTIVE_CONSTRUCTION_TOKENS: tuple[str, ...] = (
    "in progress",
    "in construction",
    "active building",
    "constructing",
    "under construction",
)
_BLDG_LVL_RE = re.compile(r"^(.*?)\s*(?:->\s*)?(?:level|lvl|l)\s*(\d{1,3})\b", re.IGNORECASE | re.ASCII)


def is_active_construction_status(status_text: object) -> bool:
    """Return True when `status_text` marks an active building construction offer."""
    st = str(status_text or "").lower()
    return any(tok in st for tok in _ACTIVE_CONSTRUCTION_TOKENS)


class _ResourcesProto(Protocol):
    @property
    def pig_iron(self) -> int: ...
    @property
    def metal(self) -> int: ...
    @property
    def kryptonite(self) -> int: ...
    @property
    def spice(self) -> int: ...


class _BuildingOfferProto(Protocol):
    @property
    def building_id(self) -> int | None: ...
    @property
    def target_level(self) -> int | None: ...
    @property
    def cost(self) -> _ResourcesProto: ...
    @property
    def can_build(self) -> bool: ...
    @property
    def status_text(self) -> str: ...
    @property
    def build_href(self) -> str | None: ...


class _OfferProto(Protocol):
    @property
    def research_key(self) -> str: ...
    @property
    def target_level(self) -> int | None: ...
    @property
    def cost(self) -> _ResourcesProto: ...
    @property
    def can_research(self) -> bool: ...
    @property
    def active(self) -> bool: ...
    @property
    def research_href(self) -> str | None: ...


class _QueueProto(Protocol):
    @property
    def category(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def detail(self) -> str: ...
    @property
    def building_id(self) -> int | None: ...
    @property
    def target_level(self) -> int | None: ...
    @property
    def origin_coords(self) -> str: ...


@runtime_checkable
class _HostileQueueProto(Protocol):
    hostile: bool


@runtime_checkable
class _RaidStatsStateProto(Protocol):
    raid_stats: Mapping[str, object] | None


class _PlanetProto(Protocol):
    @property
    def planet_id(self) -> int: ...
    @property
    def coords(self) -> str: ...
    @property
    def planet_type(self) -> str: ...
    @property
    def fields_max(self) -> int: ...
    @property
    def fields_used(self) -> int: ...
    @property
    def buildings(self) -> Mapping[str, int]: ...
    @property
    def ships(self) -> Mapping[str, int]: ...
    @property
    def resources(self) -> _ResourcesProto: ...
    @property
    def building_offers(self) -> Sequence[_BuildingOfferProto]: ...
    def building_level(self, building_id: int) -> int: ...


class _StateProto(Protocol):
    @property
    def planets(self) -> Sequence[_PlanetProto]: ...
    @property
    def active_planet_id(self) -> int | None: ...
    @property
    def researches(self) -> Mapping[str, int]: ...
    @property
    def research_offers(self) -> Sequence[_OfferProto]: ...
    @property
    def active_queues(self) -> Sequence[_QueueProto]: ...


def as_resources(raw: object | None) -> Resources:
    """Coerce a resources mapping/object into a normalized `Resources` instance."""
    if raw is None or isinstance(raw, Resources):
        return raw if isinstance(raw, Resources) else Resources()
    return Resources(*(max(0, coerce_int(getattr(raw, k, 0), 0)) for k in ("pig_iron", "metal", "kryptonite", "spice")))


def resources_from_dict(cost_map: object) -> Resources:
    """Build a normalized `Resources` bundle from a catalog cost mapping."""
    if not isinstance(cost_map, Mapping):
        return Resources()
    return Resources(*(max(0, coerce_int(cost_map.get(k, 0), 0)) for k in ("pig_iron", "metal", "kryptonite", "spice")))


def normal_planet_count(state: _StateProto) -> int:
    """Return count of owned normal planets."""
    return sum(1 for p in (state.planets or ()) if normalize_planet_type(p) == "normal")


def config_max_planets(config: object | None) -> int:
    """Return configured `max_planets` threshold (>= 1)."""
    if config is None:
        return _DEFAULT_MAX_PLANETS
    return max(1, coerce_int(getattr(config, "max_planets", _DEFAULT_MAX_PLANETS), _DEFAULT_MAX_PLANETS))


def cfg_bool(config: object | None, attr: str, default: bool) -> bool:
    """Safely read boolean flag `attr` from config with `default` fallback."""
    if config is None:
        return default
    raw = getattr(config, attr, default)
    return bool(raw) if isinstance(raw, bool) else default


def cfg_int(config: object | None, attr: str, default: int, *, min_val: int) -> int:
    """Safely read integer setting `attr` from config clamped to `>= min_val`."""
    return default if config is None else max(min_val, coerce_int(getattr(config, attr, default), default))


def cfg_float(
    config: object | None,
    attr: str,
    default: float,
    *,
    min_val: float,
    max_val: float,
) -> float:
    """Safely read finite float setting `attr` from config clamped to `[min_val, max_val]`."""
    if config is None:
        return default
    raw = getattr(config, attr, default)
    if isinstance(raw, bool):
        return default
    val = coerce_finite_float(raw, default)
    return max(min_val, min(max_val, val))


def count_docked_starbases(state: _StateProto) -> int:
    """Return total Imperial starbases (`s16`) docked across non-raid planets."""
    total = 0
    for planet in state.planets or ():
        if normalize_planet_type(planet) == "raid":
            continue
        ships = planet.ships if isinstance(planet.ships, Mapping) else {}
        total += max(0, coerce_int(ships.get(STARBASE_SHIP_KEY, 0), 0))
    return total


def count_in_flight_starbases(state: _StateProto) -> int:
    """Return total Imperial starbases (`s16`) currently in flight on friendly missions."""
    counts = count_in_flight_ships_by_planet(state)
    empire = counts.get("empire_in_flight")
    if not isinstance(empire, Mapping):
        return 0
    return max(0, coerce_int(empire.get(STARBASE_SHIP_KEY, 0), 0))


def queued_starbases_in_job(job: _QueueProto) -> int:
    """Return count of Imperial starbases (`s16`) in shipyard job `job` (0 if unrelated)."""
    if not is_shipyard_queue_job(job):
        return 0
    sid, qty = queue_job_ship_id_and_count(job)
    if sid != STARBASE_SHIP_ID:
        return 0
    return int(qty) if (qty is not None and qty > 0) else 1


def count_queued_starbases(state: _StateProto, *, now_ts: float | None = None) -> int:
    """Return total unfinished Imperial starbases (`s16`) across all non-raid shipyards via the queue model."""
    planets = [p for p in (state.planets or ()) if normalize_planet_type(p) != "raid"]
    if not planets:
        return sum(queued_starbases_in_job(job) for job in (state.active_queues or ()))
    return sum(count_planet_queued_starbases(state, p, now_ts=now_ts) for p in planets)


def job_on_planet(state: _StateProto, planet: _PlanetProto, job: _QueueProto) -> bool:
    """Return True when `job` belongs on `planet` (shipyard origin-less jobs require active match)."""
    if is_shipyard_queue_job(job):
        return shipyard_job_belongs_to_planet(state, planet, job)
    norm_c = normalize_coords(planet.coords)
    q_orig = normalize_coords(job.origin_coords)
    if q_orig:
        return bool(norm_c) and q_orig == norm_c
    if state.active_planet_id is not None:
        return int(planet.planet_id) == int(state.active_planet_id)
    hub = select_hub_planet(state)
    return hub is not None and int(planet.planet_id) == int(hub.planet_id)


def _is_shipyard_queue_job(job: _QueueProto) -> bool:
    return is_shipyard_queue_job(job)


def count_planet_queued_starbases(
    state: _StateProto,
    planet: _PlanetProto,
    *,
    now_ts: float | None = None,
) -> int:
    """Return unfinished Imperial starbases (`s16`) queued on `planet` from the queue model."""
    model = simulate_planet_shipyard_queue(state, planet, now_ts=now_ts)
    return int(model.unfinished_by_ship.get(STARBASE_SHIP_ID, 0))


def planet_has_queued_shipyard(
    state: _StateProto,
    planet: _PlanetProto,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True when `planet` has any shipyard construction queued according to the queue model."""
    return bool(simulate_planet_shipyard_queue(state, planet, now_ts=now_ts).is_busy)


def has_outbound_starbase_station(state: _StateProto, origin: _PlanetProto, dest: _PlanetProto) -> bool:
    """Return True when an outbound `STATION` flight carrying (or unlabeled) `s16` is heading `origin -> dest`."""
    norm_dest = normalize_coords(dest.coords)
    if not norm_dest:
        return False
    for job in state.active_queues or ():
        if str(job.category or "").strip().lower() != "fleet":
            continue
        if isinstance(job, _HostileQueueProto) and bool(job.hostile):
            continue
        name_s = str(job.name or "").strip()
        detail_s = str(job.detail or "").strip()
        name_l, detail_l = name_s.lower(), detail_s.lower()
        if detail_l.startswith(("shipyard", "weapons factory")):
            continue
        comb = f"{name_l} {detail_l}"
        if (
            "hostile" in comb
            or "enemy" in comb
            or "feind" in comb
            or name_l.startswith("incoming")
            or detail_l.startswith("incoming")
        ):
            continue
        if (
            "station" not in name_l
            or "↩" in name_s
            or "return" in detail_l
            or "rück" in detail_l
            or "rueck" in detail_l
        ):
            continue
        if not job_on_planet(state, origin, job):
            continue
        dest_part = (
            name_s.split("→", 1)[1] if "→" in name_s else (name_s.split("->", 1)[1] if "->" in name_s else name_s)
        )
        dest_c = extract_coords_from_text(dest_part) or extract_coords_from_text(name_s)
        if not dest_c or normalize_coords(dest_c) != norm_dest:
            continue
        parsed = parse_ship_counts_text(detail_s)
        if not parsed or parsed.get(STARBASE_SHIP_KEY, 0) > 0:
            return True
    return False


def starbase_station_cooldowns_from_state(state: object) -> dict[int, float]:
    """Extract `{planet_id: latest_gather_ts}` from `state.raid_stats['starbase_station_cooldowns']`."""
    if not isinstance(state, _RaidStatsStateProto) or not isinstance(state.raid_stats, Mapping):
        return {}
    raw = state.raid_stats.get("starbase_station_cooldowns")
    if not isinstance(raw, Mapping):
        return {}
    out: dict[int, float] = {}
    for k, v in raw.items():
        pid = coerce_int(k, 0)
        ts = coerce_finite_float(v, 0.0)
        if pid > 0 and ts > 0.0:
            out[pid] = ts
    return out


def starbase_counts(state: _StateProto, *, now_ts: float | None = None) -> tuple[int, int, int]:
    """Return `(docked, in_flight, queued)` Imperial starbase counts."""
    return count_docked_starbases(state), count_in_flight_starbases(state), count_queued_starbases(state, now_ts=now_ts)


def select_hub_planet(state: _StateProto) -> _PlanetProto | None:
    """Return the empire's hub planet (reusing `research_program.select_lab_planet`)."""
    return research_program.select_lab_planet(state)


def program_unlock_active(state: _StateProto, config: object | None = None) -> bool:
    """Return True when starbase program is unlocked (latched or `min(max_planets, effective)` + research)."""
    if not cfg_bool(config, "starbase_program_enabled", True):
        return False
    if not should_latch_program_phase(state, config):
        return False
    researches = state.researches or {}
    if max(0, coerce_int(researches.get(BLACK_HOLE_KEY, 0), 0)) >= BLACK_HOLE_REQUIRED_LEVEL:
        return True
    return bool(
        research_program.program_phase_active(state, config) or research_program.program_is_complete(researches)
    )


def queue_job_building_id_lvl(job: _QueueProto) -> tuple[int | None, int | None]:
    """Extract `(building_id, target_level)` from a building `QueueJob`."""
    bid = coerce_optional_int(job.building_id, None)
    lvl = coerce_optional_int(job.target_level, None)
    if bid is None or lvl is None:
        m_b = _BLDG_LVL_RE.match(str(job.name or "").strip())
        if m_b:
            info_u = catalog.resolve_unit("buildings", m_b.group(1).strip())
            if isinstance(info_u, Mapping):
                bid = coerce_optional_int(info_u.get("id"), bid)
            lvl = coerce_optional_int(m_b.group(2), lvl)
    return bid, lvl


def _planet_fits_starbase_before_end(
    state: _StateProto,
    planet: _PlanetProto,
    *,
    rem_end_h: float,
    now_ts: float | None = None,
) -> bool:
    speedup = coerce_finite_float(getattr(state, "speedup_factor", 1.0), 1.0)
    if speedup <= 0.0:
        speedup = 1.0
    b9 = max(0, coerce_int(planet.building_level(WEAPONS_FACTORY_ID), 0))
    b17 = max(0, coerce_int(planet.building_level(17), 0))
    model = simulate_planet_shipyard_queue(state, planet, now_ts=now_ts)
    fit = max_ship_order_quantity_before_end(
        STARBASE_SHIP_ID,
        wf_level=b9,
        micro_level=b17,
        speedup=speedup,
        queued_hours=model.queued_hours,
        rem_end_hours=rem_end_h,
    )
    return fit is None or fit >= 1


def eligible_sink_shipyard_planets(
    state: _StateProto,
    hub: _PlanetProto,
    config: object | None,
    min_wf: int,
    *,
    now_ts: float | None = None,
) -> list[_PlanetProto]:
    """Return ordered shipyard planets (`hub` first, plus qualified colonies; overflows when hub hits end date)."""
    hub_ok = max(0, coerce_int(hub.building_level(WEAPONS_FACTORY_ID), 0)) >= min_wf
    out = [hub] if hub_ok else []
    if not cfg_bool(config, "starbase_colony_shipyards_enabled", True):
        return out
    hub_pid = int(hub.planet_id)
    cols = [
        p
        for p in (state.planets or ())
        if normalize_planet_type(p) == "normal"
        and int(p.planet_id) != hub_pid
        and max(0, coerce_int(p.building_level(WEAPONS_FACTORY_ID), 0)) >= min_wf
    ]
    cols.sort(key=lambda p: int(p.planet_id))
    rem_end_h = resolve_remaining_end_hours(state, config, now_ts=now_ts)
    if rem_end_h is not None:
        cols = [p for p in cols if _planet_fits_starbase_before_end(state, p, rem_end_h=rem_end_h, now_ts=now_ts)]
    hub_runs_past_end = bool(
        rem_end_h is not None
        and hub_ok
        and not _planet_fits_starbase_before_end(state, hub, rem_end_h=rem_end_h, now_ts=now_ts)
    )
    max_planets = cfg_int(config, "starbase_shipyard_max_planets", 0, min_val=0)
    if max_planets > 0 and not hub_runs_past_end:
        cap_cols = max(0, max_planets - 1) if out else max_planets
        cols = cols[:cap_cols]
    out.extend(cols)
    return out


def effective_hub_buildings_and_queue(state: _StateProto, hub: _PlanetProto) -> tuple[dict[str, int], int]:
    """Overlay in-flight building upgrades for `hub` and return `(effective_levels, queue_slots_used)`."""
    eff_b = {str(k): max(0, coerce_int(v, 0)) for k, v in (hub.buildings or {}).items()}
    norm_hub_coords = normalize_coords(hub.coords)
    is_active_hub = state.active_planet_id is None or int(hub.planet_id) == int(state.active_planet_id)
    queue_slots = 0
    queued_keys: set[tuple[int, int]] = set()

    for job in state.active_queues or ():
        if str(job.category or "").strip().lower() != "building":
            continue
        q_orig = normalize_coords(job.origin_coords)
        if not ((bool(norm_hub_coords) and q_orig == norm_hub_coords) or (not q_orig and is_active_hub)):
            continue
        bid, lvl = queue_job_building_id_lvl(job)
        if bid is not None:
            bkey = f"b{bid}"
            nxt = max(eff_b.get(bkey, 0) + 1, lvl or 0)
            eff_b[bkey] = max(eff_b.get(bkey, 0), nxt)
            queued_keys.add((bid, nxt))
        queue_slots += 1

    if is_active_hub:
        for off in hub.building_offers or ():
            if not is_active_construction_status(off.status_text):
                continue
            bid = coerce_optional_int(off.building_id, None)
            if bid is None:
                continue
            bkey = f"b{bid}"
            cur = eff_b.get(bkey, 0)
            nxt = max(cur + 1, coerce_int(off.target_level, cur + 1))
            eff_b[bkey] = max(cur, nxt)
            if (bid, nxt) not in queued_keys:
                queue_slots += 1
    return eff_b, queue_slots


def resolve_hub_building_step(
    bid: int,
    target_lvl: int,
    eff_buildings: Mapping[str, int],
    researches: Mapping[str, int],
    visited: frozenset[int],
) -> tuple[int, str, int, int, Sequence[Mapping[str, object]]] | None:
    """Resolve the next prerequisite or target building step toward `(bid, target_lvl)`."""
    if bid in visited:
        return None
    info = catalog.BUILDING_BY_ID.get(bid)
    slug = str(info.get("slug") or "") if isinstance(info, Mapping) else ""
    if not slug:
        return None
    cur = max(0, coerce_int(eff_buildings.get(f"b{bid}", 0), 0))
    if cur >= target_lvl:
        return None
    unmet = catalog.missing_prerequisites("buildings", slug, buildings=eff_buildings, researches=researches)
    next_visited = visited | {bid}
    for req in unmet:
        if req.get("category") != "buildings":
            continue
        req_id = coerce_optional_int(req.get("id"), None)
        if req_id is None and (req_slug := str(req.get("slug") or "").strip()):
            req_unit = catalog.resolve_unit("buildings", req_slug)
            if isinstance(req_unit, Mapping):
                req_id = coerce_optional_int(req_unit.get("id"), None)
        req_lvl = max(1, coerce_int(req.get("required", 1), 1))
        if req_id is not None:
            sub = resolve_hub_building_step(req_id, req_lvl, eff_buildings, researches, next_visited)
            if sub is not None:
                return sub
    bname = str((info or {}).get("name") or slug)
    res_unmet: list[Mapping[str, object]] = [req for req in unmet if req.get("category") == "research"]
    return bid, bname, cur + 1, target_lvl, res_unmet
