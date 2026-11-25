"""Shared harvest throughput floor calculation and rejected-candidate dashboard summary."""

from __future__ import annotations

from collections.abc import Mapping
import math
import re
from typing import Protocol

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import (
    DEFAULT_UNKNOWN_DEBRIS_RESOURCES,
    estimate_fleet_flight_seconds,
    estimate_resource_per_hour,
)
from backend.core.catalog import safe_finite_float, safe_int
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.event_rules import resolve_rubblefields_event_state
from backend.core.model import GameState, PlanetState, extract_in_flight_recycle_coords, normalize_planet_type

MAX_RECYCLE_OUTBOUND_SECONDS: float = 24.0 * 3600.0
_GALAXY_PREFIX_RE = re.compile(r"(\d{1,2}):", re.ASCII)


class _YardstickEmpireProto(Protocol):
    @property
    def R_hi(self) -> float | None: ...
    @property
    def raid_R_hi(self) -> float | None: ...


class _YardstickColonyProto(Protocol):
    @property
    def R_hi(self) -> float | None: ...
    @property
    def raid_R_hi(self) -> float | None: ...


class _YardstickSnapProto(Protocol):
    @property
    def enabled(self) -> bool: ...
    @property
    def empire(self) -> _YardstickEmpireProto: ...
    def colony_for(self, planet_id: int) -> _YardstickColonyProto | None: ...


def debris_known_amount(target: Mapping[str, object]) -> int:
    """Return known total debris resources on a galaxy/raid target mapping."""
    flat_sum = sum(
        max(0, safe_int(target.get(k, 0), 0))
        for k in ("debris_pig_iron", "debris_metal", "debris_kryptonite", "debris_spice")
    )
    nested = target.get("debris")
    nested_sum = (
        sum(max(0, safe_int(nested.get(k, 0), 0)) for k in ("pig_iron", "metal", "kryptonite", "spice"))
        if isinstance(nested, Mapping)
        else 0
    )
    return max(max(0, safe_int(target.get("debris_total", 0), 0)), flat_sum, nested_sum)


def effective_colony_harvest_floor(
    cfg: StrategyConfig,
    yardstick: _YardstickSnapProto | None,
    planet_id: int,
) -> float:
    """Return per-colony `RECYCLE` `res/h` floor from explicit min, `R_hi` share, and `raid_R_hi` share."""
    floor = max(0.0, safe_finite_float(getattr(cfg, "recycle_min_res_per_hour", 0.0), 0.0))
    if not bool(getattr(cfg, "slot_yardstick_enabled", True)) or yardstick is None:
        return floor
    col = yardstick.colony_for(planet_id)
    r_hi = (col.R_hi if col is not None and col.R_hi else None) or yardstick.empire.R_hi
    raid_r_hi = (col.raid_R_hi if col is not None and col.raid_R_hi else None) or yardstick.empire.raid_R_hi
    r_hi_share = max(0.0, safe_finite_float(getattr(cfg, "harvest_floor_r_hi_share", 0.10), 0.10))
    raid_share = max(0.0, safe_finite_float(getattr(cfg, "harvest_floor_raid_share", 0.0), 0.0))
    if r_hi_share > 0.0 and r_hi is not None and r_hi > 0.0:
        floor = max(floor, r_hi_share * float(r_hi))
    if raid_share > 0.0 and raid_r_hi is not None and raid_r_hi > 0.0:
        floor = max(floor, raid_share * float(raid_r_hi))
    return floor


def _colony_debris_eval(
    state: GameState,
    rp: PlanetState,
    norm_coords: str,
    known_debris: int,
    *,
    per_rec_cap: int,
    miner_spec: int,
    debris_count: int,
) -> tuple[float, float, int, bool] | None:
    avail_s11 = max(0, safe_int((rp.ships or {}).get("s11", 0), 0))
    if avail_s11 <= 0:
        return None
    if debris_count <= 1:
        qty = avail_s11
    elif known_debris > 0:
        qty = max(1, min(avail_s11, math.ceil(known_debris / per_rec_cap)))
    else:
        qty = max(1, min(avail_s11, max(2, math.ceil(DEFAULT_UNKNOWN_DEBRIS_RESOURCES / per_rec_cap))))
    cap = fleet_cargo_capacity({"s11": qty}, miner_spec_level=miner_spec)
    exp_rubble = min(known_debris, cap) if known_debris > 0 else min(cap, DEFAULT_UNKNOWN_DEBRIS_RESOURCES)
    flight_s = estimate_fleet_flight_seconds(
        str(rp.coords or ""), norm_coords, {"s11": qty}, researches=state.researches, round_trip=True
    )
    if (flight_s / 2.0) > MAX_RECYCLE_OUTBOUND_SECONDS + 1e-6:
        return None
    if flight_s > 12.0 * 3600.0:
        m_rp = _GALAXY_PREFIX_RE.match(str(rp.coords or "").strip())
        m_tg = _GALAXY_PREFIX_RE.match(norm_coords)
        if m_rp and m_tg and int(m_rp.group(1)) != int(m_tg.group(1)):
            return None
    rph = estimate_resource_per_hour(exp_rubble, flight_s)
    full_clear = bool(known_debris > 0 and (avail_s11 * per_rec_cap) >= known_debris)
    return rph, flight_s, exp_rubble, full_clear


def summarize_harvest_floor_rejections(
    state: GameState | None,
    cfg: StrategyConfig,
    yardstick: _YardstickSnapProto | None,
) -> tuple[int, int]:
    """Return `(rejected_candidate_count, rejected_value_per_day)` caused by the active harvest floor."""
    if state is None or not state.planets:
        return 0, 0
    rec_planets = [
        p
        for p in state.planets
        if normalize_planet_type(p) != "raid" and safe_int((p.ships or {}).get("s11", 0), 0) > 0
    ]
    if not rec_planets:
        return 0, 0
    own_coords = {normalize_coords(str(p.coords or "")) for p in state.planets}
    in_flight_rec = extract_in_flight_recycle_coords(state)
    debris_targets: list[tuple[str, int]] = []
    seen_coords: set[str] = set()
    for t in getattr(state, "raid_targets", ()) or ():
        if not isinstance(t, Mapping) or not bool(t.get("has_debris")):
            continue
        nc = normalize_coords(str(t.get("coords") or ""))
        if not nc or nc in own_coords or nc in seen_coords or nc in in_flight_rec:
            continue
        seen_coords.add(nc)
        debris_targets.append((nc, debris_known_amount(t)))
    if not debris_targets:
        return 0, 0

    miner_spec = safe_int((getattr(state, "specs", None) or {}).get("miner", 0), 0)
    per_rec_cap = max(1, fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_spec))
    ev = resolve_rubblefields_event_state(state, cfg)
    ev_rem = safe_int(ev.get("remaining"), 0) if bool(ev.get("active")) and bool(ev.get("bypass_low_cap")) else 0
    ev_cap = safe_int(ev.get("max_concurrent_slots"), 0)
    if ev_cap > 0:
        ev_rem = min(ev_rem, max(0, ev_cap - len(in_flight_rec)))

    # Mark shortest-flight single-shot event targets exempt from the floor up to ev_rem.
    ev_exempt: set[str] = set()
    if ev_rem > 0:
        ev_cands: list[tuple[float, str]] = []
        for nc, known in debris_targets:
            if known <= 0:
                continue
            best_ft = min(
                (
                    res[1]
                    for rp in rec_planets
                    if (
                        res := _colony_debris_eval(
                            state,
                            rp,
                            nc,
                            known,
                            per_rec_cap=per_rec_cap,
                            miner_spec=miner_spec,
                            debris_count=len(debris_targets),
                        )
                    )
                    is not None
                    and res[3]
                ),
                default=None,
            )
            if best_ft is not None:
                ev_cands.append((best_ft, nc))
        ev_cands.sort()
        ev_exempt = {nc for _ft, nc in ev_cands[:ev_rem]}

    rejected_count = 0
    rejected_val_day = 0.0
    for nc, known in debris_targets:
        if nc in ev_exempt:
            continue
        any_valid = False
        any_accepted = False
        best_rej_rph = 0.0
        for rp in rec_planets:
            ev_res = _colony_debris_eval(
                state, rp, nc, known, per_rec_cap=per_rec_cap, miner_spec=miner_spec, debris_count=len(debris_targets)
            )
            if ev_res is None:
                continue
            rph = ev_res[0]
            any_valid = True
            floor = effective_colony_harvest_floor(cfg, yardstick, rp.planet_id)
            if floor > 0.0 and rph < floor - 1e-6:
                best_rej_rph = max(best_rej_rph, rph)
            else:
                any_accepted = True
                break
        if any_valid and not any_accepted:
            rejected_count += 1
            rejected_val_day += best_rej_rph * 24.0
    return rejected_count, round(rejected_val_day)


__all__ = [
    "MAX_RECYCLE_OUTBOUND_SECONDS",
    "debris_known_amount",
    "effective_colony_harvest_floor",
    "summarize_harvest_floor_rejections",
]
