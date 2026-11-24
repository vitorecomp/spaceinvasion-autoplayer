"""Shared manual gate pause, login prompt resolution, and notification ack helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging

from backend.core.redaction import redact_text
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_int
from backend.runtime.bridge._ledgers_plan_eval import EVENT_GATE_DETECTED, record_runtime_event
from backend.runtime.bridge.operator_alerts import evaluate_operator_alerts
from backend.runtime.postgres_ctl import get_process_env

_LOGGER = logging.getLogger(__name__)


def resolve_login_gate_message(ctx: BridgeContext, exc: BaseException | str) -> str:
    """Build a concise, redacted operator prompt asking them to log in / join universe and Resume."""
    env_uni = str(get_process_env().get("SPACEINVASION_UNIVERSE", "") or "").strip()
    acct = str(ctx.account or "").strip()
    target = env_uni or (acct if acct and acct.lower() != "default" else "")
    prefix = (
        f"Log in / join universe {redact_text(target)} in the browser, then Resume."
        if target
        else "Log in / join universe in the browser, then Resume."
    )
    detail = redact_text(bounded_api_str(exc, default="")).strip()
    if detail and "log in" not in detail.lower() and "join universe" not in detail.lower():
        return bounded_api_str(f"{prefix} ({detail})", default=prefix)
    return prefix


def record_gate_pause(
    ctx: BridgeContext,
    persist_fn: Callable[[], None],
    *,
    flag_key: str,
    msg_key: str,
    message: str,
    title: str,
    help_prompt: str,
    severity: str,
    category: str,
    action_kind: str,
    dedupe_key: str,
) -> None:
    """Set paused + gate flag in `bot_control`, persist runtime state, and emit one UI notification."""
    already_blocked = bool(ctx.bot_control.get(flag_key))
    ctx.bot_control["paused"] = True
    ctx.bot_control[flag_key] = True
    ctx.bot_control[msg_key] = message
    db = ctx.db
    if not already_blocked and db is not None:
        try:
            db.create_or_bump_notification(
                title=title,
                message=message,
                help_prompt=help_prompt,
                severity=severity,
                category=category,
                action_kind=action_kind,
                dedupe_key=dedupe_key,
            )
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to persist %s notification", category, exc_info=True)
    if not already_blocked:
        record_runtime_event(ctx, EVENT_GATE_DETECTED, message=message)
        persist_fn()
    evaluate_operator_alerts(ctx)


def ack_gate_notifications_locked(
    db: RuntimeDatabaseGateway | None,
    *,
    dedupe_keys: tuple[str, ...],
    categories: tuple[str, ...],
) -> None:
    """Acknowledge unread notifications matching any of `dedupe_keys` or `categories`."""
    if db is None:
        return
    try:
        for item in db.get_notifications(status="unread", limit=50):
            if not isinstance(item, Mapping):
                continue
            if item.get("dedupe_key") in dedupe_keys or item.get("category") in categories:
                nid = safe_api_int(item.get("id"), 0)
                if nid > 0:
                    db.acknowledge_notification(nid)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to acknowledge gate notifications", exc_info=True)
