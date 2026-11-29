"""Telemetry formatting, serialization, and PostgreSQL recording helpers for `inventory_inspect`."""

from __future__ import annotations

import logging

from backend.core.notifications import ACTION_ABORTED_DEDUPE_WINDOW_SECONDS
from backend.parsing.inventory import (
    BonusInventoryPanelState,
    EcoOverviewTimers,
    InventoryItemRow,
    InventoryStockSection,
)
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, sanitize_json_dict
from backend.session.client._missions_cleanup import MissionPageCleanupResult

_LOGGER = logging.getLogger(__name__)


def serialize_eco_overview(eco: EcoOverviewTimers) -> dict[str, object]:
    """Serialize ``EcoOverviewTimers`` into a JSON-safe response dict."""
    return sanitize_json_dict(
        {
            "found": bool(eco.found),
            "global_time": eco.global_time,
            "prod_left": eco.prod_left,
            "event_left": eco.event_left,
            "raw_redacted_js": eco.raw_redacted_js,
        }
    )


def serialize_inventory_row(row: InventoryItemRow) -> dict[str, object]:
    """Serialize a parsed ``InventoryItemRow`` into a JSON-safe dict."""
    return sanitize_json_dict(
        {
            "kind": row.kind,
            "title": row.title,
            "factor": row.factor,
            "percent": row.percent,
            "hours": row.hours,
            "quantity": row.quantity,
            "timer_text": row.timer_text,
            "control_text": row.control_text,
            "control_target": row.control_target,
            "at_max": bool(row.at_max),
            "raw_cells": list(row.raw_cells),
        }
    )


def serialize_inventory_section(sec: InventoryStockSection) -> dict[str, object]:
    """Serialize an ``InventoryStockSection`` into a JSON-safe dict."""
    return sanitize_json_dict(
        {
            "kind": sec.kind,
            "heading": sec.heading,
            "capacity_used": sec.capacity_used,
            "capacity_max": sec.capacity_max,
            "capacity_text": sec.capacity_text,
            "empty_text": sec.empty_text,
            "rows": [serialize_inventory_row(r) for r in sec.rows],
        }
    )


def format_inventory_outcome_message(
    *,
    row_count: int,
    multi_count: int,
    alien_count: int,
    cleanup_res: MissionPageCleanupResult,
    post_err_str: str,
) -> tuple[str, str]:
    """Build `(severity, message)` highlighting any post-tab failure or unverified planet switch."""
    c_note = f"cleanup={cleanup_res.cleanup_method}, planet_switch_verified={cleanup_res.planet_switch_verified}"
    unverified = not cleanup_res.cleanup_ok or not cleanup_res.planet_switch_verified

    if post_err_str:
        if unverified:
            return "error", (
                f"CRITICAL: Bonus Inventory inspect failed ({post_err_str}); "
                f"cleanup/planet-switch UNVERIFIED ({c_note}: {cleanup_res.cleanup_error or 'failed'})!"
            )
        msg = f"CRITICAL: Bonus Inventory inspect failed ({post_err_str}); {c_note}."
        if cleanup_res.cleanup_error:
            msg = f"{msg} Cleanup detail: {cleanup_res.cleanup_error}"
        return "error", msg

    if unverified:
        return "error", (
            f"CRITICAL: Bonus Inventory read (rows={row_count}, multi_production={multi_count}, "
            f"alien_bonus={alien_count}), cleanup/planet-switch UNVERIFIED "
            f"({c_note}: {cleanup_res.cleanup_error or 'failed'})!"
        )

    sw_s = (
        f" ({cleanup_res.probe_planet_from}->{cleanup_res.probe_planet_to}->{cleanup_res.final_planet_id})"
        if cleanup_res.probe_planet_to is not None
        else ""
    )
    return "info", (
        f"Inspected Bonus Inventory cleanly (rows={row_count}, multi_production={multi_count}, "
        f"alien_bonus={alien_count}, {c_note}{sw_s})."
    )


def record_inventory_inspect_telemetry(
    bridge: BrowserBridgeFacade,
    *,
    parsed: BonusInventoryPanelState | None,
    redacted_count: int,
    raw_redacted_html: str,
    cleanup_res: MissionPageCleanupResult,
    severity: str,
    message: str,
    post_error: str,
) -> tuple[bool, int | None]:
    """Persist one append-only ``INVENTORY_INSPECT`` action row and one console notification."""
    ctx = bridge.ctx
    if ctx.db is None:
        return False, None

    eco_dict = serialize_eco_overview(parsed.eco_overview) if parsed is not None else {}
    multi_dict = serialize_inventory_section(parsed.multi_production_stock) if parsed is not None else {}
    alien_dict = serialize_inventory_section(parsed.alien_bonus_stock) if parsed is not None else {}
    row_cnt = len(parsed.rows) if parsed is not None else 0
    multi_cnt = len(parsed.multi_production_stock.rows) if parsed is not None else 0
    alien_cnt = len(parsed.alien_bonus_stock.rows) if parsed is not None else 0

    details = sanitize_json_dict(
        {
            "action": "internalEconomy",
            "tab": "Bonus Inventory",
            "target_id": "setting-multi",
            "row_count": row_cnt,
            "multi_production_count": multi_cnt,
            "alien_bonus_count": alien_cnt,
            "redacted_count": int(redacted_count),
            "eco_overview": eco_dict,
            "multi_production_stock": multi_dict,
            "alien_bonus_stock": alien_dict,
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
            command="inventory_inspect",
            action={
                "kind": "INVENTORY_INSPECT",
                "priority": "P2",
                "target_name": "Bonus Inventory",
                "reason": "Operator inventory_inspect (read-only #setting-multi)",
            },
            executed=True,
            dry_run=False,
            message=message,
            details=details,
        )
        action_recorded = True
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record INVENTORY_INSPECT action_history", exc_info=True)

    title = "Bonus Inventory inspected" if severity == "info" else "CRITICAL: Bonus Inventory inspect alert"
    try:
        rec = ctx.db.create_or_bump_notification(
            title=title,
            message=message,
            severity=severity,
            category="inventory_inspect",
            action_kind="INVENTORY_INSPECT",
            target_name="Bonus Inventory",
            dedupe_key=f"inventory_inspect:{severity}",
            details=details,
            status="read" if str(severity).strip().lower() == "info" else "unread",
            dedupe_window_seconds=ACTION_ABORTED_DEDUPE_WINDOW_SECONDS,
        )
        raw_nid = rec.get("id")
        if isinstance(raw_nid, int) and not isinstance(raw_nid, bool):
            notif_id = raw_nid
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record inventory_inspect console notification", exc_info=True)

    return action_recorded, notif_id


def build_inventory_inspect_response(
    *,
    parsed: BonusInventoryPanelState,
    html_bytes: int,
    panel_html: str,
    panel_text: str,
    redacted_tokens: list[str],
    redacted_count: int,
    raw_redacted_html: str,
    cleanup_res: MissionPageCleanupResult,
    state_box: dict[str, object],
) -> dict[str, object]:
    """Assemble final JSON payload matching ``InventoryInspectPayload``."""
    all_ok = bool(cleanup_res.cleanup_ok and cleanup_res.planet_switch_verified)
    msg = str(state_box["message"] or "")
    return sanitize_json_dict(
        {
            "ok": all_ok,
            "command": "inventory_inspect",
            "action": "internalEconomy",
            "tab": "Bonus Inventory",
            "html_bytes": int(html_bytes),
            "panel_html": panel_html,
            "panel_text": panel_text,
            "redacted_tokens": redacted_tokens,
            "redacted_count": int(redacted_count),
            "eco_overview": serialize_eco_overview(parsed.eco_overview),
            "multi_production_stock": serialize_inventory_section(parsed.multi_production_stock),
            "alien_bonus_stock": serialize_inventory_section(parsed.alien_bonus_stock),
            "rows": [serialize_inventory_row(r) for r in parsed.rows],
            "raw_redacted_html": raw_redacted_html,
            "cleanup_ok": cleanup_res.cleanup_ok,
            "cleanup_method": cleanup_res.cleanup_method,
            "planet_switch_verified": cleanup_res.planet_switch_verified,
            "cleanup_error": cleanup_res.cleanup_error,
            "warning": msg if not all_ok else "",
            "critical_alert": (not all_ok),
            "action_recorded": state_box["action_recorded"],
            "notification_id": state_box["notification_id"],
            "message": msg,
        }
    )


__all__ = [
    "build_inventory_inspect_response",
    "format_inventory_outcome_message",
    "record_inventory_inspect_telemetry",
    "serialize_eco_overview",
    "serialize_inventory_row",
    "serialize_inventory_section",
]
