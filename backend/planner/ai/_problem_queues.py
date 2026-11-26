"""Transport-time estimation, friendly inbound cargo, and Blast furnace summaries."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import math
from typing import Protocol, TypeVar, runtime_checkable

from backend.combat.flight import estimate_fleet_flight_seconds, ship_effective_speed
from backend.core.coercion import coerce_finite_float, coerce_int, coerce_optional_int
from backend.core.config import safe_cfg_bool
from backend.core.coords import flight_distance as _flight_distance_units
from backend.core.coords import normalize_coords
from backend.core.model import Resources, normalize_planet_type
from backend.core.universe_profile import (
    effective_flight_seconds_scale,
    min_flight_seconds_for_mission,
    resolve_universe_profile,
)
from backend.planner.ai._sim_types import int_mapping, list_of_mappings
from backend.planner.ai._types import (
    EMBEDDED_COORDS_RE,
    PATH_NEVER,
    GameStateLike,
    HostileFlagged,
    PlanetLike,
    QueueJobLike,
    ResourcesLike,
    is_active_construction_status,
    is_queue_job_expired,
    is_valid_coords,
    resources_tuple,
)

_T = TypeVar("_T")


DEFAULT_FALLBACK_TIME_FACTOR: float = 255.0


@runtime_checkable
class TravelLawConfigLike(Protocol):
    """Structural config interface exposing the AI travel-law toggle without ``getattr``."""

    ai_use_measured_travel_law: bool


def travel_law_settings_effective_key(source: object) -> bool:
    """Return canonical ``ai_use_measured_travel_law`` boolean for drift checks and param sync.

    A result/meta mapping lacking ``ai_use_measured_travel_law`` (or ``None``) represents a legacy plan
    computed under ``_plan_travel_seconds`` (``False``), so landing ``True`` triggers auto-replan once.
    """
    if isinstance(source, TravelLawConfigLike):
        return bool(source.ai_use_measured_travel_law)
    if isinstance(source, Mapping):
        if "ai_use_measured_travel_law" not in source:
            return False
        return safe_cfg_bool(source.get("ai_use_measured_travel_law"), False)
    return False


def _pick_transport_hull(pool: Mapping[str, object] | None) -> str | None:
    if not isinstance(pool, Mapping):
        return None
    s3 = max(0, coerce_int(pool.get("s3"), 0))
    s2 = max(0, coerce_int(pool.get("s2"), 0))
    s1 = max(0, coerce_int(pool.get("s1"), 0))
    if s3 > 0 and s2 == 0 and s1 == 0:
        return "s3"
    if s2 > 0 and s1 == 0:
        return "s2"
    if s1 > 0:
        return "s2" if s2 * 25_000 >= max(1, int((s2 * 25_000 + s1 * 5_000) * 0.80)) else "s1"
    return "s2" if s2 > 0 else ("s3" if s3 > 0 else None)


def _plan_travel_seconds(distance_units: float, speed: float) -> float:
    """Legacy linear rollout travel formula (``10 + 4765 * dist / speed``) when measured law is disabled."""
    return round(max(1.0, 10.0 + (4765.0 * distance_units) / max(1.0, speed)), 2)


def estimate_interplanet_transport_seconds(
    origin_coords: str,
    target_coords: str,
    *,
    origin_ships: Mapping[str, object] | None = None,
    empire_ships: Mapping[str, object] | None = None,
    researches: Mapping[str, object] | None = None,
    fallback_distance_units: float = 1175.0,
    fallback_time_factor: float = DEFAULT_FALLBACK_TIME_FACTOR,
    use_measured_travel_law: bool = True,
) -> tuple[float, float, str]:
    """Return ``(one_way_seconds, distance_units, representative_hull)`` between two colonies."""
    orig, dest = str(origin_coords or "").strip(), str(target_coords or "").strip()
    if orig and dest and normalize_coords(orig) == normalize_coords(dest):
        return 0.0, 0.0, "local"
    hull = _pick_transport_hull(origin_ships) or _pick_transport_hull(empire_ships) or "s2"
    hull_speed = float(ship_effective_speed(hull, researches))
    has_coords = is_valid_coords(orig) and is_valid_coords(dest)
    dist = float(_flight_distance_units(orig, dest)) if has_coords else max(100.0, float(fallback_distance_units))
    if not use_measured_travel_law:
        eff_speed = (hull_speed if hull_speed > 0.0 else 3000.0) if has_coords else max(100.0, hull_speed)
        return _plan_travel_seconds(dist, eff_speed), round(dist, 2), hull
    if has_coords:
        ow = estimate_fleet_flight_seconds(orig, dest, {hull: 1}, researches=researches, round_trip=False)
        return ow, round(dist, 2), hull
    factor = max(100.0, float(fallback_time_factor))
    eff_speed = hull_speed if hull_speed > 0.0 else 3000.0
    prof = resolve_universe_profile()
    min_ow = min_flight_seconds_for_mission("TRANSPORT", prof)
    ow = round(max(1.0, min_ow, effective_flight_seconds_scale(prof) * factor / math.sqrt(eff_speed)), 2)
    return ow, round(dist, 2), hull


def resolve_untagged_building_job_planet(
    bid: int | None,
    tgt_lvl: int | None,
    planets: Sequence[PlanetLike],
    active_p: PlanetLike | None,
) -> PlanetLike | None:
    """Safely attribute a legacy ``QueueJob(category='building', origin_coords='')`` without falsely blocking ``active_p``."""
    if active_p is None:
        return None
    active_offers = active_p.building_offers
    if any(is_active_construction_status(off.status_text) for off in active_offers):
        return active_p
    if active_offers and bid is not None and tgt_lvl is not None and active_p.building_level(bid) + 1 != tgt_lvl:
        offer_matches = [
            p
            for p in planets
            if p.planet_id != active_p.planet_id
            and any(
                coerce_optional_int(off.building_id, None) == bid and is_active_construction_status(off.status_text)
                for off in p.building_offers
            )
        ]
        if len(offer_matches) == 1:
            return offer_matches[0]
        level_matches = [
            p for p in planets if p.planet_id != active_p.planet_id and p.building_level(bid) + 1 == tgt_lvl
        ]
        return level_matches[0] if len(level_matches) == 1 else None
    return active_p


def parse_friendly_inbound_fleet_job(
    job: QueueJobLike,
    coords_to_key: Mapping[str, _T],
    *,
    state_ts: float = 0.0,
    skip_expired: bool = False,
    strict_hostile_text: bool = True,
    use_last_coords: bool = True,
) -> tuple[_T, tuple[float, float, float, float], bool, str] | None:
    """Parse one non-hostile fleet queue job into ``(dest_key, cargo_tuple, is_returning, name)`` if inbound."""
    if str(job.category or "").strip().lower() != "fleet":
        return None
    if skip_expired and is_queue_job_expired(job, state_ts):
        return None
    q_name, q_det = str(job.name or ""), str(job.detail or "")
    q_name_l, q_det_l = q_name.lower(), q_det.lower()
    if q_det_l.strip().startswith(("shipyard", "weapons factory")):
        return None
    if isinstance(job, HostileFlagged) and bool(job.hostile):
        return None
    if strict_hostile_text and (
        "hostile" in q_name_l or "hostile" in q_det_l or "enemy" in q_name_l or "enemy" in q_det_l
    ):
        return None
    raw_cargo = job.cargo
    if raw_cargo is None:
        return None
    if isinstance(raw_cargo, Mapping):
        cargo_tuple: tuple[float, float, float, float] = (
            max(0.0, coerce_finite_float(raw_cargo.get("pig_iron"), 0.0)),
            max(0.0, coerce_finite_float(raw_cargo.get("metal"), 0.0)),
            max(0.0, coerce_finite_float(raw_cargo.get("kryptonite"), 0.0)),
            max(0.0, coerce_finite_float(raw_cargo.get("spice"), 0.0)),
        )
    elif isinstance(raw_cargo, ResourcesLike):
        cargo_tuple = resources_tuple(raw_cargo)
    else:
        return None
    if sum(cargo_tuple) <= 0.0:
        return None
    is_returning = ("return" in q_det_l) or ("↩" in q_name)
    dest_key: _T | None = None
    if is_returning:
        orig = str(job.origin_coords or "").strip()
        if orig:
            dest_key = coords_to_key.get(orig)
            if dest_key is None:
                dest_key = coords_to_key.get(normalize_coords(orig))
    elif any(tok in q_name_l or tok in q_det_l for tok in ("transport", "station")):
        coord_matches = EMBEDDED_COORDS_RE.findall(q_name) or EMBEDDED_COORDS_RE.findall(q_det)
        if coord_matches:
            raw_dst = coord_matches[-1] if use_last_coords else coord_matches[0]
            dest_key = coords_to_key.get(raw_dst)
            if dest_key is None:
                dest_key = coords_to_key.get(normalize_coords(raw_dst))
    return None if dest_key is None else (dest_key, cargo_tuple, is_returning, q_name)


def compute_inbound_friendly_cargo_by_planet(state: GameStateLike | None) -> dict[int, Resources]:
    """Return ``{planet_id: Resources}`` of non-hostile inbound fleet cargo heading to each normal colony."""
    if state is None:
        return {}
    state_ts = max(0.0, coerce_finite_float(state.timestamp, 0.0))
    pid_by_coords: dict[str, int] = {}
    for p in state.planets:
        if normalize_planet_type(p) != "normal":
            continue
        c = str(p.coords or "").strip()
        if c:
            pid_by_coords[c] = int(p.planet_id)
            pid_by_coords[normalize_coords(c)] = int(p.planet_id)
    if not pid_by_coords:
        return {}
    totals: dict[int, list[float]] = {}
    for job in state.active_queues:
        parsed = parse_friendly_inbound_fleet_job(job, pid_by_coords, state_ts=state_ts, skip_expired=True)
        if parsed is None:
            continue
        dest_pid, cargo_tuple, _ret, _name = parsed
        buf = totals.setdefault(int(dest_pid), [0.0, 0.0, 0.0, 0.0])
        for pos in range(4):
            buf[pos] += float(cargo_tuple[pos])
    out: dict[int, Resources] = {}
    for pid, buf in totals.items():
        res = Resources(
            pig_iron=max(0, int(round(buf[0]))),
            metal=max(0, int(round(buf[1]))),
            kryptonite=max(0, int(round(buf[2]))),
            spice=max(0, int(round(buf[3]))),
        )
        if not res.is_zero():
            out[pid] = res
    return out


def summarize_blast_furnace_entries(entries: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """Summarize per-colony Blast furnace (``b2``) levels and live throttle percentages."""
    planets_out: list[dict[str, object]] = []
    for row in entries:
        if not isinstance(row, Mapping):
            continue
        b2_lvl = max(0, coerce_int(row.get("b2_level"), 0))
        pct = max(0, min(100, coerce_int(row.get("initial_pct"), 100))) if b2_lvl > 0 else 0
        planets_out.append(
            {
                "planet_index": coerce_int(row.get("planet_index"), -1),
                "planet_id": coerce_int(row.get("planet_id"), 0),
                "coords": str(row.get("coords") or ""),
                "name": str(row.get("name") or row.get("coords") or ""),
                "b2_level": b2_lvl,
                "initial_pct": pct,
                "initial_enabled": bool(b2_lvl > 0 and pct > 0),
                "rate_known": bool(row.get("rate_known", False)),
            }
        )
    b2_cap = [row for row in planets_out if coerce_int(row["b2_level"], 0) > 0]
    enabled = sum(1 for row in b2_cap if bool(row["initial_enabled"]))
    full_on = sum(1 for row in b2_cap if coerce_int(row["initial_pct"], 0) >= 100)
    full_off = sum(1 for row in b2_cap if coerce_int(row["initial_pct"], 0) <= 0)
    if not b2_cap:
        mode, any_on, all_on = "none", False, False
    elif full_on == len(b2_cap):
        mode, any_on, all_on = "on", True, True
    elif full_off == len(b2_cap):
        mode, any_on, all_on = "off", False, False
    else:
        mode, any_on, all_on = "mixed", enabled > 0, enabled == len(b2_cap)
    return {
        "mode": mode,
        "any_enabled": any_on,
        "all_enabled": all_on,
        "enabled_count": enabled,
        "disabled_count": len(b2_cap) - enabled,
        "total_b2_planets": len(b2_cap),
        "planets": planets_out,
    }


def summarize_live_blast_furnace_state(state: GameStateLike | None) -> dict[str, object]:
    """Capture live Blast furnace (``b2``) enabled/disabled state across owned normal colonies."""
    if state is None:
        return summarize_blast_furnace_entries(())
    normal_planets = [p for p in state.planets if normalize_planet_type(p) == "normal"]
    entries: list[dict[str, object]] = []
    for idx, p in enumerate(normal_planets):
        b2_lvl = max(0, int(p.buildings.get("b2", 0) or 0))
        eco_rates = p.economy_rates
        pct = max(0, min(100, coerce_int(eco_rates.get("resource2", 100), 100))) if b2_lvl > 0 else 0
        entries.append(
            {
                "planet_index": idx,
                "planet_id": int(p.planet_id),
                "coords": str(p.coords or ""),
                "name": str(p.name or p.coords or ""),
                "b2_level": b2_lvl,
                "initial_pct": pct,
                "rate_known": "resource2" in eco_rates,
            }
        )
    return summarize_blast_furnace_entries(entries)


def build_initial_blast_furnace(
    problem: Mapping[str, object], planets: Sequence[Mapping[str, object]]
) -> tuple[dict[str, object], tuple[dict[str, object], ...]]:
    """Build initial Blast furnace summary and b2-capable planet descriptors for simulator state."""
    raw_init_bf = problem.get("initial_blast_furnace")
    if isinstance(raw_init_bf, Mapping) and isinstance(raw_init_bf.get("planets"), Sequence):
        summary = summarize_blast_furnace_entries(list_of_mappings(raw_init_bf.get("planets")))
    else:
        entries: list[dict[str, object]] = []
        for idx, p in enumerate(planets):
            if not bool(p.get("founded")):
                continue
            lvls = int_mapping(p.get("levels"))
            b2_lvl = lvls.get("b2", 0)
            entries.append(
                {
                    "planet_index": coerce_int(p.get("index"), idx),
                    "planet_id": coerce_int(p.get("planet_id"), idx + 1),
                    "coords": str(p.get("coords") or ""),
                    "name": str(p.get("name") or p.get("coords") or ""),
                    "b2_level": b2_lvl,
                    "initial_pct": coerce_int(p.get("blast_furnace_pct"), 100 if b2_lvl > 0 else 0),
                    "rate_known": bool(p.get("blast_furnace_rate_known", False)),
                }
            )
        summary = summarize_blast_furnace_entries(entries)
    capable = tuple(row for row in list_of_mappings(summary.get("planets")) if coerce_int(row.get("b2_level"), 0) > 0)
    return summary, capable


def best_donor_travel_sec(
    dest_planet: PlanetLike,
    normal_planets: Sequence[PlanetLike],
    empire_ships: Mapping[str, int],
    researches: Mapping[str, int],
    *,
    use_measured_travel_law: bool = True,
) -> float:
    """Return minimum one-way transport travel seconds from any donor normal planet to ``dest_planet``."""
    ship_donors = [
        p
        for p in normal_planets
        if p.planet_id != dest_planet.planet_id
        and sum(max(0, int((p.ships or {}).get(sk, 0) or 0)) for sk in ("s1", "s2", "s3")) > 0
    ]
    pool = ship_donors if ship_donors else [p for p in normal_planets if p.planet_id != dest_planet.planet_id]
    best_s = PATH_NEVER
    for src in pool:
        ow_s, _, _ = estimate_interplanet_transport_seconds(
            str(src.coords),
            str(dest_planet.coords),
            origin_ships=src.ships,
            empire_ships=empire_ships,
            researches=researches,
            use_measured_travel_law=use_measured_travel_law,
        )
        if ow_s < best_s:
            best_s = ow_s
    return 0.0 if not math.isfinite(best_s) else float(best_s)


def make_donor_lead_lookup(
    normal_planets: Sequence[PlanetLike],
    empire_ships: Mapping[str, int],
    researches: Mapping[str, int],
    dispatch_delay_sec: float,
    use_measured_travel_law: bool,
) -> Callable[[PlanetLike], float]:
    """Return a per-planet lead-seconds evaluator (dispatch delay + shortest donor travel)."""

    def _lead(dest: PlanetLike) -> float:
        return dispatch_delay_sec + best_donor_travel_sec(
            dest, normal_planets, empire_ships, researches, use_measured_travel_law=use_measured_travel_law
        )

    return _lead
