"""Telemetry, notification, and response-formatting helpers for `buy_christmas_offer`."""

from __future__ import annotations

from collections.abc import Mapping
import logging

from backend.core.christmas_event import GIFT_TIER_TO_COLOR
from backend.core.coercion import coerce_int
from backend.core.redaction import redact_text
from backend.runtime.bridge._christmas_state import get_christmas_event_status
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, sanitize_json_dict
from backend.runtime.bridge._ledgers_plan_eval import record_runtime_event
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked

_LOGGER = logging.getLogger(__name__)
CHRISTMAS_SHOP_EVENT_KIND: str = "christmas_shop_bought"
CHRISTMAS_NOTIF_CATEGORY: str = "christmas_event"


def blocked_buy_response(
    ctx: BridgeContext,
    *,
    tier: int,
    idx: int,
    amount: int,
    dry_run: bool,
    reason: str,
    error: str,
    eff_now: float,
    offer: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Build sanitized fail-closed JSON response for a blocked `buy_christmas_offer` call."""
    out: dict[str, object] = {
        "ok": False,
        "command": "buy_christmas_offer",
        "dry_run": bool(dry_run),
        "executed": False,
        "would_buy": False,
        "tier": tier,
        "idx": idx,
        "tier_color": GIFT_TIER_TO_COLOR.get(tier, "unknown"),
        "amount": amount,
        "blocked_reason": reason,
        "error": redact_text(error)[:240],
        "status": get_christmas_event_status(ctx, now_ts=eff_now),
    }
    if offer is not None:
        out["offer"] = dict(offer)
        out["total_cost"] = max(0, coerce_int(offer.get("cost"), 0)) * amount
    return sanitize_json_dict(out)


def deferred_buy_response(
    ctx: BridgeContext,
    *,
    tier: int,
    idx: int,
    amount: int,
    dry_run: bool,
    reason: str,
    eff_now: float,
) -> dict[str, object]:
    """Build sanitized deferral response when `buy_christmas_offer` yields to login/gates/hostiles."""
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "buy_christmas_offer",
            "dry_run": bool(dry_run),
            "deferred": True,
            "executed": False,
            "would_buy": False,
            "tier": tier,
            "idx": idx,
            "amount": amount,
            "reason": reason,
            "status": get_christmas_event_status(ctx, now_ts=eff_now),
        }
    )


def emit_buy_purchase_telemetry(
    ctx: BridgeContext,
    *,
    offer_name: str,
    color: str,
    amount: int,
    total_cost: int,
    tier: int,
    idx: int,
    before_bal: int,
    after_bal: int,
    eff_now: float,
) -> bool:
    """Emit non-blocking bell notification, runtime event, and action ledger row for a live purchase."""
    summary = f"Bought {amount}x '{offer_name}' for {total_cost} {color} gifts ({before_bal} -> {after_bal})."
    notif_ok = False
    if ctx.db is not None and not is_universe_mismatch_blocked(ctx):
        try:
            ctx.db.create_or_bump_notification(
                title="Event Shop Gift Purchase",
                message=redact_text(summary)[:280],
                help_prompt=f"Christmas Event Shop free-gift purchase completed ({summary}).",
                severity="info",
                status="read",
                category=CHRISTMAS_NOTIF_CATEGORY,
                target_name=redact_text(offer_name)[:120],
                dedupe_key=f"christmas_shop_{tier}_{idx}_{int(eff_now)}",
                requires_action=False,
                details={
                    "tier": tier,
                    "idx": idx,
                    "tier_color": color,
                    "amount": amount,
                    "total_cost": total_cost,
                    "before_balance": before_bal,
                    "after_balance": after_bal,
                },
            )
            notif_ok = True
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed emitting Event Shop notification", exc_info=True)
    record_runtime_event(
        ctx,
        CHRISTMAS_SHOP_EVENT_KIND,
        message=redact_text(summary)[:240],
        details={"tier": tier, "idx": idx, "amount": amount, "total_cost": total_cost, "color": color},
        ts=eff_now,
    )
    if ctx.db is not None and not is_universe_mismatch_blocked(ctx):
        try:
            ctx.db.record_action(
                ts=eff_now,
                source="operator",
                command="buy_christmas_offer",
                action={
                    "priority": "P2",
                    "kind": "BUY_CHRISTMAS_OFFER",
                    "target_name": redact_text(offer_name)[:120],
                    "reason": f"Operator buy_christmas_offer tier={tier} idx={idx} x{amount}",
                },
                executed=True,
                dry_run=False,
                message=redact_text(summary)[:240],
                details={"tier": tier, "idx": idx, "color": color, "amount": amount, "total_cost": total_cost},
            )
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed recording buy_christmas_offer action", exc_info=True)
    return notif_ok


__all__ = [
    "CHRISTMAS_SHOP_EVENT_KIND",
    "blocked_buy_response",
    "deferred_buy_response",
    "emit_buy_purchase_telemetry",
]
