"""UTC quiet-hours window validation and pure clock evaluation (stdlib only)."""

from __future__ import annotations

import datetime as dt
import re
import time

_QUIET_WINDOW_RE = re.compile(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$", re.ASCII)


def parse_quiet_window_minutes(raw: object) -> tuple[int, int] | None:
    """Parse `'HH:MM-HH:MM'` UTC window into `(start_minute, end_minute)` or None when empty."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("operator_quiet_hours_utc must be a string in 'HH:MM-HH:MM' format (or empty).")
    txt = raw.strip()
    if not txt:
        return None
    match = _QUIET_WINDOW_RE.fullmatch(txt)
    if match is None:
        raise ValueError(
            f"Invalid operator_quiet_hours_utc {raw!r}; expected 'HH:MM-HH:MM' UTC (e.g. '01:00-07:00') or empty."
        )
    h1, m1, h2, m2 = (int(match.group(i)) for i in (1, 2, 3, 4))
    if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= h2 <= 23 and 0 <= m2 <= 59):
        raise ValueError(f"Invalid operator_quiet_hours_utc {raw!r}; hours must be 00..23 and minutes 00..59.")
    start_m = h1 * 60 + m1
    end_m = h2 * 60 + m2
    if start_m == end_m:
        raise ValueError(f"Invalid operator_quiet_hours_utc {raw!r}; start and end times must differ.")
    return start_m, end_m


_parse_quiet_window_minutes = parse_quiet_window_minutes


def normalize_quiet_hours_utc(raw: object) -> str:
    """Validate and canonicalize an `'HH:MM-HH:MM'` UTC quiet-hours window (or `''` for off)."""
    parsed = parse_quiet_window_minutes(raw)
    if parsed is None:
        return ""
    start_m, end_m = parsed
    return f"{start_m // 60:02d}:{start_m % 60:02d}-{end_m // 60:02d}:{end_m % 60:02d}"


def minute_in_quiet_window(minute_utc: int, window: object) -> bool:
    """Return True iff minute-of-day (`0..1439` UTC) falls inside `[start, end)` of `window`."""
    try:
        parsed = parse_quiet_window_minutes(window)
    except ValueError:
        return False
    if parsed is None:
        return False
    start_m, end_m = parsed
    cur_m = int(minute_utc) % 1440
    if start_m < end_m:
        return start_m <= cur_m < end_m
    return cur_m >= start_m or cur_m < end_m


def is_quiet_hours_utc(window: object, *, now_ts: float | None = None) -> bool:
    """Return True iff UTC wall clock `now_ts` falls inside `[start, end)` of `window`."""
    eff_ts = float(now_ts) if now_ts is not None else time.time()
    utc_dt = dt.datetime.fromtimestamp(eff_ts, tz=dt.timezone.utc)
    return minute_in_quiet_window(utc_dt.hour * 60 + utc_dt.minute, window)


def seconds_until_quiet_window_ends(window: object, *, now_ts: float | None = None) -> float | None:
    """Return positive seconds until `window` ends when `now_ts` is inside quiet hours, else `None`."""
    try:
        parsed = parse_quiet_window_minutes(window)
    except ValueError:
        return None
    if parsed is None:
        return None
    eff_ts = float(now_ts) if now_ts is not None else time.time()
    utc_dt = dt.datetime.fromtimestamp(eff_ts, tz=dt.timezone.utc)
    cur_m = utc_dt.hour * 60 + utc_dt.minute
    if not minute_in_quiet_window(cur_m, window):
        return None
    _start_m, end_m = parsed
    cur_s = (utc_dt.hour * 3600.0) + (utc_dt.minute * 60.0) + float(utc_dt.second) + (utc_dt.microsecond / 1_000_000.0)
    end_s = float(end_m) * 60.0
    rem_s = end_s - cur_s
    if rem_s <= 0.0:
        rem_s += 86_400.0
    return round(rem_s, 3)


__all__ = [
    "is_quiet_hours_utc",
    "minute_in_quiet_window",
    "normalize_quiet_hours_utc",
    "parse_quiet_window_minutes",
    "seconds_until_quiet_window_ends",
]
