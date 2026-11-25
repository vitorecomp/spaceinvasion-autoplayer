"""Message formatting, normalization, and state-transition helpers for operator alerts."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
import threading
from typing import Protocol

from backend.core.env import get_env
from backend.core.redaction import redact_text
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import bounded_api_str, safe_api_float, safe_api_int
from backend.runtime.bridge.universe_guard import (
    get_universe_mismatch,
    get_universe_stamp,
    is_universe_mismatch_blocked,
)

BLOCK_KINDS: tuple[str, ...] = ("captcha_gate", "login_blocked", "universe_mismatch")


class OperatorAlertSenderFn(Protocol):
    """Typed webhook delivery callable supporting fake-sender injection in unit tests."""

    def __call__(
        self,
        *,
        url: str,
        fmt: str,
        message: str,
        title: str,
        timeout: float = 5.0,
    ) -> tuple[bool, str | None]: ...


@dataclass
class AlertRuntimeState:
    """Thread-safe per-bridge runtime state for operator alert tracking."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    active_block: dict[str, object] | None = None
    speed_bonus_alert: dict[str, object] | None = None
    hostile_alerts: dict[str, dict[str, object]] = field(default_factory=dict)
    spy_alert_sent_ts: dict[str, float] = field(default_factory=dict)
    special_event_alerted: dict[str, float] = field(default_factory=dict)
    last_home_check_ts: float | None = None
    last_activity_ts: float = 0.0
    last_persist_activity_ts: float = 0.0
    idle_alerted: bool = False
    idle_started_ts: float = 0.0
    was_op_paused: bool = False
    last_sent_ts: float | None = None
    last_error: str | None = None
    hydrated: bool = False
    has_persisted_state: bool = False
    sender: OperatorAlertSenderFn | None = None
    clock: Callable[[], float] | None = None
    sync_dispatch: bool = False
    inflight: list[threading.Thread] = field(default_factory=list)


def format_alert_duration_hm(seconds: float) -> str:
    """Format elapsed outage seconds concisely (matching e.g. `9 h 21 min`)."""
    secs = max(0.0, float(seconds))
    if secs < 60.0:
        return f"{int(round(secs))} s"
    total_mins = int(round(secs / 60.0))
    hours, mins = divmod(total_mins, 60)
    if hours <= 0:
        return f"{mins} min"
    if mins == 0:
        return f"{hours} h"
    return f"{hours} h {mins} min"


def format_alert_utc_time(ts: float) -> str:
    """Format UTC timestamp concisely without host timezone ambiguity."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def resolve_alert_universe_label(ctx: BridgeContext) -> str:
    """Return a clean non-secret universe name/ID label for operator alerts."""
    stamp = get_universe_stamp(ctx)
    stamp_name = str(stamp.get("universe_name") or "").strip() if stamp else ""
    stamp_uid = safe_api_int(stamp.get("universe_id"), 0) if stamp else 0
    env_uni = redact_text(bounded_api_str(get_env("SPACEINVASION_UNIVERSE", ""), default="")).strip()
    state_uid = safe_api_int(ctx.last_state.universe_id, 0) if ctx.last_state is not None else 0
    uid = stamp_uid or state_uid
    uni_name = redact_text(stamp_name or env_uni)
    if uni_name and uid > 0:
        return f"{uni_name} u{uid}"
    if uni_name:
        return uni_name
    if uid > 0:
        return f"universe {uid}"
    acct = redact_text(bounded_api_str(ctx.account or "", default="")).strip()
    return f"account {acct}" if acct and acct.lower() != "default" else "SpaceInvasion"


def current_active_alert_block(ctx: BridgeContext) -> tuple[str, str] | None:
    """Inspect `ctx` gates and return `(kind, safe_detail)` if a block is active."""
    if is_universe_mismatch_blocked(ctx) or bool(ctx.bot_control.get("universe_mismatch_blocked")):
        mm = get_universe_mismatch(ctx)
        db_uid = safe_api_int(mm.get("db_universe_id"), 0) if mm else 0
        br_uid = safe_api_int(mm.get("browser_universe_id"), 0) if mm else 0
        detail = f"DB u{db_uid} vs browser u{br_uid}" if db_uid > 0 and br_uid > 0 else "database universe mismatch"
        return "universe_mismatch", detail
    if bool(ctx.bot_control.get("login_blocked")):
        return "login_blocked", ""
    if bool(ctx.bot_control.get("captcha_blocked")):
        return "captcha_gate", ""
    return None


def _with_extra_line(body: str, extra_line: str | None) -> str:
    clean = str(extra_line or "").strip()
    return f"{body}\n{clean}" if clean else body


def build_block_alert_text(
    kind: str,
    phase: str,
    *,
    uni_label: str,
    utc_str: str,
    dur_str: str = "",
    detail: str = "",
    speed_bonus_line: str | None = None,
    last_look_line: str | None = None,
) -> tuple[str, str]:
    """Return `(title, body)` for block detection, reminder, or recovery alerts."""
    suffix = f"({uni_label}, {utc_str})"
    if phase == "cleared":
        reasons = {
            "captcha_gate": "verification solved",
            "login_blocked": "login resolved",
            "universe_mismatch": "universe mismatch resolved",
        }
        return (
            "SpaceInvasion bot resumed",
            f"SpaceInvasion bot resumed after {dur_str} ({reasons.get(kind, 'block cleared')}). {suffix}",
        )
    if phase == "reminder":
        if kind == "login_blocked":
            body = f"Reminder: SpaceInvasion bot paused for {dur_str} awaiting login. Open the browser view, log in, press Resume. {suffix}"
        elif kind == "universe_mismatch":
            info = detail or "database universe mismatch"
            body = f"Reminder: SpaceInvasion bot paused for {dur_str} due to universe mismatch ({info}). Fix SPACEINVASION_DB_NAME and restart. {suffix}"
        else:
            body = f"Reminder: SpaceInvasion bot paused for {dur_str} awaiting verification. Open the browser view, solve it, press Resume. {suffix}"
        body = _with_extra_line(_with_extra_line(body, speed_bonus_line), last_look_line)
        return ("SpaceInvasion bot paused (reminder)", body)
    if kind == "login_blocked":
        body = f"SpaceInvasion bot paused: browser login or universe selection is required. Open the browser view, log in, press Resume. {suffix}"
    elif kind == "universe_mismatch":
        info = detail or "database universe mismatch"
        body = f"SpaceInvasion bot paused: database universe mismatch ({info}). Update SPACEINVASION_DB_NAME and restart. {suffix}"
    else:
        body = f"SpaceInvasion bot paused: the game asks for verification. Open the browser view, solve it, press Resume. {suffix}"
    return ("SpaceInvasion bot paused", _with_extra_line(body, speed_bonus_line))


def normalize_persisted_block(raw: object) -> dict[str, object] | None:
    """Validate persisted active-block dict loaded from `meta`."""
    if not isinstance(raw, Mapping):
        return None
    kind = str(raw.get("kind") or "").strip().lower()
    if kind not in BLOCK_KINDS:
        return None
    started_ts = safe_api_float(raw.get("started_ts"), 0.0)
    last_alert_ts = safe_api_float(raw.get("last_alert_ts"), started_ts)
    if started_ts <= 0.0:
        return None
    return {
        "kind": kind,
        "started_ts": round(started_ts, 3),
        "last_alert_ts": round(max(started_ts, last_alert_ts), 3),
        "announced": bool(raw.get("announced", True)),
        "reminders_sent": max(0, safe_api_int(raw.get("reminders_sent"), 0)),
        "detail": redact_text(bounded_api_str(raw.get("detail") or "", default=""))[:128],
    }


def apply_persisted_alert_state(
    rt: AlertRuntimeState,
    raw: Mapping[str, object],
    *,
    speed_bonus_alert: dict[str, object] | None,
) -> None:
    """Restore persisted fields into `rt` under `rt.lock`."""
    rt.active_block = normalize_persisted_block(raw.get("active_block"))
    rt.speed_bonus_alert = speed_bonus_alert
    saved_act = safe_api_float(raw.get("last_activity_ts"), 0.0)
    if saved_act > 0.0:
        rt.last_activity_ts = saved_act
        rt.last_persist_activity_ts = saved_act
    rt.idle_alerted = bool(raw.get("idle_alerted", False))
    rt.idle_started_ts = max(0.0, safe_api_float(raw.get("idle_started_ts"), 0.0))
    saved_sent = safe_api_float(raw.get("last_sent_ts"), 0.0)
    rt.last_sent_ts = round(saved_sent, 3) if saved_sent > 0.0 else None
    raw_err = raw.get("last_error")
    rt.last_error = bounded_api_str(raw_err, default="")[:64] if raw_err else None
    rt.hydrated = True
    rt.has_persisted_state = True


def serialize_alert_runtime_state(rt: AlertRuntimeState) -> dict[str, object]:
    """Serialize non-secret alert state for PostgreSQL `meta['operator_alerts_state']`."""
    return {
        "active_block": dict(rt.active_block) if rt.active_block is not None else None,
        "speed_bonus_alert": dict(rt.speed_bonus_alert) if rt.speed_bonus_alert is not None else None,
        "hostile_alerts": {str(k): dict(v) for k, v in rt.hostile_alerts.items()},
        "spy_alert_sent_ts": {str(k): round(float(v), 3) for k, v in rt.spy_alert_sent_ts.items()},
        "special_event_alerted": {str(k): round(float(v), 3) for k, v in rt.special_event_alerted.items()},
        "last_home_check_ts": round(float(rt.last_home_check_ts), 3) if rt.last_home_check_ts is not None else None,
        "last_activity_ts": round(rt.last_activity_ts, 3) if rt.last_activity_ts > 0.0 else 0.0,
        "idle_alerted": bool(rt.idle_alerted),
        "idle_started_ts": round(rt.idle_started_ts, 3) if rt.idle_started_ts > 0.0 else 0.0,
        "last_sent_ts": round(rt.last_sent_ts, 3) if rt.last_sent_ts is not None else None,
        "last_error": rt.last_error,
    }


def step_active_block(
    rt: AlertRuntimeState,
    *,
    kind: str,
    detail: str,
    configured: bool,
    repeat_min: int,
    eff_now: float,
    uni_label: str,
    utc_str: str,
    outgoing: list[tuple[str, str]],
    speed_bonus_line: str | None = None,
    last_look_line: str | None = None,
) -> bool:
    """Advance active-block detection / reminder state under `rt.lock`."""
    state_changed = False
    if rt.idle_alerted:
        rt.idle_alerted = False
        rt.idle_started_ts = 0.0
        state_changed = True
    prev = rt.active_block
    if prev is not None and prev.get("kind") != kind and prev.get("announced") and configured:
        prev_started = safe_api_float(prev.get("started_ts"), eff_now)
        outgoing.append(
            build_block_alert_text(
                str(prev.get("kind") or ""),
                "cleared",
                uni_label=uni_label,
                utc_str=utc_str,
                dur_str=format_alert_duration_hm(eff_now - prev_started),
            )
        )
        prev = None
    if prev is None and configured:
        rt.active_block = {
            "kind": kind,
            "started_ts": round(eff_now, 3),
            "last_alert_ts": round(eff_now, 3),
            "announced": True,
            "reminders_sent": 0,
            "detail": detail,
        }
        outgoing.append(
            build_block_alert_text(
                kind,
                "detected",
                uni_label=uni_label,
                utc_str=utc_str,
                detail=detail,
                speed_bonus_line=speed_bonus_line,
            )
        )
        return True
    if prev is not None and configured and repeat_min > 0:
        started_ts = safe_api_float(prev.get("started_ts"), eff_now)
        last_alert_ts = safe_api_float(prev.get("last_alert_ts"), started_ts)
        if (eff_now - last_alert_ts) >= (repeat_min * 60.0):
            prev["last_alert_ts"] = round(eff_now, 3)
            prev["reminders_sent"] = max(0, safe_api_int(prev.get("reminders_sent"), 0)) + 1
            outgoing.append(
                build_block_alert_text(
                    kind,
                    "reminder",
                    uni_label=uni_label,
                    utc_str=utc_str,
                    dur_str=format_alert_duration_hm(eff_now - started_ts),
                    detail=str(prev.get("detail") or detail),
                    speed_bonus_line=speed_bonus_line,
                    last_look_line=last_look_line,
                )
            )
            return True
    return state_changed


def step_unblocked_or_idle(
    rt: AlertRuntimeState,
    *,
    configured: bool,
    op_paused: bool,
    idle_min: int,
    eff_now: float,
    uni_label: str,
    utc_str: str,
    outgoing: list[tuple[str, str]],
) -> bool:
    """Advance block recovery and idle watchdog state under `rt.lock`."""
    if op_paused:
        rt.was_op_paused = True
        if rt.idle_alerted:
            rt.idle_alerted = False
            rt.idle_started_ts = 0.0
            return True
        return False
    if rt.was_op_paused:
        rt.was_op_paused = False
        rt.last_activity_ts = eff_now
        rt.idle_alerted = False
        rt.idle_started_ts = 0.0
    prev = rt.active_block
    if prev is not None:
        prev_kind = str(prev.get("kind") or "captcha_gate")
        prev_started = safe_api_float(prev.get("started_ts"), eff_now)
        if configured and prev.get("announced"):
            outgoing.append(
                build_block_alert_text(
                    prev_kind,
                    "cleared",
                    uni_label=uni_label,
                    utc_str=utc_str,
                    dur_str=format_alert_duration_hm(eff_now - prev_started),
                )
            )
        rt.active_block = None
        rt.last_activity_ts = eff_now
        rt.idle_alerted = False
        rt.idle_started_ts = 0.0
        return True
    if configured and idle_min > 0 and not rt.idle_alerted and (eff_now - rt.last_activity_ts) >= (idle_min * 60.0):
        rt.idle_alerted = True
        rt.idle_started_ts = round(rt.last_activity_ts, 3)
        outgoing.append(
            (
                "SpaceInvasion bot idle",
                f"SpaceInvasion bot idle for {idle_min} minutes: no action executed and no gate active. ({uni_label}, {utc_str})",
            )
        )
        return True
    return False


def build_operator_alert_test_response(
    *,
    configured: bool,
    fmt: str,
    sent: bool,
    error: str | None,
    status: dict[str, object],
    message: str,
) -> dict[str, object]:
    """Assemble the public `operator_alert_test` JSON command response."""
    return {
        "ok": True,
        "command": "operator_alert_test",
        "configured": configured,
        "format": fmt,
        "sent": sent,
        "error": error,
        "last_sent_ts": status["last_sent_ts"],
        "last_error": status["last_error"],
        "operator_alerts": status,
        "message": message,
    }


__all__ = [
    "BLOCK_KINDS",
    "AlertRuntimeState",
    "OperatorAlertSenderFn",
    "apply_persisted_alert_state",
    "build_block_alert_text",
    "build_operator_alert_test_response",
    "current_active_alert_block",
    "format_alert_duration_hm",
    "format_alert_utc_time",
    "normalize_persisted_block",
    "resolve_alert_universe_label",
    "serialize_alert_runtime_state",
    "step_active_block",
    "step_unblocked_or_idle",
]
