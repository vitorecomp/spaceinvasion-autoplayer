"""Telemetry formatting and PostgreSQL recording helpers for `missions_inspect(open_card=...)`."""

from __future__ import annotations

import logging

from backend.core.notifications import ACTION_ABORTED_DEDUPE_WINDOW_SECONDS
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, sanitize_json_dict
from backend.session.client._missions_cleanup import MissionPageCleanupResult

_LOGGER = logging.getLogger(__name__)


def format_card_outcome_message(
    *,
    card_target: str,
    before_c: str,
    after_c: str,
    opened_det: bool,
    ctrl_count: int,
    cleanup_res: MissionPageCleanupResult,
    post_err_str: str,
) -> tuple[str, str]:
    """Build `(severity, message)` highlighting any post-click error, remaining overlay, or unverified switch."""
    ov_s = "" if cleanup_res.overlay_gone else ", overlay_gone=False"
    c_note = f"cleanup={cleanup_res.cleanup_method}, planet_switch_verified={cleanup_res.planet_switch_verified}{ov_s}"
    unhealthy = not cleanup_res.cleanup_ok or not cleanup_res.planet_switch_verified or not cleanup_res.overlay_gone
    if post_err_str:
        if unhealthy:
            return "error", (
                f"CRITICAL: Clicked {card_target!r}, post-click failed ({post_err_str}); "
                f"cleanup/planet-switch UNVERIFIED ({c_note}: {cleanup_res.cleanup_error or 'failed'})!"
            )
        msg = f"CRITICAL: Clicked {card_target!r}, post-click failed ({post_err_str}); {c_note}."
        if cleanup_res.cleanup_error:
            msg = f"{msg} Cleanup detail: {cleanup_res.cleanup_error}"
        return "error", msg
    if unhealthy:
        msg = (
            f"CRITICAL: Clicked {card_target!r} ({before_c or 'unknown'} -> {after_c or 'unknown'}), "
            f"cleanup/planet-switch UNVERIFIED ({c_note}: {cleanup_res.cleanup_error or 'failed'})!"
        )
        return "error", msg
    ctrl_s = f", controls={ctrl_count} (not clicked)" if ctrl_count else ""
    sw_s = (
        f" ({cleanup_res.probe_planet_from}->{cleanup_res.probe_planet_to}->{cleanup_res.final_planet_id})"
        if cleanup_res.probe_planet_to is not None
        else ""
    )
    msg = (
        f"Clicked daily card {card_target!r}; daily counter: {before_c or 'unknown'} -> "
        f"{after_c or 'unknown'}; opened={opened_det}{ctrl_s}; {c_note}{sw_s}."
    )
    return "info", msg


def record_card_probe_telemetry(
    bridge: BrowserBridgeFacade,
    *,
    card_target: str,
    before_counter: str,
    after_counter: str,
    opened_detected: bool,
    panel_changed: bool,
    confirm_count: int,
    raw_redacted_html: str,
    cleanup_res: MissionPageCleanupResult,
    severity: str,
    message: str,
    post_error: str,
    top_raw_redacted_html: str = "",
) -> tuple[bool, int | None]:
    """Persist one append-only `MISSIONS_INSPECT_CARD` action row and one console notification."""
    ctx = bridge.ctx
    if ctx.db is None:
        return False, None
    details = sanitize_json_dict(
        {
            "command": "missions_inspect",
            "open_card": card_target,
            "daily_counter_before": before_counter,
            "daily_counter_after": after_counter,
            "opened_detected": opened_detected,
            "panel_changed": panel_changed,
            "confirm_controls_count": confirm_count,
            "cleanup_ok": cleanup_res.cleanup_ok,
            "overlay_gone": cleanup_res.overlay_gone,
            "top_reloaded": cleanup_res.top_reloaded,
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
            "top_raw_redacted_html": top_raw_redacted_html,
        }
    )
    action_recorded = False
    notif_id: int | None = None
    try:
        ctx.db.record_action(
            source="operator",
            command="missions_inspect",
            action={
                "kind": "MISSIONS_INSPECT_CARD",
                "priority": "P2",
                "target_name": card_target,
                "reason": f"Operator missions_inspect open_card={card_target!r}",
            },
            executed=True,
            dry_run=False,
            message=message,
            details=details,
        )
        action_recorded = True
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record MISSIONS_INSPECT_CARD action_history", exc_info=True)
    title = (
        f"CRITICAL: Missions card cleanup/check alert ({card_target})"
        if severity == "error"
        else f"Missions card clicked: {card_target}"
    )
    try:
        rec = ctx.db.create_or_bump_notification(
            title=title,
            message=message,
            severity=severity,
            category="missions_inspect",
            action_kind="MISSIONS_INSPECT_CARD",
            target_name=card_target,
            dedupe_key=f"missions_inspect:open_card:{card_target}:{severity}",
            details=details,
            status="read" if str(severity).strip().lower() == "info" else "unread",
            dedupe_window_seconds=ACTION_ABORTED_DEDUPE_WINDOW_SECONDS,
        )
        raw_nid = rec.get("id")
        if isinstance(raw_nid, int) and not isinstance(raw_nid, bool):
            notif_id = raw_nid
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record missions_inspect console notification", exc_info=True)
    return action_recorded, notif_id


def build_card_response_payload(
    *,
    base_payload: dict[str, object],
    extra: dict[str, object],
    base_tokens: tuple[str, ...],
    new_tokens: tuple[str, ...],
    base_redacted_count: int,
    redacted_delta: int,
    state_box: dict[str, object],
) -> dict[str, object]:
    """Assemble final redacted `missions_inspect(open_card=...)` JSON payload."""
    final_cleanup = state_box["cleanup_res"]
    assert isinstance(final_cleanup, MissionPageCleanupResult)
    all_ok = bool(final_cleanup.cleanup_ok and final_cleanup.planet_switch_verified and final_cleanup.overlay_gone)
    return sanitize_json_dict(
        {
            **base_payload,
            **extra,
            "ok": all_ok,
            "redacted_tokens": sorted({*base_tokens, *new_tokens}),
            "redacted_count": base_redacted_count + redacted_delta,
            "panel_after_html": str(extra.get("panel_after_html") or base_payload["panel_html"]),
            "panel_after_text": str(extra.get("panel_after_text") or base_payload["panel_text"]),
            "raw_redacted_html": state_box["raw_redacted_html"],
            "top_raw_redacted_html": state_box["top_raw_redacted_html"],
            "cleanup_ok": final_cleanup.cleanup_ok,
            "overlay_gone": final_cleanup.overlay_gone,
            "cleanup_method": final_cleanup.cleanup_method,
            "planet_switch_verified": final_cleanup.planet_switch_verified,
            "cleanup_error": final_cleanup.cleanup_error,
            "warning": str(state_box["message"]) if not all_ok else "",
            "action_recorded": state_box["action_recorded"],
            "notification_id": state_box["notification_id"],
            "message": state_box["message"],
        }
    )


__all__ = ["build_card_response_payload", "format_card_outcome_message", "record_card_probe_telemetry"]
