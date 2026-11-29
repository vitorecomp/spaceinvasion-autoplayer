"""Merchant window close helpers: post-end one-shot `menu_refresh` and non-failure open classification."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging

from backend.core.merchant_status import apply_merchant_page_read, is_merchant_over_cap_probe, is_merchant_window_closed
from backend.parsing import extract_menu_action_links
from backend.parsing.trade import TRADE_RES_LABELS
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError
from backend.session.executor import ExecutionResult, read_merchant_page_impl

_LOGGER = logging.getLogger(__name__)


def notify_merchant_trade_failure(
    ctx: BridgeContext,
    res: ExecutionResult,
    *,
    from_id: int,
    to_id: int,
    amount: int,
    error: str,
) -> None:
    """Create or bump the deduped `merchant` warning notification on a live trade failure."""
    if ctx.db is None:
        return
    from_lbl = TRADE_RES_LABELS.get(from_id, str(from_id))
    to_lbl = TRADE_RES_LABELS.get(to_id, str(to_id))
    try:
        ctx.db.create_or_bump_notification(
            title=f"Merchant trade failed ({from_lbl} -> {to_lbl})",
            message=error,
            help_prompt=(
                f"Live MERCHANT_TRADE ({amount:,} {from_lbl} -> {to_lbl}) failed and paused automatic "
                "Merchant trades for 30 minutes. Inspect internalTrade in the game browser or acknowledge."
            ),
            severity="warning",
            category="merchant",
            action_kind="MERCHANT_TRADE",
            planet_coords=str(res.action.planet_coords or ""),
            target_name=f"{from_lbl} -> {to_lbl}",
            dedupe_key="merchant_trade_failure",
            details={
                "planet_id": int(res.action.planet_id),
                "from": from_id,
                "to": to_id,
                "amount": amount,
                "error": error,
            },
        )
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record Merchant failure notification", exc_info=True)


def is_merchant_post_end_open_failure(
    status: Mapping[str, object] | None,
    res: ExecutionResult,
    *,
    now_ts: float,
) -> bool:
    """Return True when `res` is a closed-window refusal or a post-end page-open failure (not a trade failure)."""
    if res.action.kind != "MERCHANT_TRADE" or res.executed:
        return False
    details: Mapping[str, object] = res.details if isinstance(res.details, Mapping) else {}
    if bool(details.get("window_closed")):
        return True
    if details.get("before") is not None:
        return False
    return is_merchant_window_closed(status, now_ts=now_ts)


def should_skip_merchant_validation_notif(
    status: Mapping[str, object] | None,
    res: ExecutionResult,
    *,
    now_ts: float,
) -> bool:
    """Return True when a live Merchant non-execution needs no warning notification."""
    if is_merchant_post_end_open_failure(status, res, now_ts=now_ts):
        return True
    return (
        is_merchant_over_cap_probe(res.action)
        and isinstance(res.details, Mapping)
        and not bool(res.details.get("fee_detected"))
        and res.details.get("before") is not None
    )


def run_merchant_end_menu_refresh(
    ctx: BridgeContext,
    client: GameBrowserClient,
    prev: Mapping[str, object],
    *,
    record_fn: Callable[..., dict[str, object]],
    save_fn: Callable[..., dict[str, object]],
    eff_now: float,
    claim_ts: float | None,
    priority: str = "normal",
) -> bool:
    """Run one post-end `menu_refresh` to confirm whether `internalTrade` disappeared or renewed."""
    from backend.runtime.bridge._intel_messages import is_real_client_method

    if not is_real_client_method(client, "refresh_menu_frame"):
        return False
    try:
        drv = client.driver
    except AttributeError:
        drv = None
    if drv is None:
        return False
    try:
        snap = client.refresh_menu_frame(priority=priority)
    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
        raise
    except BRIDGE_RUNTIME_ERRORS as exc:
        _LOGGER.debug("Post-end Merchant menu_refresh failed: %s", exc)
        started = prev.get("started_ts") or prev.get("first_seen_ts")
        updated = {**prev, "active": False, "last_navi_check_ts": round(eff_now, 3)}
        if started is not None:
            updated["end_menu_refreshed_started_ts"] = started
        save_fn(ctx, updated, now_ts=eff_now, assistant_pack_claim_ts=claim_ts)
        return False
    has_trade = any(link.action == "internalTrade" for link in extract_menu_action_links(snap.after_html))
    record_fn(ctx, navi_has_merchant=has_trade, now_ts=eff_now, mark_end_refreshed=True)
    return True


def read_and_record_merchant_page(
    ctx: BridgeContext,
    client: GameBrowserClient,
    obs: Mapping[str, object],
    *,
    save_fn: Callable[..., dict[str, object]],
    eff_now: float,
    claim_ts: float | None,
    claim_dur: float | None = None,
) -> bool:
    """Read `internalTrade` once during periodic refresh and persist rates/guard status."""
    try:
        parsed, _html = read_merchant_page_impl(client, priority="normal")
    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
        raise
    except BRIDGE_RUNTIME_ERRORS as exc:
        _LOGGER.debug("Periodic Merchant page read failed: %s", exc)
        updated_err = apply_merchant_page_read(
            obs,
            rates=None,
            fee_detected=False,
            key_present=False,
            error=f"Merchant page read failed: {exc}",
            now_ts=eff_now,
            assistant_pack_claim_ts=claim_ts,
            assistant_pack_duration_seconds=claim_dur,
        )
        save_fn(
            ctx,
            updated_err,
            now_ts=eff_now,
            assistant_pack_claim_ts=claim_ts,
            assistant_pack_duration_seconds=claim_dur,
        )
        return False

    if parsed is None:
        updated_missing = apply_merchant_page_read(
            obs,
            rates=None,
            fee_detected=False,
            key_present=False,
            error="internalTrade did not render Merchant form (#tradeForm).",
            now_ts=eff_now,
            assistant_pack_claim_ts=claim_ts,
            assistant_pack_duration_seconds=claim_dur,
        )
        save_fn(
            ctx,
            updated_missing,
            now_ts=eff_now,
            assistant_pack_claim_ts=claim_ts,
            assistant_pack_duration_seconds=claim_dur,
        )
        return False

    updated_ok = apply_merchant_page_read(
        obs,
        rates=parsed.rates,
        fee_detected=parsed.fee_detected,
        key_present=parsed.key_present,
        now_ts=eff_now,
        assistant_pack_claim_ts=claim_ts,
        assistant_pack_duration_seconds=claim_dur,
    )
    save_fn(
        ctx,
        updated_ok,
        now_ts=eff_now,
        assistant_pack_claim_ts=claim_ts,
        assistant_pack_duration_seconds=claim_dur,
    )
    return True


__all__ = [
    "is_merchant_post_end_open_failure",
    "notify_merchant_trade_failure",
    "read_and_record_merchant_page",
    "run_merchant_end_menu_refresh",
    "should_skip_merchant_validation_notif",
]
