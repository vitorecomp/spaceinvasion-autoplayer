"""Pure-Selenium DOM executor for `internalGoldShop` chests and Gold Market offers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import contextlib
from dataclasses import dataclass
import re
import time

from selenium.webdriver.common.by import By

from backend.core.gold_shop_spend_policy import classify_gold_market_offer
from backend.core.page_timing import begin_page_load, page_nav_trigger_scope
from backend.core.redaction import redact_text
from backend.parsing.gold_shop import GoldShopOffer, GoldShopStatus, parse_gold_event_shop
from backend.session.client import RateLimitError, is_server_rate_limit_html
from backend.session.client._event_nav import open_header_bar_action_impl
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebDriverLike, WebElementLike
from backend.session.executor._dom import mark_frame_nav, safe_click
from backend.session.executor._planet_state import pace_client_action
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext

_FORBIDDEN_CTRL_RE = re.compile(
    r"\b(?:urplasma|gotoshop|globalcollect|payment|checkout|eur|usd|planet\s*move|planeten[\s-]*umzug)\b|[€$£]",
    re.IGNORECASE | re.ASCII,
)
_BP4_RE = re.compile(r"buy_pack\(\s*(['\"])(.*?)\1\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(['\"])([^'\"]*)\5\s*\)", re.I | re.S)
_BP5_RE = re.compile(r"buy_pack\(\s*(\d+)\s*,\s*(['\"])(.*?)\2\s*,\s*(\d+)\s*,\s*(\d+)\s*,", re.I | re.S)
_LOOKUP_ERRS: tuple[type[BaseException], ...] = (AttributeError, *SELENIUM_NAV_ERRORS)


class GoldShopGuardError(RuntimeError):
    """Fail-closed Gold Shop guard refusal carrying `reason` and optional offer info."""

    def __init__(self, message: str, *, reason: str, offer: Mapping[str, object] | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.offer = dict(offer) if offer is not None else None


@dataclass(frozen=True)
class OpenGoldChestsExecResult:
    """Verified pre/post DOM & balance state for `open_gold_chests`."""

    dry_run: bool
    executed: bool
    batch_size: int
    before_html: str
    after_html: str
    before_chests: int
    after_chests: int
    before_gold: int
    after_gold: int
    before_status: GoldShopStatus
    after_status: GoldShopStatus


@dataclass(frozen=True)
class BuyGoldOfferExecResult:
    """Verified pre/post DOM, modal, & balance state for `buy_gold_market_offer`."""

    dry_run: bool
    executed: bool
    idx: int
    amount: int
    unit_cost: int
    total_cost: int
    offer_name: str
    before_html: str
    after_html: str
    before_gold: int
    after_gold: int
    modal_item: str
    modal_price: str
    before_offer: GoldShopOffer
    before_status: GoldShopStatus
    after_status: GoldShopStatus


def _is_safe_ctrl(el: WebElementLike) -> bool:
    blob = " ".join(str(el.get_attribute(k) or "") for k in ("value", "onclick", "href")) + f" {el.text or ''}"
    return bool(blob.strip()) and not _FORBIDDEN_CTRL_RE.search(blob) and bool(el.is_displayed())


def _open_gold_shop(client: BrowserClientLike) -> tuple[str, GoldShopStatus]:
    html = str(open_header_bar_action_impl(client, "internalGoldShop", priority="interactive") or "")  # type: ignore[arg-type]
    if is_server_rate_limit_html(html):
        raise RateLimitError("Rate limit page returned while opening internalGoldShop.", retry_after=30.0)
    st = parse_gold_event_shop(html)
    if not st.page_present:
        raise RuntimeError("Unexpected non-Gold-Shop HTML returned while opening internalGoldShop.")
    return html, st


def _click_and_wait(
    ctx: ExecutorContext | None,
    client: BrowserClientLike,
    driver: WebDriverLike,
    el: WebElementLike,
    done_pred: Callable[[GoldShopStatus], bool],
) -> str:
    begin_page_load("internalEventShop")
    if ctx is not None:
        pace_client_action(ctx, client, priority="interactive")
    nav_tok = mark_frame_nav(client, "F_Hauptframe")
    with page_nav_trigger_scope("internalEventShop", clock_fn=ctx.clock if ctx is not None else time.monotonic):
        safe_click(client, el)
    deadline = time.monotonic() + 5.0
    while time.monotonic() <= deadline:
        cur_tok, tok_ok = None, False
        with contextlib.suppress(*_LOOKUP_ERRS):
            cur_tok = driver.execute_script(
                "return (typeof window.__siNavToken === 'string') ? window.__siNavToken : null;"
            )
            tok_ok = True
        if tok_ok and nav_tok is not None and cur_tok != nav_tok:
            return str(
                client._wait_frame_ready("F_Hauptframe", expected_action="internalEventShop", nav_token=nav_tok) or ""
            )
        with contextlib.suppress(*_LOOKUP_ERRS):
            cur_html = str(driver.page_source or "")
            if is_server_rate_limit_html(cur_html):
                return cur_html
            if (st := parse_gold_event_shop(cur_html)).page_present and done_pred(st):
                return cur_html
        time.sleep(0.05)
    with contextlib.suppress(*_LOOKUP_ERRS):
        return str(driver.page_source or "")
    return ""


def execute_open_gold_chests_impl(
    client: BrowserClientLike,
    batch_size: int,
    *,
    dry_run: bool = True,
    ctx: ExecutorContext | None = None,
) -> OpenGoldChestsExecResult:
    """Inspect or open `batch_size` (`1`, `5`, `10`) free Gold Chests on `internalGoldShop`."""
    if batch_size not in (1, 5, 10):
        raise ValueError(f"Unsupported chest batch_size={batch_size}; allowed values are 1, 5, 10.")
    if (driver := client.driver) is None:
        raise RuntimeError("Browser driver is not attached.")
    before_html, before_st = _open_gold_shop(client)
    before_gold = int(before_st.gold_balance or 0)
    if before_st.unopened_chests < batch_size:
        raise GoldShopGuardError(
            f"Only {before_st.unopened_chests} chest(s) available (need {batch_size}).", reason="insufficient_chests"
        )
    b_re = re.compile(rf"(?:[?&])chest={batch_size}(?:[&#'\";\s]|$)", re.I | re.ASCII)
    css = f'[onclick*="autoevent=1"][onclick*="chest={batch_size}"], a[href*="autoevent=1"][href*="chest={batch_size}"]'
    btn = next(
        (
            e
            for e in driver.find_elements(By.CSS_SELECTOR, css) or ()
            if _is_safe_ctrl(e) and b_re.search(f"{e.get_attribute('onclick') or ''} {e.get_attribute('href') or ''}")
        ),
        None,
    )
    if btn is None:
        raise LookupError(f"Visible safe chest={batch_size} button not found on internalGoldShop.")
    if dry_run:
        return OpenGoldChestsExecResult(
            True,
            False,
            batch_size,
            before_html,
            "",
            before_st.unopened_chests,
            before_st.unopened_chests,
            before_gold,
            before_gold,
            before_st,
            before_st,
        )
    after_html = _click_and_wait(
        ctx, client, driver, btn, lambda st: st.unopened_chests <= before_st.unopened_chests - batch_size
    )
    if is_server_rate_limit_html(after_html):
        raise RateLimitError("Rate limit page returned after opening Gold chests.", retry_after=30.0)
    after_st = parse_gold_event_shop(after_html)
    if not after_st.page_present or after_st.unopened_chests > before_st.unopened_chests - batch_size:
        raise RuntimeError(
            f"Chest opening verification failed: {before_st.unopened_chests} -> {after_st.unopened_chests}."
        )
    if after_st.gold_balance is None or after_st.gold_balance < before_gold:
        raise RuntimeError(f"Gold verification failed after chest open: {before_gold} -> {after_st.gold_balance}.")
    return OpenGoldChestsExecResult(
        False,
        True,
        batch_size,
        before_html,
        after_html,
        before_st.unopened_chests,
        after_st.unopened_chests,
        before_gold,
        int(after_st.gold_balance),
        before_st,
        after_st,
    )


def _find_buy_pack_continue(driver: WebDriverLike, *, idx: int, cost: int) -> WebElementLike | None:
    for css in (
        f'#gold-amount-{idx} input[value="continue"]',
        f'#gold-amount-{idx} [onclick*="buy_pack"]',
        '[onclick*="buy_pack"]',
    ):
        for el in driver.find_elements(By.CSS_SELECTOR, css) or ():
            oc = str(el.get_attribute("onclick") or "")
            m4, m5 = _BP4_RE.search(oc), _BP5_RE.search(oc)
            ok = (
                (int(m4.group(3)) == cost and int(m4.group(4)) == idx)
                if m4
                else (m5 is not None and int(m5.group(4)) == cost and int(m5.group(5)) == idx)
            )
            if ok and _is_safe_ctrl(el):
                return el
    return None


def _reveal_amount_input(
    client: BrowserClientLike, driver: WebDriverLike, *, idx: int, input_id: str
) -> WebElementLike:
    eff_id = input_id or f"gold-amount-{idx}-input"

    def _vis() -> WebElementLike | None:
        return next(
            (e for e in driver.find_elements(By.CSS_SELECTOR, f"#{eff_id}") or () if bool(e.is_displayed())), None
        )

    if (inp := _vis()) is not None:
        return inp
    for sel in (
        f'[onclick*="gold-amount-{idx}"]',
        f'[href*="gold-amount-{idx}"]',
        f'[data-offer-idx="{idx}"]',
        f"div.nachricht:has(#gold-amount-{idx})",
    ):
        clicked = False
        with contextlib.suppress(*_LOOKUP_ERRS):
            if (
                trg := next((e for e in driver.find_elements(By.CSS_SELECTOR, sel) or () if _is_safe_ctrl(e)), None)
            ) is not None:
                safe_click(client, trg)
                clicked = True
        if not clicked:
            continue
        sub_dl = time.monotonic() + 0.35
        while time.monotonic() <= sub_dl:
            with contextlib.suppress(*_LOOKUP_ERRS):
                if (inp := _vis()) is not None:
                    return inp
            time.sleep(0.05)
    raise LookupError(f"Quantity popup input #{eff_id} remained hidden for idx={idx}.")


def _wait_and_verify_overlay(
    driver: WebDriverLike, *, offer_name: str, total_cost: int
) -> tuple[WebElementLike, str, str]:
    deadline = time.monotonic() + 1.2
    while time.monotonic() <= deadline:
        try:
            if any(bool(o.is_displayed()) for o in driver.find_elements(By.CSS_SELECTOR, "#gs-overlay") or ()):
                it = next((e for e in driver.find_elements(By.CSS_SELECTOR, "#gs-ov-item") or ()), None)
                pr = next((e for e in driver.find_elements(By.CSS_SELECTOR, "#gs-ov-price") or ()), None)
                go = next(
                    (e for e in driver.find_elements(By.CSS_SELECTOR, "button.gsov__go") or () if _is_safe_ctrl(e)),
                    None,
                )
                if it is not None and pr is not None and go is not None:
                    item_txt = redact_text(" ".join(str(it.text or "").split()))
                    price_txt = redact_text(" ".join(str(pr.text or "").split()))
                    digits = re.sub(r"[^\d]", "", price_txt)
                    safe_modal = not _FORBIDDEN_CTRL_RE.search(f"{item_txt} {price_txt}")
                    price_ok = safe_modal and bool(digits) and int(digits) == total_cost
                    item_ok = (
                        safe_modal
                        and bool(item_txt)
                        and (offer_name.lower() in item_txt.lower() or item_txt.lower() in offer_name.lower())
                    )
                    if not price_ok or not item_ok:
                        for c_btn in driver.find_elements(By.CSS_SELECTOR, "button.gsov__cancel") or ():
                            if bool(c_btn.is_displayed()):
                                c_btn.click()
                                break
                        raise GoldShopGuardError(
                            f"Modal mismatch: item={item_txt!r} price={price_txt!r} expected={total_cost}.",
                            reason="modal_mismatch",
                        )
                    return go, item_txt, price_txt
        except GoldShopGuardError:
            raise
        except _LOOKUP_ERRS:
            pass
        time.sleep(0.05)
    raise LookupError("Confirmation modal #gs-overlay / button.gsov__go did not open.")


def execute_buy_gold_market_offer_impl(
    client: BrowserClientLike,
    idx: int,
    amount: int = 1,
    *,
    dry_run: bool = True,
    ctx: ExecutorContext | None = None,
    expected_cost: int | None = None,
    expected_name: str | None = None,
) -> BuyGoldOfferExecResult:
    """Inspect or buy `amount` of Gold Market offer `idx` via `#gold-amount-<idx>` + `#gs-overlay`."""
    if idx < 0 or not (1 <= amount <= 50):
        raise ValueError(f"Invalid Gold Market purchase params idx={idx}, amount={amount}.")
    if (driver := client.driver) is None:
        raise RuntimeError("Browser driver is not attached.")
    before_html, before_st = _open_gold_shop(client)
    offer = next((o for o in before_st.offers if o.idx == idx), None)
    if offer is None:
        raise LookupError(f"Live Gold Market offer not found for idx={idx}.")
    if offer.forbidden or bool(classify_gold_market_offer(offer.name, forbidden=offer.forbidden)["is_forbidden"]):
        raise GoldShopGuardError(f"Refused forbidden Gold Market offer '{offer.name}'.", reason="forbidden_offer")
    if expected_cost is not None and offer.cost != expected_cost:
        raise RuntimeError(f"Offer cost mismatch for idx={idx}: expected {expected_cost}, got {offer.cost}.")
    if expected_name is not None and offer.name != expected_name:
        raise RuntimeError(f"Offer name mismatch for idx={idx}: expected {expected_name!r}, got {offer.name!r}.")
    before_gold = int(before_st.gold_balance) if before_st.gold_balance is not None else -1
    total_cost = offer.cost * amount
    if before_gold < total_cost or offer.cost <= 0:
        raise GoldShopGuardError(
            f"Insufficient Gold ({before_gold}) for {amount}x '{offer.name}'.", reason="insufficient_gold"
        )
    if dry_run:
        return BuyGoldOfferExecResult(
            True,
            False,
            idx,
            amount,
            offer.cost,
            total_cost,
            offer.name,
            before_html,
            "",
            before_gold,
            before_gold,
            "",
            "",
            offer,
            before_st,
            before_st,
        )
    inp = _reveal_amount_input(client, driver, idx=idx, input_id=offer.input_id)
    inp.clear()
    inp.send_keys(str(amount))
    if str(inp.get_attribute("value") or "").strip() != str(amount):
        raise RuntimeError(f"Failed setting Gold offer quantity input for idx={idx} to {amount}.")
    if (cont_btn := _find_buy_pack_continue(driver, idx=idx, cost=offer.cost)) is None:
        raise LookupError(f"Visible buy_pack continue button not found inside #gold-amount-{idx}.")
    safe_click(client, cont_btn)
    go_btn, modal_item, modal_price = _wait_and_verify_overlay(driver, offer_name=offer.name, total_cost=total_cost)
    after_html = _click_and_wait(
        ctx,
        client,
        driver,
        go_btn,
        lambda st: st.gold_balance is not None and st.gold_balance == before_gold - total_cost,
    )
    if is_server_rate_limit_html(after_html):
        raise RateLimitError("Rate limit page returned after Gold Market confirmation.", retry_after=30.0)
    after_st = parse_gold_event_shop(after_html)
    if not after_st.page_present or after_st.gold_balance != before_gold - total_cost:
        raise RuntimeError(f"Gold deduction failed: expected {before_gold - total_cost}, got {after_st.gold_balance}.")
    return BuyGoldOfferExecResult(
        False,
        True,
        idx,
        amount,
        offer.cost,
        total_cost,
        offer.name,
        before_html,
        after_html,
        before_gold,
        int(after_st.gold_balance),
        modal_item,
        modal_price,
        offer,
        before_st,
        after_st,
    )


__all__ = [
    "BuyGoldOfferExecResult",
    "GoldShopGuardError",
    "OpenGoldChestsExecResult",
    "execute_buy_gold_market_offer_impl",
    "execute_open_gold_chests_impl",
]
