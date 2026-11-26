"""Out-of-band operator alert lifecycle (gate, login, universe mismatch, idle watchdog)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
import math
import threading
import time
import weakref

from backend.core.model import GameState, SpeedBonusStatus
from backend.runtime.bridge import _operator_alerts_events as _ev_alerts
from backend.runtime.bridge import _operator_alerts_hostile as _hostile_alerts
from backend.runtime.bridge import _operator_alerts_speed_bonus as _sb_alerts
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_int
from backend.runtime.bridge._operator_alerts_battle import notify_defense_battle_report
from backend.runtime.bridge._operator_alerts_dispatch import dispatch_operator_alert_message
from backend.runtime.bridge._operator_alerts_speed_bonus import (
    SPEED_BONUS_AT_RISK_REPEAT_SECONDS,
    format_gate_speed_bonus_line,
)
from backend.runtime.bridge._operator_alerts_text import (
    AlertRuntimeState,
    OperatorAlertSenderFn,
    apply_persisted_alert_state,
    build_operator_alert_test_response,
    current_active_alert_block,
    format_alert_duration_hm,
    format_alert_utc_time,
    resolve_alert_universe_label,
    serialize_alert_runtime_state,
    step_active_block,
    step_unblocked_or_idle,
)
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked
from backend.runtime.webhook_sender import load_alert_webhook_config

_LOGGER = logging.getLogger(__name__)
OPERATOR_ALERTS_META_KEY: str = "operator_alerts_state"

_ALERT_RT_BY_CTX: weakref.WeakKeyDictionary[BridgeContext, AlertRuntimeState] = weakref.WeakKeyDictionary()


def _now_ts(rt: AlertRuntimeState, explicit_ts: float | None = None) -> float:
    if explicit_ts is not None and math.isfinite(explicit_ts) and explicit_ts > 0.0:
        return float(explicit_ts)
    if rt.clock is not None:
        val = float(rt.clock())
        if math.isfinite(val) and val > 0.0:
            return val
    return time.time()


def _get_rt(ctx: BridgeContext) -> AlertRuntimeState:
    rt = _ALERT_RT_BY_CTX.get(ctx)
    if rt is None:
        rt = AlertRuntimeState(last_activity_ts=time.time())
        _ALERT_RT_BY_CTX[ctx] = rt
    return rt


def _persist_alerts_state(ctx: BridgeContext, snapshot: dict[str, object], *, ts: float) -> None:
    if ctx.db is None or is_universe_mismatch_blocked(ctx) or bool(ctx.bot_control.get("universe_mismatch_blocked")):
        return
    try:
        ctx.db.save_meta_json(OPERATOR_ALERTS_META_KEY, snapshot, ts=ts)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to persist operator_alerts_state", exc_info=True)


def _dispatch_message(
    ctx: BridgeContext,
    rt: AlertRuntimeState,
    *,
    url: str,
    fmt: str,
    title: str,
    message: str,
    sync_override: bool = False,
) -> tuple[bool, str | None]:
    return dispatch_operator_alert_message(
        ctx, rt, now_ts_fn=_now_ts, url=url, fmt=fmt, title=title, message=message, sync_override=sync_override
    )


def bind_operator_alert_hooks(
    ctx: BridgeContext,
    *,
    sender: OperatorAlertSenderFn | None = None,
    clock: Callable[[], float] | None = None,
    sync_dispatch: bool | None = None,
) -> None:
    """Bind optional test/runtime webhook sender, clock, and dispatch mode onto `ctx`."""
    rt = _get_rt(ctx)
    with rt.lock:
        if sender is not None:
            rt.sender = sender
        if clock is not None:
            rt.clock = clock
            if not rt.hydrated and rt.active_block is None and not rt.idle_alerted:
                rt.last_activity_ts = _now_ts(rt)
        if sync_dispatch is not None:
            rt.sync_dispatch = bool(sync_dispatch)


def wait_for_operator_alerts(ctx: BridgeContext, *, timeout: float = 2.0) -> None:
    """Join any in-flight daemon alert delivery threads for clean shutdown or test determinism."""
    rt = _ALERT_RT_BY_CTX.get(ctx)
    if rt is None:
        return
    with rt.lock:
        threads = [t for t in rt.inflight if t.is_alive() and t is not threading.current_thread()]
    deadline = time.monotonic() + max(0.05, float(timeout))
    for thread in threads:
        rem = deadline - time.monotonic()
        if rem > 0.0:
            thread.join(timeout=rem)


def hydrate_operator_alerts_state(ctx: BridgeContext, db: RuntimeDatabaseGateway) -> None:
    """Restore persisted active block and idle watchdog state from `meta['operator_alerts_state']`."""
    rt = _get_rt(ctx)
    try:
        raw = db.load_meta_json(OPERATOR_ALERTS_META_KEY)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to load operator_alerts_state from meta", exc_info=True)
        return
    if not isinstance(raw, Mapping):
        return
    sb_alert = _sb_alerts.normalize_persisted_speed_bonus_alert(raw.get("speed_bonus_alert"))
    with rt.lock:
        apply_persisted_alert_state(rt, raw, speed_bonus_alert=sb_alert)
        _hostile_alerts.hydrate_hostile_alert_state(ctx, rt, raw)
        _ev_alerts.hydrate_special_event_alert_state(rt, raw)


def get_operator_alerts_status(ctx: BridgeContext) -> dict[str, object]:
    """Return non-secret public webhook status (`configured`, `format`, `last_sent_ts`, `last_error`)."""
    url, fmt = load_alert_webhook_config()
    rt = _ALERT_RT_BY_CTX.get(ctx)
    if rt is None:
        return {"configured": bool(url), "format": fmt, "last_sent_ts": None, "last_error": None}
    with rt.lock:
        return {"configured": bool(url), "format": fmt, "last_sent_ts": rt.last_sent_ts, "last_error": rt.last_error}


def evaluate_operator_alerts(ctx: BridgeContext, *, now_ts: float | None = None) -> int:
    """Evaluate gate, reminder, recovery, and idle watchdog state (zero browser calls)."""
    url, fmt = load_alert_webhook_config()
    configured = bool(url)
    rt = _get_rt(ctx)
    eff_now = _now_ts(rt, now_ts)
    cur_block = current_active_alert_block(ctx)
    op_paused = bool(ctx.bot_control.get("paused")) and cur_block is None
    repeat_min = max(0, safe_api_int(ctx.strategy_config.operator_alert_repeat_minutes, 30))
    idle_min = max(0, safe_api_int(ctx.strategy_config.operator_alert_idle_minutes, 60))
    uni_label = resolve_alert_universe_label(ctx)
    utc_str = format_alert_utc_time(eff_now)
    speed_bonus = ctx.last_state.speed_bonus if ctx.last_state is not None else None
    gate_sb_line = format_gate_speed_bonus_line(speed_bonus, now_ts=eff_now) if cur_block is not None else None
    gate_last_look_line = (
        _hostile_alerts.format_gate_last_look_line(ctx.last_home_check_ts) if cur_block is not None else None
    )

    outgoing: list[tuple[str, str]] = []
    persist_snapshot: dict[str, object] | None = None
    skip_db_persist = cur_block is not None and cur_block[0] == "universe_mismatch"

    with rt.lock:
        if ctx.last_home_check_ts is not None:
            rt.last_home_check_ts = round(float(ctx.last_home_check_ts), 3)
        if rt.last_activity_ts <= 0.0 or (
            eff_now < rt.last_activity_ts and rt.active_block is None and not rt.idle_alerted
        ):
            rt.last_activity_ts = eff_now
        if cur_block is not None:
            rt.was_op_paused = False
            state_changed = step_active_block(
                rt,
                kind=cur_block[0],
                detail=cur_block[1],
                configured=configured,
                repeat_min=repeat_min,
                eff_now=eff_now,
                uni_label=uni_label,
                utc_str=utc_str,
                outgoing=outgoing,
                speed_bonus_line=gate_sb_line,
                last_look_line=gate_last_look_line,
            )
        else:
            state_changed = step_unblocked_or_idle(
                rt,
                configured=configured,
                op_paused=op_paused,
                idle_min=idle_min,
                eff_now=eff_now,
                uni_label=uni_label,
                utc_str=utc_str,
                outgoing=outgoing,
            )
        if _ev_alerts.step_secondary_operator_alerts(
            ctx,
            rt,
            speed_bonus=speed_bonus,
            configured=configured,
            repeat_min=repeat_min,
            eff_now=eff_now,
            uni_label=uni_label,
            utc_str=utc_str,
            outgoing=outgoing,
        ):
            state_changed = True
        if state_changed and not skip_db_persist and (configured or rt.has_persisted_state):
            persist_snapshot = serialize_alert_runtime_state(rt)
            rt.has_persisted_state = True

    if persist_snapshot is not None:
        _persist_alerts_state(ctx, persist_snapshot, ts=eff_now)
    for title, msg in outgoing:
        _dispatch_message(ctx, rt, url=url, fmt=fmt, title=title, message=msg)
    return len(outgoing)


def dispatch_scoped_updates(
    ctx: BridgeContext,
    collect_fn: Callable[[AlertRuntimeState, float], tuple[dict[str, object] | None, list[tuple[str, str]]]],
    *,
    now_ts: float | None = None,
) -> int:
    """Evaluate a scoped alert collector and dispatch any resulting webhook messages."""
    url, fmt = load_alert_webhook_config()
    if not url:
        return 0
    rt = _get_rt(ctx)
    eff_now = _now_ts(rt, now_ts)
    persist_snapshot, outgoing = collect_fn(rt, eff_now)
    if persist_snapshot is not None:
        _persist_alerts_state(ctx, persist_snapshot, ts=eff_now)
    for title, msg in outgoing:
        _dispatch_message(ctx, rt, url=url, fmt=fmt, title=title, message=msg)
    return len(outgoing)


def notify_speed_bonus_state(
    ctx: BridgeContext, *, speed_bonus: SpeedBonusStatus | None, now_ts: float | None = None
) -> int:
    """Evaluate only the speed-bonus phone alert state machine on fresh state snapshots."""
    return dispatch_scoped_updates(
        ctx,
        lambda rt, eff_now: _sb_alerts.collect_speed_bonus_alert_updates(
            ctx, rt, speed_bonus=speed_bonus, eff_now=eff_now
        ),
        now_ts=now_ts,
    )


def notify_hostile_fleet_alerts(ctx: BridgeContext, *, state: GameState | None, now_ts: float | None = None) -> int:
    """Evaluate hostile enemy fleet alerts on newly observed states and dispatch webhook messages."""
    return dispatch_scoped_updates(
        ctx,
        lambda rt, eff_now: _hostile_alerts.collect_hostile_fleet_alert_updates(ctx, rt, state=state, eff_now=eff_now),
        now_ts=now_ts,
    )


def notify_special_event_alerts(ctx: BridgeContext, *, event_calendar: object, now_ts: float | None = None) -> int:
    """Send at most one phone alert per non-rotation special event in `event_calendar`."""
    return _dispatch_scoped_updates(
        ctx,
        lambda rt, eff_now: _ev_alerts.collect_special_event_alert_updates(
            ctx, rt, event_calendar=event_calendar, eff_now=eff_now
        ),
        now_ts=now_ts,
    )


def notify_action_executed(ctx: BridgeContext, *, action_kind: str, now_ts: float | None = None) -> bool:
    """Update idle watchdog timestamp on executed live actions and send active recovery if alerted."""
    url, fmt = load_alert_webhook_config()
    configured = bool(url)
    rt = _get_rt(ctx)
    eff_now = _now_ts(rt, now_ts)
    cur_block = current_active_alert_block(ctx)
    op_paused = bool(ctx.bot_control.get("paused")) and cur_block is None

    recovery_msg: tuple[str, str] | None = None
    persist_snapshot: dict[str, object] | None = None
    with rt.lock:
        was_idle = rt.idle_alerted
        idle_base = rt.idle_started_ts or rt.last_activity_ts or eff_now
        rt.last_activity_ts = eff_now
        rt.idle_alerted = False
        rt.idle_started_ts = 0.0
        if was_idle and configured and not op_paused and cur_block is None:
            dur_str = format_alert_duration_hm(max(0.0, eff_now - idle_base))
            uni_label = resolve_alert_universe_label(ctx)
            utc_str = format_alert_utc_time(eff_now)
            kind_clean = bounded_api_str(action_kind or "action", default="action")[:48]
            recovery_msg = (
                "SpaceInvasion bot resumed (active again)",
                f"SpaceInvasion bot active again after {dur_str}: executed {kind_clean}. ({uni_label}, {utc_str})",
            )
            persist_snapshot = serialize_alert_runtime_state(rt)
            rt.last_persist_activity_ts = eff_now
            rt.has_persisted_state = True
        elif configured and (eff_now - rt.last_persist_activity_ts) >= 60.0:
            persist_snapshot = serialize_alert_runtime_state(rt)
            rt.last_persist_activity_ts = eff_now
            rt.has_persisted_state = True

    if persist_snapshot is not None:
        _persist_alerts_state(ctx, persist_snapshot, ts=eff_now)
    if recovery_msg is not None:
        _dispatch_message(ctx, rt, url=url, fmt=fmt, title=recovery_msg[0], message=recovery_msg[1])
        return True
    return False


def notify_operator_pause_state(
    ctx: BridgeContext,
    *,
    paused: bool,
    was_gated: bool = False,
    now_ts: float | None = None,
) -> int:
    """Synchronize alert state cleanly when the operator pauses or resumes via the console."""
    rt = _get_rt(ctx)
    eff_now = _now_ts(rt, now_ts)
    if paused:
        persist_snapshot: dict[str, object] | None = None
        with rt.lock:
            changed = rt.idle_alerted
            rt.idle_alerted = False
            rt.idle_started_ts = 0.0
            rt.was_op_paused = True
            if changed and rt.has_persisted_state:
                persist_snapshot = serialize_alert_runtime_state(rt)
        if persist_snapshot is not None:
            _persist_alerts_state(ctx, persist_snapshot, ts=eff_now)
        return 0
    with rt.lock:
        rt.was_op_paused = False
        if not was_gated:
            rt.last_activity_ts = eff_now
            rt.idle_alerted = False
            rt.idle_started_ts = 0.0
    return evaluate_operator_alerts(ctx, now_ts=eff_now)


def send_operator_alert_test(ctx: BridgeContext) -> dict[str, object]:
    """Send `"test alert from the SpaceInvasion bot"` synchronously and return status + error class."""
    url, fmt = load_alert_webhook_config()
    rt = _get_rt(ctx)
    if not url:
        return build_operator_alert_test_response(
            configured=False,
            fmt=fmt,
            sent=False,
            error=None,
            status=get_operator_alerts_status(ctx),
            message="Operator alert webhook is not configured (set SPACEINVASION_ALERT_WEBHOOK_URL).",
        )
    ok, err_cls = _dispatch_message(
        ctx,
        rt,
        url=url,
        fmt=fmt,
        title="SpaceInvasion bot test alert",
        message="test alert from the SpaceInvasion bot",
        sync_override=True,
    )
    msg_txt = f"Test alert sent via {fmt} webhook." if ok else f"Test alert failed ({err_cls or 'WebhookError'})."
    return build_operator_alert_test_response(
        configured=True, fmt=fmt, sent=bool(ok), error=err_cls, status=get_operator_alerts_status(ctx), message=msg_txt
    )


__all__ = [
    "OPERATOR_ALERTS_META_KEY",
    "SPEED_BONUS_AT_RISK_REPEAT_SECONDS",
    "OperatorAlertSenderFn",
    "bind_operator_alert_hooks",
    "evaluate_operator_alerts",
    "format_gate_speed_bonus_line",
    "get_operator_alerts_status",
    "hydrate_operator_alerts_state",
    "notify_action_executed",
    "notify_defense_battle_report",
    "notify_hostile_fleet_alerts",
    "notify_operator_pause_state",
    "notify_special_event_alerts",
    "notify_speed_bonus_state",
    "send_operator_alert_test",
    "wait_for_operator_alerts",
]
