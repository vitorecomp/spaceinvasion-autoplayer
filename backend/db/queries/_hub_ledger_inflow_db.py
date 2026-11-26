"""Read-only SQL loaders for hub resolution, cargo flights, and ship-inflow series."""

from __future__ import annotations

from collections.abc import Mapping
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core._model_codec import game_state_from_dict
from backend.core.coords import normalize_coords
from backend.core.model import GameState, PlanetState
from backend.db.models import ActionHistory, LatestStateHot, PlanetSnapshot, RuntimeEvent, StateSnapshot
from backend.db.queries._hub_ledger_inflow import (
    HubCargoFlightEvent,
    HubShipInflowSeries,
    HubShipOrderEvent,
    HubStockPoint,
    build_hub_ship_inflow_hours,
    copy_res,
    parse_escape_rt_seconds,
    parse_ship_order_spend,
)
from backend.db.queries._hub_lender_inflows import parse_json_mapping
from backend.db.repos._helpers import round_ts, to_float, to_int

_CARGO_LOOKBACK_S: float = 172_800.0
_SNAPSHOT_PAD_S: float = 7_200.0
_BRACKET_COORDS_RE = re.compile(r"\[(\d{1,2}:\d{1,3}:\d{1,2})\]")


def _select_hub_planet(gs: GameState) -> PlanetState | None:
    """Select the highest Research Lab (`b8 >= 1`) non-raid planet (active planet breaks ties)."""
    eligible = [p for p in (gs.planets or ()) if str(p.planet_type or "normal").strip().lower() != "raid"]
    if not eligible:
        return None
    active_pid = gs.active_planet_id
    best = max(
        eligible,
        key=lambda p: (
            p.building_level(8),
            1 if (active_pid is not None and int(p.planet_id) == int(active_pid)) else 0,
        ),
    )
    return best if best.building_level(8) >= 1 else None


def load_latest_state_context(session: Session) -> tuple[int | None, str, GameState | None]:
    """Resolve `(hub_planet_id, hub_coords, game_state)` from hot state/snapshots (no hardcoding)."""
    raw_state = session.execute(select(LatestStateHot.state_json).where(LatestStateHot.id == 1)).scalar_one_or_none()
    if not raw_state:
        raw_state = session.execute(
            select(StateSnapshot.state_json).order_by(StateSnapshot.ts.desc(), StateSnapshot.id.desc()).limit(1)
        ).scalar_one_or_none()
    if raw_state:
        parsed = parse_json_mapping(raw_state)
        if parsed:
            gs = game_state_from_dict(parsed)
            hub = _select_hub_planet(gs)
            if hub is None:
                return None, "", gs
            return int(hub.planet_id), normalize_coords(str(hub.coords or "")), gs

    snap_rows = session.execute(
        select(
            PlanetSnapshot.planet_id, PlanetSnapshot.coords, PlanetSnapshot.planet_type, PlanetSnapshot.buildings_json
        )
        .order_by(PlanetSnapshot.ts.desc(), PlanetSnapshot.id.desc())
        .limit(200)
    ).all()
    seen: set[int] = set()
    best: tuple[int, int, str] | None = None
    for pid_r, coords_r, ptype_r, bldg_r in snap_rows:
        pid = to_int(pid_r, 0)
        if pid <= 0 or pid in seen:
            continue
        seen.add(pid)
        if str(ptype_r or "normal").strip().lower() == "raid":
            continue
        b8 = max(0, to_int(parse_json_mapping(bldg_r).get("b8", 0), 0))
        if b8 >= 1 and (best is None or (b8, pid) > (best[0], best[1])):
            best = (b8, pid, normalize_coords(str(coords_r or "")))
    return (best[1], best[2], None) if best is not None else (None, "", None)


def resolve_hub_planet(session: Session) -> tuple[int | None, str]:
    """Return `(hub_planet_id, hub_coords)` from the starbase program, or `(None, '')` on cold start."""
    pid, coords, _ = load_latest_state_context(session)
    return pid, coords


def _load_recall_timestamps(
    session: Session, *, hub_pid: int, hub_coords: str, fetch_lo: float, fetch_hi: float
) -> list[tuple[float, str]]:
    out: list[tuple[float, str]] = []
    act_rows = session.execute(
        select(ActionHistory.ts, ActionHistory.target_name, ActionHistory.reason, ActionHistory.details_json).where(
            ActionHistory.kind == "RECALL_FLEET",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= fetch_lo,
            ActionHistory.ts <= fetch_hi,
        )
    ).all()
    for ts_r, tname_r, rsn_r, det_r in act_rows:
        det = parse_json_mapping(det_r)
        orig_c = normalize_coords(str(det.get("origin_coords") or ""))
        opid = to_int(det.get("planet_id"), 0)
        if opid not in (0, hub_pid) and orig_c and hub_coords and orig_c != hub_coords:
            continue
        dest_c = ""
        for cand in (det.get("dest_coords"), tname_r, rsn_r):
            if m_b := _BRACKET_COORDS_RE.search(str(cand or "")):
                dest_c = normalize_coords(m_b.group(1))
                break
        if not dest_c and isinstance(det.get("dest_coords"), str):
            dest_c = normalize_coords(str(det.get("dest_coords")))
        out.append((to_float(ts_r, 0.0), dest_c))

    ev_rows = session.execute(
        select(RuntimeEvent.ts, RuntimeEvent.details_json).where(
            RuntimeEvent.kind == "escape_recalled",
            RuntimeEvent.ts >= fetch_lo,
            RuntimeEvent.ts <= fetch_hi,
        )
    ).all()
    for ts_r, det_r in ev_rows:
        det = parse_json_mapping(det_r)
        opid = to_int(det.get("planet_id"), 0)
        orig_c = normalize_coords(str(det.get("origin_coords") or ""))
        if opid not in (0, hub_pid) and orig_c and hub_coords and orig_c != hub_coords:
            continue
        out.append((to_float(ts_r, 0.0), normalize_coords(str(det.get("dest_coords") or ""))))
    out.sort(key=lambda item: item[0])
    return out


def load_hub_cargo_flights(
    session: Session, *, hub_pid: int, hub_coords: str, since_ts: float, until_ts: float
) -> list[HubCargoFlightEvent]:
    """Load hub `ESCAPE_FLIGHT` cargo intervals with early recall return clipping."""
    fetch_lo = max(0.0, float(since_ts) - _CARGO_LOOKBACK_S)
    fetch_hi = float(until_ts) + 60.0
    esc_rows = session.execute(
        select(ActionHistory.ts, ActionHistory.target_name, ActionHistory.reason, ActionHistory.details_json)
        .where(
            ActionHistory.kind == "ESCAPE_FLIGHT",
            ActionHistory.planet_id == hub_pid,
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= fetch_lo,
            ActionHistory.ts < float(until_ts),
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()
    if not esc_rows:
        return []
    recalls = _load_recall_timestamps(
        session, hub_pid=hub_pid, hub_coords=hub_coords, fetch_lo=fetch_lo, fetch_hi=fetch_hi
    )
    used_rec: set[int] = set()
    flights: list[HubCargoFlightEvent] = []
    for ts_r, tname_r, rsn_r, det_r in esc_rows:
        lts = to_float(ts_r, 0.0)
        det = parse_json_mapping(det_r)
        esc_raw = det.get("escape_cargo")
        if not isinstance(esc_raw, Mapping):
            continue
        cargo = copy_res(esc_raw.get("cargo") if isinstance(esc_raw.get("cargo"), Mapping) else None)
        if not any(cargo.values()):
            continue
        ret_ts = lts + parse_escape_rt_seconds(det, str(rsn_r or ""))
        dest_c = normalize_coords(str(det.get("target_coords") or ""))
        if not dest_c:
            for cand in (tname_r, rsn_r):
                if m_b := _BRACKET_COORDS_RE.search(str(cand or "")):
                    dest_c = normalize_coords(m_b.group(1))
                    break
        for idx, (rec_ts, rec_dest) in enumerate(recalls):
            if idx in used_rec or rec_ts < lts or rec_ts >= ret_ts:
                continue
            if dest_c and rec_dest and dest_c != rec_dest:
                continue
            used_rec.add(idx)
            ret_ts = min(ret_ts, max(rec_ts + 1.0, 2.0 * rec_ts - lts))
            break
        flights.append(HubCargoFlightEvent(launch_ts=lts, return_ts=ret_ts, cargo=cargo))
    return flights


def _fetch_hub_stock_points(
    session: Session, *, hub_pid: int, eff_since: float, eff_until: float
) -> list[HubStockPoint]:
    snap_rows = session.execute(
        select(
            PlanetSnapshot.ts,
            PlanetSnapshot.pig_iron,
            PlanetSnapshot.metal,
            PlanetSnapshot.kryptonite,
            PlanetSnapshot.spice,
        )
        .where(
            PlanetSnapshot.planet_id == hub_pid,
            PlanetSnapshot.ts >= max(0.0, eff_since - _SNAPSHOT_PAD_S),
            PlanetSnapshot.ts <= eff_until + _SNAPSHOT_PAD_S,
        )
        .order_by(PlanetSnapshot.ts.asc(), PlanetSnapshot.id.asc())
    ).all()
    return [
        HubStockPoint(
            ts=to_float(r[0], 0.0),
            stocks={
                "pig_iron": max(0, to_int(r[1], 0)),
                "metal": max(0, to_int(r[2], 0)),
                "kryptonite": max(0, to_int(r[3], 0)),
                "spice": max(0, to_int(r[4], 0)),
            },
        )
        for r in snap_rows
    ]


def _fetch_hub_ship_orders(
    session: Session, *, hub_pid: int, eff_since: float, eff_until: float
) -> list[HubShipOrderEvent]:
    ship_rows = session.execute(
        select(
            ActionHistory.ts,
            ActionHistory.target_id,
            ActionHistory.target_name,
            ActionHistory.target_level,
            ActionHistory.message,
            ActionHistory.details_json,
        )
        .where(
            ActionHistory.kind == "BUILD_SHIP",
            ActionHistory.planet_id == hub_pid,
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= eff_since,
            ActionHistory.ts < eff_until,
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()
    out: list[HubShipOrderEvent] = []
    for ts_r, tid_r, tname_r, tlvl_r, msg_r, det_r in ship_rows:
        sk, qty, spend = parse_ship_order_spend(tid_r, tname_r, tlvl_r, msg_r, parse_json_mapping(det_r))
        out.append(HubShipOrderEvent(ts=to_float(ts_r, 0.0), spend=spend, starbase_count=qty if sk == "s16" else 0))
    return out


def query_hub_ship_inflow_hourly(
    session: Session,
    *,
    since_ts: float,
    until_ts: float | None = None,
    bucket_seconds: int = 3600,
    hub_planet_id: int | None = None,
) -> HubShipInflowSeries:
    """Query hourly hub stock, in-flight save cargo, ship spend, and realized net-for-ships inflow."""
    eff_since = float(since_ts)
    eff_until = round_ts(until_ts)
    eff_bsec = max(60, int(bucket_seconds))
    resolved_pid, resolved_coords, gs = load_latest_state_context(session)
    eff_pid = int(hub_planet_id) if hub_planet_id is not None else resolved_pid
    eff_coords = resolved_coords
    if eff_pid is not None and not eff_coords and gs is not None:
        if (pl := next((p for p in gs.planets if int(p.planet_id) == eff_pid), None)) is not None:
            eff_coords = normalize_coords(str(pl.coords or ""))
    if eff_pid is not None and not eff_coords:
        raw_c = session.execute(
            select(PlanetSnapshot.coords)
            .where(PlanetSnapshot.planet_id == eff_pid)
            .order_by(PlanetSnapshot.ts.desc(), PlanetSnapshot.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        eff_coords = normalize_coords(str(raw_c or ""))
    if eff_pid is None or eff_until <= eff_since:
        return HubShipInflowSeries(eff_pid, eff_coords, eff_since, eff_until, eff_bsec, ())

    stock_pts = _fetch_hub_stock_points(session, hub_pid=eff_pid, eff_since=eff_since, eff_until=eff_until)
    ship_orders = _fetch_hub_ship_orders(session, hub_pid=eff_pid, eff_since=eff_since, eff_until=eff_until)
    cargo_flights = load_hub_cargo_flights(
        session, hub_pid=eff_pid, hub_coords=eff_coords, since_ts=eff_since, until_ts=eff_until
    )
    hours = build_hub_ship_inflow_hours(
        stock_pts, ship_orders, cargo_flights, since_ts=eff_since, until_ts=eff_until, bucket_seconds=eff_bsec
    )
    return HubShipInflowSeries(eff_pid, eff_coords, eff_since, eff_until, eff_bsec, hours)


__all__ = [
    "load_hub_cargo_flights",
    "load_latest_state_context",
    "query_hub_ship_inflow_hourly",
    "resolve_hub_planet",
]
