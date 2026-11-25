"""Speed-bonus phone alert state machine, formatting, and gate-alert deadline line."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone, tzinfo
import math
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.core.model import SpeedBonusStatus
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._operator_alerts_text import (
    AlertRuntimeState,
    format_alert_duration_hm,
    format_alert_utc_time,
    resolve_alert_universe_label,
    serialize_alert_runtime_state,
)
from backend.runtime.bridge._speed_bonus_alarm import evaluate_speed_bonus_alarm, format_speed_bonus_factor
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked

SPEED_BONUS_ALERT_REASONS: tuple[str, ...] = ("at_risk", "inactive")
SPEED_BONUS_AT_RISK_REPEAT_SECONDS: float = 2.0 * 3600.0


def _berlin_tz() -> tzinfo:
    try:
        return ZoneInfo("Europe/Berlin")
    except ZoneInfoNotFoundError:
        return timezone.utc


def format_speed_bonus_game_clock(speed_bonus: SpeedBonusStatus) -> str | None:
    """Return the speed-bonus deadline on the game clock (Europe/Berlin)."""
    raw_txt = str(speed_bonus.active_until_text or "").strip()
    if raw_txt:
        return raw_txt if "berlin" in raw_txt.lower() else f"{raw_txt} Europe/Berlin"
    until_ts = speed_bonus.active_until_ts
    if until_ts is not None and math.isfinite(until_ts):
        try:
            return datetime.fromtimestamp(until_ts, tz=_berlin_tz()).strftime("%Y-%m-%d %H:%M:%S Europe/Berlin")
        except (OSError, OverflowError, ValueError):
            return None
    return None


def _factor_suffix(speed_bonus: SpeedBonusStatus, *, prefer_current: bool = False) -> str:
    primary = speed_bonus.current_factor if prefer_current else speed_bonus.active_factor
    fallback = speed_bonus.active_factor if prefer_current else speed_bonus.current_factor
    factor = primary if primary is not None else fallback
    if factor is not None and math.isfinite(factor) and factor > 0.0:
        return f" x{format_speed_bonus_factor(factor)}"
    return ""


def format_gate_speed_bonus_line(
    speed_bonus: SpeedBonusStatus | None,
    *,
    now_ts: float,
) -> str | None:
    """Return one plain-text deadline line for an open gate alert, or `None` when inapplicable."""
    if speed_bonus is None or speed_bonus.active is not True:
        return None
    if speed_bonus.points_left is None or speed_bonus.points_left <= 0:
        return None
    until_ts = speed_bonus.active_until_ts
    if until_ts is None or not math.isfinite(until_ts) or not math.isfinite(now_ts):
        return None
    fac_str = _factor_suffix(speed_bonus)
    clock_str = format_speed_bonus_game_clock(speed_bonus)
    clock_paren = f" ({clock_str})" if clock_str else ""
    remaining_s = until_ts - now_ts
    if remaining_s > 0.0:
        rem_str = format_alert_duration_hm(remaining_s)
        return f"Speed bonus{fac_str} ends in {rem_str}{clock_paren} unless the bot plays before then."
    return f"Speed bonus{fac_str} deadline passed{clock_paren} unless the bot played before then."


def normalize_persisted_speed_bonus_alert(raw: object) -> dict[str, object] | None:
    """Validate persisted speed-bonus phone alert dict loaded from `meta['operator_alerts_state']`."""
    if not isinstance(raw, Mapping):
        return None
    reason = str(raw.get("reason") or "").strip().lower()
    if reason not in SPEED_BONUS_ALERT_REASONS:
        return None
    started_ts = safe_api_float(raw.get("started_ts"), 0.0)
    last_alert_ts = safe_api_float(raw.get("last_alert_ts"), started_ts)
    if started_ts <= 0.0:
        return None
    return {
        "reason": reason,
        "started_ts": round(started_ts, 3),
        "last_alert_ts": round(max(started_ts, last_alert_ts), 3),
        "announced": bool(raw.get("announced", True)),
        "reminders_sent": max(0, safe_api_int(raw.get("reminders_sent"), 0)),
    }


def _points_clause(speed_bonus: SpeedBonusStatus, *, inactive: bool) -> str:
    pts_left = speed_bonus.points_left
    pts_goal = speed_bonus.points_goal
    if inactive:
        if pts_left is not None and pts_goal is not None:
            return f" {pts_left:,} of {pts_goal:,} points needed for next activation."
        if pts_left is not None:
            return f" {pts_left:,} points needed for next activation."
        if pts_goal is not None:
            return f" {pts_goal:,} points required for next activation."
        return ""
    if pts_left is not None and pts_goal is not None:
        return f", {pts_left:,} of {pts_goal:,} points left"
    if pts_left is not None:
        return f", {pts_left:,} points left"
    return ""


def build_speed_bonus_alert_text(
    reason: str,
    phase: str,
    *,
    speed_bonus: SpeedBonusStatus,
    now_ts: float,
    uni_label: str,
    utc_str: str,
    dur_str: str = "",
) -> tuple[str, str]:
    """Return `(title, body)` for speed-bonus at-risk, inactive, reminder, or recovery alerts."""
    suffix = f"({uni_label}, {utc_str})"
    clock_str = format_speed_bonus_game_clock(speed_bonus)
    if phase == "cleared":
        fac_str = _factor_suffix(speed_bonus)
        until_clause = f" (active until {clock_str})" if clock_str else ""
        return (
            f"Speed bonus{fac_str} ok again",
            f"Speed bonus{fac_str} ok again after {dur_str}{until_clause}. {suffix}",
        )
    if reason == "inactive":
        tier_fac = _factor_suffix(speed_bonus, prefer_current=True)
        tier_clause = f" (tier{tier_fac})" if tier_fac else ""
        pts_sentence = _points_clause(speed_bonus, inactive=True)
        if phase == "reminder":
            return (
                "Speed bonus not active (reminder)",
                f"Reminder: Speed bonus not active for {dur_str}{tier_clause}.{pts_sentence} Spend resources to reach the activation goal. {suffix}",
            )
        return (
            "Speed bonus not active",
            f"Speed bonus is not active{tier_clause}.{pts_sentence} Spend resources to reach the activation goal. {suffix}",
        )
    fac_str = _factor_suffix(speed_bonus)
    until_ts = speed_bonus.active_until_ts
    remaining_s = (until_ts - now_ts) if (until_ts is not None and math.isfinite(until_ts)) else 0.0
    rem_phrase = (
        f"ends in {format_alert_duration_hm(remaining_s)}" if remaining_s > 0.0 else "deadline passed (0 min left)"
    )
    clock_paren = f" ({clock_str})" if clock_str else ""
    pts_clause = _points_clause(speed_bonus, inactive=False)
    if phase == "reminder":
        return (
            f"Speed bonus{fac_str} at risk (reminder)",
            f"Reminder: Speed bonus{fac_str} at risk: {rem_phrase}{clock_paren}{pts_clause}. Spend resources before the deadline to keep it active. {suffix}",
        )
    return (
        f"Speed bonus{fac_str} at risk",
        f"Speed bonus{fac_str} at risk: {rem_phrase}{clock_paren}{pts_clause}. Spend resources before the deadline to keep it active. {suffix}",
    )


def step_speed_bonus_alert(
    rt: AlertRuntimeState,
    *,
    speed_bonus: SpeedBonusStatus | None,
    configured: bool,
    repeat_min: int,
    eff_now: float,
    uni_label: str,
    utc_str: str,
    outgoing: list[tuple[str, str]],
) -> bool:
    """Advance speed-bonus phone alert transitions and repeat schedule under `rt.lock`."""
    if not configured:
        return False
    disposition, alarm = evaluate_speed_bonus_alarm(speed_bonus, now_ts=eff_now)
    if disposition == "unknown":
        return False
    prev = rt.speed_bonus_alert
    if disposition == "healthy":
        if prev is None:
            return False
        if prev.get("announced") and speed_bonus is not None:
            prev_started = safe_api_float(prev.get("started_ts"), eff_now)
            outgoing.append(
                build_speed_bonus_alert_text(
                    "healthy",
                    "cleared",
                    speed_bonus=speed_bonus,
                    now_ts=eff_now,
                    uni_label=uni_label,
                    utc_str=utc_str,
                    dur_str=format_alert_duration_hm(max(0.0, eff_now - prev_started)),
                )
            )
        rt.speed_bonus_alert = None
        return True

    assert alarm is not None and speed_bonus is not None
    reason = alarm.reason
    if prev is None or prev.get("reason") != reason:
        rt.speed_bonus_alert = {
            "reason": reason,
            "started_ts": round(eff_now, 3),
            "last_alert_ts": round(eff_now, 3),
            "announced": True,
            "reminders_sent": 0,
        }
        outgoing.append(
            build_speed_bonus_alert_text(
                reason,
                "detected",
                speed_bonus=speed_bonus,
                now_ts=eff_now,
                uni_label=uni_label,
                utc_str=utc_str,
            )
        )
        return True

    repeat_s = (
        SPEED_BONUS_AT_RISK_REPEAT_SECONDS
        if reason == "at_risk"
        else (float(repeat_min) * 60.0 if repeat_min > 0 else 0.0)
    )
    if repeat_s > 0.0:
        started_ts = safe_api_float(prev.get("started_ts"), eff_now)
        last_alert_ts = safe_api_float(prev.get("last_alert_ts"), started_ts)
        if (eff_now - last_alert_ts) >= repeat_s:
            prev["last_alert_ts"] = round(eff_now, 3)
            prev["reminders_sent"] = max(0, safe_api_int(prev.get("reminders_sent"), 0)) + 1
            outgoing.append(
                build_speed_bonus_alert_text(
                    reason,
                    "reminder",
                    speed_bonus=speed_bonus,
                    now_ts=eff_now,
                    uni_label=uni_label,
                    utc_str=utc_str,
                    dur_str=format_alert_duration_hm(max(0.0, eff_now - started_ts)),
                )
            )
            return True
    return False


def collect_speed_bonus_alert_updates(
    ctx: BridgeContext,
    rt: AlertRuntimeState,
    *,
    speed_bonus: SpeedBonusStatus | None,
    eff_now: float,
) -> tuple[dict[str, object] | None, list[tuple[str, str]]]:
    """Run one locked speed-bonus phone-alert step for `ctx` and return `(persist_snapshot, outgoing)`."""
    repeat_min = max(0, safe_api_int(ctx.strategy_config.operator_alert_repeat_minutes, 30))
    uni_label, utc_str = resolve_alert_universe_label(ctx), format_alert_utc_time(eff_now)
    skip_db_persist = is_universe_mismatch_blocked(ctx) or bool(ctx.bot_control.get("universe_mismatch_blocked"))
    outgoing: list[tuple[str, str]] = []
    persist_snapshot: dict[str, object] | None = None
    with rt.lock:
        changed = step_speed_bonus_alert(
            rt,
            speed_bonus=speed_bonus,
            configured=True,
            repeat_min=repeat_min,
            eff_now=eff_now,
            uni_label=uni_label,
            utc_str=utc_str,
            outgoing=outgoing,
        )
        if changed and not skip_db_persist:
            persist_snapshot = serialize_alert_runtime_state(rt)
            rt.has_persisted_state = True
    return persist_snapshot, outgoing


__all__ = [
    "SPEED_BONUS_ALERT_REASONS",
    "SPEED_BONUS_AT_RISK_REPEAT_SECONDS",
    "build_speed_bonus_alert_text",
    "collect_speed_bonus_alert_updates",
    "format_gate_speed_bonus_line",
    "format_speed_bonus_game_clock",
    "normalize_persisted_speed_bonus_alert",
    "step_speed_bonus_alert",
]
