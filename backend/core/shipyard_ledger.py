"""Shipyard 72h order ledger extraction and sequential per-planet queue simulation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import time

from backend.core._model_helpers import normalize_planet_type
from backend.core._shipyard_ledger_parse import (
    is_shipyard_queue_job,
    parse_ordered_message_qty_ship,
    queue_job_ship_id_and_count,
    resolve_ship_id,
    shipyard_job_belongs_to_planet,
)
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.coercion import coerce_finite_float, coerce_int, coerce_optional_finite_float
from backend.core.coords import normalize_coords
from backend.core.ship_timing import clamp_ship_quantity_for_end_date, ship_unit_build_seconds

SHIPYARD_LEDGER_WINDOW_SECONDS: float = 72.0 * 3600.0
STARBASE_SHIP_ID: int = 16
TRANSMITTER_SHIP_ID: int = 3
_CLOCK_SKEW_TOLERANCE_S: float = 60.0
_UNIT_BOUNDARY_TOL: float = 1e-6


@dataclass(frozen=True)
class ShipyardOrder:
    """Single executed `BUILD_SHIP` ledger entry for a planet."""

    ts: float
    ship_id: int
    quantity: int
    planet_id: int = 0
    planet_coords: str = ""


@dataclass(frozen=True)
class PlanetShipyardQueueModel:
    """Computed queue state for one planet's Weapons factory at `ref_now`."""

    planet_id: int
    is_busy: bool
    busy_until_ts: float
    queued_hours: float
    unfinished_by_ship: dict[int, int]
    has_unknown_end: bool = False
    unknown_count_ship_ids: frozenset[int] = frozenset()


@dataclass
class _QueueSegment:
    ship_id: int
    qty: int
    order_ts: float
    unit_s: float
    start: float
    end: float


def _resolve_ref_now(state: object, now_ts: float | None) -> float:
    explicit = coerce_optional_finite_float(now_ts)
    if explicit is not None and explicit > 0.0:
        return explicit
    st_ts = coerce_optional_finite_float(getattr(state, "timestamp", None))
    if st_ts is not None and st_ts > 0.0:
        return st_ts
    return time.time()


def _parse_order_entry(row: object, *, default_pid: int = 0) -> ShipyardOrder | None:
    if isinstance(row, ShipyardOrder):
        return row if (row.ship_id > 0 and row.quantity > 0 and row.ts > 0.0) else None
    if isinstance(row, Mapping):
        ts = coerce_finite_float(row.get("ts"), 0.0)
        sid = resolve_ship_id(row.get("ship_id"), target_name=str(row.get("target_name") or ""))
        qty = max(0, coerce_int(row.get("quantity"), 0))
        pid = max(0, coerce_int(row.get("planet_id"), default_pid))
        coords = normalize_coords(str(row.get("planet_coords") or ""))
    else:
        ts = coerce_finite_float(getattr(row, "ts", 0.0), 0.0)
        sid = resolve_ship_id(getattr(row, "ship_id", None))
        qty = max(0, coerce_int(getattr(row, "quantity", 0), 0))
        pid = max(0, coerce_int(getattr(row, "planet_id", default_pid), default_pid))
        coords = normalize_coords(str(getattr(row, "planet_coords", "") or ""))
    if ts <= 0.0 or sid is None or sid <= 0 or qty <= 0:
        return None
    return ShipyardOrder(ts=ts, ship_id=sid, quantity=qty, planet_id=pid, planet_coords=coords)


def extract_shipyard_orders_by_planet(
    state: object,
    *,
    now_ts: float | None = None,
) -> tuple[dict[int, list[ShipyardOrder]], dict[str, list[ShipyardOrder]], int]:
    """Extract normalized 72h shipyard ledger orders grouped by planet and total `s16` ordered."""
    ref_now = _resolve_ref_now(state, now_ts)
    cutoff = ref_now - SHIPYARD_LEDGER_WINDOW_SECONDS
    max_ts = ref_now + _CLOCK_SKEW_TOLERANCE_S

    rs = getattr(state, "raid_stats", None)
    raw_ledger = rs.get("shipyard_orders") if isinstance(rs, Mapping) else None
    parsed: list[ShipyardOrder] = []
    if isinstance(raw_ledger, Mapping):
        for raw_pid, raw_rows in raw_ledger.items():
            pid_key = max(0, coerce_int(raw_pid, 0))
            if not isinstance(raw_rows, Sequence) or isinstance(raw_rows, (str, bytes)):
                continue
            for item in raw_rows:
                if (ord_obj := _parse_order_entry(item, default_pid=pid_key)) is not None:
                    parsed.append(ord_obj)
    elif isinstance(raw_ledger, Sequence) and not isinstance(raw_ledger, (str, bytes)):
        for item in raw_ledger:
            if (ord_obj := _parse_order_entry(item)) is not None:
                parsed.append(ord_obj)

    by_pid: dict[int, list[ShipyardOrder]] = {}
    by_coords: dict[str, list[ShipyardOrder]] = {}
    s16_ordered = 0
    for ord_obj in sorted(parsed, key=lambda o: o.ts):
        if ord_obj.ts < cutoff or ord_obj.ts > max_ts:
            continue
        if ord_obj.ship_id == STARBASE_SHIP_ID:
            s16_ordered += ord_obj.quantity
        if ord_obj.planet_id > 0:
            by_pid.setdefault(ord_obj.planet_id, []).append(ord_obj)
        elif ord_obj.planet_coords:
            by_coords.setdefault(ord_obj.planet_coords, []).append(ord_obj)
    return by_pid, by_coords, s16_ordered


def starbases_ordered_in_ledger(state: object, *, now_ts: float | None = None) -> int:
    """Return total Imperial starbases (`s16`) ever ordered in the 72h ledger."""
    _by_pid, _by_coords, s16_ordered = extract_shipyard_orders_by_planet(state, now_ts=now_ts)
    return s16_ordered


def _job_end_ts(job: object, ref_now: float) -> tuple[float | None, bool]:
    fin = coerce_optional_finite_float(getattr(job, "finish_ts", None))
    rem = coerce_optional_finite_float(getattr(job, "remaining_seconds", None))
    if fin is not None and fin > 0.0:
        return (None, True) if fin <= ref_now else (fin, False)
    if rem is not None:
        return (None, True) if rem <= 0.0 else (ref_now + rem, False)
    return None, False


def _unit_seconds(ship_id: int, *, wf_level: int, micro_level: int, speedup: float) -> float:
    sec = ship_unit_build_seconds(ship_id, wf_level=wf_level, micro_level=micro_level, speedup=speedup)
    return sec if (sec is not None and sec > 0.0) else 1.0


def _reanchor_segments(
    segments: list[_QueueSegment],
    *,
    vis_ship_id: int | None,
    vis_end_ts: float,
    ref_now: float,
    wf_level: int,
    micro_level: int,
    speedup: float,
) -> None:
    anchor_idx: int | None = None
    running_idx = next((i for i, s in enumerate(segments) if s.start <= ref_now < s.end), None)
    if running_idx is not None and (vis_ship_id is None or segments[running_idx].ship_id == vis_ship_id):
        anchor_idx = running_idx
    elif vis_ship_id is not None:
        anchor_idx = next((i for i, s in enumerate(segments) if s.end > ref_now and s.ship_id == vis_ship_id), None)
    if anchor_idx is None:
        anchor_idx = next((i for i, s in enumerate(segments) if s.end > ref_now), None)

    if anchor_idx is None:
        sid = vis_ship_id or (segments[-1].ship_id if segments else STARBASE_SHIP_ID)
        unit_s = _unit_seconds(sid, wf_level=wf_level, micro_level=micro_level, speedup=speedup)
        rem_s = max(0.0, vis_end_ts - ref_now)
        qty_est = max(1, int(math.ceil((rem_s / unit_s) - _UNIT_BOUNDARY_TOL)))
        segments.append(_QueueSegment(sid, qty_est, ref_now, unit_s, ref_now, vis_end_ts))
        return

    for i in range(anchor_idx):
        if segments[i].end > ref_now:
            segments[i].end = ref_now
    seg = segments[anchor_idx]
    seg.start = min(seg.start, ref_now)
    seg.end = vis_end_ts
    prev_end = seg.end
    for j in range(anchor_idx + 1, len(segments)):
        nxt = segments[j]
        nxt.start = max(prev_end, nxt.order_ts)
        nxt.end = nxt.start + float(nxt.qty) * nxt.unit_s
        prev_end = nxt.end


def _empty_ledger_model(
    pid: int,
    vis_jobs: Sequence[tuple[int | None, int | None, float | None]],
    *,
    ref_now: float,
    wf_level: int,
    micro_level: int,
    speedup: float,
) -> PlanetShipyardQueueModel:
    if not vis_jobs:
        return PlanetShipyardQueueModel(pid, False, 0.0, 0.0, {})
    unfinished: dict[int, int] = {}
    unknown_ships: set[int] = set()
    max_end = 0.0
    has_unknown_end = False
    for jsid, jqty, end_ts in vis_jobs:
        if end_ts is not None and end_ts > ref_now:
            max_end = max(max_end, end_ts)
        else:
            has_unknown_end = True
        if jsid is None:
            continue
        if jqty is not None and jqty > 0:
            unfinished[jsid] = unfinished.get(jsid, 0) + jqty
        elif jsid == STARBASE_SHIP_ID:
            if end_ts is not None and end_ts > ref_now:
                u_s = _unit_seconds(jsid, wf_level=wf_level, micro_level=micro_level, speedup=speedup)
                est = max(1, int(math.ceil(((end_ts - ref_now) / u_s) - _UNIT_BOUNDARY_TOL)))
                unfinished[jsid] = unfinished.get(jsid, 0) + est
            else:
                unfinished[jsid] = unfinished.get(jsid, 0) + 1
        else:
            unknown_ships.add(jsid)
    queued_h = max(0.0, (max_end - ref_now) / 3600.0) if max_end > ref_now else 0.0
    return PlanetShipyardQueueModel(
        planet_id=pid,
        is_busy=True,
        busy_until_ts=max_end,
        queued_hours=queued_h,
        unfinished_by_ship=unfinished,
        has_unknown_end=has_unknown_end and max_end <= ref_now,
        unknown_count_ship_ids=frozenset(unknown_ships),
    )


def _simulate_planet_with_orders(
    state: object,
    planet: object,
    *,
    by_pid: Mapping[int, Sequence[ShipyardOrder]],
    by_coords: Mapping[str, Sequence[ShipyardOrder]],
    ref_now: float,
) -> PlanetShipyardQueueModel:
    pid = max(0, coerce_int(getattr(planet, "planet_id", 0), 0))
    norm_c = normalize_coords(str(getattr(planet, "coords", "") or ""))
    wf_level = max(1, coerce_int(planet.building_level(9), 1)) if hasattr(planet, "building_level") else 1
    micro_level = max(0, coerce_int(planet.building_level(17), 0)) if hasattr(planet, "building_level") else 0
    raw_sp = coerce_finite_float(getattr(state, "speedup_factor", 1.0), 1.0)
    speedup = raw_sp if raw_sp > 0.0 else 1.0

    orders = list(by_pid.get(pid, ())) + (list(by_coords.get(norm_c, ())) if norm_c else [])
    orders.sort(key=lambda o: o.ts)

    vis_jobs: list[tuple[int | None, int | None, float | None]] = []
    for job in getattr(state, "active_queues", ()) or ():
        if not is_shipyard_queue_job(job) or not shipyard_job_belongs_to_planet(state, planet, job):
            continue
        end_ts, expired = _job_end_ts(job, ref_now)
        if not expired:
            vis_jobs.append((*queue_job_ship_id_and_count(job), end_ts))

    if not orders:
        return _empty_ledger_model(
            pid, vis_jobs, ref_now=ref_now, wf_level=wf_level, micro_level=micro_level, speedup=speedup
        )

    segments: list[_QueueSegment] = []
    cursor = 0.0
    for ord_obj in orders:
        unit_s = _unit_seconds(ord_obj.ship_id, wf_level=wf_level, micro_level=micro_level, speedup=speedup)
        start = max(cursor, ord_obj.ts)
        end = start + float(ord_obj.quantity) * unit_s
        segments.append(_QueueSegment(ord_obj.ship_id, ord_obj.quantity, ord_obj.ts, unit_s, start, end))
        cursor = end

    timed_vis = [v for v in vis_jobs if v[2] is not None and v[2] > ref_now]
    if timed_vis:
        v_sid, _v_qty, v_end = max(timed_vis, key=lambda item: float(item[2] or 0.0))
        if v_end is not None and v_end > ref_now:
            _reanchor_segments(
                segments,
                vis_ship_id=v_sid,
                vis_end_ts=v_end,
                ref_now=ref_now,
                wf_level=wf_level,
                micro_level=micro_level,
                speedup=speedup,
            )

    unfinished_map: dict[int, int] = {}
    max_end = 0.0
    for seg in segments:
        if seg.end <= ref_now:
            continue
        max_end = max(max_end, seg.end)
        rem_units = (
            seg.qty
            if seg.start >= ref_now
            else min(
                seg.qty,
                max(1, int(math.ceil((max(0.0, seg.end - ref_now) / max(1e-9, seg.unit_s)) - _UNIT_BOUNDARY_TOL))),
            )
        )
        if rem_units > 0:
            unfinished_map[seg.ship_id] = unfinished_map.get(seg.ship_id, 0) + rem_units

    if max_end > ref_now:
        return PlanetShipyardQueueModel(pid, True, max_end, (max_end - ref_now) / 3600.0, unfinished_map)
    if vis_jobs:
        return PlanetShipyardQueueModel(pid, True, 0.0, 0.0, unfinished_map, has_unknown_end=True)
    return PlanetShipyardQueueModel(pid, False, 0.0, 0.0, {})


def simulate_planet_shipyard_queue(
    state: object,
    planet: object,
    *,
    now_ts: float | None = None,
) -> PlanetShipyardQueueModel:
    """Simulate a planet's serial FIFO shipyard queue from the 72h ledger and active-page job.

    Note: Level (`b9`/`b17`) or universe `speedup_factor` changes mid-queue are approximated
    using the planet's current building levels and the state's current `speedup_factor`.
    """
    ref_now = _resolve_ref_now(state, now_ts)
    by_pid, by_coords, _s16 = extract_shipyard_orders_by_planet(state, now_ts=ref_now)
    return _simulate_planet_with_orders(state, planet, by_pid=by_pid, by_coords=by_coords, ref_now=ref_now)


def empire_shipyard_queue_models(
    state: object,
    *,
    now_ts: float | None = None,
    include_raid: bool = False,
) -> tuple[dict[int, PlanetShipyardQueueModel], dict[int, int]]:
    """Simulate every non-raid planet's shipyard queue and sum unfinished hulls empire-wide."""
    ref_now = _resolve_ref_now(state, now_ts)
    by_pid, by_coords, _s16 = extract_shipyard_orders_by_planet(state, now_ts=ref_now)
    models: dict[int, PlanetShipyardQueueModel] = {}
    totals: dict[int, int] = {}
    for planet in getattr(state, "planets", ()) or ():
        if not include_raid and normalize_planet_type(planet) == "raid":
            continue
        pid = max(0, coerce_int(getattr(planet, "planet_id", 0), 0))
        if pid in models:
            continue
        model = _simulate_planet_with_orders(state, planet, by_pid=by_pid, by_coords=by_coords, ref_now=ref_now)
        models[pid] = model
        for sid, cnt in model.unfinished_by_ship.items():
            if cnt > 0:
                totals[sid] = totals.get(sid, 0) + cnt
    return models, totals


def clamp_planet_ship_order_before_end(
    state: object,
    planet: object,
    qty: int,
    ship_key_or_id: int | str,
    config: object | None,
    *,
    now_ts: float | None = None,
) -> int:
    """Clamp ``qty`` on ``planet`` so existing queue + order finish at/before ``account_end_utc``."""
    wanted = max(0, int(qty))
    if wanted <= 0:
        return 0
    rem_end_h = resolve_remaining_end_hours(state, config, now_ts=now_ts)
    if rem_end_h is None:
        return wanted
    if rem_end_h <= 0.0:
        return 0
    wf_level = max(1, coerce_int(planet.building_level(9), 1)) if hasattr(planet, "building_level") else 1
    micro_level = max(0, coerce_int(planet.building_level(17), 0)) if hasattr(planet, "building_level") else 0
    raw_sp = coerce_finite_float(getattr(state, "speedup_factor", 1.0), 1.0)
    speedup = raw_sp if raw_sp > 0.0 else 1.0
    q_model = simulate_planet_shipyard_queue(state, planet, now_ts=now_ts)
    return clamp_ship_quantity_for_end_date(
        wanted,
        ship_key_or_id,
        wf_level=wf_level,
        micro_level=micro_level,
        speedup=speedup,
        queued_hours=q_model.queued_hours,
        rem_end_hours=rem_end_h,
    )


__all__ = [
    "SHIPYARD_LEDGER_WINDOW_SECONDS",
    "STARBASE_SHIP_ID",
    "TRANSMITTER_SHIP_ID",
    "PlanetShipyardQueueModel",
    "ShipyardOrder",
    "clamp_planet_ship_order_before_end",
    "empire_shipyard_queue_models",
    "extract_shipyard_orders_by_planet",
    "is_shipyard_queue_job",
    "parse_ordered_message_qty_ship",
    "queue_job_ship_id_and_count",
    "resolve_ship_id",
    "shipyard_job_belongs_to_planet",
    "simulate_planet_shipyard_queue",
    "starbases_ordered_in_ledger",
]
