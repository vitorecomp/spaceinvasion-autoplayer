"""SpaceInvasion Classic catalog escape-fuel estimation and dynamic pad fuel-floor guards."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import time

from backend.core._inflight import parse_ship_counts_text
from backend.core.catalog import SHIP_SLUG_BY_KEY, cap_json_int, resolve_unit, safe_int, safe_key
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.coords import flight_distance as flight_distance_units
from backend.core.flight_math import estimate_fleet_flight_seconds, fleeter_fuel_multiplier, ship_effective_speed
from backend.core.hostile_alerts import effective_now_ts, pick_escape_destination, resolve_hostile_locked_planet_ids
from backend.core.model import GameState, PlanetState, normalize_planet_type

DEFAULT_ESCAPE_FUEL_PAD_FLOOR_SPICE: int = 500
RAID_COLONY_ESCAPE_FUEL_PAD_FLOOR_SPICE: int = 10_000
DEFAULT_ESCAPE_FUEL_LOOKAHEAD_MINUTES: int = 60
ESCAPE_FUEL_PAD_MULTIPLIER: float = 1.5
ESCAPE_FUEL_DISTANCE_DIVISOR: float = 1500.0
ESCAPE_FUEL_PAD_FLOOR_META_KEY: str = "escape_fuel_pad_floor_spice"
ESCAPE_FUEL_LOOKAHEAD_META_KEY: str = "escape_fuel_lookahead_minutes"

_INCOMING_CONVOY_TOKENS: tuple[str, ...] = ("transport", "station", "convoy", "transfer")
_RETURNING_TOKENS: tuple[str, ...] = ("return", "rück", "rueck")


@dataclass(frozen=True)
class EscapeFuelFloorBreakdown:
    """Breakdown of a planet's Spice escape-fuel pad floor (`max(cfg_floor, 1.5 * raw_fuel)`)."""

    planet_id: int
    planet_coords: str
    escape_target_coords: str
    docked_ships: dict[str, int]
    arriving_ships: dict[str, int]
    docked_fuel_spice: int
    arriving_fuel_spice: int
    raw_escape_fuel_spice: int
    dynamic_floor_spice: int
    configured_floor_spice: int
    floor_spice: int
    lookahead_minutes: int


def _mobile_ship_counts(ships: Mapping[str, object] | None) -> dict[str, int]:
    out: dict[str, int] = {}
    if not isinstance(ships, Mapping):
        return out
    for raw_k, raw_v in ships.items():
        k_s = safe_key(raw_k).strip().lower()
        if not k_s or k_s == "s9" or k_s not in SHIP_SLUG_BY_KEY:
            continue
        cnt = max(0, int(cap_json_int(coerce_int(raw_v, 0))))
        if cnt > 0:
            out[k_s] = int(cap_json_int(out.get(k_s, 0) + cnt))
    return out


def _ship_base_fuel(ship_key: str) -> int:
    slug = SHIP_SLUG_BY_KEY.get(ship_key, ship_key)
    info = resolve_unit("ships", slug)
    stats = info.get("stats") if isinstance(info, Mapping) else None
    if not isinstance(stats, Mapping):
        return 0
    return max(0, safe_int(stats.get("fuel", 0), 0))


def is_raid_colony_planet(planet: PlanetState | None) -> bool:
    """Return True when ``planet`` is a raid colony (`planet_type=='raid'` or `[RK]` marker)."""
    return planet is not None and (normalize_planet_type(planet) == "raid" or "[rk]" in str(planet.name or "").lower())


def estimate_escape_fuel_spice(
    ships: Mapping[str, object] | None,
    *,
    origin_coords: object,
    dest_coords: object,
    researches: Mapping[str, object] | None = None,
    specs: Mapping[str, object] | None = None,
) -> int:
    """Estimate round-trip escape Spice fuel at 100% speed from the ship catalog and coordinate distance.

    Uses ``sum(qty * base_fuel * (flight_distance / 1500.0) * (v_fleet / v_ship))`` scaled by
    ``fleeter_fuel_multiplier(specs)``. For pure Imperial starbase saves from Hub
    ``02:380:12 -> 02:380:08`` (``fd=1020``), ``74 * 250 * 1020 / 1500 = 12,580`` exact at Fleeter T0.
    """
    mobile = _mobile_ship_counts(ships)
    if not mobile:
        return 0
    speeds: dict[str, float] = {}
    for sk in mobile:
        spd = ship_effective_speed(sk, researches, specs=specs)
        speeds[sk] = spd if spd > 0.0 else 1.0
    v_fleet = min(speeds.values())
    orig_n = normalize_coords(origin_coords)
    dest_n = normalize_coords(dest_coords)
    if orig_n and dest_n:
        fd = flight_distance_units(orig_n, dest_n)
    else:
        fd = 1000.0
    total = 0.0
    for sk, qty in mobile.items():
        bf = _ship_base_fuel(sk)
        if bf <= 0:
            continue
        ratio = v_fleet / speeds[sk] if speeds[sk] > 0.0 else 1.0
        total += float(qty) * float(bf) * (fd / ESCAPE_FUEL_DISTANCE_DIVISOR) * ratio
    total *= fleeter_fuel_multiplier(specs)
    if not math.isfinite(total) or total <= 0.0:
        return 0
    return int(cap_json_int(math.ceil(total)))


def resolve_escape_fuel_settings(
    state: GameState | None,
    cfg: StrategyConfig | None = None,
) -> tuple[int, int]:
    """Return `(pad_floor_spice, lookahead_minutes)` from `cfg` or `state.raid_stats` metadata."""
    if isinstance(cfg, StrategyConfig):
        floor_v = max(
            0, coerce_int(getattr(cfg, ESCAPE_FUEL_PAD_FLOOR_META_KEY, DEFAULT_ESCAPE_FUEL_PAD_FLOOR_SPICE), 500)
        )
        look_v = max(
            0,
            min(
                720, coerce_int(getattr(cfg, ESCAPE_FUEL_LOOKAHEAD_META_KEY, DEFAULT_ESCAPE_FUEL_LOOKAHEAD_MINUTES), 60)
            ),
        )
        return floor_v, look_v
    rs = getattr(state, "raid_stats", None) if state is not None else None
    if isinstance(rs, Mapping):
        floor_v = max(0, coerce_int(rs.get(ESCAPE_FUEL_PAD_FLOOR_META_KEY), DEFAULT_ESCAPE_FUEL_PAD_FLOOR_SPICE))
        look_v = max(
            0, min(720, coerce_int(rs.get(ESCAPE_FUEL_LOOKAHEAD_META_KEY), DEFAULT_ESCAPE_FUEL_LOOKAHEAD_MINUTES))
        )
        return floor_v, look_v
    return DEFAULT_ESCAPE_FUEL_PAD_FLOOR_SPICE, DEFAULT_ESCAPE_FUEL_LOOKAHEAD_MINUTES


def _job_remaining_seconds(job: object, *, ref_now: float) -> float | None:
    fin = coerce_finite_float(getattr(job, "finish_ts", None), 0.0)
    if fin > 0.0 and ref_now > 0.0:
        return max(0.0, fin - ref_now)
    rem = getattr(job, "remaining_seconds", None)
    if rem is None:
        return None
    rem_f = coerce_finite_float(rem, -1.0)
    return rem_f if rem_f >= 0.0 else None


def collect_due_to_land_fleet_cohorts(
    state: GameState | None,
    planet: PlanetState | None,
    *,
    lookahead_minutes: float = DEFAULT_ESCAPE_FUEL_LOOKAHEAD_MINUTES,
    now_ts: float | None = None,
    specs: Mapping[str, object] | None = None,
) -> list[dict[str, int]]:
    """Return per-fleet mobile ship dicts for own fleets due to land on `planet` within lookahead window."""
    if state is None or planet is None or lookahead_minutes <= 0.0:
        return []
    p_coords = normalize_coords(str(planet.coords or ""))
    if not p_coords:
        return []
    ref_now = (
        coerce_finite_float(now_ts, 0.0)
        if (now_ts is not None and coerce_finite_float(now_ts, 0.0) > 0.0)
        else effective_now_ts(state)
    )
    if ref_now <= 0.0:
        ref_now = time.time()
    lookahead_s = max(0.0, float(lookahead_minutes) * 60.0)
    single_planet = len(state.planets or ()) == 1
    cohorts: list[dict[str, int]] = []
    for job in state.active_queues or ():
        if str(getattr(job, "category", "") or "").strip().lower() != "fleet":
            continue
        if bool(getattr(job, "hostile", False)):
            continue
        name_s = str(getattr(job, "name", "") or "")
        det_s = str(getattr(job, "detail", "") or "")
        name_l = name_s.lower()
        det_l = det_s.lower()
        comb_l = f"{name_l} {det_l}"
        if det_l.strip().startswith(("shipyard", "weapons factory")):
            continue
        if "hostile" in comb_l or "enemy" in comb_l or "feind" in comb_l or name_l.startswith("incoming"):
            continue

        ships = _mobile_ship_counts(parse_ship_counts_text(det_s) or parse_ship_counts_text(name_s))
        if not ships:
            continue
        rem_s = _job_remaining_seconds(job, ref_now=ref_now)
        if rem_s is None or rem_s > lookahead_s:
            continue

        q_orig = normalize_coords(str(getattr(job, "origin_coords", "") or ""))
        is_returning = "↩" in name_s or any(tok in det_l for tok in _RETURNING_TOKENS)
        if is_returning:
            if q_orig == p_coords or (not q_orig and single_planet):
                cohorts.append(ships)
            continue

        if any(tok in comb_l for tok in _INCOMING_CONVOY_TOKENS):
            dest_c = normalize_coords(extract_coords_from_text(name_s) or extract_coords_from_text(det_s))
            if dest_c == p_coords and q_orig != p_coords:
                cohorts.append(ships)
            continue

        if q_orig == p_coords:
            dest_c = normalize_coords(extract_coords_from_text(name_s) or extract_coords_from_text(det_s))
            if dest_c and dest_c != p_coords:
                one_way_s = estimate_fleet_flight_seconds(
                    p_coords, dest_c, ships, researches=state.researches, round_trip=False, specs=specs
                )
                if (rem_s + one_way_s) <= lookahead_s:
                    cohorts.append(ships)
    return cohorts


def compute_planet_escape_fuel_floor(
    state: GameState | None,
    planet: PlanetState | None,
    cfg: StrategyConfig | None = None,
    *,
    now_ts: float | None = None,
    dest_coords: str | None = None,
    exclude_ships: Mapping[str, int] | None = None,
    configured_floor_override: int | None = None,
    lookahead_minutes_override: int | None = None,
) -> EscapeFuelFloorBreakdown:
    """Compute a planet's Spice pad floor = `max(cfg_floor, ceil(1.5 * fuel(docked + due <= lookahead)))`."""
    cfg_floor, lookahead_min = resolve_escape_fuel_settings(state, cfg)
    if configured_floor_override is not None:
        cfg_floor = max(0, coerce_int(configured_floor_override, cfg_floor))
    elif is_raid_colony_planet(planet):
        cfg_floor = max(cfg_floor, RAID_COLONY_ESCAPE_FUEL_PAD_FLOOR_SPICE)
    if lookahead_minutes_override is not None:
        lookahead_min = max(0, coerce_int(lookahead_minutes_override, lookahead_min))

    if planet is None:
        return EscapeFuelFloorBreakdown(
            planet_id=0,
            planet_coords="",
            escape_target_coords="",
            docked_ships={},
            arriving_ships={},
            docked_fuel_spice=0,
            arriving_fuel_spice=0,
            raw_escape_fuel_spice=0,
            dynamic_floor_spice=0,
            configured_floor_spice=cfg_floor,
            floor_spice=cfg_floor,
            lookahead_minutes=lookahead_min,
        )

    p_coords = normalize_coords(str(planet.coords or "")) or str(planet.coords or "")
    eff_now = (
        coerce_finite_float(now_ts, 0.0)
        if (now_ts is not None and coerce_finite_float(now_ts, 0.0) > 0.0)
        else (effective_now_ts(state) if state is not None else time.time())
    )
    eff_dest = normalize_coords(dest_coords) if dest_coords else ""
    if not eff_dest and state is not None:
        locked = resolve_hostile_locked_planet_ids(state, now_ts=eff_now)
        eff_dest = normalize_coords(pick_escape_destination(state, planet, exclude_pids=locked))
    if not eff_dest:
        eff_dest = p_coords

    docked = _mobile_ship_counts(planet.ships)
    if exclude_ships:
        excl = _mobile_ship_counts(exclude_ships)
        docked = {k: rem for k, cnt in docked.items() if (rem := cnt - excl.get(k, 0)) > 0}

    researches = state.researches if state is not None else None
    specs = getattr(state, "specs", None) if state is not None else None
    docked_fuel = estimate_escape_fuel_spice(
        docked, origin_coords=p_coords, dest_coords=eff_dest, researches=researches, specs=specs
    )

    cohorts = collect_due_to_land_fleet_cohorts(
        state, planet, lookahead_minutes=float(lookahead_min), now_ts=eff_now, specs=specs
    )
    arriving_tot: dict[str, int] = {}
    arriving_fuel = 0
    for cohort in cohorts:
        for sk, cnt in cohort.items():
            arriving_tot[sk] = arriving_tot.get(sk, 0) + cnt
        arriving_fuel += estimate_escape_fuel_spice(
            cohort, origin_coords=p_coords, dest_coords=eff_dest, researches=researches, specs=specs
        )

    raw_fuel = docked_fuel + arriving_fuel
    dyn_floor = int(cap_json_int(math.ceil(ESCAPE_FUEL_PAD_MULTIPLIER * float(raw_fuel)))) if raw_fuel > 0 else 0
    floor_spice = max(cfg_floor, dyn_floor)
    return EscapeFuelFloorBreakdown(
        planet_id=int(planet.planet_id),
        planet_coords=p_coords,
        escape_target_coords=eff_dest,
        docked_ships=docked,
        arriving_ships=arriving_tot,
        docked_fuel_spice=docked_fuel,
        arriving_fuel_spice=arriving_fuel,
        raw_escape_fuel_spice=raw_fuel,
        dynamic_floor_spice=dyn_floor,
        configured_floor_spice=cfg_floor,
        floor_spice=floor_spice,
        lookahead_minutes=lookahead_min,
    )


def resolve_pad_fuel_floor_spice(
    state: GameState | None,
    planet: PlanetState | None,
    cfg: StrategyConfig | None = None,
    *,
    pad_fuel_floors: Mapping[int, int] | None = None,
    fallback_floor: int = DEFAULT_ESCAPE_FUEL_PAD_FLOOR_SPICE,
    now_ts: float | None = None,
) -> int:
    """Resolve effective Spice pad fuel floor from explicit map, live fleet breakdown, or config fallback."""
    if planet is not None and isinstance(pad_fuel_floors, Mapping) and planet.planet_id in pad_fuel_floors:
        return max(0, coerce_int(pad_fuel_floors[planet.planet_id], fallback_floor))
    if state is not None and planet is not None:
        return compute_planet_escape_fuel_floor(state, planet, cfg, now_ts=now_ts).floor_spice
    cfg_floor = coerce_int(getattr(cfg, ESCAPE_FUEL_PAD_FLOOR_META_KEY, fallback_floor), fallback_floor)
    return max(0, fallback_floor, cfg_floor)


__all__ = [
    "DEFAULT_ESCAPE_FUEL_LOOKAHEAD_MINUTES",
    "DEFAULT_ESCAPE_FUEL_PAD_FLOOR_SPICE",
    "ESCAPE_FUEL_LOOKAHEAD_META_KEY",
    "ESCAPE_FUEL_PAD_FLOOR_META_KEY",
    "ESCAPE_FUEL_PAD_MULTIPLIER",
    "EscapeFuelFloorBreakdown",
    "RAID_COLONY_ESCAPE_FUEL_PAD_FLOOR_SPICE",
    "collect_due_to_land_fleet_cohorts",
    "compute_planet_escape_fuel_floor",
    "estimate_escape_fuel_spice",
    "is_raid_colony_planet",
    "resolve_escape_fuel_settings",
    "resolve_pad_fuel_floor_spice",
]
