"""Pure-Selenium DOM executor for free `internalEventShop` `buy_pack` offers."""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
from dataclasses import dataclass
import re
import time

from selenium.common.exceptions import NoAlertPresentException, UnexpectedAlertPresentException
from selenium.webdriver.common.by import By

from backend.core.christmas_event import GIFT_TIER_TO_COLOR, evaluate_buy_christmas_offer_guards
from backend.core.page_timing import begin_page_load, page_nav_trigger_scope
from backend.core.redaction import redact_text
from backend.parsing.christmas_event import (
    EventShopOffer,
    is_confirmed_event_shop_html,
    parse_christmas_event_shop,
    parse_header_gift_counters,
)
from backend.session.client._event_nav import open_header_bar_action_impl
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebDriverLike, WebElementLike
from backend.session.executor._christmas import _dismiss_alert_if_any
from backend.session.executor._dom import mark_frame_nav, safe_click
from backend.session.executor._planet_state import pace_client_action
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext

_FORBIDDEN_CONTROL_RE = re.compile(
    r"\b(?:urplasma|gotoshop|globalcollect|santa|real\s*money|echtgeld|eur|usd)\b|[€$£]",
    re.IGNORECASE | re.ASCII,
)
_FORBIDDEN_ALERT_RE = re.compile(
    r"\b(?:urplasma|gotoshop|santa|real\s*money|echtgeld|eur|usd|bits)\b|[€$£]",
    re.IGNORECASE | re.ASCII,
)
_SAFE_BUY_ALERT_HINTS: tuple[str, ...] = (
    "purchase",
    "kaufen",
    "item",
    "box",
    "paket",
    "buy",
    "confirm",
    "bestätigen",
    "bestaetigen",
)
_BUY_TRIGGER_RE = re.compile(r"buy_pack\(\s*(\d+)\s*,.*?,\s*(\d+)\s*,\s*(\d+)\s*(?:,|\))", re.IGNORECASE | re.DOTALL)
_LOOKUP_ERRORS: tuple[type[BaseException], ...] = (AttributeError, *SELENIUM_NAV_ERRORS)


class BuyOfferGuardError(RuntimeError):
    """Fail-closed live offer guard refusal carrying structured `blocked_reason` and offer details."""

    def __init__(self, message: str, *, reason: str, offer: Mapping[str, object] | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.offer = dict(offer) if offer is not None else None


@dataclass(frozen=True)
class BuyChristmasOfferExecResult:
    """Verified pre/post DOM & balance state for one live `buy_christmas_offer` execution."""

    before_html: str
    after_html: str
    before_offer: EventShopOffer
    before_gifts: dict[str, int]
    after_gifts: dict[str, int]
    confirm_handled: str
    confirm_text: str


def _is_safe_shop_control(el: WebElementLike) -> bool:
    parts = [
        str(el.get_attribute("value") or ""),
        str(el.get_attribute("onclick") or ""),
        str(el.get_attribute("href") or ""),
        str(el.text or ""),
    ]
    combined = " ".join(parts).strip()
    if not combined or _FORBIDDEN_CONTROL_RE.search(combined):
        return False
    return bool(el.is_displayed())


def _is_matching_confirm_text(raw_text: str, *, offer_name: str, color: str) -> bool:
    low = raw_text.lower()
    if _FORBIDDEN_ALERT_RE.search(low):
        return False
    return (
        any(tok in low for tok in _SAFE_BUY_ALERT_HINTS)
        or (bool(color) and color in low)
        or (bool(offer_name) and offer_name.lower() in low)
    )


def _handle_open_alert(driver: WebDriverLike, *, offer_name: str, color: str) -> tuple[str, str] | None:
    try:
        alert = driver.switch_to.alert
    except (NoAlertPresentException, AttributeError):
        return None
    raw_txt = redact_text(str(alert.text or "").strip())
    if not _is_matching_confirm_text(raw_txt, offer_name=offer_name, color=color):
        with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError):
            alert.dismiss()
        raise RuntimeError(f"Aborted unexpected confirmation dialog during buy_christmas_offer: {raw_txt}")
    alert.accept()
    return "accepted_alert", raw_txt


def _ensure_tier_tab_visible(client: BrowserClientLike, driver: WebDriverLike, *, tier: int) -> None:
    def _is_cat_visible() -> bool:
        try:
            divs = list(driver.find_elements(By.ID, f"gift-cat-{tier}") or ())
            return any(bool(d.is_displayed()) for d in divs)
        except _LOOKUP_ERRORS:
            return False

    if _is_cat_visible():
        return
    tabs = list(driver.find_elements(By.CSS_SELECTOR, f'#shop [onclick*="chooseGiftCategory({tier})"]') or ())
    safe_tab = next((el for el in tabs if _is_safe_shop_control(el)), None)
    if safe_tab is None:
        raise LookupError(f"Gift Shop category tab for tier {tier} not found or unsafe.")
    safe_click(client, safe_tab)
    deadline = time.monotonic() + 0.8
    while not _is_cat_visible() and time.monotonic() < deadline:
        time.sleep(0.05)
    if not _is_cat_visible():
        raise RuntimeError(f"Gift Shop container #gift-cat-{tier} remained hidden after clicking category tab.")


def _find_buy_trigger(driver: WebDriverLike, *, tier: int, idx: int, cost: int) -> WebElementLike:
    css = f'#gift-cat-{tier} a[href*="buy_pack("]'
    matches: list[WebElementLike] = []
    for el in driver.find_elements(By.CSS_SELECTOR, css) or ():
        href = str(el.get_attribute("href") or "")
        m = _BUY_TRIGGER_RE.search(href)
        if m is None:
            continue
        if int(m.group(1)) == tier and int(m.group(2)) == cost and int(m.group(3)) == idx and _is_safe_shop_control(el):
            matches.append(el)
    if len(matches) != 1:
        raise LookupError(f"Expected 1 safe buy_pack trigger for tier={tier} idx={idx}, found {len(matches)}.")
    return matches[0]


def _fill_amount_and_find_continue(
    client: BrowserClientLike,
    driver: WebDriverLike,
    *,
    tier: int,
    idx: int,
    cost: int,
    amount: int,
    input_id: str,
) -> WebElementLike:
    eff_input_id = input_id or f"gold-amount{tier}-{idx}-input"
    deadline = time.monotonic() + 0.8
    inp: WebElementLike | None = None
    cont: WebElementLike | None = None
    while time.monotonic() <= deadline:
        with contextlib.suppress(*_LOOKUP_ERRORS):
            inps = list(driver.find_elements(By.CSS_SELECTOR, f"#{eff_input_id}") or ())
            inp = next((el for el in inps if bool(el.is_displayed())), None)
            btns = list(
                driver.find_elements(By.CSS_SELECTOR, f'#gold-amount{tier}-{idx} input[value="continue"]') or ()
            )
            cont = next((el for el in btns if _is_safe_shop_control(el)), None)
            if inp is not None and cont is not None:
                break
        time.sleep(0.05)
    if inp is None or cont is None:
        raise LookupError(f"Quantity popover #gold-amount{tier}-{idx} did not open after clicking buy_pack trigger.")
    oc = str(cont.get_attribute("onclick") or "")
    m = _BUY_TRIGGER_RE.search(oc)
    if m is None or int(m.group(1)) != tier or int(m.group(2)) != cost or int(m.group(3)) != idx:
        raise RuntimeError(f"Continue button onclick mismatch for tier={tier} idx={idx}: {redact_text(oc)}")
    inp.clear()
    inp.send_keys(str(amount))
    val_after = str(inp.get_attribute("value") or "").strip()
    if val_after != str(amount):
        raise RuntimeError(f"Failed setting amount input #{eff_input_id} to {amount!r} (got {val_after!r}).")
    return cont


def _click_continue_and_confirm(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    driver: WebDriverLike,
    cont_btn: WebElementLike,
    *,
    offer_name: str,
    color: str,
    before_gifts: dict[str, int],
    expected_cost: int,
) -> tuple[str, str, str]:
    begin_page_load("internalEventShop")
    pace_client_action(ctx, client, priority="interactive")
    nav_tok = mark_frame_nav(client, "F_Hauptframe")
    confirm_handled = "none"
    confirm_text = ""
    try:
        with page_nav_trigger_scope("internalEventShop", clock_fn=ctx.clock):
            safe_click(client, cont_btn)
    except UnexpectedAlertPresentException:
        handled = _handle_open_alert(driver, offer_name=offer_name, color=color)
        if handled is not None:
            confirm_handled, confirm_text = handled

    deadline = time.monotonic() + 5.0
    after_html = ""
    while time.monotonic() <= deadline:
        try:
            handled = _handle_open_alert(driver, offer_name=offer_name, color=color)
            if handled is not None:
                if confirm_handled == "none":
                    confirm_handled, confirm_text = handled
                continue
        except UnexpectedAlertPresentException:
            handled = _handle_open_alert(driver, offer_name=offer_name, color=color)
            if handled is not None and confirm_handled == "none":
                confirm_handled, confirm_text = handled
            continue

        cur_tok: object = None
        tok_ok = False
        try:
            cur_tok = driver.execute_script(
                "return (typeof window.__siNavToken === 'string') ? window.__siNavToken : null;"
            )
            tok_ok = True
        except UnexpectedAlertPresentException:
            handled = _handle_open_alert(driver, offer_name=offer_name, color=color)
            if handled is not None and confirm_handled == "none":
                confirm_handled, confirm_text = handled
            continue
        except _LOOKUP_ERRORS:
            tok_ok = False
        if tok_ok and nav_tok is not None and cur_tok != nav_tok:
            after_html = str(
                client._wait_frame_ready("F_Hauptframe", expected_action="internalEventShop", nav_token=nav_tok) or ""
            )
            break
        with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError):
            cur_html = str(driver.page_source or "")
            if is_confirmed_event_shop_html(cur_html):
                cur_gifts = parse_header_gift_counters(cur_html) or {}
                spent = int(before_gifts.get(color, 0)) - int(cur_gifts.get(color, 0))
                if spent == expected_cost:
                    after_html = cur_html
                    break
        time.sleep(0.05)

    if not after_html:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError):
            after_html = str(driver.page_source or "")
    if confirm_handled == "none":
        with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError):
            extra_alert = _dismiss_alert_if_any(driver)
            if extra_alert:
                confirm_text = redact_text(extra_alert)[:160]
    return after_html, confirm_handled, confirm_text


def execute_buy_christmas_offer_impl(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    *,
    tier: int,
    idx: int,
    amount: int = 1,
    expected_cost: int | None = None,
    expected_name: str | None = None,
    allow_counter_trap: bool = False,
    stacking_state: Mapping[str, object] | None = None,
    boost_day_start_utc: str = "",
    now_ts: float | None = None,
) -> BuyChristmasOfferExecResult:
    """Open `internalEventShop`, verify live offer & balance, buy via pure Selenium clicks/inputs, and re-read."""
    before_html = str(open_header_bar_action_impl(client, "internalEventShop", priority="interactive") or "")  # type: ignore[arg-type]
    if not is_confirmed_event_shop_html(before_html):
        raise RuntimeError("Unexpected non-event-shop HTML returned while opening internalEventShop.")
    before_parsed = parse_christmas_event_shop(before_html)
    live_offer = next((o for o in before_parsed.offers if o.tier == tier and o.idx == idx), None)
    if live_offer is None:
        raise LookupError(f"Live Event Shop offer not found for tier={tier}, idx={idx}.")
    if expected_cost is not None and live_offer.cost != expected_cost:
        raise RuntimeError(
            f"Live offer cost mismatch for tier={tier} idx={idx}: expected {expected_cost}, got {live_offer.cost}."
        )
    if expected_name is not None and live_offer.name != expected_name:
        raise RuntimeError(
            f"Live offer name mismatch for tier={tier} idx={idx}: expected {expected_name!r}, got {live_offer.name!r}."
        )
    color = GIFT_TIER_TO_COLOR.get(tier, "")
    before_gifts = dict(before_parsed.gifts or {})
    live_offer_dict: dict[str, object] = {
        "tier": live_offer.tier,
        "tier_color": live_offer.tier_color,
        "name": live_offer.name,
        "cost": live_offer.cost,
        "idx": live_offer.idx,
        "input_id": live_offer.input_id,
    }
    allowed, reason, guard_err = evaluate_buy_christmas_offer_guards(
        live_offer_dict,
        gifts=before_gifts,
        amount=amount,
        allow_counter_trap=allow_counter_trap,
        stacking_state=stacking_state,
        boost_day_start_utc=boost_day_start_utc,
        now_ts=now_ts,
    )
    if not allowed:
        raise BuyOfferGuardError(guard_err, reason=reason, offer=live_offer_dict)
    total_cost = live_offer.cost * max(1, int(amount))

    driver = client.driver
    if driver is None:
        raise RuntimeError("Browser driver not attached.")
    _ensure_tier_tab_visible(client, driver, tier=tier)
    trigger_a = _find_buy_trigger(driver, tier=tier, idx=idx, cost=live_offer.cost)
    safe_click(client, trigger_a)
    cont_btn = _fill_amount_and_find_continue(
        client, driver, tier=tier, idx=idx, cost=live_offer.cost, amount=amount, input_id=live_offer.input_id
    )
    after_html, confirm_handled, confirm_text = _click_continue_and_confirm(
        ctx,
        client,
        driver,
        cont_btn,
        offer_name=live_offer.name,
        color=color,
        before_gifts=before_gifts,
        expected_cost=total_cost,
    )
    after_gifts = dict(parse_header_gift_counters(after_html) or {})
    return BuyChristmasOfferExecResult(
        before_html=before_html,
        after_html=after_html,
        before_offer=live_offer,
        before_gifts=before_gifts,
        after_gifts=after_gifts,
        confirm_handled=confirm_handled,
        confirm_text=confirm_text,
    )


__all__ = ["BuyChristmasOfferExecResult", "BuyOfferGuardError", "execute_buy_christmas_offer_impl"]
