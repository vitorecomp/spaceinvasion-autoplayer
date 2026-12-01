"""Guarded operator executor for free `internalEventShop` `buy_christmas_offer` purchases."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from selenium.common.exceptions import WebDriverException

from backend.core.christmas_event import (
    GIFT_TIER_TO_COLOR,
    classify_event_shop_offer,
    evaluate_buy_christmas_offer_guards,
    find_event_shop_offer,
)
from backend.core.coercion import coerce_int
from backend.core.model import GameState
from backend.core.page_purpose import command_context
from backend.parsing.christmas_event import is_confirmed_event_shop_html
from backend.runtime.bridge._advent_ops import check_advent_preconditions
from backend.runtime.bridge._advent_state import get_advent_calendar_status
from backend.runtime.bridge._boost_prep import load_economy_stacking_state
from backend.runtime.bridge._christmas_shop_log import (
    CHRISTMAS_SHOP_EVENT_KIND,
    blocked_buy_response,
    deferred_buy_response,
    emit_buy_purchase_telemetry,
    record_christmas_offer_buff_timers,
)
from backend.runtime.bridge._christmas_state import (
    get_christmas_event_status,
    load_christmas_event_meta,
    observe_event_shop_html,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import sanitize_json_dict
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge._stacking_check import note_multi_production_detected
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError, is_server_rate_limit_html
from backend.session.executor._christmas_shop import (
    BuyChristmasOfferExecResult,
    BuyOfferGuardError,
    execute_buy_christmas_offer_impl,
)


def _finalize_live_purchase(
    ctx: BridgeContext,
    eff_state: GameState | None,
    res: BuyChristmasOfferExecResult,
    *,
    tier: int,
    idx: int,
    amount: int,
    eff_now: float,
) -> dict[str, object]:
    check_html = res.after_html or res.before_html
    if is_server_rate_limit_html(check_html):
        raise RateLimitError("Rate limit page returned during buy_christmas_offer.", retry_after=30.0)
    if not is_confirmed_event_shop_html(check_html):
        return blocked_buy_response(
            ctx,
            tier=tier,
            idx=idx,
            amount=amount,
            dry_run=False,
            reason="non_event_shop_html",
            error="Unexpected non-event-shop HTML after buy_christmas_offer click.",
            eff_now=eff_now,
        )

    color = GIFT_TIER_TO_COLOR.get(tier, "unknown")
    expected_total = int(res.before_offer.cost) * amount
    before_bal = int(res.before_gifts.get(color, 0))
    after_bal = int(res.after_gifts.get(color, -1)) if res.after_gifts else -1
    observe_event_shop_html(ctx, check_html, state=eff_state, now_ts=eff_now)
    if after_bal < 0 or (before_bal - after_bal) != expected_total:
        return blocked_buy_response(
            ctx,
            tier=tier,
            idx=idx,
            amount=amount,
            dry_run=False,
            reason="balance_verification_failed",
            error=(
                f"Gift balance verification failed for {color}: expected decrease of {expected_total}, "
                f"observed {before_bal} -> {res.after_gifts.get(color) if res.after_gifts else 'missing'}."
            ),
            eff_now=eff_now,
        )

    cls_info = classify_event_shop_offer(res.before_offer.name)
    record_christmas_offer_buff_timers(ctx, offer_name=res.before_offer.name, amount=amount, eff_now=eff_now)
    if bool(cls_info["is_multi_prod"]):
        fac = cls_info.get("factor")
        hrs = cls_info.get("duration_hours")
        note_multi_production_detected(
            ctx,
            source="event_shop",
            reward_text=res.before_offer.name,
            factor=fac if isinstance(fac, int) else None,
            duration_hours=(hrs * amount) if isinstance(hrs, int) else None,
            started_ts=eff_now,
            ts=eff_now,
        )

    notif_ok = emit_buy_purchase_telemetry(
        ctx,
        offer_name=res.before_offer.name,
        color=color,
        amount=amount,
        total_cost=expected_total,
        tier=tier,
        idx=idx,
        before_bal=before_bal,
        after_bal=after_bal,
        eff_now=eff_now,
    )
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "buy_christmas_offer",
            "dry_run": False,
            "executed": True,
            "balance_verified": True,
            "tier": tier,
            "idx": idx,
            "tier_color": color,
            "offer_name": res.before_offer.name,
            "unit_cost": res.before_offer.cost,
            "amount": amount,
            "total_cost": expected_total,
            "gifts_before": res.before_gifts,
            "gifts_after": res.after_gifts,
            "confirm_handled": res.confirm_handled,
            "confirm_text": res.confirm_text,
            "notification_emitted": notif_ok,
            "status": get_christmas_event_status(ctx, now_ts=eff_now),
        }
    )


def _buy_christmas_offer_dry_run(
    ctx: BridgeContext,
    *,
    tier: int,
    idx: int,
    amount: int,
    allow_counter_trap: bool,
    cached_offers: object,
    cached_offer: Mapping[str, object] | None,
    gifts_map: Mapping[str, object],
    stacking_state: Mapping[str, object],
    boost_day: str,
    eff_now: float,
) -> dict[str, object]:
    if cached_offer is None:
        empty_cat = not isinstance(cached_offers, list) or len(cached_offers) == 0
        reason = "event_shop_catalog_empty" if empty_cat else "offer_not_found"
        err = (
            "Event Shop catalog not cached yet; inspect with run_gift_o_mat(refresh=True) first."
            if empty_cat
            else f"Offer tier={tier} idx={idx} not found in cached Event Shop catalog."
        )
        return blocked_buy_response(
            ctx, tier=tier, idx=idx, amount=amount, dry_run=True, reason=reason, error=err, eff_now=eff_now
        )
    allowed, reason, err = evaluate_buy_christmas_offer_guards(
        cached_offer,
        gifts=gifts_map,
        amount=amount,
        allow_counter_trap=allow_counter_trap,
        stacking_state=stacking_state,
        boost_day_start_utc=boost_day,
        now_ts=eff_now,
    )
    if not allowed:
        return blocked_buy_response(
            ctx,
            tier=tier,
            idx=idx,
            amount=amount,
            dry_run=True,
            reason=reason,
            error=err,
            eff_now=eff_now,
            offer=cached_offer,
        )
    color = GIFT_TIER_TO_COLOR[tier]
    unit_cost = coerce_int(cached_offer.get("cost"), 0)
    total_cost = unit_cost * amount
    gifts_after = {k: max(0, coerce_int(gifts_map.get(k), 0)) for k in GIFT_TIER_TO_COLOR.values()}
    gifts_after[color] = max(0, gifts_after[color] - total_cost)
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "buy_christmas_offer",
            "dry_run": True,
            "executed": False,
            "would_buy": True,
            "tier": tier,
            "idx": idx,
            "tier_color": color,
            "offer": dict(cached_offer),
            "unit_cost": unit_cost,
            "amount": amount,
            "total_cost": total_cost,
            "gifts_before": gifts_map,
            "gifts_after_expected": gifts_after,
            "message": f"Dry run: would buy {amount}x '{cached_offer['name']}' for {total_cost} {color} gifts.",
            "status": get_christmas_event_status(ctx, now_ts=eff_now),
        }
    )


def _check_live_preconditions(
    ctx: BridgeContext,
    eff_state: GameState | None,
    *,
    tier: int,
    idx: int,
    amount: int,
    eff_now: float,
) -> dict[str, object] | None:
    defer_reason = check_advent_preconditions(
        ctx, eff_state, dry_run=False, auto=False, eff_now=eff_now, feature_enabled=True
    )
    if defer_reason is not None:
        return deferred_buy_response(
            ctx, tier=tier, idx=idx, amount=amount, dry_run=False, reason=defer_reason, eff_now=eff_now
        )
    adv_st = get_advent_calendar_status(ctx, now_ts=eff_now)
    if bool(adv_st.get("daily_login_bonus_present")) and bool(ctx.bot_control.get("daily_login_bonus_present", True)):
        return deferred_buy_response(
            ctx, tier=tier, idx=idx, amount=amount, dry_run=False, reason="daily_login_bonus_pending", eff_now=eff_now
        )
    return None


def _buy_christmas_offer_live(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    eff_state: GameState | None,
    *,
    client_provider: Callable[[], GameBrowserClient] | None,
    tier: int,
    idx: int,
    amount: int,
    allow_counter_trap: bool,
    cached_offer: Mapping[str, object] | None,
    gifts_map: Mapping[str, object],
    stacking_state: Mapping[str, object],
    boost_day: str,
    eff_now: float,
) -> dict[str, object]:
    if (
        deferred := _check_live_preconditions(ctx, eff_state, tier=tier, idx=idx, amount=amount, eff_now=eff_now)
    ) is not None:
        return deferred

    if cached_offer is not None:
        allowed, reason, err = evaluate_buy_christmas_offer_guards(
            cached_offer,
            gifts=gifts_map,
            amount=amount,
            allow_counter_trap=allow_counter_trap,
            stacking_state=stacking_state,
            boost_day_start_utc=boost_day,
            now_ts=eff_now,
        )
        if not allowed:
            return blocked_buy_response(
                ctx,
                tier=tier,
                idx=idx,
                amount=amount,
                dry_run=False,
                reason=reason,
                error=err,
                eff_now=eff_now,
                offer=cached_offer,
            )

    eff_client = client if client is not None else (client_provider() if client_provider is not None else None)
    if eff_client is None:
        return blocked_buy_response(
            ctx,
            tier=tier,
            idx=idx,
            amount=amount,
            dry_run=False,
            reason="no_browser_client",
            error="No browser client.",
            eff_now=eff_now,
        )

    exp_cost = coerce_int(cached_offer.get("cost"), 0) if cached_offer is not None else None
    exp_name = str(cached_offer.get("name") or "") if cached_offer is not None else None
    with command_context("buy_christmas_offer", overwrite=False):
        try:
            res = execute_buy_christmas_offer_impl(
                ctx.live_executor._ctx,
                eff_client,
                tier=tier,
                idx=idx,
                amount=amount,
                expected_cost=exp_cost if (exp_cost and exp_cost > 0) else None,
                expected_name=exp_name or None,
                allow_counter_trap=allow_counter_trap,
                stacking_state=stacking_state,
                boost_day_start_utc=boost_day,
                now_ts=eff_now,
            )
        except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
            raise
        except BuyOfferGuardError as exc:
            return blocked_buy_response(
                ctx,
                tier=tier,
                idx=idx,
                amount=amount,
                dry_run=False,
                reason=exc.reason,
                error=str(exc),
                eff_now=eff_now,
                offer=exc.offer,
            )
        except (LookupError, RuntimeError, AttributeError, ValueError, WebDriverException) as exc:
            return blocked_buy_response(
                ctx,
                tier=tier,
                idx=idx,
                amount=amount,
                dry_run=False,
                reason="execution_failed",
                error=str(exc),
                eff_now=eff_now,
            )
    return _finalize_live_purchase(ctx, eff_state, res, tier=tier, idx=idx, amount=amount, eff_now=eff_now)


def buy_christmas_offer_locked(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    state: GameState | None,
    *,
    client_provider: Callable[[], GameBrowserClient] | None = None,
    tier: int,
    idx: int,
    amount: int = 1,
    dry_run: bool = True,
    allow_counter_trap: bool = False,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Preview (`dry_run=True`) or buy (`dry_run=False`) one free-gift Event Shop offer."""
    eff_state = state if state is not None else ctx.last_state
    eff_now = resolve_bridge_now_wall(ctx, eff_state, now_ts)
    meta = load_christmas_event_meta(ctx, now_ts=eff_now)
    cached_offers = meta.get("offers")
    cached_offer = find_event_shop_offer(cached_offers, tier=tier, idx=idx)
    cached_gifts = meta.get("gifts")
    gifts_map: Mapping[str, object] = cached_gifts if isinstance(cached_gifts, Mapping) else {}
    stacking_state = load_economy_stacking_state(ctx)
    boost_day = str(ctx.strategy_config.boost_day_start_utc or "")

    if dry_run:
        return _buy_christmas_offer_dry_run(
            ctx,
            tier=tier,
            idx=idx,
            amount=amount,
            allow_counter_trap=allow_counter_trap,
            cached_offers=cached_offers,
            cached_offer=cached_offer,
            gifts_map=gifts_map,
            stacking_state=stacking_state,
            boost_day=boost_day,
            eff_now=eff_now,
        )
    return _buy_christmas_offer_live(
        ctx,
        client,
        eff_state,
        client_provider=client_provider,
        tier=tier,
        idx=idx,
        amount=amount,
        allow_counter_trap=allow_counter_trap,
        cached_offer=cached_offer,
        gifts_map=gifts_map,
        stacking_state=stacking_state,
        boost_day=boost_day,
        eff_now=eff_now,
    )


__all__ = ["CHRISTMAS_SHOP_EVENT_KIND", "buy_christmas_offer_locked"]
