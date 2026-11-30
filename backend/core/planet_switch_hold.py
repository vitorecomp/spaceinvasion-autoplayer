"""Shared domain constants, P0 exemptions, and status formatters for planet-switch holds."""

from __future__ import annotations

from collections.abc import Mapping
import datetime as dt
import time

from backend.core.coercion import coerce_finite_float

PLANET_SWITCH_BLOCKED_HOLD_KIND: str = "planet_switch_blocked"
PLANET_SWITCH_HOLD_SECONDS: float = 300.0

MISMATCH_CASE_SWITCH_FAILED: str = "switch_failed"


def is_p0_escape_action(action: object) -> bool:
    """Return True when ``action`` is a P0 emergency escape flight (never held by switch holds)."""
    if action is None:
        return False
    if isinstance(action, Mapping):
        prio = str(action.get("priority") or "").strip().upper()
        kind = str(action.get("kind") or "").strip().upper()
    else:
        prio = str(getattr(action, "priority", "") or "").strip().upper()
        kind = str(getattr(action, "kind", "") or "").strip().upper()
    return prio == "P0" and kind == "ESCAPE_FLIGHT"


def format_hold_hh_mm(until_ts: float) -> str:
    """Format UTC expiry timestamp as ``HH:MM``."""
    return dt.datetime.fromtimestamp(float(until_ts), tz=dt.timezone.utc).strftime("%H:%M")


def format_planet_switch_blocked_message(coords: str, until_ts: float) -> str:
    """Format the single bell/status message for persistent Case (b) switch-failure hold."""
    clean_coords = str(coords or "").strip() or "?"
    return f"planet switch failed twice on [{clean_coords}]: holding until {format_hold_hh_mm(until_ts)}"


def build_planet_switch_hold_payload(
    *,
    kind: str | None,
    until_ts: float | None,
    observed_pid: int | None = None,
    requested_pid: int | None = None,
    planet_coords: str = "",
    message: str = "",
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Return normalized `/bot_status` hold status dict while active, else ``None``."""
    if kind != PLANET_SWITCH_BLOCKED_HOLD_KIND:
        return None
    eff_until = coerce_finite_float(until_ts, 0.0)
    eff_now = coerce_finite_float(now_ts, time.time()) if now_ts is not None else time.time()
    rem_s = eff_until - eff_now
    if eff_until <= 0.0 or rem_s <= 0.0:
        return None
    eff_msg = str(message or "").strip() or format_planet_switch_blocked_message(planet_coords, eff_until)
    obs_val = (
        observed_pid
        if (isinstance(observed_pid, int) and not isinstance(observed_pid, bool) and observed_pid > 0)
        else None
    )
    req_val = (
        requested_pid
        if (isinstance(requested_pid, int) and not isinstance(requested_pid, bool) and requested_pid > 0)
        else None
    )
    return {
        "active": True,
        "kind": kind,
        "until_ts": round(eff_until, 3),
        "until_utc_hhmm": format_hold_hh_mm(eff_until),
        "remaining_seconds": round(rem_s, 2),
        "observed_planet_id": obs_val,
        "requested_planet_id": req_val,
        "planet_coords": str(planet_coords or "").strip(),
        "message": eff_msg,
    }


def parse_planet_switch_hold_active(bot_ctrl: Mapping[str, object]) -> tuple[bool, str, float]:
    """Extract ``(active, kind, remaining_seconds)`` cleanly from a `/bot_status` payload."""
    raw_hold = bot_ctrl.get("planet_switch_hold")
    if isinstance(raw_hold, Mapping) and bool(raw_hold.get("active")):
        kind = str(raw_hold.get("kind") or "").strip()
        rem_s = max(0.0, coerce_finite_float(raw_hold.get("remaining_seconds"), 0.0))
        if kind == PLANET_SWITCH_BLOCKED_HOLD_KIND and rem_s > 0.0:
            return True, kind, rem_s
    if bool(bot_ctrl.get("planet_switch_blocked")):
        rem_s = max(
            0.0,
            coerce_finite_float(
                bot_ctrl.get("planet_switch_hold_remaining_seconds")
                or bot_ctrl.get("planet_switch_blocked_remaining_seconds"),
                0.0,
            ),
        )
        if rem_s > 0.0:
            return True, PLANET_SWITCH_BLOCKED_HOLD_KIND, rem_s
    return False, "", 0.0


__all__ = [
    "MISMATCH_CASE_SWITCH_FAILED",
    "PLANET_SWITCH_BLOCKED_HOLD_KIND",
    "PLANET_SWITCH_HOLD_SECONDS",
    "build_planet_switch_hold_payload",
    "format_hold_hh_mm",
    "format_planet_switch_blocked_message",
    "is_p0_escape_action",
    "parse_planet_switch_hold_active",
]
