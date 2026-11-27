"""Executed build/research/ship spend, transport lane, IDT win, and fuel loaders."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re

from sqlalchemy import select
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from backend.core.catalog import SHIP_SLUG_BY_KEY, resolve_unit
from backend.core.coords import extract_coords_from_text, flight_time_factor, normalize_coords
from backend.core.model import GameState
from backend.db.models import ActionHistory
from backend.db.queries._hub_ledger_inflow import (
    copy_res,
    extract_escape_cargo,
    extract_inspection_map,
    parse_ship_order_spend,
    zero_res,
)
from backend.db.queries._hub_lender_inflows import parse_json_mapping
from backend.db.repos._helpers import to_float, to_int

_LOOKBACK_S: float = 172_800.0
_DEFAULT_RT_S: float = 3_600.0
_FUEL_DIVISOR: float = 3_800.0

_ARROW_COORDS_RE = re.compile(r"->\s*\[(\d{1,2}:\d{1,3}:\d{1,2})\]")
_SHIP_COUNT_RE = re.compile(r"\b(\d{1,9})\s*x\s*(s\d{1,3})\b", re.IGNORECASE | re.ASCII)
_KEEPS_AMT_RE = re.compile(r",\s*keeps\s+(\d+(?:\.\d+)?)\s*([Mk]?)\b")
_TRANSMITTER_PRIZE_RE = re.compile(
    r"\bobtain:\s*([\d,]+)\s+(Pig iron|Metal|Kryptonite|Spice)\b",
    re.IGNORECASE | re.ASCII,
)
_PRIZE_KEY_MAP: dict[str, str] = {
    "pig iron": "pig_iron",
    "metal": "metal",
    "kryptonite": "kryptonite",
    "spice": "spice",
}
_FLEET_FUEL_KINDS: frozenset[str] = frozenset(
    {"ATTACK", "SPY", "RECYCLE", "COLONIZE", "TRANSPORT", "ESCAPE_FLIGHT", "STATION"}
)


@dataclass(frozen=True)
class TransportEvent:
    """Executed `TRANSPORT` dispatch and arrival record."""

    ts: float
    arr_ts: float
    orig_pid: int
    orig_coords: str
    dest_pid: int
    dest_coords: str
    tag: str
    cargo: dict[str, int]
    ships: dict[str, int]
    cargo_capacity: int
    reserve_stated: int | None
    reason: str


@dataclass(frozen=True)
class SpendEvent:
    """Executed resource spend (`BUILD`, `RESEARCH`, `BUILD_SHIP`) or IDT prize."""

    ts: float
    planet_id: int
    kind: str
    category: str
    spend: dict[str, int]
    ship_count: int = 0


def parse_keeps_reserve(text: str) -> int | None:
    """Parse `', keeps X.YM/k for ...'` stated reserve in a convoy `plan.reason`."""
    if not text or not (m := _KEEPS_AMT_RE.search(text)):
        return None
    val = to_float(m.group(1), -1.0)
    if val < 0.0:
        return None
    suffix = m.group(2)
    mult = 1_000_000.0 if suffix == "M" else (1_000.0 if suffix == "k" else 1.0)
    return int(round(val * mult))


def _extract_ships(details: Mapping[str, object], reason: str, plan_rsn: str) -> dict[str, int]:
    for container in (details, extract_inspection_map(details)):
        raw_ships = container.get("ships")
        if isinstance(raw_ships, Mapping):
            parsed = {str(k).lower(): max(0, to_int(v, 0)) for k, v in raw_ships.items() if to_int(v, 0) > 0}
            if parsed:
                return parsed
    for txt in (plan_rsn, reason):
        out: dict[str, int] = {}
        for qty_s, sk_raw in _SHIP_COUNT_RE.findall(txt):
            sk = sk_raw.lower()
            out[sk] = out.get(sk, 0) + max(0, to_int(qty_s, 0))
        if out:
            return out
    return {}


def estimate_action_fuel_spice(
    kind: str, details: Mapping[str, object], reason: str, orig_coords: str, dest_coords: str
) -> int:
    """Estimate Spice fuel burned by an executed fleet dispatch (exact `escape_cargo.fuel` first)."""
    esc = extract_escape_cargo(details)
    if isinstance(esc, Mapping) and (logged := to_int(esc.get("fuel"), -1)) >= 0:
        return logged
    if not orig_coords or not dest_coords:
        return 0
    plan_obj = details.get("plan")
    plan_rsn = str(plan_obj.get("reason") or "") if isinstance(plan_obj, Mapping) else ""
    ships = _extract_ships(details, reason, plan_rsn)
    if not ships:
        return 0
    ftf = flight_time_factor(orig_coords, dest_coords)
    unit_total = 0.0
    for sk, cnt in ships.items():
        info = resolve_unit("ships", SHIP_SLUG_BY_KEY.get(sk, sk))
        stats = info.get("stats") if isinstance(info, Mapping) else None
        fuel_val = max(0, to_int(stats.get("fuel", 0), 0)) if isinstance(stats, Mapping) else 0
        unit_total += cnt * fuel_val * ftf / _FUEL_DIVISOR
    if kind == "STATION":
        unit_total *= 0.5
    return max(0, int(round(unit_total)))


def _resolve_transport_dest(
    det: Mapping[str, object],
    tid: int | None,
    tname: str,
    message: str,
    reason: str,
    plan_rsn: str,
    coords_to_pid: Mapping[str, int],
    meta: Mapping[int, tuple[str, str]],
) -> tuple[int, str]:
    insp = extract_inspection_map(det)
    dpid = to_int(det.get("target_planet_id"), 0) or to_int(tid, 0)
    dest_c = ""
    for raw_dest in (
        det.get("target_coords"),
        det.get("dest_coords"),
        insp.get("dest_coords"),
        insp.get("target_coords"),
    ):
        if raw_dest and (dest_c := normalize_coords(str(raw_dest))):
            break
    if not dest_c:
        for txt in (message, plan_rsn, reason):
            if m_arr := _ARROW_COORDS_RE.search(txt):
                dest_c = normalize_coords(m_arr.group(1))
                break
    if not dest_c and tname:
        dest_c = normalize_coords(extract_coords_from_text(tname))
    if not dest_c and dpid > 0 and dpid in meta:
        dest_c = meta[dpid][0]
    if dpid <= 0 and dest_c:
        dpid = coords_to_pid.get(dest_c, 0)
    return dpid, dest_c


def _classify_transport_tag(det: Mapping[str, object], reason: str, plan_rsn: str) -> str:
    plan_obj = det.get("plan")
    tag = str(plan_obj.get("tag") or "").strip().lower() if isinstance(plan_obj, Mapping) else ""
    if tag == "hub_convoy" or reason.startswith("Hub convoy:") or plan_rsn.startswith("Hub convoy:"):
        return "hub_convoy"
    if tag == "hub_lender":
        return "hub_lender"
    if tag == "plan_transport":
        return "plan_transport"
    if tag == "loan" or "loan" in tag:
        return "loan"
    return "other"


def _fleet_cargo_capacity(ships: Mapping[str, int], *, miner_spec_level: int = 0) -> int:
    total = 0
    for key, cnt in ships.items():
        if cnt <= 0:
            continue
        sk = str(key).strip().lower()
        info = resolve_unit("ships", SHIP_SLUG_BY_KEY.get(sk, sk))
        stats = info.get("stats") if isinstance(info, Mapping) else None
        cargo = max(0, to_int(stats.get("cargo", 0), 0)) if isinstance(stats, Mapping) else 0
        total += cnt * cargo
    spec_lvl = min(100_000, max(0, to_int(miner_spec_level, 0)))
    return int(total * (1.0 + 0.05 * spec_lvl)) if spec_lvl > 0 else total


def _parse_transport_event(
    *,
    ts_val: float,
    since_ts: float,
    until_ts: float,
    opid: int,
    orig_c: str,
    tid_r: int | None,
    tname: str,
    msg: str,
    rsn: str,
    plan_rsn: str,
    det: Mapping[str, object],
    coords_to_pid: Mapping[str, int],
    meta: Mapping[int, tuple[str, str]],
    miner_spec: int,
) -> TransportEvent | None:
    dpid, dest_c = _resolve_transport_dest(det, tid_r, tname, msg, rsn, plan_rsn, coords_to_pid, meta)
    rt_s = max(0.0, to_float(det.get("flight_seconds_round_trip"), _DEFAULT_RT_S))
    ow_s = to_float(det.get("flight_seconds_one_way"), rt_s / 2.0)
    arr_ts = ts_val + max(0.0, ow_s)
    if not ((since_ts <= ts_val < until_ts) or (since_ts <= arr_ts < until_ts)):
        return None
    ships = _extract_ships(det, rsn, plan_rsn)
    cap = _fleet_cargo_capacity(ships, miner_spec_level=miner_spec) if ships else 0
    raw_cost = det.get("cost")
    return TransportEvent(
        ts=ts_val,
        arr_ts=arr_ts,
        orig_pid=opid,
        orig_coords=orig_c,
        dest_pid=dpid,
        dest_coords=dest_c,
        tag=_classify_transport_tag(det, rsn, plan_rsn),
        cargo=copy_res(raw_cost if isinstance(raw_cost, Mapping) else None),
        ships=ships,
        cargo_capacity=cap,
        reserve_stated=parse_keeps_reserve(plan_rsn or rsn),
        reason=plan_rsn or rsn or msg,
    )


def _parse_transmitter_win(msg: str) -> dict[str, int]:
    prize = zero_res()
    for amt_s, res_lbl in _TRANSMITTER_PRIZE_RE.findall(msg):
        if rk := _PRIZE_KEY_MAP.get(res_lbl.lower()):
            prize[rk] += max(0, to_int(amt_s.replace(",", ""), 0))
    return prize


def _process_action_row(
    rm: RowMapping,
    *,
    since_ts: float,
    until_ts: float,
    coords_to_pid: Mapping[str, int],
    meta: Mapping[int, tuple[str, str]],
    miner_spec: int,
    spends: list[SpendEvent],
    transports: list[TransportEvent],
    fuel_by_pid: dict[int, list[tuple[float, int]]],
) -> None:
    ts_val = to_float(rm["ts"], 0.0)
    kind = str(rm["kind"] or "").strip().upper()
    det = parse_json_mapping(rm["details_json"])
    rsn, msg = str(rm["reason"] or ""), str(rm["message"] or "")
    pid_r, pc_r, tid_r, tname_r, tlvl_r = (
        rm["planet_id"],
        rm["planet_coords"],
        rm["target_id"],
        rm["target_name"],
        rm["target_level"],
    )
    insp = extract_inspection_map(det)
    orig_c = normalize_coords(str(det.get("origin_coords") or insp.get("origin_coords") or pc_r or ""))
    opid = to_int(det.get("origin_planet_id"), 0) or to_int(pid_r, 0) or coords_to_pid.get(orig_c, 0)
    if not orig_c and opid in meta:
        orig_c = meta[opid][0]
    plan_obj = det.get("plan")
    plan_rsn = str(plan_obj.get("reason") or "") if isinstance(plan_obj, Mapping) else ""
    in_win = since_ts <= ts_val < until_ts
    eff_tid = to_int(tid_r, 0) or None

    if in_win and kind in _FLEET_FUEL_KINDS and opid > 0:
        _dpid, dest_c = _resolve_transport_dest(
            det, eff_tid, str(tname_r or ""), msg, rsn, plan_rsn, coords_to_pid, meta
        )
        if (fuel := estimate_action_fuel_spice(kind, det, rsn, orig_c, dest_c)) > 0:
            fuel_by_pid.setdefault(opid, []).append((ts_val, fuel))

    if kind == "TRANSPORT":
        tr = _parse_transport_event(
            ts_val=ts_val,
            since_ts=since_ts,
            until_ts=until_ts,
            opid=opid,
            orig_c=orig_c,
            tid_r=eff_tid,
            tname=str(tname_r or ""),
            msg=msg,
            rsn=rsn,
            plan_rsn=plan_rsn,
            det=det,
            coords_to_pid=coords_to_pid,
            meta=meta,
            miner_spec=miner_spec,
        )
        if tr is not None:
            transports.append(tr)
    elif in_win and kind in ("BUILD", "RESEARCH") and opid > 0:
        raw_c = det.get("cost")
        cost = copy_res(raw_c if isinstance(raw_c, Mapping) else None)
        if any(cost.values()):
            spends.append(SpendEvent(ts_val, opid, kind, "builds" if kind == "BUILD" else "research", cost))
    elif in_win and kind == "BUILD_SHIP" and opid > 0:
        sk, qty, spend = parse_ship_order_spend(
            eff_tid, str(tname_r or "") or None, to_int(tlvl_r, 0) or None, msg or None, det
        )
        cat = "starbases" if sk == "s16" else ("transmitters" if sk == "s3" else "other_ships")
        spends.append(SpendEvent(ts_val, opid, kind, cat, spend, qty))
    elif in_win and kind == "ACTIVATE_TRANSMITTER" and opid > 0:
        if any((prize := _parse_transmitter_win(msg)).values()):
            spends.append(SpendEvent(ts_val, opid, kind, "transmitter_win", prize))


def load_action_ledger_events(
    session: Session,
    *,
    since_ts: float,
    until_ts: float,
    coords_to_pid: Mapping[str, int],
    meta: Mapping[int, tuple[str, str]],
    game_state: GameState | None,
) -> tuple[list[SpendEvent], list[TransportEvent], dict[int, list[tuple[float, int]]]]:
    """Load executed spend actions, transports, prizes, and estimated Spice fuel for the window."""
    miner_spec = max(0, to_int((game_state.specs or {}).get("miner", 0), 0)) if game_state else 0
    rows = session.execute(
        select(
            ActionHistory.ts,
            ActionHistory.kind,
            ActionHistory.planet_id,
            ActionHistory.planet_coords,
            ActionHistory.target_id,
            ActionHistory.target_name,
            ActionHistory.target_level,
            ActionHistory.reason,
            ActionHistory.message,
            ActionHistory.details_json,
        )
        .where(
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= max(0.0, float(since_ts) - _LOOKBACK_S),
            ActionHistory.ts < float(until_ts),
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()

    spends: list[SpendEvent] = []
    transports: list[TransportEvent] = []
    fuel_by_pid: dict[int, list[tuple[float, int]]] = {}
    for raw_r in rows:
        _process_action_row(
            raw_r._mapping,
            since_ts=float(since_ts),
            until_ts=float(until_ts),
            coords_to_pid=coords_to_pid,
            meta=meta,
            miner_spec=miner_spec,
            spends=spends,
            transports=transports,
            fuel_by_pid=fuel_by_pid,
        )
    return spends, transports, fuel_by_pid


__all__ = [
    "SpendEvent",
    "TransportEvent",
    "estimate_action_fuel_spice",
    "load_action_ledger_events",
    "parse_keeps_reserve",
]
