"""Stdlib-only ISO-UTC account end-date parsing and canonical formatting."""

from __future__ import annotations

from datetime import datetime, timezone
import re

ACCOUNT_END_DEFAULT: str = ""

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$", re.ASCII)
_ISO_DATETIME_PREFIX_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d{1,6})?(?:Z|[+-]\d{2}:?\d{2})$",
    re.ASCII,
)


def _parse_iso_end_datetime(raw: str) -> datetime:
    txt = raw.strip()
    if _DATE_ONLY_RE.match(txt):
        try:
            parsed_date = datetime.fromisoformat(txt)
        except ValueError as exc:
            raise ValueError(f"Invalid 'account_end_utc' date {raw!r}; expected ISO UTC YYYY-MM-DD.") from exc
        return datetime(parsed_date.year, parsed_date.month, parsed_date.day, 0, 0, 0, tzinfo=timezone.utc)
    if not _ISO_DATETIME_PREFIX_RE.match(txt):
        raise ValueError(
            "Config field 'account_end_utc' must be empty or ISO UTC (YYYY-MM-DD or YYYY-MM-DDTHH:MM(:SS)Z)."
        )
    iso_norm = txt
    if len(iso_norm) > 5 and iso_norm[-5] in ("+", "-") and ":" not in iso_norm[-5:]:
        iso_norm = f"{iso_norm[:-2]}:{iso_norm[-2:]}"
    try:
        dt = datetime.fromisoformat(iso_norm)
    except ValueError as exc:
        raise ValueError(f"Invalid 'account_end_utc' timestamp {raw!r}; expected ISO UTC.") from exc
    if dt.tzinfo is None:
        raise ValueError("Config field 'account_end_utc' must specify UTC ('Z' or offset).")
    return dt.astimezone(timezone.utc)


def format_canonical_utc(dt: datetime) -> str:
    """Format a UTC datetime canonically (``YYYY-MM-DDTHH:MMZ`` or ``...HH:MM:SSZ``)."""
    utc_dt = dt.astimezone(timezone.utc)
    if utc_dt.second == 0 and utc_dt.microsecond == 0:
        return utc_dt.strftime("%Y-%m-%dT%H:%MZ")
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_account_end_utc_ts(raw: object) -> float | None:
    """Parse optional ISO-UTC end date string into Unix seconds (``None`` when empty/unset)."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("Config field 'account_end_utc' must be a string (empty or ISO UTC).")
    txt = raw.strip()
    if not txt:
        return None
    return _parse_iso_end_datetime(txt).timestamp()


def normalize_account_end_utc(raw: object, *, strict: bool = False) -> str:
    """Normalize optional ``account_end_utc`` string (``''`` when empty/invalid on non-strict load)."""
    if raw is None:
        return ACCOUNT_END_DEFAULT
    if not isinstance(raw, str):
        if strict:
            raise ValueError("Config field 'account_end_utc' must be a string (empty or ISO UTC).")
        return ACCOUNT_END_DEFAULT
    txt = raw.strip()
    if not txt:
        return ACCOUNT_END_DEFAULT
    try:
        dt = _parse_iso_end_datetime(txt)
    except ValueError:
        if strict:
            raise
        return ACCOUNT_END_DEFAULT
    return format_canonical_utc(dt)


__all__ = [
    "ACCOUNT_END_DEFAULT",
    "format_canonical_utc",
    "normalize_account_end_utc",
    "parse_account_end_utc_ts",
]
