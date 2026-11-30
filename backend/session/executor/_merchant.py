"""Guarded Merchant Assistant (`internalTrade`) reader and Offer-mode trade executor."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import time

from selenium.common.exceptions import WebDriverException

from backend.core.merchant_status import is_merchant_window_closed
from backend.core.model import GameState, PlannedAction, Resources
from backend.core.page_purpose import RANK_ACTION, RANK_PAGE_KIND, page_purpose
from backend.core.page_timing import begin_page_load, page_nav_trigger_scope
from backend.parsing.trade import (
    TRADE_RES_ID_TO_KEY,
    TRADE_RES_LABELS,
    TradePageData,
    decode_merchant_target_id,
    expected_trade_receive,
    parse_trade_page,
    trade_page_to_dict,
)
from backend.session.executor._dom import mark_frame_nav
from backend.session.executor._merchant_dom import (
    MERCHANT_PRODUCTION_DRIFT_SECONDS,
    SECURITY_ERRORS,
    fill_offer_form_natively,
    inspect_live_submit_and_fee_guard,
    native_click,
    open_merchant_page,
    read_live_trade_stocks_before_submit,
    readback_and_verify_offer_form,
    verify_post_trade_deltas,
    wait_trade_reload_html,
)
from backend.session.executor._planet_state import pace_client_action, sleep_action_delay
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import ExecutionResult
from backend.session.executor.planet_select import PlanetSelector


def _abort(
    action: PlannedAction,
    message: str,
    *,
    dry_run: bool,
    details: dict[str, object],
    validated: bool = False,
) -> ExecutionResult:
    return ExecutionResult(
        executed=False,
        dry_run=dry_run,
        action=action,
        message=message,
        validated=validated,
        validation_error=message if not validated else None,
        details=details,
    )


def _patch_state_stocks(state: GameState, planet_id: int, after_page: TradePageData) -> GameState | None:
    if planet_id <= 0 or not after_page.stocks:
        return None
    updated_planets = []
    changed = False
    for planet in state.planets:
        if planet.planet_id != planet_id:
            updated_planets.append(planet)
            continue
        cur = planet.resources
        new_res = Resources(
            pig_iron=int(after_page.stocks.get("pig_iron", cur.pig_iron)),
            metal=int(after_page.stocks.get("metal", cur.metal)),
            kryptonite=int(after_page.stocks.get("kryptonite", cur.kryptonite)),
            spice=int(after_page.stocks.get("spice", cur.spice)),
        )
        updated_planets.append(replace(planet, resources=new_res))
        changed = True
    if not changed:
        return None
    return replace(state, planets=tuple(updated_planets))


def read_merchant_page_impl(
    client: BrowserClientLike,
    *,
    priority: str = "normal",
) -> tuple[TradePageData | None, str]:
    """Read `internalTrade` once under page purpose `'merchant'` without modifying any form."""
    with page_purpose("merchant", rank=RANK_PAGE_KIND):
        html = open_merchant_page(client, priority=priority)
    return parse_trade_page(html), html


def _open_and_select_trade_page(
    selector: PlanetSelector,
    client: BrowserClientLike,
    planet_id: int,
) -> tuple[TradePageData | None, str | None]:
    try:
        html = open_merchant_page(client, priority="interactive")
        if planet_id > 0:
            switched, new_html = selector.select_planet_if_needed(
                client,
                planet_id,
                html=html,
                require_confirm=True,
            )
            if switched and isinstance(new_html, str) and new_html:
                html = new_html
    except SECURITY_ERRORS:
        raise
    except (WebDriverException, RuntimeError, ValueError) as exc:
        return None, f"Failed to open internalTrade on planet {planet_id}: {exc}"

    parsed = parse_trade_page(html)
    if parsed is None:
        return None, "Merchant page (#tradeForm / SI_TPL.trade) not found; Merchant Assistant may be inactive."
    if planet_id > 0 and parsed.planet_id is not None and parsed.planet_id != planet_id:
        return parsed, f"Merchant page stayed on planet {parsed.planet_id} instead of requested planet {planet_id}."
    return parsed, None


def _check_live_preconditions(
    before_page: TradePageData,
    *,
    from_id: int,
    amount: int,
    expected_recv: int,
) -> str | None:
    if before_page.fee_detected:
        return f"Aborted by fee guard: submit_text={before_page.submit_text!r} or urplasma marker in #tradeForm."
    if not before_page.key_present:
        return "Aborted: trade key token is missing from #tradeForm."
    if expected_recv <= 0:
        return "Aborted: expected receive amount is 0 for requested trade."
    have_from = before_page.stocks.get(TRADE_RES_ID_TO_KEY[from_id])
    if have_from is not None and have_from < amount:
        return f"Aborted: insufficient {TRADE_RES_LABELS[from_id]} stock ({have_from:,} < {amount:,})."
    return None


def _build_dry_run_result(
    action: PlannedAction,
    before_page: TradePageData,
    *,
    planet_id: int,
    from_id: int,
    to_id: int,
    amount: int,
    expected_recv: int,
    base_details: dict[str, object],
) -> ExecutionResult:
    dry_err = ""
    if before_page.fee_detected:
        dry_err = "Fee guard flagged #tradeForm (submit button text != 'trade' or urplasma present)."
    elif not before_page.key_present:
        dry_err = "Trade key token is missing from #tradeForm."
    elif expected_recv <= 0:
        dry_err = "Expected receive amount is 0 for requested trade."
    eff_pid = before_page.planet_id or planet_id
    msg = (
        f"[DRY-RUN] Merchant: {amount:,} {TRADE_RES_LABELS[from_id]} -> "
        f"{expected_recv:,} {TRADE_RES_LABELS[to_id]} on planet {eff_pid}."
        if not dry_err
        else f"[DRY-RUN] Merchant blocked: {dry_err}"
    )
    return ExecutionResult(
        executed=False,
        dry_run=True,
        action=action,
        message=msg,
        validated=not bool(dry_err),
        validation_error=dry_err or None,
        details=base_details,
    )


def _execute_live_merchant_trade(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    before_page: TradePageData,
    *,
    planet_id: int,
    from_id: int,
    to_id: int,
    amount: int,
    expected_recv: int,
    base_details: dict[str, object],
) -> ExecutionResult:
    pre_err = _check_live_preconditions(before_page, from_id=from_id, amount=amount, expected_recv=expected_recv)
    if pre_err is not None:
        return _abort(action, pre_err, dry_run=False, details=base_details)

    form, fill_err = fill_offer_form_natively(client, from_id=from_id, to_id=to_id, amount=amount)
    if fill_err is not None or form is None:
        return _abort(action, fill_err or "Aborted: failed to fill Offer form.", dry_run=False, details=base_details)

    readback, rb_err = readback_and_verify_offer_form(
        form, from_id=from_id, to_id=to_id, amount=amount, expected_receive=expected_recv
    )
    base_details["readback"] = readback
    if rb_err is not None:
        return _abort(action, rb_err, dry_run=False, details=base_details)

    submit_el, guard_info, guard_err = inspect_live_submit_and_fee_guard(form)
    base_details["live_fee_guard"] = guard_info
    if guard_err is not None or submit_el is None:
        base_details["fee_detected"] = bool(guard_info.get("fee_detected", True))
        return _abort(action, guard_err or "Aborted by live fee guard.", dry_run=False, details=base_details)

    begin_page_load("internalTrade")
    pace_client_action(ctx, client, priority="interactive")
    nav_token = mark_frame_nav(client)
    sleep_action_delay(ctx)
    live_before_stocks = read_live_trade_stocks_before_submit(client, form, before_page.stocks)
    try:
        with page_nav_trigger_scope("internalTrade", clock_fn=ctx.clock):
            native_click(client, submit_el)
        after_html = wait_trade_reload_html(client, nav_token=nav_token)
    except SECURITY_ERRORS:
        raise
    except (WebDriverException, RuntimeError) as exc:
        return _abort(action, f"Merchant submit failed (no retry): {exc}", dry_run=False, details=base_details)

    after_page = parse_trade_page(after_html)
    eff_pid = before_page.planet_id or planet_id
    ok_verify, verify_err, verify_info = verify_post_trade_deltas(
        before_page,
        after_page,
        planet_id=eff_pid,
        from_key=TRADE_RES_ID_TO_KEY[from_id],
        to_key=TRADE_RES_ID_TO_KEY[to_id],
        amount=amount,
        expected_receive=expected_recv,
        before_stocks=live_before_stocks,
    )
    base_details.update(verify_info)
    if not ok_verify:
        return _abort(action, verify_err, dry_run=False, details=base_details)

    ctx.executed_timestamps.append(ctx.clock())
    updated_state = _patch_state_stocks(state, eff_pid, after_page) if after_page is not None else None
    to_delta = verify_info.get("to_delta")
    actual_recv = int(to_delta) if isinstance(to_delta, int) and not isinstance(to_delta, bool) else expected_recv
    base_details["given"] = amount
    base_details["received"] = expected_recv
    base_details["actual_received_delta"] = actual_recv
    return ExecutionResult(
        executed=True,
        dry_run=False,
        action=action,
        message=(
            f"Merchant traded {amount:,} {TRADE_RES_LABELS[from_id]} -> "
            f"{expected_recv:,} {TRADE_RES_LABELS[to_id]} on planet {eff_pid}."
        ),
        updated_state=updated_state,
        validated=True,
        details=base_details,
    )


def build_merchant_window_closed_result(action: PlannedAction, *, dry_run: bool) -> ExecutionResult:
    """Return a zero-click refusal result once the Merchant window has closed."""
    pair = decode_merchant_target_id(action.target_id)
    amount = (
        int(action.target_level)
        if isinstance(action.target_level, int) and not isinstance(action.target_level, bool)
        else 0
    )
    planet_id = int(action.planet_id) if action.planet_id > 0 else 0
    details: dict[str, object] = {"window_closed": True, "planet_id": planet_id, "amount": amount}
    if pair is not None:
        from_id, to_id = pair
        details.update(
            {
                "from": from_id,
                "from_key": TRADE_RES_ID_TO_KEY[from_id],
                "to": to_id,
                "to_key": TRADE_RES_ID_TO_KEY[to_id],
            }
        )
    return _abort(action, "Merchant window closed", dry_run=dry_run, details=details)


def execute_merchant_trade_impl(
    ctx: ExecutorContext,
    selector: PlanetSelector,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    dry_run: bool,
    merchant_status: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> ExecutionResult:
    """Inspect (`dry_run=True`) or execute (`dry_run=False`) one Offer-mode Merchant trade."""
    eff_status: object = merchant_status if merchant_status is not None else state.raid_stats.get("merchant_status")
    eff_now = float(now_ts) if isinstance(now_ts, (int, float)) and not isinstance(now_ts, bool) else time.time()
    if isinstance(eff_status, Mapping) and is_merchant_window_closed(eff_status, now_ts=eff_now):
        return build_merchant_window_closed_result(action, dry_run=dry_run)

    pair = decode_merchant_target_id(action.target_id)
    amount = (
        int(action.target_level)
        if isinstance(action.target_level, int) and not isinstance(action.target_level, bool)
        else 0
    )
    if pair is None or amount <= 0:
        return _abort(
            action,
            "Invalid MERCHANT_TRADE action: expected valid (from, to) target_id and positive amount.",
            dry_run=dry_run,
            details={"target_id": action.target_id, "amount": amount},
        )
    from_id, to_id = pair
    from_key, to_key = TRADE_RES_ID_TO_KEY[from_id], TRADE_RES_ID_TO_KEY[to_id]
    planet_id = int(action.planet_id) if action.planet_id > 0 else 0

    with page_purpose("merchant", rank=RANK_ACTION):
        before_page, open_err = _open_and_select_trade_page(selector, client, planet_id)
        if open_err is not None or before_page is None:
            return _abort(
                action,
                open_err or "Failed to load internalTrade.",
                dry_run=dry_run,
                details={
                    "planet_id": planet_id,
                    "from": from_id,
                    "from_key": from_key,
                    "to": to_id,
                    "to_key": to_key,
                    "amount": amount,
                    "before": trade_page_to_dict(before_page) if before_page is not None else None,
                },
            )

        expected_recv = expected_trade_receive(amount, from_id, to_id, before_page.rates)
        before_dict = trade_page_to_dict(before_page)
        base_details: dict[str, object] = {
            "planet_id": before_page.planet_id or planet_id,
            "from": from_id,
            "from_key": from_key,
            "to": to_id,
            "to_key": to_key,
            "amount": amount,
            "expected_receive": expected_recv,
            "rates": before_dict["rates"],
            "stocks": before_dict["stocks"],
            "storage_max": before_dict["storage_max"],
            "production_per_sec": before_dict["production_per_sec"],
            "key_present": before_page.key_present,
            "fee_detected": before_page.fee_detected,
            "submit_text": before_page.submit_text,
            "before": before_dict,
        }
        if dry_run:
            return _build_dry_run_result(
                action,
                before_page,
                planet_id=planet_id,
                from_id=from_id,
                to_id=to_id,
                amount=amount,
                expected_recv=expected_recv,
                base_details=base_details,
            )
        return _execute_live_merchant_trade(
            ctx,
            client,
            state,
            action,
            before_page,
            planet_id=planet_id,
            from_id=from_id,
            to_id=to_id,
            amount=amount,
            expected_recv=expected_recv,
            base_details=base_details,
        )


__all__ = [
    "MERCHANT_PRODUCTION_DRIFT_SECONDS",
    "build_merchant_window_closed_result",
    "execute_merchant_trade_impl",
    "read_merchant_page_impl",
]
