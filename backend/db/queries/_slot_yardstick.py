"""24h fleet-slot yardstick launch aggregation over `action_history`."""

from __future__ import annotations

from collections.abc import Mapping
import json
import statistics

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.db.models import ActionHistory
from backend.db.repos._helpers import to_float, to_int

_YARDSTICK_KINDS: tuple[str, ...] = ("ATTACK", "RECYCLE", "TRANSPORT", "STATION")
_HIGH_KINDS: frozenset[str] = frozenset({"ATTACK", "TRANSPORT", "STATION"})
_VALUE_KINDS: frozenset[str] = frozenset({"ATTACK", "TRANSPORT"})
_WINDOW_S: float = 86400.0
_MAX_RECENT_CLASSES: int = 200


def _parse_details_obj(raw: object) -> Mapping[str, object]:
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


def _rollup_bucket(
    hi_count: int,
    rt_hours: list[float],
    rph_vals: list[float],
    raid_rph_vals: list[float],
) -> dict[str, object]:
    return {
        "hi_count_24h": int(hi_count),
        "hi_rt_count": len(rt_hours),
        "hi_mean_rt_h": round(sum(rt_hours) / len(rt_hours), 4) if rt_hours else 0.0,
        "r_hi": round(float(statistics.median(rph_vals)), 2) if rph_vals else None,
        "r_hi_count": len(rph_vals),
        "raid_r_hi": round(float(statistics.median(raid_rph_vals)), 2) if raid_rph_vals else None,
        "raid_r_hi_count": len(raid_rph_vals),
    }


def query_slot_yardstick_history_24h(session: Session, *, now: float) -> dict[str, object]:
    """Summarize 24h executed fleet launches from `action_history.details_json`."""
    since_ts = max(0.0, float(now) - _WINDOW_S)
    rows = session.execute(
        select(
            ActionHistory.ts,
            ActionHistory.kind,
            ActionHistory.planet_id,
            ActionHistory.planet_coords,
            ActionHistory.target_name,
            ActionHistory.details_json,
        )
        .where(
            ActionHistory.kind.in_(_YARDSTICK_KINDS),
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= since_ts,
        )
        .order_by(ActionHistory.ts.desc(), ActionHistory.id.desc())
    ).all()

    emp_hi_cnt = 0
    emp_rt_h: list[float] = []
    emp_rph: list[float] = []
    emp_raid_rph: list[float] = []
    by_pid_hi: dict[int, int] = {}
    by_pid_rt_h: dict[int, list[float]] = {}
    by_pid_rph: dict[int, list[float]] = {}
    by_pid_raid_rph: dict[int, list[float]] = {}
    coords_by_pid: dict[int, str] = {}
    recent_classes: list[dict[str, object]] = []

    for row_ts, raw_kind, raw_pid, raw_coords, raw_target, raw_details in rows:
        details = _parse_details_obj(raw_details)
        rt_s = to_float(details.get("flight_seconds_round_trip"), 0.0)
        if rt_s <= 0.0:
            continue
        kind_u = str(raw_kind or "").upper()
        pid = to_int(details.get("origin_planet_id"), 0) or to_int(raw_pid, 0)
        if pid <= 0:
            continue
        norm_orig = normalize_coords(str(raw_coords or ""))
        if norm_orig and pid not in coords_by_pid:
            coords_by_pid[pid] = norm_orig
        cls_raw = str(details.get("slot_class") or "").strip().lower()
        if kind_u in ("STATION", "TRANSPORT"):
            slot_cls = "high"
        elif cls_raw in ("high", "low"):
            slot_cls = cls_raw
        else:
            slot_cls = "low" if kind_u == "RECYCLE" else "high"
        ts_f = to_float(row_ts, 0.0)
        if (ts_f + rt_s) >= float(now) and len(recent_classes) < _MAX_RECENT_CLASSES:
            recent_classes.append(
                {
                    "pid": pid,
                    "kind": kind_u,
                    "target_coords": extract_coords_from_text(str(raw_target or "")),
                    "slot_class": slot_cls,
                    "finish_ts": round(ts_f + rt_s, 1),
                }
            )
        if kind_u in _HIGH_KINDS and slot_cls == "high":
            rt_h = rt_s / 3600.0
            emp_hi_cnt += 1
            emp_rt_h.append(rt_h)
            by_pid_hi[pid] = by_pid_hi.get(pid, 0) + 1
            by_pid_rt_h.setdefault(pid, []).append(rt_h)
            rph = to_float(details.get("value_per_slot_hour"), 0.0)
            if kind_u in _VALUE_KINDS and rph > 0.0:
                emp_rph.append(rph)
                by_pid_rph.setdefault(pid, []).append(rph)
                if kind_u == "ATTACK":
                    emp_raid_rph.append(rph)
                    by_pid_raid_rph.setdefault(pid, []).append(rph)

    by_planet: dict[str, dict[str, object]] = {}
    all_pids = set(by_pid_hi) | set(by_pid_rt_h) | set(by_pid_rph) | set(by_pid_raid_rph)
    for pid in sorted(all_pids):
        bucket = _rollup_bucket(
            by_pid_hi.get(pid, 0),
            by_pid_rt_h.get(pid, []),
            by_pid_rph.get(pid, []),
            by_pid_raid_rph.get(pid, []),
        )
        by_planet[str(pid)] = bucket
        c_key = coords_by_pid.get(pid)
        if c_key and c_key not in by_planet:
            by_planet[c_key] = bucket

    return {
        "empire": _rollup_bucket(emp_hi_cnt, emp_rt_h, emp_rph, emp_raid_rph),
        "by_planet": by_planet,
        "recent_classes": recent_classes,
    }


__all__ = ["query_slot_yardstick_history_24h"]
