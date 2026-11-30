"""Operator notification listing, lookup, acknowledgement, and bulk-dismiss `@command` handlers."""

from __future__ import annotations

from dataclasses import dataclass, field

from backend.db.repos.notifications import format_notification_code, parse_notification_id
from backend.runtime.api.handlers._bridge_proto import BridgeApiFacade
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._helpers import (
    bounded_api_str,
    parse_command_int,
    sanitize_json_dict,
)
from backend.runtime.bridge.universe_guard import (
    UNIVERSE_MISMATCH_NOTIFICATION_CODE,
    get_universe_mismatch,
    is_universe_mismatch_blocked,
    merge_universe_mismatch_notifications,
)

_VALID_LIST_STATUSES: frozenset[str] = frozenset({"active", "unread", "read", "dismissed", "history", "all"})


@dataclass(frozen=True)
class NotificationsListParams:
    """Parameters for listing persisted operator notifications."""

    limit: int = field(default=50, metadata={"bounds": FieldBounds(min_val=1, max_val=200)})
    status: str | None = field(
        default="active",
        metadata={
            "bounds": FieldBounds(
                strip=True,
                description="Status filter: 'active' (default), 'unread', 'read', 'dismissed'/'history', or 'all'",
            )
        },
    )


@dataclass(frozen=True)
class NotificationGetParams:
    """Parameters for fetching a single notification by numeric ID or `NTF-XXXX` code."""

    notification_id: int | str | None = None
    notification_code: str | None = None
    id: int | str | None = None


@dataclass(frozen=True)
class NotificationAckParams:
    """Parameters for acknowledging, dismissing, or adding a resolution note to a notification."""

    notification_id: int | str | None = None
    notification_code: str | None = None
    status: str | None = field(default="read", metadata={"bounds": FieldBounds(strip=True)})
    note: str | None = field(
        default=None,
        metadata={
            "bounds": FieldBounds(
                strip=True,
                max_len=500,
                description="Optional resolution note stored in details.resolution",
            )
        },
    )
    who: str | None = field(
        default=None,
        metadata={
            "bounds": FieldBounds(
                strip=True,
                max_len=64,
                description="Optional resolver identity stored in details.resolution (default 'operator')",
            )
        },
    )


@dataclass(frozen=True)
class NotificationsAckAllParams:
    """Parameters for acknowledging or dismissing active notifications in bulk."""

    status: str | None = field(default="read", metadata={"bounds": FieldBounds(strip=True)})
    scope: str | None = field(
        default="unread",
        metadata={
            "bounds": FieldBounds(
                strip=True,
                description="Rows targeted: 'unread' (default), 'read', or 'all' active rows",
            )
        },
    )
    note: str | None = field(
        default=None,
        metadata={
            "bounds": FieldBounds(
                strip=True,
                max_len=500,
                description="Optional bulk resolution note stored in details.resolution",
            )
        },
    )
    who: str | None = field(
        default=None,
        metadata={
            "bounds": FieldBounds(
                strip=True,
                max_len=64,
                description="Optional resolver identity stored in details.resolution (default 'operator')",
            )
        },
    )


def _handle_notifications_list(bridge: BridgeApiFacade, params: NotificationsListParams) -> dict[str, object]:
    """List persisted operator notifications (active by default) and current unread count."""
    n_status = bounded_api_str(params.status or "active", default="active").strip().lower()
    if n_status == "history":
        n_status = "dismissed"
    if n_status not in _VALID_LIST_STATUSES:
        raise ApiRequestError(
            "status must be 'active', 'unread', 'read', 'dismissed', 'history', or 'all'.",
            field="status",
        )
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
    """Acknowledge, dismiss, or re-mark a single notification, optionally recording `note`."""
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
        raise ApiRequestError("status must be 'read', 'dismissed', or 'unread'.", field="status")
    note_s = bounded_api_str(params.note, default="").strip() if params.note is not None else ""
    who_s = bounded_api_str(params.who, default="").strip() if params.who is not None else ""

    with bridge.ctx.state_lock:
        db = bridge.ctx.db
        if db is None:
            raise ApiRequestError("Database notifications are not configured.")
        updated_item = db.acknowledge_notification(
            int(nid),
            status=ack_st,
            note=note_s or None,
            who=who_s or None,
        )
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
    """Mark active notifications in `scope` (`unread`, `read`, `all`) as `read` or `dismissed`."""
    ack_st = bounded_api_str(params.status or "read", default="read").strip().lower()
    if ack_st not in ("read", "dismissed"):
        raise ApiRequestError("status must be 'read' or 'dismissed'.", field="status")
    scope_s = bounded_api_str(params.scope or "unread", default="unread").strip().lower()
    if scope_s not in ("unread", "read", "all"):
        raise ApiRequestError("scope must be 'unread', 'read', or 'all'.", field="scope")
    note_s = bounded_api_str(params.note, default="").strip() if params.note is not None else ""
    who_s = bounded_api_str(params.who, default="").strip() if params.who is not None else ""

    with bridge.ctx.state_lock:
        db = bridge.ctx.db
        changed = (
            0
            if (db is None or is_universe_mismatch_blocked(bridge.ctx))
            else int(
                db.acknowledge_all_notifications(
                    status=ack_st,
                    scope=scope_s,
                    note=note_s or None,
                    who=who_s or None,
                )
            )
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


def register_notification_handlers(registry: CommandRegistry[BridgeApiFacade]) -> None:
    """Register notification list/get/ack/ack_all API commands."""
    registry.command(
        "notifications_list",
        needs_browser=False,
        mutates=False,
        summary="List persisted operator notifications (active by default) and unread count.",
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
        summary="Acknowledge, dismiss, or annotate a single operator notification.",
        params=NotificationAckParams,
    )(_handle_notification_ack)
    registry.command(
        "notifications_ack_all",
        needs_browser=False,
        mutates=True,
        summary="Mark active notifications in scope ('unread', 'read', 'all') as read or dismissed.",
        params=NotificationsAckAllParams,
    )(_handle_notifications_ack_all)


__all__ = [
    "NotificationAckParams",
    "NotificationGetParams",
    "NotificationsAckAllParams",
    "NotificationsListParams",
    "register_notification_handlers",
]
