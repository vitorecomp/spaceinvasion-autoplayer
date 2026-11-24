"""Shipyard queue horizon batching, capacity-step guard, and queue-hour telemetry helpers."""

from __future__ import annotations

from collections.abc import Sequence
import math
import time

from backend.core.coercion import coerce_finite_float, coerce_int, coerce_optional_finite_float, coerce_optional_int
from backend.core.coords import normalize_coords
from backend.core.model import PlannedAction
from backend.core.ship_timing import clamp_ship_build_quantity
from backend.core.shipyard_ledger import simulate_planet_shipyard_queue
from backend.planner._starbase_capacity import starbase_shipyard_rate_per_day
from backend.planner._starbase_counts import (
    STARBASE_SHIP_ID,
    WEAPONS_FACTORY_ID,
    _PlanetProto,
    _StateProto,
    as_resources,
    cfg_float,
    eligible_sink_shipyard_planets,
    is_active_construction_status,
    job_on_planet,
    queue_job_building_id_lvl,
)
from backend.planner.eta import compute_action_eta

STARBASE_SINK_PREFIX: str = "Starbase sink:"
DEFAULT_STARBASE_HORIZON_HOURS: float = 12.0
MAX_STARBASE_HORIZON_HOURS: float = 48.0
_CAPACITY_BUILDING_IDS: frozenset[int] = frozenset({WEAPONS_FACTORY_ID, 17})


def cfg_starbase_horizon_hours(config: object | None) -> float:
    """Return configured `starbase_queue_horizon_hours` clamped to `[0.0, 48.0]`."""
    return cfg_float(
        config,
        "starbase_queue_horizon_hours",
        DEFAULT_STARBASE_HORIZON_HOURS,
        min_val=0.0,
        max_val=MAX_STARBASE_HORIZON_HOURS,
    )


def _resolve_ref_now(state: object, now_ts: float | None) -> float:
    explicit = coerce_optional_finite_float(now_ts)
    if explicit is not None and explicit > 0.0:
        return explicit
    st_ts = coerce_optional_finite_float(getattr(state, "timestamp", None))
    if st_ts is not None and st_ts > 0.0:
        return st_ts
    return time.time()


def _job_remaining_seconds(job: object, ref_now: float) -> float | None:
    rem = coerce_optional_finite_float(getattr(job, "remaining_seconds", None))
    if rem is not None:
        return max(0.0, rem)
    fin = coerce_optional_finite_float(getattr(job, "finish_ts", None))
    if fin is not None and fin > 0.0:
        return max(0.0, fin - ref_now)
    return None


def _state_speedup(state: object) -> float:
    sp = coerce_finite_float(getattr(state, "speedup_factor", 1.0), 1.0)
    return sp if sp > 0.0 else 1.0


def planet_queued_starbase_hours(
    state: _StateProto,
    planet: _PlanetProto,
    *,
    now_ts: float | None = None,
) -> float:
    """Return total queued hours on `planet`'s shipyard from the 72h order ledger and queue model."""
    return simulate_planet_shipyard_queue(state, planet, now_ts=now_ts).queued_hours


def _active_research_wait_hours(state: _StateProto, ref_now: float) -> float | None:
    waits: list[float] = []
    for job in getattr(state, "active_queues", ()) or ():
        if str(getattr(job, "category", "") or "").strip().lower() != "research":
            continue
        rem_s = _job_remaining_seconds(job, ref_now)
        if rem_s is not None:
            waits.append(rem_s / 3600.0)
    return min(waits) if waits else None


def _active_building_wait_hours(state: _StateProto, planet: _PlanetProto, ref_now: float) -> float | None:
    waits: list[float] = []
    for job in getattr(state, "active_queues", ()) or ():
        if str(getattr(job, "category", "") or "").strip().lower() != "building":
            continue
        if not job_on_planet(state, planet, job):
            continue
        rem_s = _job_remaining_seconds(job, ref_now)
        if rem_s is not None:
            waits.append(rem_s / 3600.0)
    return min(waits) if waits else None


def _planned_step_wait_hours(
    state: _StateProto,
    planet: _PlanetProto,
    act: PlannedAction,
    ref_now: float,
) -> float | None:
    raw_wh = coerce_optional_finite_float(getattr(act, "wait_hours", None))
    if raw_wh is not None and raw_wh >= 0.0:
        return raw_wh
    reason_l = str(getattr(act, "reason", "") or "").lower()
    missing = as_resources(getattr(act, "missing", None))
    if not missing.is_zero():
        eta = compute_action_eta(state, act)  # type: ignore[arg-type]
        calc_wh = coerce_optional_finite_float(eta.get("wait_hours"))
        if calc_wh is not None and calc_wh >= 0.0:
            return calc_wh
    if "(requires " in reason_l:
        return _active_research_wait_hours(state, ref_now)
    if "(build queue full)" in reason_l:
        return _active_building_wait_hours(state, planet, ref_now)
    return None


def planet_capacity_step_guard(
    state: _StateProto,
    planet: _PlanetProto,
    existing_plan: Sequence[PlannedAction],
    *,
    now_ts: float | None = None,
) -> tuple[bool, float | None]:
    """Return `(ready_now, min_due_hours)` for any P1 or active `b9`/`b17` step on `planet`."""
    pid = int(planet.planet_id)
    ref_now = _resolve_ref_now(state, now_ts)
    due_hours: list[float] = []
    seen_active_cap = False

    for job in getattr(state, "active_queues", ()) or ():
        if str(getattr(job, "category", "") or "").strip().lower() != "building":
            continue
        if not job_on_planet(state, planet, job):
            continue
        bid, _lvl = queue_job_building_id_lvl(job)
        if bid not in _CAPACITY_BUILDING_IDS:
            continue
        seen_active_cap = True
        rem_s = _job_remaining_seconds(job, ref_now)
        due_hours.append((rem_s / 3600.0) if rem_s is not None else 0.0)

    is_active = state.active_planet_id is None or pid == int(state.active_planet_id)
    if is_active and not seen_active_cap:
        for off in planet.building_offers or ():
            oid = coerce_optional_int(off.building_id, None)
            if oid in _CAPACITY_BUILDING_IDS and is_active_construction_status(off.status_text):
                due_hours.append(0.0)

    for act in existing_plan:
        if int(getattr(act, "planet_id", 0) or 0) != pid:
            continue
        if str(getattr(act, "priority", "") or "").strip().upper() != "P1":
            continue
        kind_u = str(getattr(act, "kind", "") or "").strip().upper()
        if kind_u not in ("BUILD", "WAIT_RESOURCES"):
            continue
        if coerce_optional_int(getattr(act, "target_id", None), None) not in _CAPACITY_BUILDING_IDS:
            continue
        if kind_u == "BUILD" and bool(getattr(act, "executable_now", False)):
            return True, 0.0
        wait_h = _planned_step_wait_hours(state, planet, act, ref_now)
        if wait_h is not None:
            due_hours.append(wait_h)

    return False, (min(due_hours) if due_hours else None)


def compute_sink_batch_order(
    state: _StateProto,
    planet: _PlanetProto,
    config: object | None,
    *,
    payable: int,
    min_wf: int,
    existing_plan: Sequence[PlannedAction],
    now_ts: float | None = None,
) -> tuple[int, float, float, float, float] | None:
    """Compute `(qty, rate_hr, queued_h, after_h, horizon_h)` for one sink order, or `None`."""
    if payable < 1:
        return None
    ready_now, step_due_h = planet_capacity_step_guard(state, planet, existing_plan, now_ts=now_ts)
    if ready_now:
        return None

    b9_lvl = max(0, coerce_int(planet.building_level(WEAPONS_FACTORY_ID), 0))
    b17_lvl = max(0, coerce_int(planet.building_level(17), 0))
    speedup = _state_speedup(state)
    rate_per_day = starbase_shipyard_rate_per_day(b9_lvl, b17_lvl, speedup, min_wf=min_wf)
    rate_hr = rate_per_day / 24.0
    horizon_h = cfg_starbase_horizon_hours(config)
    model = simulate_planet_shipyard_queue(state, planet, now_ts=now_ts)
    queued_h = model.queued_hours

    if horizon_h <= 0.0:
        if model.is_busy:
            return None
        after_0 = queued_h + (1.0 / rate_hr if rate_hr > 0.0 else 0.0)
        return 1, rate_hr, queued_h, after_0, 0.0

    if rate_hr <= 0.0 or queued_h >= (horizon_h / 2.0) or (model.is_busy and model.has_unknown_end):
        return None

    raw_k = min(payable, max(1, math.ceil((horizon_h - queued_h) * rate_hr)))
    if step_due_h is not None:
        if queued_h > 0.0 and queued_h >= step_due_h:
            return None
        rem_step_h = max(0.0, step_due_h - queued_h)
        raw_k = min(raw_k, max(1, math.floor(rem_step_h * rate_hr)))

    clamped_k = clamp_ship_build_quantity(
        max(1, raw_k),
        STARBASE_SHIP_ID,
        wf_level=b9_lvl,
        micro_level=b17_lvl,
        speedup=speedup,
    )
    qty = max(1, min(payable, clamped_k))
    after_h = queued_h + (qty / rate_hr)
    return qty, rate_hr, queued_h, after_h, horizon_h


def summarize_shipyard_horizons(
    state: _StateProto,
    config: object | None,
    *,
    hub: _PlanetProto | None,
    min_wf: int,
    now_ts: float | None = None,
) -> tuple[float, float, list[dict[str, object]]]:
    """Return `(horizon_h, total_queued_h, per_shipyard_rows)` for `/dashboard` `starbases`."""
    horizon_h = round(cfg_starbase_horizon_hours(config), 2)
    if hub is None:
        return horizon_h, 0.0, []
    hub_pid = int(hub.planet_id)
    ships_rows: list[dict[str, object]] = []
    total_qh = 0.0
    for p in eligible_sink_shipyard_planets(state, hub, config, min_wf):
        model = simulate_planet_shipyard_queue(state, p, now_ts=now_ts)
        qh = model.queued_hours
        total_qh += qh
        ships_rows.append(
            {
                "planet_id": int(p.planet_id),
                "coords": normalize_coords(p.coords) or str(p.coords or ""),
                "is_hub": int(p.planet_id) == hub_pid,
                "b9": max(0, coerce_int(p.building_level(WEAPONS_FACTORY_ID), 0)),
                "b17": max(0, coerce_int(p.building_level(17), 0)),
                "queued_s16": int(model.unfinished_by_ship.get(STARBASE_SHIP_ID, 0)),
                "queued_hours": round(qh, 2),
                "horizon_hours": horizon_h,
            }
        )
    return horizon_h, round(total_qh, 2), ships_rows


__all__ = [
    "DEFAULT_STARBASE_HORIZON_HOURS",
    "MAX_STARBASE_HORIZON_HOURS",
    "STARBASE_SINK_PREFIX",
    "cfg_starbase_horizon_hours",
    "compute_sink_batch_order",
    "planet_capacity_step_guard",
    "planet_queued_starbase_hours",
    "summarize_shipyard_horizons",
]
