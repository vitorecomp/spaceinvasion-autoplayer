"""Pure Merchant Assistant source duration constants, duration parser, and over-cap probe helpers."""

from __future__ import annotations

import math
import re

MERCHANT_SHORTEST_UNKNOWN_DURATION_SECONDS: float = 24.0 * 3600.0
MERCHANT_OVER_CAP_PROBE_TAG: str = "(over-cap probe)"
MERCHANT_SOURCE_SHORTEST_DURATIONS: dict[str, float] = {
    "space_pass": 24.0 * 3600.0,
    "advent": 24.0 * 3600.0,
    "event_shop": 24.0 * 3600.0,
    "transmitter": 24.0 * 3600.0,
    "vip": 7.0 * 24.0 * 3600.0,
    "shop": 30.0 * 24.0 * 3600.0,
    "menu": 24.0 * 3600.0,
}

_ASSISTANT_KW_RE = re.compile(
    r"\b(?:assistant\s+pack|assistent(?:en)?[-\s]*paket|merchant(?:\s+(?:assistant|pack))?|handels?\s*assistent(?:en)?|händler|haendler)\b",
    re.IGNORECASE,
)
_DURATION_DAYS_RE = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(?:days?|d|tage?)\b", re.IGNORECASE)
_DURATION_HOURS_RE = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(?:hours?|hrs?|h|stunden?)\b", re.IGNORECASE)


def parse_assistant_duration_seconds(text: object, *, require_keyword: bool = False) -> float | None:
    """Parse assistant duration (`24 hours`, `3 days`, `7d`, `30 days`) into seconds, or `None`."""
    if not isinstance(text, str) or not text.strip():
        return None
    if require_keyword and not _ASSISTANT_KW_RE.search(text):
        return None
    if m_d := _DURATION_DAYS_RE.search(text):
        days = float(m_d.group(1).replace(",", "."))
        if math.isfinite(days) and days > 0.0:
            return round(days * 86400.0, 3)
    if m_h := _DURATION_HOURS_RE.search(text):
        hours = float(m_h.group(1).replace(",", "."))
        if math.isfinite(hours) and hours > 0.0:
            return round(hours * 3600.0, 3)
    return None


def shortest_duration_for_source(source: object) -> float:
    """Return conservative shortest duration in seconds for `source` when exact length is unknown."""
    key = str(source or "").strip().lower()
    return MERCHANT_SOURCE_SHORTEST_DURATIONS.get(key, MERCHANT_SHORTEST_UNKNOWN_DURATION_SECONDS)


def is_merchant_over_cap_probe(action_or_text: object) -> bool:
    """Return True when `action_or_text` represents a one-time over-cap `MERCHANT_TRADE` probe."""
    if isinstance(action_or_text, str):
        return MERCHANT_OVER_CAP_PROBE_TAG in action_or_text
    target_name = getattr(action_or_text, "target_name", "")
    reason = getattr(action_or_text, "reason", "")
    return MERCHANT_OVER_CAP_PROBE_TAG in f"{target_name} {reason}"


__all__ = [
    "MERCHANT_OVER_CAP_PROBE_TAG",
    "MERCHANT_SHORTEST_UNKNOWN_DURATION_SECONDS",
    "MERCHANT_SOURCE_SHORTEST_DURATIONS",
    "is_merchant_over_cap_probe",
    "parse_assistant_duration_seconds",
    "shortest_duration_for_source",
]
