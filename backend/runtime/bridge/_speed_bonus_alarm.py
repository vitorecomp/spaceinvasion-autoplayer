"""Speed-bonus risk/inactivity alarm evaluation and persistent UI notification sync."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import time
from typing import Literal

from backend.core.model import SpeedBonusStatus
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from backend.runtime.bridge._helpers import safe_api_int

SPEED_BONUS_ALARM_CATEGORY = "speed_bonus"
SPEED_BONUS_ALARM_DEDUPE_KEY = "speed_bonus:alarm"
SPEED_BONUS_RISK_WINDOW_SECONDS = 8.0 * 3600.0


@dataclass(frozen=True)
class SpeedBonusAlarm:
    """Resolved speed-bonus operator alarm payload."""

    reason: Literal["inactive", "at_risk"]
    severity: str
    title: str
    message: str
    help_prompt: str
    details: dict[str, object]


def format_speed_bonus_factor(factor: float) -> str:
    """Format a speed-bonus multiplier concisely (e.g. ``20.0 -> '20'``, ``1.5 -> '1.5'``)."""
    return f"{int(factor)}" if factor.is_integer() else f"{factor:g}"


def _fmt_remaining(remaining_seconds: float) -> str:
    if remaining_seconds <= 0.0:
        return "0m"
    total_mins = max(1, int(remaining_seconds // 60))
    hours, mins = divmod(total_mins, 60)
    if hours > 0:
        return f"{hours}h {mins:02d}m" if mins > 0 else f"{hours}h"
    return f"{mins}m"


def _build_details(
    sb: SpeedBonusStatus,
    *,
    reason: Literal["inactive", "at_risk"],
    remaining_seconds: float | None,
) -> dict[str, object]:
    return {
        "alarm_reason": reason,
        "active": sb.active,
        "active_factor": sb.active_factor,
        "current_factor": sb.current_factor,
        "active_until_text": sb.active_until_text,
        "active_until_ts": sb.active_until_ts,
        "remaining_seconds": round(remaining_seconds, 1) if remaining_seconds is not None else None,
        "points_goal": sb.points_goal,
        "points_left": sb.points_left,
    }


def _build_inactive_alarm(sb: SpeedBonusStatus, remaining_seconds: float | None) -> SpeedBonusAlarm:
    parts = ["The account speed bonus is not active."]
    if sb.current_factor is not None:
        parts.append(f"Current tier factor is x{format_speed_bonus_factor(sb.current_factor)}.")
    if sb.points_goal is not None and sb.points_left is not None:
        parts.append(f"Next activation requires {sb.points_goal:,} points ({sb.points_left:,} points left).")
    elif sb.points_left is not None:
        parts.append(f"{sb.points_left:,} points left for next activation.")
    elif sb.points_goal is not None:
        parts.append(f"Next activation requires {sb.points_goal:,} points.")
    if sb.active_until_text:
        parts.append(f"Last active until {sb.active_until_text} (Europe/Berlin).")
    return SpeedBonusAlarm(
        reason="inactive",
        severity="error",
        title="Speed bonus is not active",
        message=" ".join(parts),
        help_prompt=(
            "Spend resources on buildings, research, or ships to reach the activation point goal "
            "so the hourly server check reactivates the speed bonus."
        ),
        details=_build_details(sb, reason="inactive", remaining_seconds=remaining_seconds),
    )


def _build_at_risk_alarm(sb: SpeedBonusStatus, remaining_seconds: float) -> SpeedBonusAlarm:
    fac_label = f" (x{format_speed_bonus_factor(sb.active_factor)})" if sb.active_factor is not None else ""
    title = f"Speed bonus{fac_label} at risk"
    if remaining_seconds <= 0.0:
        time_phrase = "deadline has passed (0m remaining)"
    else:
        time_phrase = f"expires in {_fmt_remaining(remaining_seconds)}"
    until_clause = f" at {sb.active_until_text} (Europe/Berlin)" if sb.active_until_text else ""
    pts_left = sb.points_left if sb.points_left is not None else 0
    goal_clause = f" toward the {sb.points_goal:,}-point renewal goal" if sb.points_goal is not None else ""
    message = f"Speed bonus{fac_label} {time_phrase}{until_clause}, with {pts_left:,} points still needed{goal_clause}."
    return SpeedBonusAlarm(
        reason="at_risk",
        severity="warning",
        title=title,
        message=message,
        help_prompt=(
            "Spend resources on buildings, research, or ships before the deadline so the hourly "
            "server check renews the speed bonus for another 24 hours."
        ),
        details=_build_details(sb, reason="at_risk", remaining_seconds=remaining_seconds),
    )


def evaluate_speed_bonus_alarm(
    speed_bonus: SpeedBonusStatus | None,
    *,
    now_ts: float,
) -> tuple[Literal["unknown", "healthy", "alarm"], SpeedBonusAlarm | None]:
    """Classify a parsed ``SpeedBonusStatus`` as ``unknown``, ``healthy``, or ``alarm``."""
    if speed_bonus is None:
        return "unknown", None
    until_ts = speed_bonus.active_until_ts
    remaining_s: float | None = (
        until_ts - now_ts if (until_ts is not None and math.isfinite(until_ts) and math.isfinite(now_ts)) else None
    )
    if speed_bonus.active is False:
        return "alarm", _build_inactive_alarm(speed_bonus, remaining_s)
    if (
        speed_bonus.points_left is not None
        and speed_bonus.points_left > 0
        and remaining_s is not None
        and remaining_s < SPEED_BONUS_RISK_WINDOW_SECONDS
    ):
        return "alarm", _build_at_risk_alarm(speed_bonus, remaining_s)
    if speed_bonus.active is True:
        return "healthy", None
    return "unknown", None


def _is_speed_bonus_notif(item: Mapping[str, object]) -> bool:
    return item.get("dedupe_key") == SPEED_BONUS_ALARM_DEDUPE_KEY or item.get("category") == SPEED_BONUS_ALARM_CATEGORY


def sync_speed_bonus_alarm_for_db(
    db: RuntimeDatabaseGateway | None,
    speed_bonus: SpeedBonusStatus | None,
    *,
    now_ts: float | None = None,
) -> Literal["noop", "raised", "kept", "cleared"]:
    """Raise, keep, or clear the single persistent speed-bonus operator notification."""
    if db is None:
        return "noop"
    eff_now = float(now_ts) if (now_ts is not None and math.isfinite(now_ts)) else time.time()
    disposition, alarm = evaluate_speed_bonus_alarm(speed_bonus, now_ts=eff_now)
    if disposition == "unknown":
        return "noop"

    matching = [
        item
        for item in db.get_notifications(status="active", limit=50)
        if isinstance(item, Mapping) and _is_speed_bonus_notif(item)
    ]
    if disposition == "healthy":
        if not matching:
            return "noop"
        for item in matching:
            nid = safe_api_int(item.get("id"), 0)
            if nid > 0:
                db.acknowledge_notification(
                    nid,
                    status="dismissed",
                    note="Speed bonus healthy / goal met",
                    who="bot:speed_bonus_alarm",
                    ts=eff_now,
                )
        return "cleared"

    assert alarm is not None
    for item in matching:
        det = item.get("details")
        det_map = det if isinstance(det, Mapping) else {}
        same_reason = det_map.get("alarm_reason") == alarm.reason
        same_cycle = alarm.reason == "inactive" or det_map.get("active_until_text") == alarm.details.get(
            "active_until_text"
        )
        if same_reason and same_cycle:
            return "kept"

    for item in matching:
        if item.get("status") != "unread":
            nid = safe_api_int(item.get("id"), 0)
            if nid > 0:
                db.acknowledge_notification(
                    nid,
                    status="dismissed",
                    note=f"Superseded by updated speed bonus alarm ({alarm.reason})",
                    who="bot:speed_bonus_alarm",
                    ts=eff_now,
                )

    db.create_or_bump_notification(
        title=alarm.title,
        message=alarm.message,
        help_prompt=alarm.help_prompt,
        severity=alarm.severity,
        category=SPEED_BONUS_ALARM_CATEGORY,
        action_kind="SPEED_BONUS",
        dedupe_key=SPEED_BONUS_ALARM_DEDUPE_KEY,
        details=alarm.details,
        ts=eff_now,
    )
    return "raised"


__all__ = [
    "SPEED_BONUS_ALARM_CATEGORY",
    "SPEED_BONUS_ALARM_DEDUPE_KEY",
    "SPEED_BONUS_RISK_WINDOW_SECONDS",
    "SpeedBonusAlarm",
    "evaluate_speed_bonus_alarm",
    "format_speed_bonus_factor",
    "sync_speed_bonus_alarm_for_db",
]
