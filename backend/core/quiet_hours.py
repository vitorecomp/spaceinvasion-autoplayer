"""UTC quiet-hours window validation and pure clock evaluation (stdlib only)."""

from __future__ import annotations

from collections.abc import Sequence
import datetime as dt
import re
import time

_QUIET_WINDOW_RE = re.compile(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$", re.ASCII)
NIGHT_CHECK_LULL_WINDOW_UTC: str = "23:00-06:00"
NIGHT_SAVE_LEAD_SECONDS: float = 2.0 * 3600.0
_DAY_MINUTES: int = 1440
_DAY_SECONDS: float = 86_400.0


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


def _utc_second_of_day(ts: float | None) -> float:
    eff_ts = float(ts) if ts is not None else time.time()
    utc_dt = dt.datetime.fromtimestamp(eff_ts, tz=dt.timezone.utc)
    return (utc_dt.hour * 3600.0) + (utc_dt.minute * 60.0) + float(utc_dt.second) + (utc_dt.microsecond / 1_000_000.0)


def merged_utc_minute_intervals(windows: Sequence[object] | object) -> tuple[tuple[int, int], ...]:
    """Merge valid `'HH:MM-HH:MM'` UTC windows into circular `[start_min, end_min)` intervals."""
    raw_list = [windows] if isinstance(windows, (str, bytes)) or not isinstance(windows, Sequence) else list(windows)
    pieces: list[tuple[int, int]] = []
    for item in raw_list:
        try:
            parsed = parse_quiet_window_minutes(item)
        except ValueError:
            continue
        if parsed is None:
            continue
        s, e = parsed
        if s < e:
            pieces.append((s, e))
        else:
            pieces.append((s, _DAY_MINUTES))
            if e > 0:
                pieces.append((0, e))
    if not pieces:
        return ()
    pieces.sort()
    merged: list[tuple[int, int]] = [pieces[0]]
    for s, e in pieces[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    if len(merged) >= 2 and merged[0][0] == 0 and merged[-1][1] == _DAY_MINUTES:
        tail_s, _ = merged.pop()
        merged[0] = (tail_s, _DAY_MINUTES + merged[0][1])
    elif len(merged) == 1 and merged[0] == (0, _DAY_MINUTES):
        return ((0, _DAY_MINUTES),)
    return tuple(sorted(merged))


def is_timestamp_in_utc_windows(windows: Sequence[object] | object, *, ts: float) -> bool:
    """Return True iff UTC clock time `ts` falls inside any merged interval of `windows`."""
    intervals = merged_utc_minute_intervals(windows)
    if not intervals:
        return False
    cur_s = _utc_second_of_day(ts)
    for a_m, b_m in intervals:
        a_s, b_s = float(a_m) * 60.0, float(b_m) * 60.0
        if a_s <= cur_s < b_s or a_s <= (cur_s + _DAY_SECONDS) < b_s:
            return True
    return False


def is_in_night_save_window(
    windows: Sequence[object] | object,
    *,
    now_ts: float | None = None,
    lead_seconds: float = NIGHT_SAVE_LEAD_SECONDS,
) -> bool:
    """Return True iff `now_ts` falls in `windows` or within `lead_seconds` before any interval start."""
    intervals = merged_utc_minute_intervals(windows)
    if not intervals:
        return False
    lead = max(0.0, float(lead_seconds))
    cur_s = _utc_second_of_day(now_ts)
    for a_m, b_m in intervals:
        if b_m - a_m >= _DAY_MINUTES:
            return True
        a_s, b_s = float(a_m) * 60.0 - lead, float(b_m) * 60.0
        for probe in (cur_s, cur_s + _DAY_SECONDS, cur_s - _DAY_SECONDS):
            if a_s <= probe < b_s:
                return True
    return False


__all__ = [
    "NIGHT_CHECK_LULL_WINDOW_UTC",
    "NIGHT_SAVE_LEAD_SECONDS",
    "is_in_night_save_window",
    "is_quiet_hours_utc",
    "is_timestamp_in_utc_windows",
    "merged_utc_minute_intervals",
    "minute_in_quiet_window",
    "normalize_quiet_hours_utc",
    "parse_quiet_window_minutes",
    "seconds_until_quiet_window_ends",
]
