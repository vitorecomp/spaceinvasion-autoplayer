"""Piecewise time-integrated hub starbase horizon reserve for `hub_lender`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import math
import re
import time

from backend.core import catalog
from backend.core.coercion import coerce_optional_finite_float, coerce_optional_int
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.planner._starbase_capacity import starbase_shipyard_rate_per_day
from backend.planner._starbase_counts import (
    BLACK_HOLE_KEY,
    BLACK_HOLE_REQUIRED_LEVEL,
    WEAPONS_FACTORY_ID,
    is_active_construction_status,
    job_on_planet,
    queue_job_building_id_lvl,
)
from backend.planner._starbase_horizon import cfg_starbase_horizon_hours
from backend.planner._starbase_prices import STARBASE_RECIPE
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._end_date import cap_hub_starbases_before_end, resolve_hub_reserve_end_horizon

_BUILDER_READY_WINDOW_S: float = 600.0
_TIMER_TEXT_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_TRAILING_LEVEL_RE = re.compile(r"(?:^|\s)(?:level|lvl|l)?\s*(\d{1,3})\s*$", re.IGNORECASE | re.ASCII)


def resolve_now_ts(state: GameState | None, now_ts: float | None) -> float:
    """Resolve current epoch seconds from `now_ts`, `state.timestamp`, or wall clock."""
    if now_ts is not None and math.isfinite(now_ts) and now_ts > 0.0:
        return float(now_ts)
    if state is not None:
        st_ts = _safe_strategy_float(getattr(state, "timestamp", 0.0), 0.0)
        if st_ts > 0.0:
            return st_ts
    return time.time()


def _queue_rem_seconds(job: object, ref_now: float) -> float | None:
    fin = coerce_optional_finite_float(getattr(job, "finish_ts", None))
    if fin is not None and fin > 0.0 and ref_now > 0.0:
        return max(0.0, fin - ref_now)
    rem = coerce_optional_finite_float(getattr(job, "remaining_seconds", None))
    return max(0.0, rem) if rem is not None else None


def _parse_job_name_and_level(raw_name: str, category: str) -> tuple[str | None, int | None]:
    clean = _TIMER_TEXT_RE.sub("", re.sub(r"\(.*?\)", "", raw_name)).strip()
    lvl_match = _TRAILING_LEVEL_RE.search(clean)
    parsed_lvl = coerce_optional_int(lvl_match.group(1), None) if lvl_match else None
    base_name = clean[: lvl_match.start()].strip() if lvl_match else clean
    unit = catalog.resolve_unit(category, base_name)
    uid = str(unit["id"]) if isinstance(unit, Mapping) and unit.get("id") else None
    return uid, parsed_lvl


def _black_hole_unlock_wait_hours(state: GameState, ref_now: float) -> float:
    r15 = max(0, _safe_strategy_int((state.researches or {}).get(BLACK_HOLE_KEY, 0), 0))
    if r15 >= BLACK_HOLE_REQUIRED_LEVEL:
        return 0.0
    for job in state.active_queues or ():
        if _safe_strategy_str(getattr(job, "category", "")).strip().lower() != "research":
            continue
        raw_name = _safe_strategy_str(getattr(job, "name", ""))
        uid, parsed_lvl = _parse_job_name_and_level(raw_name, "research")
        low_name = raw_name.lower()
        is_r15 = (
            uid == BLACK_HOLE_KEY
            or "black hole" in low_name
            or "schwarzes-loch" in low_name
            or "schwarzes loch" in low_name
        )
        if not is_r15:
            continue
        tgt = coerce_optional_int(getattr(job, "target_level", None), None) or parsed_lvl or (r15 + 1)
        if tgt < BLACK_HOLE_REQUIRED_LEVEL:
            continue
        rem_s = _queue_rem_seconds(job, ref_now)
        return (rem_s / 3600.0) if (rem_s is not None and rem_s > 0.0) else 0.0
    return 0.0


def _hub_under_construction_events(
    state: GameState,
    hub: PlanetState,
    ref_now: float,
) -> list[tuple[float, int, int]]:
    events: list[tuple[float, int, int]] = []
    seen: set[tuple[int, int]] = set()
    for job in state.active_queues or ():
        if _safe_strategy_str(getattr(job, "category", "")).strip().lower() != "building":
            continue
        if not job_on_planet(state, hub, job):
            continue
        bid, lvl = queue_job_building_id_lvl(job)
        if bid is None or lvl is None:
            uid, parsed_lvl = _parse_job_name_and_level(_safe_strategy_str(getattr(job, "name", "")), "buildings")
            if bid is None and uid and uid.startswith("b") and uid[1:].isdigit():
                bid = int(uid[1:])
            if lvl is None:
                lvl = parsed_lvl
        if bid not in (WEAPONS_FACTORY_ID, 17):
            continue
        built = max(0, hub.building_level(bid))
        new_lvl = max(built + 1, int(lvl or (built + 1)))
        rem_s = _queue_rem_seconds(job, ref_now)
        done_h = (rem_s / 3600.0) if rem_s is not None else 0.0
        events.append((done_h, bid, new_lvl))
        seen.add((bid, new_lvl))
    is_active_hub = state.active_planet_id is None or int(hub.planet_id) == int(state.active_planet_id)
    if is_active_hub:
        for off in hub.building_offers or ():
            if not is_active_construction_status(off.status_text):
                continue
            bid = coerce_optional_int(off.building_id, None)
            if bid not in (WEAPONS_FACTORY_ID, 17):
                continue
            built = max(0, hub.building_level(bid))
            new_lvl = max(built + 1, _safe_strategy_int(off.target_level, built + 1))
            if (bid, new_lvl) not in seen:
                events.append((0.0, bid, new_lvl))
    events.sort()
    return events


def _format_reserve_basis(
    ref_now: float,
    horizon_h: float,
    unlock_h: float,
    built_b17: int,
    events: Sequence[tuple[float, int, int]],
) -> str:
    parts: list[str] = []
    if unlock_h > 1e-9:
        parts.append(f"unlock in {unlock_h:.1f} h")
    for done_h, bid, lvl in events:
        if done_h <= 1e-9 or (horizon_h > 0.0 and done_h >= horizon_h):
            continue
        hh_mm = datetime.fromtimestamp(ref_now + done_h * 3600.0, tz=timezone.utc).strftime("%H:%M")
        parts.append(f"level {lvl} from {hh_mm}" if bid == 17 else f"b{bid} level {lvl} from {hh_mm}")
    if not parts:
        parts.append("horizon 0 h (min 1)" if horizon_h <= 0.0 else f"level {built_b17} built, {horizon_h:g} h")
    return ", ".join(parts)


def _lookup_planet_res_bucket(table: object, pid_key: str, coord_key: str) -> Mapping[str, object]:
    if not isinstance(table, Mapping):
        return {}
    if pid_key and isinstance(raw := table.get(pid_key), Mapping):
        return raw
    if coord_key and isinstance(raw_c := table.get(coord_key), Mapping):
        return raw_c
    return {}


def compute_hub_inflow_bounds(
    state: GameState,
    hub: PlanetState,
    horizon_h: float,
) -> tuple[Resources, Resources]:
    """Return `(inflow_lo, inflow_hi)` over `horizon_h` from measured 24h and 48h hub arrivals."""
    if horizon_h <= 0.0:
        return Resources(), Resources()
    rs = getattr(state, "raid_stats", None)
    raw_inflow = rs.get("hub_lender_inflow") if isinstance(rs, Mapping) else None
    if not isinstance(raw_inflow, Mapping):
        return Resources(), Resources()
    pid_key = str(int(hub.planet_id)) if int(hub.planet_id) > 0 else ""
    coord_key = normalize_coords(_safe_strategy_str(hub.coords))

    l24 = _lookup_planet_res_bucket(raw_inflow.get("loot_by_origin_24h"), pid_key, coord_key)
    l48 = _lookup_planet_res_bucket(raw_inflow.get("loot_by_origin_48h"), pid_key, coord_key)
    c24 = _lookup_planet_res_bucket(raw_inflow.get("convoy_arrivals_24h"), pid_key, coord_key)
    c48 = _lookup_planet_res_bucket(raw_inflow.get("convoy_arrivals_48h"), pid_key, coord_key)

    lo_vals: list[int] = []
    hi_vals: list[int] = []
    for rk in ("pig_iron", "metal", "kryptonite", "spice"):
        r24 = (max(0, _safe_strategy_int(l24.get(rk), 0)) + max(0, _safe_strategy_int(c24.get(rk), 0))) / 24.0
        r48 = (max(0, _safe_strategy_int(l48.get(rk), 0)) + max(0, _safe_strategy_int(c48.get(rk), 0))) / 48.0
        lo_vals.append(max(0, math.floor(min(r24, r48) * horizon_h)))
        hi_vals.append(max(0, math.ceil(max(r24, r48) * horizon_h)))
    return Resources(*lo_vals), Resources(*hi_vals)


def _compute_cap_starbases(
    state: GameState,
    hub: PlanetState,
    *,
    min_wf: int,
    built_b9: int,
    horizon_h: float,
    unlock_h: float,
    ref_now: float,
) -> tuple[int, int, list[tuple[float, int, int]]]:
    events = _hub_under_construction_events(state, hub, ref_now)
    built_b17 = max(0, hub.building_level(17))
    speedup = _safe_strategy_float(getattr(state, "speedup_factor", 1.0), 1.0)
    if speedup <= 0.0:
        speedup = 1.0
    if horizon_h <= 0.0:
        cap_n = 0 if unlock_h > 1e-9 else 1
    elif unlock_h >= horizon_h - 1e-9:
        cap_n = 0
    else:
        t_start = max(0.0, unlock_h)
        pts = sorted({t_start, horizon_h} | {dh for dh, _b, _l in events if t_start < dh < horizon_h})
        consumed = 0.0
        for t0, t1 in zip(pts, pts[1:], strict=False):
            if (t1 - t0) <= 1e-9:
                continue
            b9_t = max([built_b9, *(lv for dh, bid, lv in events if bid == WEAPONS_FACTORY_ID and dh <= t0 + 1e-9)])
            b17_t = max([built_b17, *(lv for dh, bid, lv in events if bid == 17 and dh <= t0 + 1e-9)])
            rate_day = starbase_shipyard_rate_per_day(min(b9_t, 1_000_000), min(b17_t, 60), speedup, min_wf=min_wf)
            if math.isfinite(rate_day) and rate_day > 0.0:
                consumed += (t1 - t0) * (rate_day / 24.0)
        raw_ceil = max(0, math.ceil(consumed - 1e-9))
        cap_n = max(1, raw_ceil) if unlock_h <= 1e-9 else raw_ceil
    return cap_n, built_b17, events


@dataclass(frozen=True)
class HubReserveSnapshot:
    """Typed reserve breakdown exported by `compute_hub_reserve_snapshot`."""

    cap_n: int
    capacity_need: Resources
    binding_n: float
    inflow_lo: Resources
    inflow_hi: Resources
    reserve: Resources
    basis: str
    reserve_mode: str


def _empty_reserve_snapshot(basis: str, reserve_mode: str) -> HubReserveSnapshot:
    return HubReserveSnapshot(
        cap_n=0,
        capacity_need=Resources(),
        binding_n=0.0,
        inflow_lo=Resources(),
        inflow_hi=Resources(),
        reserve=Resources(),
        basis=basis,
        reserve_mode=reserve_mode,
    )


def compute_hub_reserve_snapshot(
    state: GameState,
    hub: PlanetState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> HubReserveSnapshot:
    """Compute capacity need, conservative inflow bounds, binding starbases, and effective reserve."""
    del existing_plan  # Planned steps that have not started do not raise the reserve.
    mode_raw = _safe_strategy_str(getattr(cfg, "hub_lender_reserve_mode", "binding")).strip().lower()
    reserve_mode = mode_raw if mode_raw in ("binding", "capacity") else "binding"
    min_wf = max(1, _safe_strategy_int(getattr(cfg, "starbase_min_weapons_factory_level", 13), 13))
    built_b9 = max(0, hub.building_level(WEAPONS_FACTORY_ID))
    if not bool(getattr(cfg, "hub_lender_enabled", True)) or built_b9 < min_wf:
        return _empty_reserve_snapshot(
            "disabled" if not bool(getattr(cfg, "hub_lender_enabled", True)) else "unqualified", reserve_mode
        )

    ref_now = resolve_now_ts(state, now_ts)
    base_horizon_h = cfg_starbase_horizon_hours(cfg)
    rem_end_h, horizon_h = resolve_hub_reserve_end_horizon(state, cfg, base_horizon_h=base_horizon_h, ref_now=ref_now)
    if rem_end_h is not None and rem_end_h <= 0.0:
        return _empty_reserve_snapshot("end_date_reached", reserve_mode)
    unlock_h = _black_hole_unlock_wait_hours(state, ref_now)
    cap_n, built_b17, events = _compute_cap_starbases(
        state, hub, min_wf=min_wf, built_b9=built_b9, horizon_h=horizon_h, unlock_h=unlock_h, ref_now=ref_now
    )
    cap_n = cap_hub_starbases_before_end(
        state, hub, cap_n=cap_n, built_b9=built_b9, built_b17=built_b17, rem_end_h=rem_end_h, ref_now=ref_now
    )
    basis = _format_reserve_basis(ref_now, horizon_h, unlock_h, built_b17, events)
    capacity_need = Resources(
        0, cap_n * int(STARBASE_RECIPE[1]), cap_n * int(STARBASE_RECIPE[2]), cap_n * int(STARBASE_RECIPE[3])
    )
    inflow_lo, inflow_hi = compute_hub_inflow_bounds(state, hub, horizon_h)
    binding_n, binding_resv = _compute_binding_reserve(hub, cap_n=cap_n, inflow_lo=inflow_lo, inflow_hi=inflow_hi)
    eff_resv = capacity_need if reserve_mode == "capacity" else binding_resv
    return HubReserveSnapshot(cap_n, capacity_need, binding_n, inflow_lo, inflow_hi, eff_resv, basis, reserve_mode)


def _compute_binding_reserve(
    hub: PlanetState,
    *,
    cap_n: int,
    inflow_lo: Resources,
    inflow_hi: Resources,
) -> tuple[float, Resources]:
    if cap_n <= 0:
        return 0.0, Resources()
    avail_m = max(0, _safe_strategy_int(hub.resources.metal, 0)) + max(0, inflow_hi.metal)
    avail_k = max(0, _safe_strategy_int(hub.resources.kryptonite, 0)) + max(0, inflow_hi.kryptonite)
    avail_s = max(0, _safe_strategy_int(hub.resources.spice, 0)) + max(0, inflow_hi.spice)
    best_num, best_den = int(cap_n), 1
    for avail_r, cost_r in (
        (avail_m, int(STARBASE_RECIPE[1])),
        (avail_k, int(STARBASE_RECIPE[2])),
        (avail_s, int(STARBASE_RECIPE[3])),
    ):
        if cost_r > 0 and avail_r * best_den < best_num * cost_r:
            best_num, best_den = avail_r, cost_r
    if best_num <= 0:
        return 0.0, Resources()
    binding_n = (
        float(min(10**12, best_num // best_den)) if best_num > best_den * 10**12 else round(best_num / best_den, 2)
    )
    needs = [(best_num * int(STARBASE_RECIPE[idx]) + best_den - 1) // best_den for idx in (1, 2, 3)]
    lo_vals = (inflow_lo.metal, inflow_lo.kryptonite, inflow_lo.spice)
    return round(binding_n, 2), Resources(0, *(max(0, n - max(0, lo)) for n, lo in zip(needs, lo_vals, strict=True)))


def compute_hub_horizon_reserve_details(
    state: GameState,
    hub: PlanetState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> tuple[int, Resources, str]:
    """Return `(cap_starbases, reserve_resources, basis)` respecting `hub_lender_reserve_mode`."""
    snap = compute_hub_reserve_snapshot(state, hub, cfg, existing_plan=existing_plan, now_ts=now_ts)
    return snap.cap_n, snap.reserve, snap.basis


def compute_hub_horizon_reserve(
    state: GameState,
    hub: PlanetState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> tuple[int, Resources]:
    """Return `(starbases_reserved, reserve_resources)` over `starbase_queue_horizon_hours` on `hub`."""
    n_s16, resv, _basis = compute_hub_horizon_reserve_details(
        state, hub, cfg, existing_plan=existing_plan, now_ts=now_ts
    )
    return n_s16, resv


def _builder_ready_within(
    state: GameState,
    dest: PlanetState,
    existing_plan: Sequence[PlannedAction],
    ref_now: float,
) -> bool:
    for act in existing_plan:
        if act.planet_id == dest.planet_id and act.priority in ("P0", "P1") and act.kind == "BUILD":
            if act.executable_now:
                return False
    seen_finite_job = False
    for job in state.active_queues or ():
        if _safe_strategy_str(getattr(job, "category", "")).strip().lower() != "building":
            continue
        if not job_on_planet(state, dest, job):
            continue
        rem = getattr(job, "remaining_seconds", None)
        if rem is not None and math.isfinite(float(rem)):
            rem_s: float | None = max(0.0, float(rem))
        else:
            fin = _safe_strategy_float(getattr(job, "finish_ts", 0.0), 0.0)
            rem_s = max(0.0, fin - ref_now) if fin > 0.0 else None
        if rem_s is None or rem_s > _BUILDER_READY_WINDOW_S:
            return False
        seen_finite_job = True
    is_active = state.active_planet_id is None or dest.planet_id == state.active_planet_id
    if is_active and not seen_finite_job:
        for off in dest.building_offers or ():
            if is_active_construction_status(getattr(off, "status_text", "")):
                return False
    return True


__all__ = [
    "HubReserveSnapshot",
    "_builder_ready_within",
    "compute_hub_horizon_reserve",
    "compute_hub_horizon_reserve_details",
    "compute_hub_inflow_bounds",
    "compute_hub_reserve_snapshot",
    "resolve_now_ts",
]
