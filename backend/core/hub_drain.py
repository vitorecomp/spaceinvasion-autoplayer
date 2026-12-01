"""Shared leaf predicates for Hub Recycler drain (`P1 STATION`) and `s11` transport withholding."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import re
from typing import TypeVar

from backend.core.coercion import coerce_int
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.flight_math import estimate_fleet_flight_seconds

_PlanetT = TypeVar("_PlanetT")

HUB_SURPLUS_STATION_TAG: str = "[Hub surplus]"
PROBE_STATION_TAG: str = "[Probe seed]"
HUB_RAID_S3_STATION_TAG: str = "[Raid s3 seed]"
HUB_SURPLUS_DRAIN_MIN_S11: int = 100
HUB_SPARE_RAID_S3_KEEP: int = 100
HUB_RAID_S3_SEED_MAX_COLONIES: int = 4
HUB_RAID_S3_SEED_MIN: int = 15
HUB_RAID_S3_SEED_MAX: int = 25
HUB_RAID_S3_NIGHT_WINDOW_UTC: str = "23:00-06:00"
_MAX_HARVEST_OUTBOUND_SECONDS: float = 24.0 * 3600.0
_MAX_CROSS_GALAXY_RT_SECONDS: float = 12.0 * 3600.0
_DEBRIS_KEYS: tuple[str, ...] = ("debris_pig_iron", "debris_metal", "debris_kryptonite", "debris_spice")
_RECYCLE_JOB_RE = re.compile(r"\b(\d{1,9})\s*x?\s*(?:recyclers?|s11)\b", re.IGNORECASE | re.ASCII)


def _is_p1_hub_surplus_station(act: object) -> tuple[bool, str]:
    kind = str(getattr(act, "kind", "") or "").strip().upper()
    prio = str(getattr(act, "priority", "") or "").strip().upper()
    rsn = str(getattr(act, "reason", "") or "")
    return (kind == "STATION" and prio == "P1" and HUB_SURPLUS_STATION_TAG in rsn), rsn


def is_hub_raid_s3_station(act: object) -> bool:
    """Return True when `act` is a `P1` Hub-surplus raid-`s3` colony seeding `STATION`."""
    ok, rsn = _is_p1_hub_surplus_station(act)
    return ok and HUB_RAID_S3_STATION_TAG in rsn


def is_hub_surplus_recycler_station(act: object) -> bool:
    """Return True when `act` is a `P1` Hub-surplus `s11` one-way `STATION` deployment."""
    ok, rsn = _is_p1_hub_surplus_station(act)
    return ok and HUB_RAID_S3_STATION_TAG not in rsn


def _building_level(planet: object, bid: int) -> int:
    fn = getattr(planet, "building_level", None)
    if callable(fn):
        return max(0, coerce_int(fn(bid), 0))
    bldgs = getattr(planet, "buildings", None)
    if isinstance(bldgs, Mapping):
        return max(0, coerce_int(bldgs.get(f"b{bid}", bldgs.get(str(bid), 0)), 0))
    return 0


def resolve_hub_planet(state: object) -> object | None:
    """Return the empire's hub planet (highest Research Lab `b8 >= 1`, active planet breaks ties)."""
    planets = getattr(state, "planets", ()) or ()
    eligible = [p for p in planets if str(getattr(p, "planet_type", "normal") or "normal").strip().lower() != "raid"]
    if not eligible:
        return None
    active_pid = coerce_int(getattr(state, "active_planet_id", None), 0)
    best = max(
        eligible,
        key=lambda p: (
            _building_level(p, 8),
            1 if (active_pid > 0 and coerce_int(getattr(p, "planet_id", 0), 0) == active_pid) else 0,
        ),
    )
    return best if _building_level(best, 8) >= 1 else None


def _hub_docked_ship(state: object | None, ship_key: str) -> int:
    hub = resolve_hub_planet(state) if state is not None else None
    ships = getattr(hub, "ships", None) if hub is not None else None
    return max(0, coerce_int((ships or {}).get(ship_key, 0), 0))


def hub_docked_s11(state: object | None) -> int:
    """Return docked `s11` Recycler count on the empire's hub planet, or `0` when absent."""
    return _hub_docked_ship(state, "s11")


def hub_docked_s3(state: object | None) -> int:
    """Return docked `s3` Transmitter count on the empire's hub planet, or `0` when absent."""
    return _hub_docked_ship(state, "s3")


def is_hub_surplus_station_ready(act: object, state: object | None = None) -> bool:
    """Return True for `P1 [Hub surplus] STATION` deployments when Hub holds enough surplus hulls."""
    is_s11_drain = is_hub_surplus_recycler_station(act)
    is_s3_seed = is_hub_raid_s3_station(act)
    if not (is_s11_drain or is_s3_seed):
        return False
    if state is None:
        return True
    lbl = f"{getattr(act, 'target_name', '') or ''} {getattr(act, 'reason', '') or ''}".lower()
    if is_s3_seed or ("s3" in lbl and "s11" not in lbl):
        return hub_docked_s3(state) >= (HUB_SPARE_RAID_S3_KEEP + HUB_RAID_S3_SEED_MIN)
    return hub_docked_s11(state) >= HUB_SURPLUS_DRAIN_MIN_S11


def is_hub_transport_destination(
    state: object,
    *,
    target_id: int | None = None,
    dest_coords: object = "",
    target_name: str = "",
    reason: str = "",
) -> bool:
    """Return True when a `TRANSPORT` or `Hub convoy:` heads TO the empire's Hub."""
    if str(reason or "").startswith("Hub convoy:"):
        return True
    hub = resolve_hub_planet(state)
    if hub is None:
        return False
    hub_pid = coerce_int(getattr(hub, "planet_id", 0), 0)
    if target_id is not None and coerce_int(target_id, 0) > 0 and coerce_int(target_id, 0) == hub_pid:
        return True
    hub_c = normalize_coords(str(getattr(hub, "coords", "") or ""))
    if not hub_c:
        return False
    cand_c = normalize_coords(str(dest_coords or "") or extract_coords_from_text(f"{target_name} {reason}"))
    return bool(cand_c and cand_c == hub_c)


def _debris_amount(raw: Mapping[str, object]) -> int:
    tot = sum(max(0, coerce_int(raw.get(k, 0), 0)) for k in _DEBRIS_KEYS)
    return tot if tot > 0 else max(0, coerce_int(raw.get("debris_total", 0), 0))


def _known_debris_map(state: object) -> dict[str, int]:
    by_coords: dict[str, int] = {}
    for raw in getattr(state, "raid_targets", ()) or ():
        if not isinstance(raw, Mapping):
            continue
        tc = normalize_coords(str(raw.get("coords") or raw.get("target_coords") or ""))
        if not tc:
            continue
        known = _debris_amount(raw)
        if known > 0 or bool(raw.get("has_debris", False)):
            by_coords[tc] = max(by_coords.get(tc, 0), known if known > 0 else 25_000)
    rs = getattr(state, "raid_stats", None)
    raw_meta = rs.get("galaxy_debris_amounts") if isinstance(rs, Mapping) else None
    if isinstance(raw_meta, Mapping):
        for raw_c, raw_val in raw_meta.items():
            tc = normalize_coords(str(raw_c or ""))
            if not tc:
                continue
            known = _debris_amount(raw_val) if isinstance(raw_val, Mapping) else max(0, coerce_int(raw_val, 0))
            if known > 0:
                by_coords[tc] = max(by_coords.get(tc, 0), known)
    return by_coords


def _inflight_recycle_targets(state: object) -> set[str]:
    targets: set[str] = set()
    for job in getattr(state, "active_queues", ()) or ():
        if str(getattr(job, "category", "") or "").lower() != "fleet" or bool(getattr(job, "hostile", False)):
            continue
        name_s = str(getattr(job, "name", "") or "")
        detail_s = str(getattr(job, "detail", "") or "")
        if "recycle" not in f"{name_s} {detail_s}".lower() and "trümmer" not in f"{name_s} {detail_s}".lower():
            continue
        tc = normalize_coords(extract_coords_from_text(name_s))
        if tc and _RECYCLE_JOB_RE.search(f"{name_s} {detail_s}"):
            targets.add(tc)
    return targets


def _gal_num(coords: str) -> str:
    return coords.split(":", 1)[0].lstrip("0")


def colony_has_ready_harvest_debris(state: object, origin: object) -> bool:
    """Return True when non-Hub `origin` holds docked `s11` and an unharvested debris target in reach."""
    hub = resolve_hub_planet(state)
    orig_pid = coerce_int(getattr(origin, "planet_id", 0), 0)
    if hub is None or (orig_pid > 0 and orig_pid == coerce_int(getattr(hub, "planet_id", 0), 0)):
        return False
    ships = getattr(origin, "ships", None) or {}
    if max(0, coerce_int(ships.get("s11", 0), 0)) <= 0:
        return False
    orig_c = normalize_coords(str(getattr(origin, "coords", "") or ""))
    if not orig_c:
        return False
    debris_map = _known_debris_map(state)
    if not debris_map:
        return False
    in_flight = _inflight_recycle_targets(state)
    res_map = getattr(state, "researches", None)
    orig_gal = _gal_num(orig_c)
    for tc in debris_map:
        if tc in in_flight:
            continue
        rt_s = estimate_fleet_flight_seconds(orig_c, tc, {"s11": 1}, researches=res_map, round_trip=True)
        if rt_s <= 0.0 or (rt_s / 2.0) > _MAX_HARVEST_OUTBOUND_SECONDS + 1e-6:
            continue
        if _gal_num(tc) != orig_gal and rt_s > _MAX_CROSS_GALAXY_RT_SECONDS + 1e-6:
            continue
        return True
    return False


def compute_hub_surplus_slot_reserves(
    actions: Sequence[object],
    planets_by_id: Mapping[int, _PlanetT],
    default_p: _PlanetT,
    *,
    allow_transport: bool,
    spy_res_by_pid: Mapping[int, int],
    usable_slots_for: Callable[[_PlanetT], int],
    save_res_by_pid: Mapping[int, int] | None = None,
) -> dict[int, int]:
    """Return per-planet fleet slots reserved for `P1 [Hub surplus]` `STATION` deployments."""
    if not allow_transport:
        return {}
    cnt: dict[int, int] = {}
    for act in actions:
        if getattr(act, "priority", "") == "P3" or not is_hub_surplus_recycler_station(act):
            continue
        pid = coerce_int(getattr(act, "planet_id", 0), 0)
        p_o = planets_by_id.get(pid, default_p)
        ships = getattr(p_o, "ships", None) or {}
        if max(0, coerce_int(ships.get("s11", 0), 0)) > 0:
            p_id = coerce_int(getattr(p_o, "planet_id", 0), 0)
            cnt[p_id] = cnt.get(p_id, 0) + 1
    save_map = save_res_by_pid or {}
    return {
        pid_h: min(
            n_h,
            max(
                0,
                usable_slots_for(planets_by_id.get(pid_h, default_p))
                - save_map.get(pid_h, 0)
                - spy_res_by_pid.get(pid_h, 0),
            ),
        )
        for pid_h, n_h in cnt.items()
    }


def resolve_fleet_tier_hold(
    act_kind: str,
    *,
    is_esc_st: bool,
    is_hub_st: bool,
    used_slots: int,
    max_slots: int,
    save_res: int,
    eff_res: int,
    hub_sur_res: int,
    tr_res: int,
    col_res: int,
    st_res: int,
) -> tuple[str, str] | None:
    """Return tier reservation `(marker, suffix)` hold for a fleet action or `None` when runnable."""
    tiers: tuple[tuple[bool, int, int, str, str], ...] = (
        (True, eff_res, save_res + eff_res, "reserved for spy", "Spy probes"),
        (
            act_kind in ("TRANSPORT", "COLONIZE", "ATTACK", "RECYCLE")
            or (act_kind == "STATION" and not is_esc_st and not is_hub_st),
            hub_sur_res,
            save_res + eff_res + hub_sur_res,
            "reserved for hub surplus",
            "Hub surplus s11 drain",
        ),
        (
            act_kind in ("COLONIZE", "ATTACK", "RECYCLE")
            or (act_kind == "STATION" and not is_esc_st and not is_hub_st),
            tr_res,
            save_res + eff_res + hub_sur_res + tr_res,
            "reserved for transport",
            "Transport",
        ),
        (
            act_kind in ("STATION", "ATTACK", "RECYCLE", "ALIEN_ATTACK") and not is_hub_st,
            col_res,
            save_res + eff_res + hub_sur_res + tr_res + col_res,
            "reserved for colony",
            "Colony ship",
        ),
        (
            act_kind in ("ATTACK", "RECYCLE", "ALIEN_ATTACK"),
            st_res,
            save_res + eff_res + hub_sur_res + tr_res + col_res + st_res,
            "reserved for station",
            "Station deployment",
        ),
    )
    for matches, res_n, used_res, key, label in tiers:
        if matches and res_n > 0 and used_slots >= max_slots - used_res:
            return (
                key,
                f"[Hold: Fleet slot reserved for {label} ({used_slots}/{max_slots} in flight, {res_n} reserved)]",
            )
    return None


def format_transport_abort_no_hulls(coords: str, block: str | None, eff_rec_reserve: int) -> str:
    """Return specific aborted `ExecutionResult` reason when zero transport cargo hulls remain."""
    if block == "hub-bound":
        return f"Aborted: Recyclers (s11) cannot transport towards Hub and no other cargo hulls remain on [{coords}]."
    if block == "colony-harvest":
        return f"Aborted: Recyclers (s11) withheld while colony [{coords}] has ready harvest work and no other cargo hulls remain."
    return (
        f"Aborted: no cargo hulls stationed on [{coords}] (Small or Large transports, "
        f"Transmitters, or Recyclers above the reserve of {eff_rec_reserve})."
    )


def incoming_s11_within_window(state: object, planet: object, *, window_s: float = 3600.0) -> int:
    """Return `s11` count returning or one-way `STATION`ing to `planet` within `window_s` seconds."""
    norm_p = normalize_coords(str(getattr(planet, "coords", "") or ""))
    if not norm_p or window_s <= 0.0:
        return 0
    active_pid = coerce_int(getattr(state, "active_planet_id", None), 0)
    active_c = ""
    for p in getattr(state, "planets", ()) or ():
        if coerce_int(getattr(p, "planet_id", 0), 0) == active_pid:
            active_c = normalize_coords(str(getattr(p, "coords", "") or ""))
            break
    total = 0
    for job in getattr(state, "active_queues", ()) or ():
        if str(getattr(job, "category", "") or "").lower() != "fleet" or bool(getattr(job, "hostile", False)):
            continue
        rem = getattr(job, "remaining_seconds", None)
        if not isinstance(rem, (int, float)) or isinstance(rem, bool) or rem <= 0.0 or rem > window_s:
            continue
        q_name = str(getattr(job, "name", "") or "")
        q_det = str(getattr(job, "detail", "") or "")
        q_comb = f"{q_name} {q_det}"
        q_l = q_comb.lower()
        is_ret = "↩" in q_name or "return" in q_l or "rück" in q_l or "rueck" in q_l
        if "station" in q_l and not is_ret:
            dest_part = (
                q_name.split("→", 1)[1] if "→" in q_name else (q_name.split("->", 1)[1] if "->" in q_name else q_name)
            )
            arrives_at = normalize_coords(extract_coords_from_text(dest_part) or extract_coords_from_text(q_name))
        elif is_ret:
            arrives_at = normalize_coords(str(getattr(job, "origin_coords", "") or "")) or active_c
        else:
            continue
        if arrives_at != norm_p:
            continue
        for match in _RECYCLE_JOB_RE.finditer(q_comb):
            total += max(0, coerce_int(match.group(1), 0))
    return total


def harvest_fragment_hold_reason(
    *,
    qty: int,
    need_s11: int,
    flight_s: float,
    rem_debris: int,
    incoming_1h: int,
    max_other_docked: int = 0,
) -> str | None:
    """Return a concise hold reason when a harvest fragment is too small on a long or non-final trip."""
    eff_need = max(1, int(need_s11))
    if qty <= 0 or qty >= eff_need:
        return None
    min_meaningful = min(eff_need, max(40, eff_need // 2))
    if qty >= min_meaningful:
        return None
    if flight_s >= 7_200.0 and incoming_1h >= max(10, qty // 2):
        return f"Waiting for {incoming_1h} returning Recycler(s) within 1h"
    if flight_s >= 14_400.0 and rem_debris >= 1_000_000:
        return f"Fragment ({qty}x s11) too small for >=4h large-field harvest"
    if flight_s >= 7_200.0 and rem_debris >= 1_000_000 and max_other_docked >= max(2 * qty, 40):
        return f"More Recyclers docked on another origin ({max_other_docked}x s11)"
    return None


__all__ = [
    "HUB_RAID_S3_NIGHT_WINDOW_UTC",
    "HUB_RAID_S3_SEED_MAX",
    "HUB_RAID_S3_SEED_MAX_COLONIES",
    "HUB_RAID_S3_SEED_MIN",
    "HUB_RAID_S3_STATION_TAG",
    "HUB_SPARE_RAID_S3_KEEP",
    "HUB_SURPLUS_DRAIN_MIN_S11",
    "HUB_SURPLUS_STATION_TAG",
    "PROBE_STATION_TAG",
    "colony_has_ready_harvest_debris",
    "compute_hub_surplus_slot_reserves",
    "format_transport_abort_no_hulls",
    "harvest_fragment_hold_reason",
    "hub_docked_s3",
    "hub_docked_s11",
    "incoming_s11_within_window",
    "is_hub_raid_s3_station",
    "is_hub_surplus_recycler_station",
    "is_hub_surplus_station_ready",
    "is_hub_transport_destination",
    "resolve_fleet_tier_hold",
    "resolve_hub_planet",
]
