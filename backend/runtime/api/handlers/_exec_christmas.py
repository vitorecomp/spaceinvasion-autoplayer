"""API command handlers for `run_gift_o_mat` and `buy_christmas_offer` (zero-Urplasma Event Shop)."""

from __future__ import annotations

from dataclasses import dataclass, field

from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._christmas import run_gift_o_mat_locked
from backend.runtime.bridge._christmas_shop import buy_christmas_offer_locked
from backend.runtime.bridge._christmas_state import get_christmas_event_status
from backend.runtime.bridge._helpers import parse_command_int
from backend.runtime.bridge._shop_purchase_counts import enrich_christmas_offers_with_purchases


@dataclass(frozen=True)
class RunGiftOMatParams:
    """Parameters for `run_gift_o_mat` (`dry_run` defaults to true)."""

    hours: object = field(
        default=None,
        metadata={
            "bounds": FieldBounds(
                min_val=2,
                max_val=12,
                description="Optional Gift-O-Mat cycle duration in hours (2, 8, or 12); defaults to strategy setting.",
            )
        },
    )
    dry_run: bool = True
    refresh: bool = False
    auto: bool = False


def _cmd_run_gift_o_mat(bridge: BrowserBridgeFacade, params: RunGiftOMatParams) -> dict[str, object]:
    raw_hours = parse_command_int("hours", params.hours, allow_none=True, min_val=2, max_val=12)
    if raw_hours is not None and raw_hours not in {2, 8, 12}:
        raise ApiRequestError("Invalid parameter 'hours': allowed values are 2, 8, or 12.", field="hours")

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        state = session.cached_or_fetch(
            include_buildings=False,
            include_research=False,
            include_shipyard=False,
            include_home=False,
        )
        res = run_gift_o_mat_locked(
            bridge.ctx,
            None,
            state,
            client_provider=session.get_client,
            hours=raw_hours,
            dry_run=bool(params.dry_run),
            auto=bool(params.auto),
            refresh=bool(params.refresh),
        )
        if bool(res.get("executed")) or bool(params.refresh) or not bool(params.dry_run):
            bridge.ctx.invalidate_dashboard_cache()
            bridge.refresh_bot_control_status_snapshot()
        return res

    return run_browser_command(
        bridge,
        "run_gift_o_mat",
        {"hours": raw_hours, "dry_run": bool(params.dry_run), "refresh": bool(params.refresh)},
        _run,
    )


@dataclass(frozen=True)
class BuyChristmasOfferParams:
    """Parameters for `buy_christmas_offer` (`dry_run` defaults to true; zero Urplasma)."""

    tier: int = field(
        metadata={
            "bounds": FieldBounds(min_val=1, max_val=4, description="Gift tier (1=green, 2=blue, 3=yellow, 4=red).")
        }
    )
    idx: int = field(
        metadata={"bounds": FieldBounds(min_val=0, max_val=99, description="Zero-based offer index inside tier.")}
    )
    amount: int = field(
        default=1,
        metadata={"bounds": FieldBounds(min_val=1, max_val=50, description="Quantity to purchase (1..50).")},
    )
    dry_run: bool = True
    allow_counter_trap: bool = False


def _cmd_buy_christmas_offer(bridge: BrowserBridgeFacade, params: BuyChristmasOfferParams) -> dict[str, object]:
    tier = parse_command_int("tier", params.tier, allow_none=False, min_val=1, max_val=4)
    idx = parse_command_int("idx", params.idx, allow_none=False, min_val=0, max_val=99)
    amount = parse_command_int("amount", params.amount, allow_none=False, min_val=1, max_val=50)
    if tier is None or idx is None or amount is None:
        raise ApiRequestError("Parameters 'tier', 'idx', and 'amount' are required integers.", field="tier")

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        state = session.cached_or_fetch(
            include_buildings=False,
            include_research=False,
            include_shipyard=False,
            include_home=False,
        )
        res = buy_christmas_offer_locked(
            bridge.ctx,
            None,
            state,
            client_provider=session.get_client,
            tier=tier,
            idx=idx,
            amount=amount,
            dry_run=bool(params.dry_run),
            allow_counter_trap=bool(params.allow_counter_trap),
        )
        if bool(res.get("executed")) or not bool(params.dry_run):
            bridge.ctx.invalidate_dashboard_cache()
            bridge.refresh_bot_control_status_snapshot()
            if bridge.ctx.snapshot_publisher.current() is not None:
                bridge.publish_section_snapshot(
                    {
                        "christmas_event": enrich_christmas_offers_with_purchases(
                            bridge.ctx, get_christmas_event_status(bridge.ctx)
                        )
                    }
                )
        return res

    return run_browser_command(
        bridge,
        "buy_christmas_offer",
        {
            "tier": tier,
            "idx": idx,
            "amount": amount,
            "dry_run": bool(params.dry_run),
            "allow_counter_trap": bool(params.allow_counter_trap),
        },
        _run,
    )


def register_christmas_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register `run_gift_o_mat` and `buy_christmas_offer` commands."""
    registry.command(
        "run_gift_o_mat",
        needs_browser=True,
        mutates=True,
        summary="Inspect Event Shop or collect/start one free Gift-O-Mat cycle on internalEventShop (dry_run defaults to true).",
        params=RunGiftOMatParams,
    )(_cmd_run_gift_o_mat)
    registry.command(
        "buy_christmas_offer",
        needs_browser=True,
        mutates=True,
        summary="Preview or purchase one free-gift Event Shop offer on internalEventShop (dry_run defaults to true; zero Urplasma).",
        params=BuyChristmasOfferParams,
    )(_cmd_buy_christmas_offer)


__all__ = ["BuyChristmasOfferParams", "RunGiftOMatParams", "register_christmas_handlers"]
