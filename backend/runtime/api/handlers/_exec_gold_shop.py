"""API command handlers for `open_gold_chests` and `buy_gold_market_offer` (zero Urplasma)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from selenium.common.exceptions import WebDriverException

from backend.core.coercion import coerce_int
from backend.core.gold_shop_spend_policy import classify_gold_market_offer
from backend.core.model import GameState
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._advent_ops import check_advent_preconditions
from backend.runtime.bridge._advent_state import get_advent_calendar_status
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gold_shop_state import (
    get_gold_shop_status,
    gold_shop_fail_response,
    load_gold_shop_meta,
    preview_buy_gold_market_offer,
    record_gold_shop_action,
)
from backend.runtime.bridge._helpers import (
    BRIDGE_RUNTIME_ERRORS,
    parse_command_int,
    safe_api_float,
    sanitize_json_dict,
)
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge._ledgers_plan_eval import record_runtime_event
from backend.runtime.bridge._shop_purchase_counts import (
    get_enriched_gold_shop_status,
    invalidate_shop_purchase_counts,
)
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import RateLimitError
from backend.session.executor._gold_shop import (
    BuyGoldOfferExecResult,
    GoldShopGuardError,
    execute_buy_gold_market_offer_impl,
    execute_open_gold_chests_impl,
)


@dataclass(frozen=True)
class OpenGoldChestsParams:
    """Parameters for `open_gold_chests` (`dry_run` defaults to true)."""

    batch_size: int = field(
        default=10,
        metadata={"bounds": FieldBounds(min_val=1, max_val=10, description="Chest open batch size (1, 5, or 10).")},
    )
    dry_run: bool = True


@dataclass(frozen=True)
class BuyGoldMarketOfferParams:
    """Parameters for `buy_gold_market_offer` (`dry_run` defaults to true; zero Urplasma)."""

    idx: int = field(metadata={"bounds": FieldBounds(min_val=0, max_val=99, description="Gold Market offer index.")})
    amount: int = field(
        default=1,
        metadata={"bounds": FieldBounds(min_val=1, max_val=50, description="Quantity to purchase (1..50).")},
    )
    dry_run: bool = True


def _check_live_deferral(ctx: BridgeContext, state: GameState | None, eff_now: float) -> str | None:
    reason = check_advent_preconditions(ctx, state, dry_run=False, auto=False, eff_now=eff_now, feature_enabled=True)
    if reason is not None:
        return reason
    adv = get_advent_calendar_status(ctx, now_ts=eff_now)
    if bool(adv.get("daily_login_bonus_present")) and bool(ctx.bot_control.get("daily_login_bonus_present", True)):
        return "daily_login_bonus_pending"
    return None


def _emit_gold_telemetry(
    ctx: BridgeContext, *, kind: str, title: str, msg: str, ts: float, detail: dict[str, object]
) -> None:
    if ctx.db is not None and not is_universe_mismatch_blocked(ctx):
        try:
            ctx.db.create_or_bump_notification(
                title=title,
                message=msg[:280],
                help_prompt=f"Gold Shop {kind}: {msg[:240]}",
                severity="info",
                status="read",
                category="gold_shop",
            )
        except BRIDGE_RUNTIME_ERRORS:
            pass
    record_runtime_event(ctx, kind, message=msg[:240], details=detail, ts=ts)


def _preview_open_gold_chests(ctx: BridgeContext, *, batch: int, eff_now: float) -> dict[str, object]:
    meta = load_gold_shop_meta(ctx)
    if safe_api_float(meta.get("shop_last_seen_ts"), 0.0) <= 0.0:
        return gold_shop_fail_response(
            ctx,
            cmd="open_gold_chests",
            kind="open",
            dry_run=True,
            reason="gold_shop_catalog_empty",
            err="Gold Shop catalog not cached yet; inspect with navigate(action='internalGoldShop') first.",
            eff_now=eff_now,
            extra={"would_open": False, "batch_size": batch},
        )
    chests = max(0, coerce_int(meta.get("unopened_chests"), 0))
    gold = max(0, coerce_int(meta.get("gold_balance"), 0))
    if chests < batch:
        return gold_shop_fail_response(
            ctx,
            cmd="open_gold_chests",
            kind="open",
            dry_run=True,
            reason="insufficient_chests",
            err=f"Only {chests} unopened chest(s) available (need {batch}).",
            eff_now=eff_now,
            extra={"would_open": False, "batch_size": batch},
        )
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "open_gold_chests",
            "dry_run": True,
            "executed": False,
            "would_open": True,
            "batch_size": batch,
            "chests_before": chests,
            "chests_after": chests - batch,
            "gold_before": gold,
            "gold_after": gold,
            "status": get_gold_shop_status(ctx),
        }
    )


def _run_open_chests_session(
    bridge: BrowserBridgeFacade, session: BrowserCommandSession, *, batch: int, dry: bool
) -> dict[str, object]:
    ctx = bridge.ctx
    state = session.cached_or_fetch(
        include_buildings=False, include_research=False, include_shipyard=False, include_home=False
    )
    eff_now = resolve_bridge_now_wall(ctx, state, None)
    if dry:
        return _preview_open_gold_chests(ctx, batch=batch, eff_now=eff_now)
    if (def_r := _check_live_deferral(ctx, state, eff_now)) is not None:
        return sanitize_json_dict(
            {
                "ok": True,
                "command": "open_gold_chests",
                "dry_run": False,
                "deferred": True,
                "executed": False,
                "would_open": False,
                "batch_size": batch,
                "reason": def_r,
                "status": get_gold_shop_status(ctx),
            }
        )
    try:
        res = execute_open_gold_chests_impl(session.get_client(), batch, dry_run=False, ctx=ctx.live_executor._ctx)
    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
        raise
    except GoldShopGuardError as exc:
        out = gold_shop_fail_response(
            ctx,
            cmd="open_gold_chests",
            kind="open",
            dry_run=False,
            reason=exc.reason,
            err=str(exc),
            eff_now=eff_now,
            extra={"would_open": False, "batch_size": batch},
        )
        bridge.refresh_bot_control_status_snapshot()
        return out
    except (LookupError, RuntimeError, AttributeError, ValueError, WebDriverException) as exc:
        out = gold_shop_fail_response(
            ctx,
            cmd="open_gold_chests",
            kind="open",
            dry_run=False,
            reason="execution_failed",
            err=str(exc),
            eff_now=eff_now,
            extra={"would_open": False, "batch_size": batch},
        )
        bridge.refresh_bot_control_status_snapshot()
        return out
    record_gold_shop_action(ctx, kind="open", html=res.after_html, state=state, now_ts=eff_now)
    detail: dict[str, object] = {
        "batch_size": batch,
        "chests_before": res.before_chests,
        "chests_after": res.after_chests,
        "gold_before": res.before_gold,
        "gold_after": res.after_gold,
    }
    _emit_gold_telemetry(
        ctx,
        kind="gold_chests_opened",
        title="Gold Chests Opened",
        msg=f"Opened {batch}x Gold chests ({res.before_chests} -> {res.after_chests}; Gold {res.before_gold} -> {res.after_gold}).",
        ts=eff_now,
        detail=detail,
    )
    ctx.invalidate_dashboard_cache()
    bridge.refresh_bot_control_status_snapshot()
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "open_gold_chests",
            "dry_run": False,
            "executed": True,
            "would_open": True,
            **detail,
            "status": get_gold_shop_status(ctx),
        }
    )


def _run_buy_offer_session(
    bridge: BrowserBridgeFacade, session: BrowserCommandSession, *, idx: int, amount: int, dry: bool
) -> dict[str, object]:
    ctx = bridge.ctx
    state = session.cached_or_fetch(
        include_buildings=False, include_research=False, include_shipyard=False, include_home=False
    )
    eff_now = resolve_bridge_now_wall(ctx, state, None)
    if dry:
        return preview_buy_gold_market_offer(ctx, idx=idx, amount=amount, eff_now=eff_now)
    if (def_r := _check_live_deferral(ctx, state, eff_now)) is not None:
        return sanitize_json_dict(
            {
                "ok": True,
                "command": "buy_gold_market_offer",
                "dry_run": False,
                "deferred": True,
                "executed": False,
                "would_buy": False,
                "idx": idx,
                "amount": amount,
                "reason": def_r,
                "status": get_gold_shop_status(ctx),
            }
        )
    raw_offers = load_gold_shop_meta(ctx).get("offers")
    cached_offer = (
        next((o for o in raw_offers if isinstance(o, Mapping) and coerce_int(o.get("idx"), -1) == idx), None)
        if isinstance(raw_offers, list)
        else None
    )
    exp_cost = coerce_int(cached_offer.get("cost"), 0) if cached_offer is not None else 0
    exp_name = str(cached_offer.get("name") or "") if cached_offer is not None else ""
    try:
        res = execute_buy_gold_market_offer_impl(
            session.get_client(),
            idx,
            amount,
            dry_run=False,
            ctx=ctx.live_executor._ctx,
            expected_cost=exp_cost if exp_cost > 0 else None,
            expected_name=exp_name or None,
        )
    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
        raise
    except GoldShopGuardError as exc:
        out = gold_shop_fail_response(
            ctx,
            cmd="buy_gold_market_offer",
            kind="spend",
            dry_run=False,
            reason=exc.reason,
            err=str(exc),
            eff_now=eff_now,
            extra={"would_buy": False, "idx": idx, "amount": amount},
        )
        bridge.refresh_bot_control_status_snapshot()
        return out
    except (LookupError, RuntimeError, AttributeError, ValueError, WebDriverException) as exc:
        out = gold_shop_fail_response(
            ctx,
            cmd="buy_gold_market_offer",
            kind="spend",
            dry_run=False,
            reason="execution_failed",
            err=str(exc),
            eff_now=eff_now,
            extra={"would_buy": False, "idx": idx, "amount": amount},
        )
        bridge.refresh_bot_control_status_snapshot()
        return out
    return _finalize_buy_offer(bridge, ctx, state, res, idx=idx, amount=amount, eff_now=eff_now)


def _finalize_buy_offer(
    bridge: BrowserBridgeFacade,
    ctx: BridgeContext,
    state: GameState | None,
    res: BuyGoldOfferExecResult,
    *,
    idx: int,
    amount: int,
    eff_now: float,
) -> dict[str, object]:
    record_gold_shop_action(ctx, kind="spend", html=res.after_html, state=state, now_ts=eff_now)
    cls_info = classify_gold_market_offer(res.offer_name)
    cut_h = cls_info.get("research_cut_hours")
    detail: dict[str, object] = {
        "idx": idx,
        "amount": amount,
        "offer_name": res.offer_name,
        "unit_cost": res.unit_cost,
        "total_cost": res.total_cost,
        "gold_before": res.before_gold,
        "gold_after": res.after_gold,
        "research_cut_hours": cut_h if isinstance(cut_h, int) else 0,
    }
    _emit_gold_telemetry(
        ctx,
        kind="gold_market_bought",
        title="Gold Market Purchase",
        msg=f"Bought {amount}x '{res.offer_name}' for {res.total_cost} Gold ({res.before_gold} -> {res.after_gold}).",
        ts=eff_now,
        detail=detail,
    )
    invalidate_shop_purchase_counts(ctx)
    ctx.invalidate_dashboard_cache()
    bridge.refresh_bot_control_status_snapshot()
    if ctx.snapshot_publisher.current() is not None:
        bridge.publish_section_snapshot({"gold_shop": get_enriched_gold_shop_status(ctx)})
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "buy_gold_market_offer",
            "dry_run": False,
            "executed": True,
            "would_buy": True,
            **detail,
            "modal_item": res.modal_item,
            "modal_price": res.modal_price,
            "status": get_gold_shop_status(ctx),
        }
    )


def _cmd_open_gold_chests(bridge: BrowserBridgeFacade, params: OpenGoldChestsParams) -> dict[str, object]:
    batch = parse_command_int("batch_size", params.batch_size, allow_none=False, min_val=1, max_val=10)
    if batch not in {1, 5, 10}:
        raise ApiRequestError("Invalid parameter 'batch_size': allowed values are 1, 5, or 10.", field="batch_size")
    dry = bool(params.dry_run)
    return run_browser_command(
        bridge,
        "open_gold_chests",
        {"batch_size": batch, "dry_run": dry},
        lambda session: _run_open_chests_session(bridge, session, batch=batch, dry=dry),
    )


def _cmd_buy_gold_market_offer(bridge: BrowserBridgeFacade, params: BuyGoldMarketOfferParams) -> dict[str, object]:
    idx = parse_command_int("idx", params.idx, allow_none=False, min_val=0, max_val=99)
    amount = parse_command_int("amount", params.amount, allow_none=False, min_val=1, max_val=50)
    if idx is None or amount is None:
        raise ApiRequestError("Parameters 'idx' and 'amount' are required integers.", field="idx")
    dry = bool(params.dry_run)
    return run_browser_command(
        bridge,
        "buy_gold_market_offer",
        {"idx": idx, "amount": amount, "dry_run": dry},
        lambda session: _run_buy_offer_session(bridge, session, idx=idx, amount=amount, dry=dry),
    )


def register_gold_shop_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register `open_gold_chests` and `buy_gold_market_offer` commands."""
    registry.command(
        "open_gold_chests",
        needs_browser=True,
        mutates=True,
        summary="Inspect or open a batch (1, 5, or 10) of free Gold Chests on internalGoldShop (dry_run defaults to true).",
        params=OpenGoldChestsParams,
    )(_cmd_open_gold_chests)
    registry.command(
        "buy_gold_market_offer",
        needs_browser=True,
        mutates=True,
        summary="Preview or purchase one Gold Market offer on internalGoldShop via #gs-overlay confirmation (dry_run defaults to true; zero Urplasma).",
        params=BuyGoldMarketOfferParams,
    )(_cmd_buy_gold_market_offer)


__all__ = ["BuyGoldMarketOfferParams", "OpenGoldChestsParams", "register_gold_shop_handlers"]
