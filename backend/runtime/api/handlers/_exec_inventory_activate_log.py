"""Telemetry formatting and PostgreSQL recording helpers for ``inventory_activate``."""

from __future__ import annotations

import logging

from backend.parsing._inventory_timers import EcoOverviewTimers
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._exec_inventory_log import serialize_eco_overview, serialize_inventory_row
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, sanitize_json_dict
from backend.session.client._inventory_activate import InventoryActivateResult
from backend.session.client._missions_cleanup import MissionPageCleanupResult

_LOGGER = logging.getLogger(__name__)


def format_inventory_activate_outcome_message(
    *,
    label: str,
    consumed: bool,
    timer_started: bool,
    count_before: int | None,
    count_after: int | None,
    cleanup_res: MissionPageCleanupResult,
    post_err_str: str,
) -> tuple[str, str]:
    """Build ``(severity, message)`` highlighting any post-click failure or unverified planet switch."""
    c_note = f"cleanup={cleanup_res.cleanup_method}, planet_switch_verified={cleanup_res.planet_switch_verified}"
    unverified = not cleanup_res.cleanup_ok or not cleanup_res.planet_switch_verified

    if post_err_str:
        if unverified:
            return "error", (
                f"CRITICAL: Activation click on '{label}' failed post-click ({post_err_str}); "
                f"cleanup/planet-switch UNVERIFIED ({c_note}: {cleanup_res.cleanup_error or 'failed'})!"
            )
        msg = f"CRITICAL: Activation click on '{label}' failed post-click ({post_err_str}); {c_note}."
        if cleanup_res.cleanup_error:
            msg = f"{msg} Cleanup detail: {cleanup_res.cleanup_error}"
        return "error", msg

    if unverified:
        return "error", (
            f"CRITICAL: Activated '{label}' (consumed={consumed}, timer_started={timer_started}, "
            f"count {count_before}->{count_after}), cleanup/planet-switch UNVERIFIED "
            f"({c_note}: {cleanup_res.cleanup_error or 'failed'})!"
        )

    sw_s = (
        f" ({cleanup_res.probe_planet_from}->{cleanup_res.probe_planet_to}->{cleanup_res.final_planet_id})"
        if cleanup_res.probe_planet_to is not None
        else ""
    )
    return "info", (
        f"Activated '{label}' cleanly (consumed={consumed}, timer_started={timer_started}, "
        f"count {count_before}->{count_after}, {c_note}{sw_s})."
    )


def record_inventory_activate_telemetry(
    bridge: BrowserBridgeFacade,
    *,
    item: str,
    matched_title: str,
    control_text: str,
    control_target: str,
    action_param: str,
    count_before: int | None,
    count_after: int | None,
    consumed: bool,
    timer_started: bool,
    confirm_handled: str,
    eco_before: EcoOverviewTimers | None,
    eco_after: EcoOverviewTimers | None,
    raw_redacted_html: str,
    cleanup_res: MissionPageCleanupResult,
    severity: str,
    message: str,
    post_error: str,
) -> tuple[bool, int | None]:
    """Persist one append-only ``INVENTORY_ACTIVATE`` action row and one console notification."""
    ctx = bridge.ctx
    if ctx.db is None:
        return False, None
    label = matched_title or item
    details = sanitize_json_dict(
        {
            "item": item,
            "matched_title": label,
            "control_text": control_text,
            "control_target": control_target,
            "action_param": action_param,
            "count_before": count_before,
            "count_after": count_after,
            "consumed_or_decremented": consumed,
            "timer_started": timer_started,
            "activated_or_changed": bool(consumed or timer_started),
            "confirm_handled": confirm_handled,
            "eco_overview_before": serialize_eco_overview(eco_before) if eco_before is not None else {},
            "eco_overview_after": serialize_eco_overview(eco_after) if eco_after is not None else {},
            "cleanup_ok": cleanup_res.cleanup_ok,
            "cleanup_method": cleanup_res.cleanup_method,
            "dialog_closed": cleanup_res.dialog_closed,
            "frame_reloaded": cleanup_res.frame_reloaded,
            "planet_switch_verified": cleanup_res.planet_switch_verified,
            "planet_options_count": cleanup_res.planet_options_count,
            "probe_planet_from": cleanup_res.probe_planet_from,
            "probe_planet_to": cleanup_res.probe_planet_to,
            "final_planet_id": cleanup_res.final_planet_id,
            "cleanup_error": cleanup_res.cleanup_error,
            "post_error": post_error,
            "raw_redacted_html": raw_redacted_html,
        }
    )

    action_recorded = False
    notif_id: int | None = None
    try:
        ctx.db.record_action(
            source="operator",
            command="inventory_activate",
            action={
                "kind": "INVENTORY_ACTIVATE",
                "priority": "P2",
                "target_name": label,
                "reason": f"Operator inventory_activate {item}",
            },
            executed=True,
            dry_run=False,
            message=message,
            details=details,
        )
        action_recorded = True
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record INVENTORY_ACTIVATE action_history", exc_info=True)

    title = (
        f"Bonus Inventory activated: {label}" if severity == "info" else f"CRITICAL: Bonus Inventory alert ({label})"
    )
    dedupe = f"inventory_activate:{action_param or label}:{severity}"
    try:
        rec = ctx.db.create_or_bump_notification(
            title=title,
            message=message,
            severity=severity,
            category="inventory_activate",
            action_kind="INVENTORY_ACTIVATE",
            target_name=label,
            dedupe_key=dedupe,
            details=details,
        )
        raw_nid = rec.get("id")
        if isinstance(raw_nid, int) and not isinstance(raw_nid, bool):
            notif_id = raw_nid
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record inventory_activate console notification", exc_info=True)

    return action_recorded, notif_id


def new_activate_state_box(item: str, fallback_pid: int | None) -> dict[str, object]:
    """Initialize mutable state box consumed by live ``finally:`` inventory_activate audit."""
    return {
        "raw_after_html": "",
        "preferred_pid": fallback_pid,
        "matched_title": item,
        "control_text": "",
        "control_target": "",
        "action_param": "",
        "count_before": None,
        "count_after": None,
        "consumed": False,
        "timer_started": False,
        "confirm_handled": "none",
        "eco_before": None,
        "eco_after": None,
        "raw_redacted_html": "",
        "cleanup_res": None,
        "action_recorded": False,
        "notification_id": None,
        "severity": "info",
        "message": "",
    }


def populate_box_from_activate_res(
    state_box: dict[str, object], res: InventoryActivateResult, *, fallback_pid: int | None
) -> None:
    """Copy successful live ``InventoryActivateResult`` fields into ``state_box`` for ``finally:`` telemetry."""
    state_box.update(
        {
            "raw_after_html": res.after_html,
            "preferred_pid": res.preferred_planet_id or fallback_pid,
            "matched_title": res.matched_row.title,
            "control_text": res.control_text,
            "control_target": res.control_target,
            "action_param": res.action_param,
            "count_before": res.count_before,
            "count_after": res.count_after,
            "consumed": bool(res.consumed_or_decremented),
            "timer_started": bool(res.timer_started),
            "confirm_handled": res.confirm_handled,
            "eco_before": res.eco_before,
            "eco_after": res.eco_after,
        }
    )


def build_dry_run_activate_response(res: InventoryActivateResult) -> dict[str, object]:
    """Build zero-click dry-run JSON payload for ``inventory_activate``."""
    msg = f"Dry run: would click {res.control_text!r} ({res.action_param or res.control_target}) on '{res.matched_row.title}'."
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "inventory_activate",
            "item": res.item,
            "dry_run": True,
            "executed": False,
            "would_click": True,
            "matched_row": serialize_inventory_row(res.matched_row),
            "control_text": res.control_text,
            "control_target": res.control_target,
            "action_param": res.action_param,
            "count_before": res.count_before,
            "count_after": None,
            "consumed_or_decremented": False,
            "timer_started": False,
            "activated_or_changed": False,
            "confirm_handled": "none",
            "confirm_text": "",
            "eco_overview_before": serialize_eco_overview(res.eco_before),
            "eco_overview_after": None,
            "action_recorded": False,
            "notification_id": None,
            "critical_alert": False,
            "message": msg,
        }
    )


def build_live_activate_response(
    res: InventoryActivateResult,
    *,
    state_box: dict[str, object],
    final_cleanup: MissionPageCleanupResult,
) -> dict[str, object]:
    """Build final JSON payload for live ``inventory_activate(dry_run=False)`` execution."""
    all_ok = bool(final_cleanup.cleanup_ok and final_cleanup.planet_switch_verified)
    return sanitize_json_dict(
        {
            "ok": all_ok,
            "command": "inventory_activate",
            "item": res.item,
            "dry_run": False,
            "executed": bool(res.executed),
            "would_click": False,
            "matched_row": serialize_inventory_row(res.matched_row),
            "control_text": res.control_text,
            "control_target": res.control_target,
            "action_param": res.action_param,
            "count_before": res.count_before,
            "count_after": res.count_after,
            "consumed_or_decremented": bool(res.consumed_or_decremented),
            "timer_started": bool(res.timer_started),
            "activated_or_changed": bool(res.consumed_or_decremented or res.timer_started),
            "confirm_handled": res.confirm_handled,
            "confirm_text": res.confirm_text,
            "eco_overview_before": serialize_eco_overview(res.eco_before),
            "eco_overview_after": serialize_eco_overview(res.eco_after),
            "raw_redacted_html": state_box["raw_redacted_html"],
            "cleanup_ok": final_cleanup.cleanup_ok,
            "cleanup_method": final_cleanup.cleanup_method,
            "planet_switch_verified": final_cleanup.planet_switch_verified,
            "cleanup_error": final_cleanup.cleanup_error,
            "warning": str(state_box["message"]) if not all_ok else "",
            "critical_alert": (not all_ok),
            "action_recorded": state_box["action_recorded"],
            "notification_id": state_box["notification_id"],
            "message": state_box["message"],
        }
    )


__all__ = [
    "build_dry_run_activate_response",
    "build_live_activate_response",
    "format_inventory_activate_outcome_message",
    "new_activate_state_box",
    "populate_box_from_activate_res",
    "record_inventory_activate_telemetry",
]
