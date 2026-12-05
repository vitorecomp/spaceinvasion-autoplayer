"""Pure SpaceInvasion Classic hull cargo capacity, transport packing, and Escape flight planning."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
from typing import Protocol

from backend.combat.fuel import estimate_escape_fuel_spice
from backend.core.catalog import SHIP_SLUG_BY_KEY, fmt_compact_int, resolve_unit, safe_int, safe_key
from backend.core.hostile_alerts import pack_escape_cargo
from backend.core.model import PlanetState, Resources
from backend.core.transport_hulls import load_transport_hulls

RESOURCE_KEYS: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice")
_WEIGHTED_PACK_TIE_ORDER: tuple[str, ...] = ("metal", "kryptonite", "spice", "pig_iron")


class ResourcesLike(Protocol):
    """Minimal read-only structural protocol for 4-resource bundles."""

    @property
    def pig_iron(self) -> int: ...

    @property
    def metal(self) -> int: ...

    @property
    def kryptonite(self) -> int: ...

    @property
    def spice(self) -> int: ...


@dataclass(frozen=True)
class EscapeFlightPlan:
    """Simulated or executable fleet-save dispatch maximizing saved resource value."""

    planet_id: int
    planet_coords: str
    target_coords: str
    ships: dict[str, int]
    cargo: Resources
    total_capacity: int
    fuel_reserved_spice: int
    duration_hint: str
    feasible: bool
    reason: str
    needed_fuel_spice: int = 0
    missing_fuel_spice: int = 0
    pad_fuel_floor_spice: int = 0


def _safe_fleet_int(value: object, default: int = 0) -> int:
    if value is None or isinstance(value, (bool, Mapping, list, tuple, set, frozenset, BaseException)):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else default
    return safe_int(value, default)


def fleet_cargo_capacity(ships: Mapping[str, int], *, miner_spec_level: int = 0) -> int:
    """Return total fleet cargo capacity in units across all non-zero ships."""
    total = 0
    if not isinstance(ships, Mapping):
        return 0
    for key, count in ships.items():
        cnt = _safe_fleet_int(count, 0)
        if cnt <= 0:
            continue
        key_s = safe_key(key)
        slug = SHIP_SLUG_BY_KEY.get(key_s, key_s)
        info = resolve_unit("ships", slug)
        if not info:
            continue
        stats = info.get("stats")
        cargo = _safe_fleet_int(stats.get("cargo", 0), 0) if isinstance(stats, Mapping) else 0
        total += cnt * cargo
    spec_lvl = min(100_000, max(0, _safe_fleet_int(miner_spec_level, 0)))
    if spec_lvl > 0:
        try:
            total = int(total * (1.0 + 0.05 * spec_lvl))
        except OverflowError:
            total = (total * (100 + 5 * spec_lvl)) // 100
    return total


def _collect_escape_ships(planet: PlanetState, *, save_solar_cells: bool) -> dict[str, int]:
    ships_to_save: dict[str, int] = {}
    for key, count in planet.ships.items():
        cnt = _safe_fleet_int(count, 0)
        if cnt <= 0:
            continue
        key_s = safe_key(key)
        if key_s != "s9" or save_solar_cells:
            ships_to_save[key_s] = cnt
    return ships_to_save


def plan_escape_flight(
    planet: PlanetState,
    *,
    target_coords: str,
    fuel_reserve_spice: int = 500,
    pad_fuel_floor_spice: int | None = None,
    researches: Mapping[str, object] | None = None,
    min_launch_fuel_spice: int | None = None,
    duration_hint: str = "next_login",
    save_solar_cells: bool = False,
    resource_weights: object = None,
    specs: Mapping[str, object] | None = None,
    ships_override: Mapping[str, int] | None = None,
) -> EscapeFlightPlan:
    """Pack saved resources in priority order: Metal -> Kryptonite -> Spice -> Pig iron.

    SpaceInvasion Classic Escape flights (`SAVE`) are invisible to Asteroid Galaxy scanners.
    """
    fuel_reserve = max(0, _safe_fleet_int(fuel_reserve_spice, 0))
    p_coords_s = safe_key(planet.coords)
    t_coords_s = safe_key(target_coords)
    dur_hint_s = safe_key(duration_hint)
    ships_to_save = (
        {
            k_s: int(v)
            for k, v in ships_override.items()
            if _safe_fleet_int(v, 0) > 0 and (k_s := safe_key(k).strip().lower()) != "s9"
        }
        if ships_override is not None
        else _collect_escape_ships(planet, save_solar_cells=save_solar_cells)
    )
    cap = fleet_cargo_capacity(ships_to_save)
    if not ships_to_save or cap <= 0:
        return EscapeFlightPlan(
            planet_id=planet.planet_id,
            planet_coords=p_coords_s,
            target_coords=t_coords_s,
            ships={},
            cargo=Resources(),
            total_capacity=0,
            fuel_reserved_spice=fuel_reserve,
            duration_hint=dur_hint_s,
            feasible=False,
            reason="No mobile ships with cargo capacity stationed on planet",
        )
    est_fuel = estimate_escape_fuel_spice(
        ships_to_save, origin_coords=p_coords_s, dest_coords=t_coords_s, researches=researches, specs=specs
    )
    eff_pad_floor = (
        max(0, _safe_fleet_int(pad_fuel_floor_spice, 0)) if pad_fuel_floor_spice is not None else fuel_reserve
    )
    res_spice = _safe_fleet_int(planet.resources.spice, 0)
    req_launch = (
        max(0, _safe_fleet_int(min_launch_fuel_spice, 0))
        if min_launch_fuel_spice is not None
        else min(fuel_reserve, 50)
    )
    if res_spice < req_launch and cap > 0:
        missing_spice = max(1, req_launch - res_spice)
        reason = f"Insufficient Spice for escape-flight fuel ({fmt_compact_int(res_spice)} available, need {fmt_compact_int(req_launch)}, missing {fmt_compact_int(missing_spice)})"
        return EscapeFlightPlan(
            planet_id=planet.planet_id,
            planet_coords=p_coords_s,
            target_coords=t_coords_s,
            ships=ships_to_save,
            cargo=Resources(),
            total_capacity=cap,
            fuel_reserved_spice=fuel_reserve,
            duration_hint=dur_hint_s,
            feasible=False,
            reason=reason,
            needed_fuel_spice=req_launch,
            missing_fuel_spice=missing_spice,
            pad_fuel_floor_spice=eff_pad_floor,
        )

    cargo = pack_escape_cargo(
        planet.resources,
        cap,
        fuel_reserve_spice=fuel_reserve,
        pad_fuel_floor_spice=pad_fuel_floor_spice,
        resource_weights=resource_weights,
    )
    ship_cnt_str = fmt_compact_int(sum(ships_to_save.values()))
    return EscapeFlightPlan(
        planet_id=planet.planet_id,
        planet_coords=p_coords_s,
        target_coords=t_coords_s,
        ships=ships_to_save,
        cargo=cargo,
        total_capacity=cap,
        fuel_reserved_spice=fuel_reserve,
        duration_hint=dur_hint_s,
        feasible=True,
        reason=f"Packed {cargo.format_short()} into {ship_cnt_str} ships",
        needed_fuel_spice=est_fuel,
        missing_fuel_spice=0,
        pad_fuel_floor_spice=eff_pad_floor,
    )


def extract_target_debris_components(raw_target: Mapping[str, object]) -> tuple[int, int, int, int] | None:
    """Extract `(pig_iron, metal, kryptonite, spice)` debris breakdown when present, else `None`."""
    if not isinstance(raw_target, Mapping):
        return None
    for nested_key in ("debris", "debris_available"):
        nested = raw_target.get(nested_key)
        if isinstance(nested, Mapping):
            vals = tuple(max(0, _safe_fleet_int(nested.get(rk, 0), 0)) for rk in RESOURCE_KEYS)
            if sum(vals) > 0:
                return vals[0], vals[1], vals[2], vals[3]
    prefixed = tuple(max(0, _safe_fleet_int(raw_target.get(f"debris_{rk}", 0), 0)) for rk in RESOURCE_KEYS)
    if sum(prefixed) > 0:
        return prefixed[0], prefixed[1], prefixed[2], prefixed[3]
    return None


def extract_target_debris_resources(raw_target: Mapping[str, object]) -> int:
    """Extract known total debris resources (Pig iron + Metal + Kryptonite + Spice) from a target mapping."""
    if not isinstance(raw_target, Mapping):
        return 0
    explicit_total = max(0, _safe_fleet_int(raw_target.get("debris_total", 0), 0))
    if explicit_total > 0:
        return explicit_total
    comp = extract_target_debris_components(raw_target)
    return sum(comp) if comp is not None else 0


def select_transport_ships(
    stationed_ships: Mapping[str, int],
    cargo_units: int,
    *,
    miner_spec_level: int = 0,
    prefer_fast_before_recycler: bool = False,
    raid_s3_reserve: int = 0,
) -> dict[str, int]:
    """Select the smallest hull mix able to carry `cargo_units` (`load_transport_hulls`).

    `stationed_ships` holds the hulls the colony may load (`transport_hulls_available`). Outside
    active ready-rubble windows, loads `s1 -> s11 -> s2 -> s3`; when
    `prefer_fast_before_recycler=True`, loads `s1 -> s2 -> unreserved s3 -> s11`.
    """
    if not isinstance(stationed_ships, Mapping) or cargo_units <= 0:
        return {}
    return load_transport_hulls(
        stationed_ships,
        int(cargo_units),
        lambda key: fleet_cargo_capacity({key: 1}, miner_spec_level=miner_spec_level),
        prefer_fast_before_recycler=prefer_fast_before_recycler,
        raid_s3_reserve=raid_s3_reserve,
    )


def _pack_resource_budget(avail_by_res: Mapping[str, int], cap_left: int) -> dict[str, int]:
    """Pack up to `cap_left` units from `avail_by_res`, proportionally when total exceeds `cap_left`."""
    cap = max(0, int(cap_left))
    clean = {rk: max(0, int(avail_by_res.get(rk, 0))) for rk in RESOURCE_KEYS}
    total_want = sum(clean.values())
    if cap <= 0 or total_want <= 0:
        return {rk: 0 for rk in RESOURCE_KEYS}
    if total_want <= cap:
        return clean
    packed = {rk: int((clean[rk] * cap) // total_want) for rk in RESOURCE_KEYS}
    rem_cap = cap - sum(packed.values())
    for rk in ("spice", "metal", "kryptonite", "pig_iron"):
        if rem_cap <= 0:
            break
        take = min(clean[rk] - packed[rk], rem_cap)
        if take > 0:
            packed[rk] += take
            rem_cap -= take
    return packed


def pack_weighted_resource_budget(
    avail_by_res: Mapping[str, int],
    cap_left: int,
    resource_weights: Mapping[str, float] | None = None,
) -> dict[str, int]:
    """Pack up to `cap_left` units by descending `resource_weights` (tie-break: M -> K -> S -> P)."""
    cap = max(0, int(cap_left))
    clean = {rk: max(0, int(avail_by_res.get(rk, 0))) for rk in RESOURCE_KEYS}
    total_want = sum(clean.values())
    if cap <= 0 or total_want <= 0:
        return dict.fromkeys(RESOURCE_KEYS, 0)
    if total_want <= cap:
        return clean
    if not isinstance(resource_weights, Mapping):
        return _pack_resource_budget(clean, cap)

    def _rank(rk: str) -> tuple[float, int]:
        raw_w = resource_weights.get(rk, 0.0)
        w = (
            float(raw_w)
            if isinstance(raw_w, (int, float)) and not isinstance(raw_w, bool) and math.isfinite(raw_w)
            else 0.0
        )
        return (-max(0.0, w), _WEIGHTED_PACK_TIE_ORDER.index(rk))

    packed = dict.fromkeys(RESOURCE_KEYS, 0)
    rem_cap = cap
    for rk in sorted(RESOURCE_KEYS, key=_rank):
        if rem_cap <= 0:
            break
        take = min(clean[rk], rem_cap)
        if take > 0:
            packed[rk] = take
            rem_cap -= take
    return packed


def _res_to_dict(bundle: ResourcesLike) -> dict[str, int]:
    return {
        rk: max(0, int(val))
        for rk, val in (
            ("pig_iron", bundle.pig_iron),
            ("metal", bundle.metal),
            ("kryptonite", bundle.kryptonite),
            ("spice", bundle.spice),
        )
    }


def top_up_transport_cargo(
    packed: Resources,
    need: Resources,
    surplus: Resources,
    dest_free_storage: Resources | None,
    capacity: int,
) -> Resources:
    """Top up `packed` with additional spare `surplus` up to `capacity` and `dest_free_storage`."""
    cap_left = max(0, int(capacity))
    base = _res_to_dict(packed)
    rem_cap = max(0, cap_left - sum(base.values()))
    if rem_cap <= 0:
        return Resources(**base)

    need_d = _res_to_dict(need)
    surplus_d = _res_to_dict(surplus)
    dest_d = _res_to_dict(dest_free_storage) if dest_free_storage is not None else None

    extra_avail: dict[str, int] = {}
    for rk in RESOURCE_KEYS:
        if dest_d is not None:
            extra_avail[rk] = min(surplus_d[rk], max(0, dest_d[rk] - base[rk]))
        else:
            extra_avail[rk] = surplus_d[rk]

    req_extra = {rk: extra_avail[rk] if need_d[rk] > 0 else 0 for rk in RESOURCE_KEYS}
    add1 = _pack_resource_budget(req_extra, rem_cap)
    for rk in RESOURCE_KEYS:
        if add1[rk] > 0:
            base[rk] += add1[rk]
            extra_avail[rk] = max(0, extra_avail[rk] - add1[rk])
            rem_cap = max(0, rem_cap - add1[rk])

    if rem_cap > 0:
        add2 = _pack_resource_budget(extra_avail, rem_cap)
        for rk in RESOURCE_KEYS:
            base[rk] += add2[rk]

    return Resources(**base)


def pack_transport_cargo(
    need: Resources,
    surplus: Resources,
    dest_free_storage: Resources | None,
    capacity: int,
    *,
    fill_to_capacity: bool = False,
) -> Resources:
    """Pack transport cargo satisfying `need` bounded by `surplus`, `dest_free_storage`, and `capacity`."""
    cap_left = max(0, int(capacity))
    if cap_left <= 0:
        return Resources()
    need_d = _res_to_dict(need)
    surplus_d = _res_to_dict(surplus)
    dest_d = _res_to_dict(dest_free_storage) if dest_free_storage is not None else None

    avail_by_res = {
        rk: min(need_d[rk], surplus_d[rk], dest_d[rk]) if dest_d is not None else min(need_d[rk], surplus_d[rk])
        for rk in RESOURCE_KEYS
    }

    packed_map = _pack_resource_budget(avail_by_res, cap_left)
    packed_res = Resources(**packed_map)
    if fill_to_capacity and packed_res.total() < cap_left:
        rem_surplus = Resources(
            max(0, surplus_d["pig_iron"] - packed_res.pig_iron),
            max(0, surplus_d["metal"] - packed_res.metal),
            max(0, surplus_d["kryptonite"] - packed_res.kryptonite),
            max(0, surplus_d["spice"] - packed_res.spice),
        )
        return top_up_transport_cargo(packed_res, need, rem_surplus, dest_free_storage, cap_left)
    return packed_res
