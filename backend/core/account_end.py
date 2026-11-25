"""Optional ISO-UTC account end-date parsing, normalization, and horizon helpers."""

from __future__ import annotations

from collections.abc import Mapping
import math
import time

from backend.core.coercion import coerce_optional_finite_float
from backend.core.settings.end_date import (
    ACCOUNT_END_DEFAULT,
    format_canonical_utc,
    normalize_account_end_utc,
    parse_account_end_utc_ts,
)


def extract_account_end_utc(source: object | None) -> str:
    """Extract normalized ``account_end_utc`` from a string, Mapping, or StrategyConfig object."""
    if source is None:
        return ACCOUNT_END_DEFAULT
    if isinstance(source, str):
        return normalize_account_end_utc(source, strict=False)
    if isinstance(source, Mapping):
        return normalize_account_end_utc(source.get("account_end_utc", ACCOUNT_END_DEFAULT), strict=False)
    raw = getattr(source, "account_end_utc", ACCOUNT_END_DEFAULT)
    return normalize_account_end_utc(raw, strict=False)


def has_account_end_date(source: object | None) -> bool:
    """Return True when ``source`` configures a valid non-empty ``account_end_utc``."""
    return bool(extract_account_end_utc(source))


def resolve_ref_now_ts(state: object | None, now_ts: float | None = None) -> float:
    """Resolve reference Unix timestamp (`now_ts`, else valid `state.timestamp`, else wall clock)."""
    explicit = coerce_optional_finite_float(now_ts)
    if explicit is not None and explicit > 0.0:
        return explicit
    st_ts = coerce_optional_finite_float(getattr(state, "timestamp", None)) if state is not None else None
    if st_ts is not None and st_ts > 0.0:
        return st_ts
    return time.time()


def resolve_remaining_end_hours(
    state: object | None,
    config: object | None,
    *,
    now_ts: float | None = None,
) -> float | None:
    """Return non-negative hours until configured end date (`None` if unset; `0.0` if past)."""
    raw_utc = extract_account_end_utc(config)
    if not raw_utc:
        return None
    end_ts = parse_account_end_utc_ts(raw_utc)
    if end_ts is None or not math.isfinite(end_ts):
        return None
    ref_now = resolve_ref_now_ts(state, now_ts)
    return max(0.0, (end_ts - ref_now) / 3600.0)


def effective_horizon_hours(
    base_horizon_hours: float,
    state: object | None,
    config: object | None,
    *,
    now_ts: float | None = None,
) -> float:
    """Cap ``base_horizon_hours`` by remaining time before ``account_end_utc`` when configured."""
    base = max(0.0, float(base_horizon_hours))
    rem_h = resolve_remaining_end_hours(state, config, now_ts=now_ts)
    if rem_h is None:
        return base
    return max(0.0, min(base, rem_h))


__all__ = [
    "ACCOUNT_END_DEFAULT",
    "effective_horizon_hours",
    "extract_account_end_utc",
    "format_canonical_utc",
    "has_account_end_date",
    "normalize_account_end_utc",
    "parse_account_end_utc_ts",
    "resolve_ref_now_ts",
    "resolve_remaining_end_hours",
]
