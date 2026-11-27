"""Pure Space Pass Rubblefields pace guard and eligibility constants (stdlib + core only)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timezone
import re
from zoneinfo import ZoneInfo

from backend.core.coercion import coerce_finite_float, coerce_int

RUBBLE_EVENT_HIGH_VALUE_MIN: int = 100_000
RUBBLE_EVENT_BIG_FIELD_MIN: int = 250_000
RUBBLE_EVENT_SHORT_RT_MAX_SECONDS: float = 6.0 * 3600.0
SPACE_PASS_PACE_BUFFER_SECONDS: float = 36.0 * 3600.0
RUBBLE_PACE_WARMUP_HOURS: float = 6.0

_BERLIN_TZ = ZoneInfo("Europe/Berlin")
_MONTH_MAP: dict[str, int] = {
    "january": 1,
    "januar": 1,
    "february": 2,
    "februar": 2,
    "march": 3,
    "marz": 3,
    "april": 4,
    "may": 5,
    "mai": 5,
    "june": 6,
    "juni": 6,
    "july": 7,
    "juli": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "oktober": 10,
    "november": 11,
    "december": 12,
    "dezember": 12,
}
_PERIOD_NAMED_END_RE = re.compile(r"->\s*(\d{1,2})\.\s*([A-Za-z]+)", re.ASCII)
_PERIOD_NUM_END_RE = re.compile(r"-\s*(\d{1,2})\.(\d{1,2})\.", re.ASCII)


def _berlin_day_end_epoch(day_obj: date) -> float:
    return datetime(day_obj.year, day_obj.month, day_obj.day, 23, 59, 59, tzinfo=_BERLIN_TZ).timestamp()


def _berlin_day_start_epoch(day_obj: date) -> float:
    return datetime(day_obj.year, day_obj.month, day_obj.day, 0, 0, 0, tzinfo=_BERLIN_TZ).timestamp()


def _parse_iso_date(raw: object) -> date | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _parse_task_period_end_epoch(period_text: object, *, eff_now: float) -> float | None:
    txt = " ".join(str(period_text or "").strip().split())
    if not txt:
        return None
    now_berlin = datetime.fromtimestamp(eff_now, tz=timezone.utc).astimezone(_BERLIN_TZ).date()
    m_named = _PERIOD_NAMED_END_RE.search(txt)
    if m_named:
        day_n = int(m_named.group(1))
        month_n = _MONTH_MAP.get(m_named.group(2).lower())
        if month_n is None:
            return None
    else:
        m_num = _PERIOD_NUM_END_RE.search(txt)
        if not m_num:
            return None
        day_n = int(m_num.group(1))
        month_n = int(m_num.group(2))
    for year in (now_berlin.year, now_berlin.year + 1):
        try:
            cand = date(year, month_n, day_n)
        except ValueError:
            continue
        if (cand - now_berlin).days >= -14:
            return _berlin_day_end_epoch(cand)
    return None


def resolve_rubble_period_end_epoch(
    ev: Mapping[str, object],
    sp_status: object,
    sp_task: Mapping[str, object] | None,
    *,
    now_ts: float,
) -> float | None:
    """Return earliest known Space Pass / event period end timestamp in epoch seconds."""
    cands: list[float] = []
    ev_end_d = _parse_iso_date(ev.get("event_end"))
    if ev_end_d is not None:
        cands.append(_berlin_day_end_epoch(ev_end_d))
    if isinstance(sp_status, Mapping):
        read_ts = coerce_finite_float(sp_status.get("read_ts"), 0.0)
        runtime = sp_status.get("runtime")
        rem_s = coerce_finite_float(runtime.get("seconds"), 0.0) if isinstance(runtime, Mapping) else 0.0
        if read_ts > 0.0 and rem_s > 0.0:
            cands.append(read_ts + rem_s)
    if not cands and sp_task is not None:
        parsed_end = _parse_task_period_end_epoch(sp_task.get("period"), eff_now=now_ts)
        if parsed_end is not None:
            cands.append(parsed_end)
    return min(cands) if cands else None


def resolve_rubble_pace_state(
    ev: Mapping[str, object],
    sp_status: object,
    sp_task: Mapping[str, object] | None,
    *,
    in_flight_rec: int = 0,
    now_ts: float,
) -> dict[str, object]:
    """Compute required clears/h until 36h before period end and whether current pace is behind."""
    remaining = max(0, coerce_int(ev.get("remaining"), 0))
    effective_done = max(0, coerce_int(ev.get("effective_done"), 0))
    if not bool(ev.get("active")) or remaining <= 0:
        return {
            "pace_behind": False,
            "required_clears_per_h": 0.0,
            "realized_clears_per_h": None,
            "hours_left_to_safe": None,
        }

    period_end_ts = resolve_rubble_period_end_epoch(ev, sp_status, sp_task, now_ts=now_ts)
    if period_end_ts is None:
        return {
            "pace_behind": False,
            "required_clears_per_h": None,
            "realized_clears_per_h": None,
            "hours_left_to_safe": None,
        }

    safe_deadline_ts = period_end_ts - SPACE_PASS_PACE_BUFFER_SECONDS
    hours_left_to_safe = (safe_deadline_ts - now_ts) / 3600.0
    if hours_left_to_safe <= 0.0:
        return {
            "pace_behind": True,
            "required_clears_per_h": None,
            "realized_clears_per_h": None,
            "hours_left_to_safe": 0.0,
        }

    required_rate = float(remaining) / hours_left_to_safe
    start_d = _parse_iso_date(ev.get("event_start"))
    realized_rate: float | None = None
    pace_behind = False
    if start_d is not None:
        start_ts = _berlin_day_start_epoch(start_d)
        elapsed_h = max(0.0, (now_ts - start_ts) / 3600.0)
        if elapsed_h >= RUBBLE_PACE_WARMUP_HOURS:
            realized_rate = float(effective_done) / elapsed_h
            pace_behind = realized_rate < required_rate
        else:
            warmup_rate = float(effective_done + max(0, int(in_flight_rec))) / RUBBLE_PACE_WARMUP_HOURS
            realized_rate = float(effective_done) / max(1e-6, elapsed_h) if elapsed_h > 0.0 else 0.0
            pace_behind = warmup_rate < required_rate
    return {
        "pace_behind": pace_behind,
        "required_clears_per_h": round(required_rate, 4),
        "realized_clears_per_h": round(realized_rate, 4) if realized_rate is not None else None,
        "hours_left_to_safe": round(hours_left_to_safe, 2),
    }


__all__ = [
    "RUBBLE_EVENT_BIG_FIELD_MIN",
    "RUBBLE_EVENT_HIGH_VALUE_MIN",
    "RUBBLE_EVENT_SHORT_RT_MAX_SECONDS",
    "RUBBLE_PACE_WARMUP_HOURS",
    "SPACE_PASS_PACE_BUFFER_SECONDS",
    "resolve_rubble_pace_state",
    "resolve_rubble_period_end_epoch",
]
