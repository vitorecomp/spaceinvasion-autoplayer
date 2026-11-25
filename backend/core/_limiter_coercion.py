"""Pure numeric clamping and coercion helpers for ``backend.session.limiter``."""

from __future__ import annotations

from collections.abc import Sequence
import math
import re

DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS: float = 45.0
PAGE_VIEW_HOUR_WINDOW_SECONDS: float = 3600.0
_HOUR_BUCKET_SECONDS: int = 60

_EMPTY_PAGEVIEW_MODAL_RE = re.compile(
    r"made\s+more\s+than\s*<span\b[^>]*\bid=[\"']?pageview-amount[\"']?[^>]*>"
    r"(?:\s|&nbsp;|&#160;|0|-)*</span>\s*page\s+views",
    re.IGNORECASE,
)


def parse_optional_float(val: object) -> float | None:
    """Parse a finite float from int/float/ASCII str/bytes, returning None on invalid input."""
    if isinstance(val, bool) or not isinstance(val, (int, float, str, bytes, bytearray)):
        return None
    if isinstance(val, (int, float)):
        parsed = float(val)
        return parsed if math.isfinite(parsed) else None
    s = (bytes(val).decode("utf-8", errors="replace") if isinstance(val, (bytes, bytearray)) else val).strip()
    if not s or not s.isascii():
        return None
    try:
        parsed = float(s)
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) else None


def safe_bounded_float(val: object, default: float, *, min_val: float = 0.05, max_val: float = 300.0) -> float:
    """Coerce `val` into a finite float bounded to `[min_val, max_val]`."""
    base = min_val if not math.isfinite(default) else max(min_val, min(max_val, float(default)))
    parsed = parse_optional_float(val)
    return base if parsed is None else max(min_val, min(max_val, parsed))


def safe_clamp_cooldown(val: object, default: float) -> float:
    """Clamp a retry-after cooldown duration to `[1.0, 3600.0]` seconds."""
    safe_def = default if (math.isfinite(default) and default > 0.0) else DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS
    return safe_bounded_float(val, safe_def, min_val=1.0, max_val=3600.0)


def safe_clamped_int(val: object, default: int, *, min_val: int, max_val: int) -> int:
    """Coerce `val` into an integer clamped to `[min_val, max_val]`."""
    safe_def = max(min_val, min(max_val, default))
    if isinstance(val, int) and not isinstance(val, bool):
        return max(min_val, min(max_val, val))
    parsed = parse_optional_float(val)
    return safe_def if parsed is None else max(min_val, min(max_val, int(parsed)))


def serialize_hour_view_buckets(
    hour_views: Sequence[tuple[float, int]],
    *,
    now_mono: float,
    now_wall: float,
) -> list[list[int]]:
    """Aggregate monotonic `(ts, count)` pairs into rolling 3600s `[epoch_sec, count]` minute buckets."""
    buckets: dict[int, int] = {}
    for ts_mono, cnt in hour_views:
        age = max(0.0, now_mono - ts_mono)
        if age >= PAGE_VIEW_HOUR_WINDOW_SECONDS or cnt <= 0:
            continue
        b_sec = int((now_wall - age) // _HOUR_BUCKET_SECONDS) * _HOUR_BUCKET_SECONDS
        if b_sec > 0:
            buckets[b_sec] = buckets.get(b_sec, 0) + cnt
    return [[b_sec, buckets[b_sec]] for b_sec in sorted(buckets)]


def decode_seeded_hour_buckets(
    buckets: Sequence[Sequence[int]],
    *,
    now_mono: float,
    now_wall: float,
) -> list[tuple[float, int]]:
    """Convert persisted `[epoch_sec, count]` minute buckets into fresh monotonic `(ts, count)` entries."""
    seeded: list[tuple[float, int]] = []
    for pair in buckets:
        if len(pair) != 2:
            continue
        b_sec = safe_clamped_int(pair[0], 0, min_val=0, max_val=10**12)
        cnt = safe_clamped_int(pair[1], 0, min_val=0, max_val=100_000)
        if b_sec <= 0 or cnt <= 0:
            continue
        age = now_wall - float(b_sec)
        if 0.0 <= age < PAGE_VIEW_HOUR_WINDOW_SECONDS:
            seeded.append((now_mono - age, cnt))
    return seeded


class RateLimitError(RuntimeError):
    """Raised when SpaceInvasion's per-minute page-view throttle or local budget triggers."""

    def __init__(
        self,
        message: str = "SpaceInvasion per-minute page-view throttle hit; waiting before next read.",
        *,
        retry_after: float = DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS,
        server_throttle: bool = True,
    ) -> None:
        super().__init__(message)
        self.retry_after = safe_clamp_cooldown(retry_after, DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS)
        self.server_throttle = bool(server_throttle)
        self.recorded_limiter_id: int | None = None

    @property
    def _recorded_limiter_id(self) -> int | None:
        return self.recorded_limiter_id

    @_recorded_limiter_id.setter
    def _recorded_limiter_id(self, value: int | None) -> None:
        self.recorded_limiter_id = value


def is_server_rate_limit_html(html: str) -> bool:
    """Return `True` only on active server page-view throttle HTML, ignoring empty AJAX modal templates."""
    if not isinstance(html, str) or not html:
        return False
    low = html.lower()
    if "made more than" not in low or "page views" not in low:
        return False
    cleaned = _EMPTY_PAGEVIEW_MODAL_RE.sub("", html).lower()
    return "made more than" in cleaned and "page views" in cleaned


_parse_optional_float = parse_optional_float
_safe_bounded_float = safe_bounded_float
_safe_clamp_cooldown = safe_clamp_cooldown
_safe_clamped_int = safe_clamped_int

__all__ = [
    "DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS",
    "PAGE_VIEW_HOUR_WINDOW_SECONDS",
    "RateLimitError",
    "_parse_optional_float",
    "_safe_bounded_float",
    "_safe_clamp_cooldown",
    "_safe_clamped_int",
    "decode_seeded_hour_buckets",
    "is_server_rate_limit_html",
    "parse_optional_float",
    "safe_bounded_float",
    "safe_clamp_cooldown",
    "safe_clamped_int",
    "serialize_hour_view_buckets",
]
