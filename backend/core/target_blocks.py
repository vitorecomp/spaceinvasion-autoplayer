"""Canonical target protection blocks (`can't be attacked`), scan freshness, and discovery refusal breaker."""

from __future__ import annotations

from collections.abc import Sequence
import math

DEFAULT_PROTECTION_BLOCK_SECONDS: float = 21_600.0
CANT_BE_ATTACKED_BLOCK_SECONDS: float = 3650.0 * 86_400.0
YELLOW_AZ_BLOCK_SECONDS: float = 72.0 * 3600.0
DEFAULT_DISCOVERY_MAX_SCAN_AGE_HOURS: int = 24
DISCOVERY_CONSECUTIVE_REFUSAL_LIMIT: int = 3
DISCOVERY_PAUSED_REFUSALS_EVENT: str = "discovery_paused_refusals"

ATTACK_ZONE_SUBSTRINGS: tuple[str, ...] = (
    "outside your attack zone",
    "attackzone",
    "attack zone",
    "angriffszone",
)

CANT_BE_ATTACKED_SUBSTRINGS: tuple[str, ...] = (
    "can't be attacked",
    "cannot be attacked",
    "can not be attacked",
    "dieser spieler kann nicht angegriffen werden",
    "kann nicht angegriffen werden",
)

NON_ATTACKABLE_SLOT_COLORS: frozenset[str] = frozenset({"free", "blue", "green", "white", "purple", "dark_red"})


def _safe_float(val: object, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, (int, float)):
        out = float(val)
        return out if math.isfinite(out) else default
    if isinstance(val, str):
        try:
            out = float(val.strip())
        except ValueError:
            return default
        return out if math.isfinite(out) else default
    return default


def is_attack_zone_reason(reason: object) -> bool:
    """Return True when ``reason`` indicates a target is outside the attacker's Attack Zone."""
    low = str(reason or "").strip().lower()
    return any(tok in low for tok in ATTACK_ZONE_SUBSTRINGS)


def is_cant_be_attacked_reason(reason: object) -> bool:
    """Return True when `reason` is a server `"can't be attacked"` protection refusal."""
    low = str(reason or "").strip().lower()
    if not low or ("mission unavailable" in low and "can't be attacked" not in low):
        return False
    return any(tok in low for tok in CANT_BE_ATTACKED_SUBSTRINGS)


def cant_be_attacked_block_seconds(
    reason: object,
    *,
    default_seconds: float = DEFAULT_PROTECTION_BLOCK_SECONDS,
    is_yellow: bool = False,
) -> float:
    """Return block TTL seconds: 72h for yellow AZ rejections, ~10y for `can't be attacked`, else `default_seconds`."""
    if is_yellow and is_attack_zone_reason(reason):
        return YELLOW_AZ_BLOCK_SECONDS
    return CANT_BE_ATTACKED_BLOCK_SECONDS if is_cant_be_attacked_reason(reason) else float(default_seconds)


def did_slot_change_on_scan(
    *,
    prev_owner: object = "",
    prev_planet_name: object = "",
    prev_status_color: object = "",
    prev_is_inactive: object = False,
    prev_is_spacia: object = False,
    prev_points: object = None,
    owner: object = "",
    planet_name: object = "",
    status_color: object = "",
    is_inactive: object = False,
    is_spacia: object = False,
    points: object = None,
) -> bool:
    """Return True when a galaxy scan observed any identity/status/points change on a slot."""
    p_own = str(prev_owner or "").strip().lower()
    n_own = str(owner or "").strip().lower()
    p_name = str(prev_planet_name or "").strip().lower()
    n_name = str(planet_name or "").strip().lower()
    p_col = str(prev_status_color or "").strip().lower()
    n_col = str(status_color or "").strip().lower()
    if (
        p_own != n_own
        or p_name != n_name
        or p_col != n_col
        or bool(prev_is_inactive) != bool(is_inactive)
        or bool(prev_is_spacia) != bool(is_spacia)
    ):
        return True
    if prev_points is not None and points is not None:
        return int(_safe_float(prev_points, 0.0)) != int(_safe_float(points, 0.0))
    return False


def is_attackable_slot_status(
    *,
    status_color: object,
    owner: object = "",
    is_spacia: object = False,
) -> bool:
    """Return True when a scanned galaxy slot is occupied by an attackable owner/Spacia."""
    col = str(status_color or "").strip().lower()
    if col in NON_ATTACKABLE_SLOT_COLORS:
        return False
    own = str(owner or "").strip()
    return bool(bool(is_spacia) or own or bool(col))


def is_target_cant_attack_blocked(
    *,
    blocked_until_ts: float,
    block_reason: object,
    last_blocked_ts: float = 0.0,
    last_scanned_ts: float = 0.0,
    status_color: object = "",
    owner: object = "",
    is_spacia: object = False,
    now_ts: float,
) -> bool:
    """Return True when target is currently blocked (honoring scan-gated `"can't be attacked"` rules)."""
    b_until = _safe_float(blocked_until_ts, 0.0)
    now_f = _safe_float(now_ts, 0.0)
    if is_cant_be_attacked_reason(block_reason):
        b_ts = _safe_float(last_blocked_ts, 0.0)
        s_ts = _safe_float(last_scanned_ts, 0.0)
        if b_ts > 0.0:
            if s_ts > b_ts and is_attackable_slot_status(
                status_color=status_color,
                owner=owner,
                is_spacia=is_spacia,
            ):
                return False
            return True
        return b_until > now_f
    return b_until > now_f


def is_discovery_scan_fresh(
    last_scanned_ts: object,
    *,
    max_age_hours: int | float,
    now_ts: float,
) -> bool:
    """Return True when slot scan age is within `max_age_hours` (or `<= 0` disables cutoff)."""
    max_h = _safe_float(max_age_hours, float(DEFAULT_DISCOVERY_MAX_SCAN_AGE_HOURS))
    if max_h <= 0.0:
        return True
    scan_ts = _safe_float(last_scanned_ts, 0.0)
    if scan_ts <= 0.0:
        return False
    now_f = _safe_float(now_ts, 0.0)
    return (now_f - scan_ts) <= (max_h * 3600.0)


def is_discovery_spy_attempt(
    *,
    kind: object,
    dry_run: object,
    reason: object = "",
    plan_reason: object = "",
) -> bool:
    """Return True when an action ledger row represents a non-dry discovery raid `SPY` attempt."""
    if str(kind or "").strip().upper() != "SPY" or bool(dry_run):
        return False
    comb = f"{plan_reason or ''} {reason or ''}".lower()
    if "free slot" in comb or "colony" in comb or "stale" in comb:
        return False
    return "before raiding" in comb or "tutorial spy" in comb


def utc_hour_bounds(now_ts: float) -> tuple[float, float]:
    """Return `(hour_start_ts, next_hour_ts)` for the UTC hour containing `now_ts`."""
    ref = max(0.0, _safe_float(now_ts, 0.0))
    hour_start = float(math.floor(ref / 3600.0) * 3600.0)
    return (hour_start, hour_start + 3600.0)


def evaluate_discovery_refusal_breaker(
    attempts: Sequence[tuple[float, bool, str]],
    paused_event_ts: Sequence[float] = (),
    *,
    now_ts: float,
    limit: int = DISCOVERY_CONSECUTIVE_REFUSAL_LIMIT,
) -> tuple[bool, float, int]:
    """Evaluate current-UTC-hour consecutive `"can't be attacked"` discovery refusal breaker.

    Returns `(paused, paused_until_ts, consecutive_refusals)`.
    """
    hour_start, hour_end = utc_hour_bounds(now_ts)
    now_f = max(0.0, _safe_float(now_ts, 0.0))
    ev_in_hour = any(hour_start <= _safe_float(ev_ts, -1.0) < hour_end for ev_ts in paused_event_ts)
    streak = 0
    for ts_val, executed, reason_txt in sorted(attempts, key=lambda item: _safe_float(item[0], 0.0)):
        t = _safe_float(ts_val, -1.0)
        if not (hour_start <= t <= now_f and t < hour_end):
            continue
        if executed:
            streak = 0
        elif is_cant_be_attacked_reason(reason_txt):
            streak += 1
    eff_limit = max(1, int(limit))
    paused = bool(ev_in_hour or streak >= eff_limit)
    return (paused, hour_end if paused else 0.0, streak)


__all__ = [
    "ATTACK_ZONE_SUBSTRINGS",
    "CANT_BE_ATTACKED_BLOCK_SECONDS",
    "CANT_BE_ATTACKED_SUBSTRINGS",
    "DEFAULT_DISCOVERY_MAX_SCAN_AGE_HOURS",
    "DEFAULT_PROTECTION_BLOCK_SECONDS",
    "DISCOVERY_CONSECUTIVE_REFUSAL_LIMIT",
    "DISCOVERY_PAUSED_REFUSALS_EVENT",
    "NON_ATTACKABLE_SLOT_COLORS",
    "YELLOW_AZ_BLOCK_SECONDS",
    "cant_be_attacked_block_seconds",
    "did_slot_change_on_scan",
    "evaluate_discovery_refusal_breaker",
    "is_attack_zone_reason",
    "is_attackable_slot_status",
    "is_cant_be_attacked_reason",
    "is_discovery_scan_fresh",
    "is_discovery_spy_attempt",
    "is_target_cant_attack_blocked",
    "utc_hour_bounds",
]
