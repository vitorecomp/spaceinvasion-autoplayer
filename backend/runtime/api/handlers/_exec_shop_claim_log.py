"""Telemetry formatting and PostgreSQL recording helpers for live `shop_claim_free` calls."""

from __future__ import annotations

import logging

from backend.core.notifications import ACTION_ABORTED_DEDUPE_WINDOW_SECONDS
from backend.parsing.shop_free import ShopBalanceSnapshot
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, sanitize_json_dict
from backend.session.client._missions_cleanup import MissionPageCleanupResult
from backend.session.client._shop_claim import ShopFreeClaimResult

_LOGGER = logging.getLogger(__name__)


def format_shop_claim_outcome_message(
    *,
    item: str,
    card_title: str,
    balances_before: ShopBalanceSnapshot | None,
    balances_after: ShopBalanceSnapshot | None,
    balance_unchanged: bool,
    claimed_or_gone: bool,
    tx_games: int,
    cleanup_res: MissionPageCleanupResult,
    post_err_str: str,
) -> tuple[str, str]:
    """Build `(severity, message)` highlighting any post-click error, balance change, or unverified switch."""
    label = card_title or item
    c_note = f"cleanup={cleanup_res.cleanup_method}, planet_switch_verified={cleanup_res.planet_switch_verified}"
    unverified = not cleanup_res.cleanup_ok or not cleanup_res.planet_switch_verified
    b_before = balances_before.as_dict() if balances_before is not None else {}
    b_after = balances_after.as_dict() if balances_after is not None else {}

    if post_err_str:
        if unverified:
            return "error", (
                f"CRITICAL: Claim click on '{label}' failed post-click ({post_err_str}); "
                f"cleanup/planet-switch UNVERIFIED ({c_note}: {cleanup_res.cleanup_error or 'failed'})!"
            )
        msg = f"CRITICAL: Claim click on '{label}' failed post-click ({post_err_str}); {c_note}."
        if cleanup_res.cleanup_error:
            msg = f"{msg} Cleanup detail: {cleanup_res.cleanup_error}"
        return "error", msg

    if not balance_unchanged:
        base = f"CRITICAL: Balance changed claiming '{label}'! before={b_before} after={b_after}; {c_note}"
        if unverified:
            return "error", f"{base}; cleanup/planet-switch UNVERIFIED ({cleanup_res.cleanup_error or 'failed'})!"
        return "error", f"{base}."

    if unverified:
        return "error", (
            f"CRITICAL: Claimed '{label}' (claimed_or_gone={claimed_or_gone}, transmitter_games={tx_games}), "
            f"cleanup/planet-switch UNVERIFIED ({c_note}: {cleanup_res.cleanup_error or 'failed'})!"
        )

    sw_s = (
        f" ({cleanup_res.probe_planet_from}->{cleanup_res.probe_planet_to}->{cleanup_res.final_planet_id})"
        if cleanup_res.probe_planet_to is not None
        else ""
    )
    msg = (
        f"Claimed '{label}' cleanly (claimed_or_gone={claimed_or_gone}, balance_unchanged=True, "
        f"transmitter_games={tx_games}, {c_note}{sw_s})."
    )
    return "info", msg


def record_shop_claim_telemetry(
    bridge: BrowserBridgeFacade,
    *,
    item: str,
    card_title: str,
    control_text: str,
    control_target: str,
    balances_before: ShopBalanceSnapshot | None,
    balances_after: ShopBalanceSnapshot | None,
    balance_unchanged: bool,
    claimed_or_gone: bool,
    confirm_handled: str,
    tx_games: int,
    received_items: list[str],
    raw_redacted_html: str,
    cleanup_res: MissionPageCleanupResult,
    severity: str,
    message: str,
    post_error: str,
) -> tuple[bool, int | None]:
    """Persist one append-only `SHOP_CLAIM_FREE` action row and one console notification."""
    ctx = bridge.ctx
    if ctx.db is None:
        return False, None
    label = card_title or item
    details = sanitize_json_dict(
        {
            "item": item,
            "card_title": label,
            "control_text": control_text,
            "control_target": control_target,
            "balances_before": balances_before.as_dict() if balances_before is not None else {},
            "balances_after": balances_after.as_dict() if balances_after is not None else {},
            "balance_unchanged": balance_unchanged,
            "claimed_or_gone": claimed_or_gone,
            "confirm_handled": confirm_handled,
            "received": {"transmitter_games": tx_games, "items": received_items},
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
            command="shop_claim_free",
            action={
                "kind": "SHOP_CLAIM_FREE",
                "priority": "P2",
                "target_name": label,
                "reason": f"Operator shop_claim_free {item}",
            },
            executed=True,
            dry_run=False,
            message=message,
            details=details,
        )
        action_recorded = True
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record SHOP_CLAIM_FREE action_history", exc_info=True)

    title = f"Free shop offer claimed: {label}" if severity == "info" else f"CRITICAL: Free shop claim alert ({label})"
    try:
        rec = ctx.db.create_or_bump_notification(
            title=title,
            message=message,
            severity=severity,
            category="shop_claim_free",
            action_kind="SHOP_CLAIM_FREE",
            target_name=label,
            dedupe_key=f"shop_claim_free:{item}:{severity}",
            details=details,
            status="read" if str(severity).strip().lower() == "info" else "unread",
            dedupe_window_seconds=ACTION_ABORTED_DEDUPE_WINDOW_SECONDS,
        )
        raw_nid = rec.get("id")
        if isinstance(raw_nid, int) and not isinstance(raw_nid, bool):
            notif_id = raw_nid
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record shop_claim_free console notification", exc_info=True)
    return action_recorded, notif_id


def new_claim_state_box(fallback_pid: int | None) -> dict[str, object]:
    """Initialize mutable state box consumed by live `finally:` shop-claim audit."""
    return {
        "raw_after_html": "",
        "preferred_pid": fallback_pid,
        "balances_before": None,
        "balances_after": None,
        "balance_unchanged": True,
        "claimed_or_gone": False,
        "confirm_handled": "none",
        "tx_games": 0,
        "received_items": [],
        "card_title": "",
        "control_text": "",
        "control_target": "",
        "raw_redacted_html": "",
        "cleanup_res": None,
        "action_recorded": False,
        "notification_id": None,
        "severity": "info",
        "message": "",
    }


def populate_box_from_claim_res(
    state_box: dict[str, object], claim_res: ShopFreeClaimResult, *, fallback_pid: int | None
) -> None:
    """Copy successful live `ShopFreeClaimResult` fields into `state_box` for `finally:` telemetry."""
    ctrl = claim_res.inspection.control
    state_box.update(
        {
            "raw_after_html": claim_res.after_html,
            "preferred_pid": claim_res.preferred_planet_id or fallback_pid,
            "balances_before": claim_res.balances_before,
            "balances_after": claim_res.balances_after,
            "balance_unchanged": bool(claim_res.balance_unchanged),
            "claimed_or_gone": bool(claim_res.claimed_or_gone),
            "confirm_handled": claim_res.confirm_handled,
            "tx_games": int(claim_res.received.transmitter_games),
            "received_items": list(claim_res.received.items),
            "card_title": claim_res.inspection.card_title,
            "control_text": ctrl.text if ctrl is not None else "",
            "control_target": ctrl.safe_target if ctrl is not None else "",
        }
    )


def build_live_shop_claim_response(
    claim_res: ShopFreeClaimResult,
    *,
    state_box: dict[str, object],
    final_cleanup: MissionPageCleanupResult,
) -> dict[str, object]:
    """Assemble final JSON payload for live `shop_claim_free(dry_run=False)` execution."""
    ctrl = claim_res.inspection.control
    all_ok = bool(claim_res.balance_unchanged and final_cleanup.cleanup_ok and final_cleanup.planet_switch_verified)
    return sanitize_json_dict(
        {
            "ok": all_ok,
            "command": "shop_claim_free",
            "item": claim_res.item,
            "dry_run": False,
            "executed": bool(claim_res.executed),
            "would_click": False,
            "card_title": claim_res.inspection.card_title,
            "contents": list(claim_res.inspection.contents),
            "end_time": claim_res.inspection.end_time,
            "control_text": ctrl.text if ctrl is not None else "",
            "control_target": ctrl.safe_target if ctrl is not None else "",
            "balances_before": claim_res.balances_before.as_dict(),
            "balances_after": claim_res.balances_after.as_dict(),
            "balance_unchanged": bool(claim_res.balance_unchanged),
            "claimed_or_gone": bool(claim_res.claimed_or_gone),
            "confirm_handled": claim_res.confirm_handled,
            "confirm_text": claim_res.confirm_text,
            "received": {
                "transmitter_games": int(claim_res.received.transmitter_games),
                "items": list(claim_res.received.items),
            },
            "raw_redacted_html": state_box["raw_redacted_html"],
            "cleanup_ok": final_cleanup.cleanup_ok,
            "cleanup_method": final_cleanup.cleanup_method,
            "planet_switch_verified": final_cleanup.planet_switch_verified,
            "cleanup_error": final_cleanup.cleanup_error,
            "warning": str(state_box["message"]) if not all_ok else "",
            "action_recorded": state_box["action_recorded"],
            "notification_id": state_box["notification_id"],
            "critical_alert": (not all_ok),
            "message": state_box["message"],
        }
    )


__all__ = [
    "build_live_shop_claim_response",
    "format_shop_claim_outcome_message",
    "new_claim_state_box",
    "populate_box_from_claim_res",
    "record_shop_claim_telemetry",
]
