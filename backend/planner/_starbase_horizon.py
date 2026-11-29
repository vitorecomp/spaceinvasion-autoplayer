"""Shipyard queue horizon batching, capacity-step guard, and queue-hour telemetry helpers."""

from __future__ import annotations

from collections.abc import Sequence
import math
import time
from typing import cast

from backend.core._standing_save_night import effective_night_save_windows
from backend.core.account_end import resolve_ref_now_ts, resolve_remaining_end_hours
from backend.core.coercion import coerce_finite_float, coerce_int, coerce_optional_finite_float, coerce_optional_int
from backend.core.coords import normalize_coords
from backend.core.model import GameState, PlanetState, PlannedAction
from backend.core.quiet_hours import is_in_night_save_window
from backend.core.ship_timing import (
    clamp_ship_build_quantity,
    max_ship_order_quantity_before_end,
    ship_unit_build_seconds,
)
from backend.core.shipyard_ledger import simulate_planet_shipyard_queue
from backend.core.standing_save import planet_has_active_hostile_attack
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
    fin = coerce_optional_finite_float(getattr(job, "finish_ts", None))
    if fin is not None and fin > 0.0:
        if ref_now > 0.0 and fin <= ref_now:
            return 0.0
        return max(0.0, fin - ref_now) if ref_now > 0.0 else None
    rem = coerce_optional_finite_float(getattr(job, "remaining_seconds", None))
    if rem is not None:
        return max(0.0, rem)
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


def should_flush_starbases_to_horizon(
    state: object,
    planet: object,
    config: object | None,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True inside night/quiet window when `planet` holds `s16` ready for standing save (no attack)."""
    if not bool(getattr(config, "allow_fleetsave", False)) or not bool(
        getattr(config, "starbase_standing_save_enabled", True)
    ):
        return False
    min_docked = max(1, coerce_int(getattr(config, "starbase_save_min_docked", 1), 1))
    docked_s16 = max(0, coerce_int((getattr(planet, "ships", None) or {}).get("s16", 0), 0))
    if docked_s16 < min_docked:
        return False
    eff_now = _resolve_ref_now(state, now_ts)
    windows = effective_night_save_windows(str(getattr(config, "operator_quiet_hours_utc", "") or ""))
    if not is_in_night_save_window(windows, now_ts=eff_now):
        return False
    return not planet_has_active_hostile_attack(cast(GameState, state), cast(PlanetState, planet), now_ts=eff_now)


def compute_sink_batch_order(
    state: _StateProto,
    planet: _PlanetProto,
    config: object | None,
    *,
    payable: int,
    min_wf: int,
    existing_plan: Sequence[PlannedAction],
    now_ts: float | None = None,
    flush_to_horizon: bool = False,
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
    rem_end_h = resolve_remaining_end_hours(state, config, now_ts=now_ts)
    model = simulate_planet_shipyard_queue(state, planet, now_ts=now_ts)
    queued_h = model.queued_hours
    max_fit_end = max_ship_order_quantity_before_end(
        STARBASE_SHIP_ID,
        wf_level=b9_lvl,
        micro_level=b17_lvl,
        speedup=speedup,
        queued_hours=queued_h,
        rem_end_hours=rem_end_h,
    )
    if max_fit_end is not None and max_fit_end < 1:
        return None

    if horizon_h <= 0.0:
        if model.is_busy:
            return None
        after_0 = queued_h + (1.0 / rate_hr if rate_hr > 0.0 else 0.0)
        return 1, rate_hr, queued_h, after_0, 0.0

    if rate_hr <= 0.0 or (model.is_busy and model.has_unknown_end):
        return None
    eff_horizon = min(horizon_h, rem_end_h) if rem_end_h is not None else horizon_h
    if rem_end_h is None or rem_end_h > horizon_h:
        limit_h = eff_horizon if flush_to_horizon else (horizon_h / 2.0)
        if queued_h >= limit_h:
            return None
    elif queued_h >= rem_end_h:
        return None

    raw_k = min(payable, max(1, math.ceil(max(0.0, eff_horizon - queued_h) * rate_hr)))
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
    if max_fit_end is not None:
        qty = min(qty, max_fit_end)
        if qty < 1:
            return None
    after_h = queued_h + (qty / rate_hr)
    return qty, rate_hr, queued_h, after_h, eff_horizon


def summarize_shipyard_horizons(
    state: _StateProto,
    config: object | None,
    *,
    hub: _PlanetProto | None,
    min_wf: int,
    now_ts: float | None = None,
) -> tuple[float, float, list[dict[str, object]]]:
    """Return `(horizon_h, total_queued_h, per_shipyard_rows)` for `/dashboard` `starbases`."""
    base_h = cfg_starbase_horizon_hours(config)
    rem_end_h = resolve_remaining_end_hours(state, config, now_ts=now_ts)
    horizon_h = round(min(base_h, rem_end_h) if rem_end_h is not None else base_h, 2)
    if hub is None:
        return horizon_h, 0.0, []
    hub_pid = int(hub.planet_id)
    ships_rows: list[dict[str, object]] = []
    total_qh = 0.0
    for p in eligible_sink_shipyard_planets(state, hub, config, min_wf, now_ts=now_ts):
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


def estimate_queued_starbases_before_end(
    state: _StateProto,
    *,
    rem_end_h: float,
    min_wf: int = 13,
    ref_now: float | None = None,
) -> tuple[int, int]:
    """Return ``(queued_s16_finishing_before_end, remaining_shipyard_capacity_before_end)``."""
    if rem_end_h <= 0.0:
        return 0, 0
    st_ts = ref_now if (ref_now is not None and ref_now > 0.0) else resolve_ref_now_ts(state, None)
    sp_raw = getattr(state, "speedup_factor", 1.0)
    speedup = (
        float(sp_raw) if isinstance(sp_raw, (int, float)) and not isinstance(sp_raw, bool) and sp_raw > 0.0 else 1.0
    )
    q_done = cap_left = 0
    for planet in state.planets or ():
        if str(getattr(planet, "planet_type", "normal") or "normal").strip().lower() not in ("normal", ""):
            continue
        b9 = max(0, coerce_int(planet.building_level(WEAPONS_FACTORY_ID), 0))
        b17 = max(0, coerce_int(planet.building_level(17), 0))
        q_model = simulate_planet_shipyard_queue(state, planet, now_ts=st_ts)
        q_s16 = max(0, coerce_int(q_model.unfinished_by_ship.get(STARBASE_SHIP_ID, 0), 0))
        q_h = max(0.0, coerce_finite_float(q_model.queued_hours, 0.0))
        if b9 >= min_wf:
            fit_add = max_ship_order_quantity_before_end(
                STARBASE_SHIP_ID,
                wf_level=b9,
                micro_level=b17,
                speedup=speedup,
                queued_hours=q_h,
                rem_end_hours=rem_end_h,
            )
            if fit_add is not None and fit_add > 0:
                cap_left += fit_add
        if q_s16 > 0:
            if q_h <= rem_end_h + 1e-6:
                q_done += q_s16
            else:
                unit_s = ship_unit_build_seconds(
                    STARBASE_SHIP_ID, wf_level=max(1, b9), micro_level=b17, speedup=speedup
                )
                if unit_s is not None and unit_s > 0.0:
                    non_s16_s = max(0.0, q_h * 3600.0 - float(q_s16) * unit_s)
                    avail_for_s16 = max(0.0, rem_end_h * 3600.0 - non_s16_s)
                    q_done += min(q_s16, int((avail_for_s16 + 1e-6) // unit_s))
    return q_done, cap_left


__all__ = [
    "DEFAULT_STARBASE_HORIZON_HOURS",
    "MAX_STARBASE_HORIZON_HOURS",
    "STARBASE_SINK_PREFIX",
    "cfg_starbase_horizon_hours",
    "compute_sink_batch_order",
    "estimate_queued_starbases_before_end",
    "planet_capacity_step_guard",
    "planet_queued_starbase_hours",
    "should_flush_starbases_to_horizon",
    "summarize_shipyard_horizons",
]
