"""Database queries for colony 24h peak M+K+S stocks and escape-reserve ledger telemetry."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core._inflight import parse_ship_counts_text
from backend.core.catalog import cap_json_int
from backend.core.colony_escape_reserve import (
    COLONY_ESCAPE_RESERVE_TAG,
    COLONY_PEAK_MKS_24H_META_KEY,
    COLONY_RESERVE_HUB_RAID_24H_META_KEY,
    COLONY_RESERVE_LEDGER_META_KEY,
)
from backend.core.raid_ships import parse_raid_fleet_note
from backend.core.shipyard_ledger import SHIPYARD_LEDGER_WINDOW_SECONDS, parse_ordered_message_qty_ship
from backend.db.models import PlanetSnapshot
from backend.db.queries._action_window_cache import load_executed_actions_window
from backend.db.queries._query_watermark_cache import (
    WatermarkedValueCache,
    db_watermark_cache_scope,
    query_table_watermark,
    session_bind_key,
)
from backend.db.repos._helpers import normalize_coords, to_float, to_int

_WINDOW_24H_S: float = 86_400.0
_PEAK_CACHE_PAD_S: float = 4.0 * 3600.0
_MAX_PEAK_ID_GAP: int = 2000
_RECENT_RAID_WINDOW_S: float = 12.0 * 3600.0
_WINDOW_1H_S: float = 3600.0
_RAID_LOOKBACK_PAD_S: float = 6.0 * 3600.0
_CLOCK_SKEW_S: float = 60.0
_STATION_S3_RE = re.compile(r"\b(\d{1,9})x\s*s3\b", re.IGNORECASE | re.ASCII)
_PEAK_MKS_CACHE = WatermarkedValueCache()


def _parse_details_dict(raw_json: str | None) -> dict[str, object]:
    if not raw_json or not raw_json.strip():
        return {}
    try:
        parsed = json.loads(raw_json)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_station_s3_qty(details: Mapping[str, object], reason: str, message: str) -> int:
    raw_ships = details.get("ships")
    if isinstance(raw_ships, Mapping) and (q_d := to_int(raw_ships.get("s3"), 0)) > 0:
        return q_d
    plan_obj = details.get("plan")
    plan_rsn = str(plan_obj.get("reason") or "") if isinstance(plan_obj, Mapping) else ""
    for txt in (reason, plan_rsn, message):
        if m_tok := _STATION_S3_RE.search(txt):
            return max(0, to_int(m_tok.group(1), 0))
        parsed = parse_ship_counts_text(txt)
        if parsed.get("s3", 0) > 0:
            return int(parsed["s3"])
    return 0


def _parse_peak_rows(rows: Sequence[object]) -> tuple[tuple[float, int, str, int], ...]:
    parsed: list[tuple[float, int, str, int]] = []
    for row in rows:
        raw_ts, raw_pid, raw_coords, raw_mks = row[0], row[1], row[2], row[3]  # type: ignore[index]
        mks = max(0, to_int(raw_mks, 0))
        if mks <= 0:
            continue
        pid = to_int(raw_pid, 0)
        coords = normalize_coords(str(raw_coords or ""))
        if pid <= 0 and not coords:
            continue
        parsed.append((to_float(raw_ts, 0.0), pid, coords, mks))
    return tuple(parsed)


def _load_peak_snapshot_window(session: Session, *, cutoff: float) -> tuple[tuple[float, int, str, int], ...]:
    bkey = session_bind_key(session)
    wm = query_table_watermark(session, PlanetSnapshot.id, PlanetSnapshot.ts)
    if (hit := _PEAK_MKS_CACHE.get(bkey, wm, required_floor_ts=cutoff)) is not None:
        return hit  # type: ignore[return-value]
    fetch_floor = max(0.0, cutoff - _PEAK_CACHE_PAD_S)
    cols = (
        PlanetSnapshot.ts,
        PlanetSnapshot.planet_id,
        PlanetSnapshot.coords,
        PlanetSnapshot.metal + PlanetSnapshot.kryptonite + PlanetSnapshot.spice,
    )
    if (inc := _PEAK_MKS_CACHE.get_incremental(bkey, wm, required_floor_ts=cutoff)) is not None:
        old_wm, cached_floor, cached_val = inc
        if isinstance(cached_val, tuple) and 0 < (wm[1] - old_wm[1]) <= _MAX_PEAK_ID_GAP:
            delta = _parse_peak_rows(
                session.execute(
                    select(*cols).where(PlanetSnapshot.id > old_wm[1], PlanetSnapshot.ts >= cached_floor)
                ).all()
            )
            if fetch_floor > cached_floor + _PEAK_CACHE_PAD_S:
                merged = tuple(r for r in (*cached_val, *delta) if r[0] >= fetch_floor)
                stored_floor = fetch_floor
            else:
                merged = (*cached_val, *delta) if delta else cached_val
                stored_floor = cached_floor
            _PEAK_MKS_CACHE.put(bkey, wm, merged, floor_ts=stored_floor)
            return merged
    rows = session.execute(select(*cols).where(PlanetSnapshot.ts >= fetch_floor)).all()
    parsed = _parse_peak_rows(rows)
    _PEAK_MKS_CACHE.put(bkey, wm, parsed, floor_ts=fetch_floor)
    return parsed


def query_colony_peak_mks_24h(session: Session, *, now: float) -> dict[str, int]:
    """Return `{planet_id_or_coords: max(metal + kryptonite + spice)}` over the trailing 24 hours."""
    ref = max(0.0, float(now))
    cutoff = max(0.0, ref - _WINDOW_24H_S)
    max_ts = ref + _CLOCK_SKEW_S
    peaks: dict[str, int] = {}
    for ts_val, pid, coords, peak in _load_peak_snapshot_window(session, cutoff=cutoff):
        if ts_val < cutoff or ts_val > max_ts or peak <= 0:
            continue
        capped = cap_json_int(peak)
        for key in (str(pid) if pid > 0 else "", coords):
            if key and capped > peaks.get(key, 0):
                peaks[key] = capped
    return peaks


def query_colony_escape_reserve_orders(session: Session, *, now: float) -> dict[str, object]:
    """Return 1h/72h `[Colony escape reserve]` BUILD_SHIP and STATION `s3` counters from `ActionHistory`."""
    ref = max(0.0, float(now))
    since_72h = max(0.0, ref - SHIPYARD_LEDGER_WINDOW_SECONDS)
    since_1h = max(0.0, ref - _WINDOW_1H_S)
    max_ts = ref + _CLOCK_SKEW_S
    rows = load_executed_actions_window(session, min_ts=since_72h, now=ref)

    ordered_1h = 0
    ordered_72h = 0
    stationed_72h = 0
    staged_balance_72h = 0
    hub_orders: list[dict[str, object]] = []
    for row in rows:
        ts_val = row.ts
        kind_s = row.kind
        if kind_s not in ("BUILD_SHIP", "STATION") or ts_val < since_72h or ts_val > max_ts or ts_val <= 0.0:
            continue
        rsn_s = row.reason
        msg_s = row.message
        det_raw = row.details_json
        if COLONY_ESCAPE_RESERVE_TAG not in rsn_s and COLONY_ESCAPE_RESERVE_TAG not in det_raw:
            continue
        det = row.details
        pid = max(0, to_int(row.planet_id, 0))
        if kind_s == "BUILD_SHIP":
            tid = to_int(row.target_id, 0)
            msg_qty, msg_sid = parse_ordered_message_qty_ship(msg_s)
            sid = tid if tid > 0 else (to_int(det.get("ship_id"), 0) or (msg_sid or 0))
            if sid != 3:
                continue
            qty = max(
                0,
                to_int(det.get("quantity"), 0) or to_int(row.target_level, 0) or (msg_qty or 0),
            )
            if qty <= 0:
                continue
            ordered_72h += qty
            staged_balance_72h += qty
            if ts_val >= since_1h:
                ordered_1h += qty
            hub_orders.append({"ts": round(ts_val, 3), "planet_id": pid, "quantity": cap_json_int(qty)})
        elif kind_s == "STATION":
            st_qty = _extract_station_s3_qty(det, rsn_s, msg_s)
            stationed_72h += st_qty
            staged_balance_72h = max(0, staged_balance_72h - st_qty)

    return {
        "ordered_1h": cap_json_int(ordered_1h),
        "ordered_72h": cap_json_int(ordered_72h),
        "stationed_72h": cap_json_int(stationed_72h),
        "staged_balance_72h": cap_json_int(staged_balance_72h),
        "hub_orders": hub_orders,
    }


def _extract_attack_s3_qty(det: Mapping[str, object], reason: str, msg: str) -> int:
    plan_obj = det.get("plan")
    plan_rsn = str(plan_obj.get("reason") or "") if isinstance(plan_obj, Mapping) else ""
    if (noted := parse_raid_fleet_note(plan_rsn) or parse_raid_fleet_note(reason)).get("s3", 0) > 0:
        return int(noted["s3"])
    raw_ships = det.get("ships")
    if isinstance(raw_ships, Mapping) and (q_d := to_int(raw_ships.get("s3"), 0)) > 0:
        return q_d
    return max(0, to_int(parse_ship_counts_text(msg).get("s3"), 0))


def _sweep_peak_concurrent(events: Sequence[tuple[float, int, int]]) -> int:
    cur = peak = 0
    for _t, _ord, delta in sorted(events, key=lambda item: (item[0], item[1])):
        cur = max(0, cur + delta)
        if cur > peak:
            peak = cur
    return peak


def query_hub_raid_s3_usage_24h(session: Session, *, now: float) -> dict[str, object]:
    """Return trailing 24h & 12h-launch peak concurrent and max single `ATTACK` `s3` per origin planet."""
    ref = max(0.0, float(now))
    cutoff = max(0.0, ref - _WINDOW_24H_S)
    recent_cutoff = max(0.0, ref - _RECENT_RAID_WINDOW_S)
    fetch_lo = max(0.0, cutoff - _RAID_LOOKBACK_PAD_S)
    rows = load_executed_actions_window(session, min_ts=fetch_lo, now=ref)
    events_by_key: dict[str, list[tuple[float, int, int]]] = {}
    recent_events_by_key: dict[str, list[tuple[float, int, int]]] = {}
    max_single_by_key: dict[str, int] = {}
    recent_max_single_by_key: dict[str, int] = {}
    cnt_by_key: dict[str, int] = {}
    for row in rows:
        ts_val = row.ts
        if row.kind != "ATTACK" or ts_val < fetch_lo or ts_val > ref + _CLOCK_SKEW_S or ts_val <= 0.0:
            continue
        det = row.details
        s3_qty = _extract_attack_s3_qty(det, row.reason, row.message)
        if s3_qty <= 0:
            continue
        rt_s = max(
            60.0,
            to_float(det.get("flight_seconds_round_trip"), 0.0)
            or (2.0 * to_float(det.get("flight_seconds_one_way"), 0.0))
            or 3600.0,
        )
        start, end = max(cutoff, ts_val), min(ref, ts_val + rt_s)
        if end <= start:
            continue
        opid = to_int(det.get("origin_planet_id"), 0) or to_int(row.planet_id, 0)
        ocoords = normalize_coords(str(det.get("origin_coords") or row.planet_coords or ""))
        is_recent_launch = ts_val >= recent_cutoff
        for key in (str(opid) if opid > 0 else "", ocoords):
            if not key:
                continue
            buf = events_by_key.setdefault(key, [])
            buf.append((start, 1, s3_qty))
            buf.append((end, -1, -s3_qty))
            max_single_by_key[key] = max(max_single_by_key.get(key, 0), s3_qty)
            if is_recent_launch:
                r_end = min(ref, ts_val + rt_s)
                r_buf = recent_events_by_key.setdefault(key, [])
                r_buf.append((ts_val, 1, s3_qty))
                r_buf.append((r_end, -1, -s3_qty))
                recent_max_single_by_key[key] = max(recent_max_single_by_key.get(key, 0), s3_qty)
            if ts_val >= cutoff:
                cnt_by_key[key] = cnt_by_key.get(key, 0) + 1
    by_planet: dict[str, dict[str, int]] = {}
    for key, evs in events_by_key.items():
        peak = _sweep_peak_concurrent(evs)
        recent_peak = _sweep_peak_concurrent(recent_events_by_key.get(key, ()))
        by_planet[key] = {
            "peak_concurrent_s3": cap_json_int(peak),
            "recent_peak_concurrent_s3": cap_json_int(recent_peak),
            "max_single_s3": cap_json_int(max_single_by_key.get(key, 0)),
            "recent_max_single_s3": cap_json_int(recent_max_single_by_key.get(key, 0)),
            "attack_count": cap_json_int(cnt_by_key.get(key, 0)),
        }
    return {"window_hours": 24, "by_planet": by_planet}


def query_colony_escape_reserve_payloads(session: Session, *, now: float) -> dict[str, object]:
    """Return `raid_stats` entries for colony 24h peak M+K+S, Hub 24h raid usage, and escape ledger."""
    with db_watermark_cache_scope():
        return {
            COLONY_PEAK_MKS_24H_META_KEY: query_colony_peak_mks_24h(session, now=now),
            COLONY_RESERVE_LEDGER_META_KEY: query_colony_escape_reserve_orders(session, now=now),
            COLONY_RESERVE_HUB_RAID_24H_META_KEY: query_hub_raid_s3_usage_24h(session, now=now),
        }


__all__ = [
    "query_colony_escape_reserve_orders",
    "query_colony_escape_reserve_payloads",
    "query_colony_peak_mks_24h",
    "query_hub_raid_s3_usage_24h",
]
