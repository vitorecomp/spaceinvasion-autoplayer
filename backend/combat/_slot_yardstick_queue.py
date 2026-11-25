"""Queue-job slot classification and reason duration/throughput parsers for `slot_yardstick`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re

from backend.core.catalog import safe_int
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.model import GameState, classify_queue_mission, is_in_flight_fleet_job

_REASON_RPH_RE = re.compile(r"(\d[\d,]*)\s*res/h", re.IGNORECASE | re.ASCII)
_REASON_RT_RE = re.compile(
    r"(?:(\d+)d\s*)?(?:(\d+)h\s*)?(?:(\d+)m\s*)?(?:(\d+)s\s*)?RT\b",
    re.IGNORECASE | re.ASCII,
)
_classify_queue_mission = classify_queue_mission


def parse_reason_rph(reason: object) -> float | None:
    """Extract `res/h` from a planner reason string, or `None` if absent."""
    match = _REASON_RPH_RE.search(str(reason or ""))
    if not match:
        return None
    val = safe_int(match.group(1).replace(",", ""), -1)
    return float(val) if val >= 0 else None


def parse_reason_rt_seconds(reason: object) -> float | None:
    """Extract round-trip duration in seconds from `(... RT ...)` in `reason`, or `None`."""
    match = _REASON_RT_RE.search(str(reason or ""))
    if not match or not any(match.group(i) for i in (1, 2, 3, 4)):
        return None
    total = (
        safe_int(match.group(1) or 0, 0) * 86400
        + safe_int(match.group(2) or 0, 0) * 3600
        + safe_int(match.group(3) or 0, 0) * 60
        + safe_int(match.group(4) or 0, 0)
    )
    return float(total) if total > 0 else None


def match_in_flight_classes(
    state: GameState, recent_classes: object
) -> tuple[dict[int, int], dict[int, int], dict[int, int]]:
    """Return `(in_flight_high_by_pid, in_flight_low_by_pid, in_flight_event_by_pid)` across `state.planets`."""
    pid_by_coords: dict[str, int] = {}
    high_by_pid: dict[int, int] = {}
    low_by_pid: dict[int, int] = {}
    event_by_pid: dict[int, int] = {}
    for p in state.planets or ():
        pid = int(p.planet_id)
        high_by_pid[pid] = 0
        low_by_pid[pid] = 0
        event_by_pid[pid] = 0
        norm_c = normalize_coords(str(p.coords or ""))
        if norm_c:
            pid_by_coords[norm_c] = pid
    recent_list = [r for r in recent_classes if isinstance(r, Mapping)] if isinstance(recent_classes, Sequence) else []
    used_recent: set[int] = set()
    default_pid = int(state.active_planet_id or (state.planets[0].planet_id if state.planets else 0))
    for job in state.active_queues or ():
        if not is_in_flight_fleet_job(job):
            continue
        pid = pid_by_coords.get(extract_coords_from_text(str(job.origin_coords or "")), default_pid)
        if pid not in high_by_pid:
            continue
        mission = classify_queue_mission(job)
        dest_c = extract_coords_from_text(str(job.name or ""))
        matched_class: str | None = None
        if mission in ("ATTACK", "TRANSPORT"):
            matched_class = "high"
        if matched_class is None:
            for idx, rec in enumerate(recent_list):
                if idx in used_recent or safe_int(rec.get("pid", 0), 0) != pid:
                    continue
                if str(rec.get("kind") or "").upper() != mission:
                    continue
                rec_target = normalize_coords(str(rec.get("target_coords") or ""))
                if dest_c and rec_target and rec_target != dest_c:
                    continue
                cls_s = str(rec.get("slot_class") or "").lower()
                if cls_s in ("high", "low", "event"):
                    used_recent.add(idx)
                    matched_class = cls_s
                    break
        if matched_class is None:
            matched_class = "low" if mission == "RECYCLE" else "high"
        if matched_class == "low":
            low_by_pid[pid] += 1
        elif matched_class == "event":
            event_by_pid[pid] += 1
        else:
            high_by_pid[pid] += 1
    return high_by_pid, low_by_pid, event_by_pid


__all__ = ["classify_queue_mission", "match_in_flight_classes", "parse_reason_rph", "parse_reason_rt_seconds"]
