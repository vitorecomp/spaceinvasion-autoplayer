"""DB arrival inflow (loot + convoys) and STATION recycler cooldown/peak queries."""

from __future__ import annotations

from collections.abc import Mapping
import json
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.catalog import cap_json_int
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.db.models import ActionHistory
from backend.db.queries._raid_stats_calc import attach_battle_report_origins, load_norm_battle_samples
from backend.db.repos._helpers import RESOURCE_KEYS, to_float, to_int

_WINDOW_24H: float = 86_400.0
_WINDOW_48H: float = 172_800.0
_STATION_COOLDOWN_S: float = 21_600.0
_STATION_FETCH_WINDOW_S: float = 28_800.0
_PEAK_LOOKBACK_EXTRA_S: float = 43_200.0
_ROUND_TRIP_SHIP_KINDS: tuple[str, ...] = ("RECYCLE", "TRANSPORT", "ATTACK", "COLONIZE", "SPY")
_SHIP_S11_RE = re.compile(r"\b(\d{1,9})\s*x\s*s11\b", re.IGNORECASE | re.ASCII)
_RECYCLER_WORDS_RE = re.compile(r"\b(\d{1,9})\s+Recyclers?(?:\(s\))?\b", re.IGNORECASE | re.ASCII)


def parse_json_mapping(raw: object) -> Mapping[str, object]:
    """Safely parse a JSON dict or return an empty dict."""
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, Mapping):
                return parsed
        except (ValueError, TypeError):
            return {}
    return {}


def _add_res_bucket(target: dict[str, dict[str, int]], keys: tuple[str, ...], res: Mapping[str, object]) -> None:
    for key in keys:
        if not key:
            continue
        bucket = target.setdefault(key, dict.fromkeys(RESOURCE_KEYS, 0))
        for rk in RESOURCE_KEYS:
            bucket[rk] += max(0, to_int(res.get(rk, 0), 0))


def _cap_nested_buckets(raw: Mapping[str, Mapping[str, int]]) -> dict[str, dict[str, int]]:
    return {k: {rk: cap_json_int(v.get(rk, 0)) for rk in RESOURCE_KEYS} for k, v in raw.items()}


def _extract_s11_count_from_text(text: str) -> int:
    if not text:
        return 0
    total = 0
    for m in _SHIP_S11_RE.finditer(text):
        total += max(0, to_int(m.group(1), 0))
    if total > 0:
        return total
    for m in _RECYCLER_WORDS_RE.finditer(text):
        total += max(0, to_int(m.group(1), 0))
    return total


def _extract_s11_count(details: Mapping[str, object], reason_s: str, plan_reason: str) -> int:
    ships = details.get("ships")
    if isinstance(ships, Mapping):
        s11 = max(0, to_int(ships.get("s11", 0), 0))
        if s11 > 0:
            return s11
    for text in (plan_reason, reason_s):
        cnt = _extract_s11_count_from_text(text)
        if cnt > 0:
            return cnt
    return 0


def query_hub_inflows_48h(session: Session, *, now: float) -> dict[str, object]:
    """Measure 24h and 48h won raid loot by origin and `Hub convoy` arrivals by destination."""
    ref = max(0.0, float(now))
    c_24 = ref - _WINDOW_24H
    c_48 = ref - _WINDOW_48H

    loot_24: dict[str, dict[str, int]] = {}
    loot_48: dict[str, dict[str, int]] = {}
    battles = load_norm_battle_samples(session, window_seconds=_WINDOW_48H, now=ref)
    if battles:
        origins = attach_battle_report_origins(session, battles)
        for battle, (orig_pid, orig_c) in zip(battles, origins, strict=True):
            if not battle.won or battle.ts < c_48 or battle.ts > ref + 60.0:
                continue
            keys = (str(orig_pid) if orig_pid and orig_pid > 0 else "", normalize_coords(orig_c))
            if not any(keys):
                continue
            _add_res_bucket(loot_48, keys, battle.loot)
            if battle.ts >= c_24:
                _add_res_bucket(loot_24, keys, battle.loot)

    conv_24: dict[str, dict[str, int]] = {}
    conv_48: dict[str, dict[str, int]] = {}
    rows = session.execute(
        select(
            ActionHistory.ts,
            ActionHistory.target_id,
            ActionHistory.target_name,
            ActionHistory.reason,
            ActionHistory.details_json,
        ).where(
            ActionHistory.kind == "TRANSPORT",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= max(0.0, c_48 - _PEAK_LOOKBACK_EXTRA_S),
        )
    ).all()
    for raw_ts, raw_tid, raw_tname, raw_reason, raw_det in rows:
        row_ts = to_float(raw_ts, 0.0)
        if row_ts <= 0.0:
            continue
        reason_s = str(raw_reason or "")
        det = parse_json_mapping(raw_det)
        plan_obj = det.get("plan")
        plan_tag = str(plan_obj.get("tag") or "") if isinstance(plan_obj, Mapping) else ""
        plan_rsn = str(plan_obj.get("reason") or "") if isinstance(plan_obj, Mapping) else ""
        if not (reason_s.startswith("Hub convoy:") or plan_tag == "hub_convoy" or plan_rsn.startswith("Hub convoy:")):
            continue
        rt_s = max(0.0, to_float(det.get("flight_seconds_round_trip"), 0.0))
        arr_ts = row_ts + (rt_s / 2.0 if rt_s > 0.0 else 0.0)
        if arr_ts < c_48 or arr_ts > ref + 60.0:
            continue
        cost_obj = det.get("cost")
        if not isinstance(cost_obj, Mapping) and isinstance(plan_obj, Mapping):
            cost_obj = plan_obj.get("cost")
        if not isinstance(cost_obj, Mapping):
            continue
        tid = to_int(raw_tid, 0)
        t_c = normalize_coords(extract_coords_from_text(str(raw_tname or "")))
        keys = (str(tid) if tid > 0 else "", t_c)
        if not any(keys):
            continue
        _add_res_bucket(conv_48, keys, cost_obj)
        if arr_ts >= c_24:
            _add_res_bucket(conv_24, keys, cost_obj)

    return {
        "loot_by_origin_24h": _cap_nested_buckets(loot_24),
        "loot_by_origin_48h": _cap_nested_buckets(loot_48),
        "convoy_arrivals_24h": _cap_nested_buckets(conv_24),
        "convoy_arrivals_48h": _cap_nested_buckets(conv_48),
    }


def query_station_received_6h(session: Session, *, now: float) -> dict[str, float]:
    """Return `{dest_pid_or_coords: landed_ts}` for executed `STATION` flights within the last 6h (+inbound)."""
    ref = max(0.0, float(now))
    since_ts = max(0.0, ref - _STATION_FETCH_WINDOW_S)
    rows = session.execute(
        select(
            ActionHistory.ts,
            ActionHistory.target_id,
            ActionHistory.target_name,
            ActionHistory.reason,
            ActionHistory.details_json,
        ).where(
            ActionHistory.kind == "STATION",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= since_ts,
        )
    ).all()
    out: dict[str, float] = {}
    for raw_ts, raw_tid, raw_tname, raw_reason, raw_det in rows:
        row_ts = to_float(raw_ts, 0.0)
        if row_ts <= 0.0:
            continue
        det = parse_json_mapping(raw_det)
        plan_obj = det.get("plan")
        plan_rsn = str(plan_obj.get("reason") or "") if isinstance(plan_obj, Mapping) else ""
        if _extract_s11_count(det, str(raw_reason or ""), plan_rsn) <= 0:
            continue
        ow_s = max(
            0.0,
            to_float(det.get("flight_seconds_one_way"), to_float(det.get("flight_seconds_round_trip"), 0.0)),
        )
        landed_ts = row_ts + ow_s
        if (ref - landed_ts) >= _STATION_COOLDOWN_S:
            continue
        tid = to_int(raw_tid, 0)
        t_c = normalize_coords(
            extract_coords_from_text(str(raw_tname or ""))
            or extract_coords_from_text(plan_rsn)
            or extract_coords_from_text(str(raw_reason or ""))
        )
        for key in (str(tid) if tid > 0 else "", t_c):
            if key:
                out[key] = max(out.get(key, 0.0), landed_ts)
    return out


def query_station_s11_peak_48h(session: Session, *, now: float) -> dict[str, int]:
    """Return peak concurrent `s11` count in flight per origin planet across the trailing 48 hours."""
    ref = max(0.0, float(now))
    win_start = max(0.0, ref - _WINDOW_48H)
    fetch_start = max(0.0, win_start - _PEAK_LOOKBACK_EXTRA_S)
    rows = session.execute(
        select(
            ActionHistory.ts,
            ActionHistory.planet_id,
            ActionHistory.planet_coords,
            ActionHistory.reason,
            ActionHistory.details_json,
        ).where(
            ActionHistory.kind.in_(_ROUND_TRIP_SHIP_KINDS),
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= fetch_start,
            ActionHistory.ts <= ref + 60.0,
        )
    ).all()

    events_by_key: dict[str, list[tuple[float, int]]] = {}
    for raw_ts, raw_pid, raw_pc, raw_reason, raw_det in rows:
        row_ts = to_float(raw_ts, 0.0)
        if row_ts <= 0.0:
            continue
        det = parse_json_mapping(raw_det)
        plan_obj = det.get("plan")
        plan_rsn = str(plan_obj.get("reason") or "") if isinstance(plan_obj, Mapping) else ""
        s11 = _extract_s11_count(det, str(raw_reason or ""), plan_rsn)
        if s11 <= 0:
            continue
        rt_s = max(60.0, to_float(det.get("flight_seconds_round_trip"), 3600.0))
        end_ts = row_ts + rt_s
        if end_ts < win_start:
            continue
        s_clip = max(win_start, row_ts)
        e_clip = min(ref, end_ts)
        if e_clip < s_clip:
            continue
        pid = to_int(det.get("origin_planet_id"), 0) or to_int(raw_pid, 0)
        pc = normalize_coords(str(raw_pc or ""))
        for key in (str(pid) if pid > 0 else "", pc):
            if key:
                buf = events_by_key.setdefault(key, [])
                buf.append((s_clip, s11))
                buf.append((e_clip, -s11))

    peaks: dict[str, int] = {}
    for key, evs in events_by_key.items():
        # Process arrivals/starts (+s11) before finishes (-s11) at exact ties only if needed? Finishing (-s11) before (+s11) avoids artificial overlap at exact landing boundary.
        evs.sort(key=lambda item: (item[0], item[1]))
        cur = 0
        best = 0
        for _t, delta in evs:
            cur = max(0, cur + delta)
            if cur > best:
                best = cur
        if best > 0:
            peaks[key] = cap_json_int(best)
    return peaks


__all__ = [
    "parse_json_mapping",
    "query_hub_inflows_48h",
    "query_station_received_6h",
    "query_station_s11_peak_48h",
]
