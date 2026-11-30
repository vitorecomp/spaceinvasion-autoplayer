"""Non-browser bot control and operator notification `@command` handlers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

from backend.db.repos.notifications import format_notification_code, parse_notification_id
from backend.runtime.api.handlers._bridge_proto import BridgeApiFacade
from backend.runtime.api.handlers._browser_restart import RestartBrowserParams as RestartBrowserParams
from backend.runtime.api.handlers._browser_restart import register_browser_restart_handlers
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._commander_flow import record_commander_telemetry_for_ctx
from backend.runtime.bridge._fresh_login import clear_fresh_login_attempt_latch
from backend.runtime.bridge._helpers import (
    bounded_api_str,
    parse_command_int,
    sanitize_json_dict,
)
from backend.runtime.bridge._ledgers_plan_eval import (
    EVENT_BOT_PAUSED,
    EVENT_BOT_RESUMED,
    EVENT_GATE_CLEARED,
    record_runtime_event,
)
from backend.runtime.bridge._lifecycle_gates import clear_gate_resuming, mark_gate_resuming
from backend.runtime.bridge._resume_safe import (
    activate_stale_resume_on_event,
    complete_stale_resume_observe_tick,
    maybe_trigger_stale_ai_replan_at_resume,
)
from backend.runtime.bridge.operator_alerts import notify_operator_pause_state, send_operator_alert_test
from backend.runtime.bridge.universe_guard import (
    UNIVERSE_MISMATCH_NOTIFICATION_CODE,
    get_universe_mismatch,
    is_universe_mismatch_blocked,
    merge_universe_mismatch_notifications,
)


class _UnsetType:
    """Deterministic sentinel distinguishing omitted JSON keys from explicit `null`."""

    def __repr__(self) -> str:
        return "UNSET"


_UNSET: Final[_UnsetType] = _UnsetType()


@dataclass(frozen=True)
class BotControlParams:
    """Parameters for the `bot_control` pause/resume and mode-override command."""

    paused: bool | _UnsetType = _UNSET
    action: str | None = field(
        default=None,
        metadata={"bounds": FieldBounds(strip=True, description="Optional 'pause' or 'resume' action")},
    )
    mode_override: str | None | _UnsetType = _UNSET


@dataclass(frozen=True)
class NotificationsListParams:
    """Parameters for listing persisted operator notifications."""

    limit: int = field(default=50, metadata={"bounds": FieldBounds(min_val=1, max_val=200)})
    status: str | None = field(default="all", metadata={"bounds": FieldBounds(strip=True)})


@dataclass(frozen=True)
class NotificationGetParams:
    """Parameters for fetching a single notification by numeric ID or `NTF-XXXX` code."""

    notification_id: int | str | None = None
    notification_code: str | None = None
    id: int | str | None = None


@dataclass(frozen=True)
class NotificationAckParams:
    """Parameters for acknowledging or updating a single notification's status."""

    notification_id: int | str | None = None
    notification_code: str | None = None
    status: str | None = field(default="read", metadata={"bounds": FieldBounds(strip=True)})


@dataclass(frozen=True)
class NotificationsAckAllParams:
    """Parameters for acknowledging all active notifications."""

    status: str | None = field(default="read", metadata={"bounds": FieldBounds(strip=True)})


@dataclass(frozen=True)
class OperatorAlertTestParams:
    """Parameters for sending a test webhook alert."""


@dataclass(frozen=True)
class CommanderTelemetryParams:
    """Parameters for reporting Commander wake timer and sweep-deferred tick telemetry."""

    wake_seconds: float | None = field(
        default=None,
        metadata={"bounds": FieldBounds(min_val=0.0, max_val=86400.0, description="Seconds until next wake")},
    )
    wake_reason: str = field(
        default="",
        metadata={"bounds": FieldBounds(strip=True, description="Human-readable wake reason")},
    )
    sweep_deferred: bool = False


def _resolve_paused_override(params: BotControlParams) -> bool | None:
    paused_in: bool | None = None
    if params.action is not None:
        act = params.action.strip().lower()
        if act == "pause":
            paused_in = True
        elif act == "resume":
            paused_in = False
        elif act:
            raise ApiRequestError("action must be 'pause' or 'resume'.", field="action")
    if params.paused is not _UNSET:
        paused_in = bool(params.paused)
    return paused_in


def _handle_bot_control(bridge: BridgeApiFacade, params: BotControlParams) -> dict[str, object]:
    """Pause/resume automation, clear CAPTCHA gates on resume, or toggle mode override."""
    paused_in = _resolve_paused_override(params)
    mode_ov = params.mode_override
    if mode_ov is not _UNSET and mode_ov not in (None, "live", "dry-run"):
        raise ApiRequestError("mode_override must be null, 'live', or 'dry-run'.", field="mode_override")

    with bridge.ctx.state_lock:
        mismatch_info = get_universe_mismatch(bridge.ctx)
        if mismatch_info is not None:
            if paused_in is False:
                mismatch_msg = str(mismatch_info.get("message") or "Database universe mismatch active.")
                raise ApiRequestError(
                    f"{mismatch_msg} Automation can only resume after restarting with a matching database.",
                    field="paused",
                )
            bridge.ctx.bot_control["paused"] = True
            bridge.ctx.bot_control["captcha_blocked"] = True
            bridge.ctx.bot_control["universe_mismatch_blocked"] = True
            ctrl_copy = dict(bridge.ctx.bot_control)
            was_paused = True
            was_gated = True
        else:
            was_paused = bool(bridge.ctx.bot_control.get("paused"))
            was_gated = bool(bridge.ctx.bot_control.get("captcha_blocked")) or bool(
                bridge.ctx.bot_control.get("login_blocked")
            )
            if paused_in is not None:
                bridge.ctx.bot_control["paused"] = paused_in
                if paused_in:
                    clear_gate_resuming(bridge.ctx, clear_fast_resume=True, clear_deferred_syncs=True)
                    bridge.ctx.sweep_wake_event.set()
                else:
                    bridge.ctx.bot_control["captcha_blocked"] = False
                    bridge.ctx.bot_control["captcha_message"] = None
                    bridge.ctx.bot_control.pop("login_blocked", None)
                    bridge.ctx.bot_control.pop("login_message", None)
                    if was_gated:
                        mark_gate_resuming(bridge.ctx)
                    if was_paused or was_gated:
                        activate_stale_resume_on_event(bridge.ctx, trigger="bot_resumed")
                    bridge.lifecycle.ack_captcha_notifications_locked()
                    bridge.lifecycle.ack_login_notifications_locked()
                    clear_fresh_login_attempt_latch(bridge.ctx)
                    bridge.ctx.invalidate_dashboard_cache()
            if mode_ov is not _UNSET:
                bridge.ctx.bot_control["mode_override"] = mode_ov
            bridge.lifecycle.persist_runtime_state()
            ctrl_copy = dict(bridge.ctx.bot_control)

    if mismatch_info is None:
        if paused_in is not None and paused_in != was_paused:
            record_runtime_event(bridge.ctx, EVENT_BOT_PAUSED if paused_in else EVENT_BOT_RESUMED, source="api")
        if paused_in is False and was_gated:
            record_runtime_event(bridge.ctx, EVENT_GATE_CLEARED, source="api")
        if paused_in is False and (was_paused or was_gated):
            maybe_trigger_stale_ai_replan_at_resume(
                bridge.ctx,
                evaluate_gate_fn=bridge.evaluate_ai_planner_gate_locked,
                start_ai_fn=bridge.start_ai_planner_job,
            )
        if paused_in is not None:
            notify_operator_pause_state(bridge.ctx, paused=paused_in, was_gated=was_gated)
    bridge.publish_bot_control_snapshot()
    return sanitize_json_dict({"ok": True, "command": "bot_control", "bot_control": ctrl_copy})


def _handle_notifications_list(bridge: BridgeApiFacade, params: NotificationsListParams) -> dict[str, object]:
    """List persisted operator notifications and current unread count."""
    n_status = bounded_api_str(params.status or "all", default="all").strip().lower()
    with bridge.ctx.state_lock:
        db = bridge.ctx.db
        raw_items: list[dict[str, object]] = (
            [dict(row) for row in db.get_notifications(status=n_status, limit=params.limit)] if db is not None else []
        )
        raw_unread = int(db.unread_notification_count()) if db is not None else 0
        items, unread_cnt = merge_universe_mismatch_notifications(
            bridge.ctx, raw_items, raw_unread, status=n_status, limit=params.limit
        )
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "notifications_list",
            "unread_count": unread_cnt,
            "items": items,
        }
    )


def _handle_notification_get(bridge: BridgeApiFacade, params: NotificationGetParams) -> dict[str, object]:
    """Fetch a single notification by numeric ID or `NTF-XXXX` code."""
    raw_nid: object = (
        params.notification_id
        if params.notification_id is not None
        else (params.notification_code if params.notification_code is not None else params.id)
    )
    parsed_nid = parse_notification_id(raw_nid if isinstance(raw_nid, (int, str)) else None)
    if parsed_nid is None:
        raise ApiRequestError("'notification_get' requires a valid 'notification_id' (e.g. 42 or 'NTF-0042').")

    with bridge.ctx.state_lock:
        db = bridge.ctx.db
        if db is None:
            raise ApiRequestError("Database notifications are not configured.")
        found_item = db.get_notification(parsed_nid)
        if found_item is None:
            raise ApiRequestError(f"Notification {format_notification_code(parsed_nid)} not found.")
    return sanitize_json_dict({"ok": True, "command": "notification_get", "item": found_item})


def _handle_notification_ack(bridge: BridgeApiFacade, params: NotificationAckParams) -> dict[str, object]:
    """Acknowledge, dismiss, or re-mark a single notification as unread."""
    raw_ack_nid: object = params.notification_id if params.notification_id is not None else params.notification_code
    if (
        isinstance(raw_ack_nid, str) and raw_ack_nid.strip().upper() == UNIVERSE_MISMATCH_NOTIFICATION_CODE
    ) or is_universe_mismatch_blocked(bridge.ctx):
        mismatch = get_universe_mismatch(bridge.ctx)
        if mismatch is not None:
            raise ApiRequestError(
                f"{mismatch.get('message') or 'Database universe mismatch active.'} "
                "Database writes are disabled until restart with a matching database."
            )
    nid = (
        parse_notification_id(raw_ack_nid)
        if isinstance(raw_ack_nid, str)
        else parse_command_int("notification_id", raw_ack_nid, min_val=1, max_val=2**62)
    )
    if nid is None:
        raise ApiRequestError("'notification_id' must be a positive integer or code like 'NTF-0042'.")

    ack_st = bounded_api_str(params.status or "read", default="read").strip().lower()
    if ack_st not in ("read", "dismissed", "unread"):
        raise ApiRequestError("status must be 'read', 'dismissed', or 'unread'.")

    with bridge.ctx.state_lock:
        db = bridge.ctx.db
        if db is None:
            raise ApiRequestError("Database notifications are not configured.")
        updated_item = db.acknowledge_notification(int(nid), status=ack_st)
        if updated_item is None:
            raise ApiRequestError(f"Notification #{nid} not found.")
        summary = bridge.lifecycle.get_notifications_summary_locked()

    bridge.publish_section_snapshot({"notifications": summary})
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "notification_ack",
            "item": updated_item,
            "notifications": summary,
        }
    )


def _handle_notifications_ack_all(bridge: BridgeApiFacade, params: NotificationsAckAllParams) -> dict[str, object]:
    """Mark all active notifications as `read` or `dismissed`."""
    ack_st = bounded_api_str(params.status or "read", default="read").strip().lower()
    if ack_st not in ("read", "dismissed"):
        raise ApiRequestError("status must be 'read' or 'dismissed'.")

    with bridge.ctx.state_lock:
        db = bridge.ctx.db
        changed = (
            0
            if (db is None or is_universe_mismatch_blocked(bridge.ctx))
            else int(db.acknowledge_all_notifications(status=ack_st))
        )
        summary = bridge.lifecycle.get_notifications_summary_locked()

    bridge.publish_section_snapshot({"notifications": summary})
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "notifications_ack_all",
            "updated_count": changed,
            "notifications": summary,
        }
    )


def _handle_operator_alert_test(
    bridge: BridgeApiFacade,
    _params: OperatorAlertTestParams,
) -> dict[str, object]:
    """Send `"test alert from the SpaceInvasion bot"` to the configured operator webhook."""
    res = send_operator_alert_test(bridge.ctx)
    bridge.publish_snapshot()
    return sanitize_json_dict(res)


def _handle_commander_telemetry(
    bridge: BridgeApiFacade,
    params: CommanderTelemetryParams,
) -> dict[str, object]:
    """Record live Commander wake schedule and optional sweep-deferred tick count without Chrome lock."""
    flow = record_commander_telemetry_for_ctx(
        bridge.ctx,
        wake_seconds=params.wake_seconds,
        wake_reason=params.wake_reason,
        sweep_deferred=bool(params.sweep_deferred),
    )
    complete_stale_resume_observe_tick(bridge.ctx)
    bridge.ctx.snapshot_dirty = True
    return sanitize_json_dict({"ok": True, "command": "commander_telemetry", "commander_flow": flow})


def register_bot_control_handlers(registry: CommandRegistry[BridgeApiFacade]) -> None:
    """Register all non-browser bot-control, notification, and operator-alert commands."""
    registry.command(
        "bot_control",
        needs_browser=False,
        mutates=True,
        summary="Pause/resume automation, clear CAPTCHA gates on resume, or update mode_override.",
        params=BotControlParams,
    )(_handle_bot_control)
    registry.command(
        "notifications_list",
        needs_browser=False,
        mutates=False,
        summary="List persisted operator notifications and current unread count.",
        params=NotificationsListParams,
    )(_handle_notifications_list)
    registry.command(
        "notification_get",
        needs_browser=False,
        mutates=False,
        summary="Fetch a single operator notification by numeric ID or NTF-XXXX code.",
        params=NotificationGetParams,
    )(_handle_notification_get)
    registry.command(
        "notification_ack",
        needs_browser=False,
        mutates=True,
        summary="Acknowledge, dismiss, or re-mark a single operator notification.",
        params=NotificationAckParams,
    )(_handle_notification_ack)
    registry.command(
        "notifications_ack_all",
        needs_browser=False,
        mutates=True,
        summary="Mark all active operator notifications as read or dismissed.",
        params=NotificationsAckAllParams,
    )(_handle_notifications_ack_all)
    registry.command(
        "operator_alert_test",
        needs_browser=False,
        mutates=False,
        summary="Send a test alert to the configured operator webhook without blocking Chrome.",
        params=OperatorAlertTestParams,
    )(_handle_operator_alert_test)
    registry.command(
        "commander_telemetry",
        needs_browser=False,
        mutates=False,
        summary="Record live Commander wake schedule and sweep-deferred tick events without Chrome lock.",
        params=CommanderTelemetryParams,
    )(_handle_commander_telemetry)
    register_browser_restart_handlers(registry)
