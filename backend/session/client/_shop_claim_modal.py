"""Dialog/confirm verification and post-click settle helpers for `shop_claim_free`."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from selenium.common.exceptions import NoAlertPresentException, UnexpectedAlertPresentException
from selenium.webdriver.common.by import By

from backend.core.bounded_poll import run_bounded_poll
from backend.core.redaction import redact_text
from backend.parsing.shop_free import (
    ShopBalanceSnapshot,
    ShopClaimReceivedInfo,
    ShopFreeOfferInspection,
    inspect_shop_free_offer,
    verify_shop_free_confirm_dialog,
)
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    client_monotonic,
    client_sleep,
)
from backend.session.client.frames import FrameNavigator
from backend.session.client.guards import PageGuardChecker

SHOP_CLAIM_ERRORS: tuple[type[BaseException], ...] = (
    *SELENIUM_NAV_ERRORS,
    ValueError,
    TypeError,
    KeyError,
    RuntimeError,
    AttributeError,
    OSError,
)


class ShopClaimError(RuntimeError):
    """Explicit guardrail refusal or browser failure during `shop_claim_free`."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "shop_claim_failed",
        status_code: int = 409,
        clicked: bool = False,
        after_html: str = "",
        alert_text: str = "",
        balances_before: ShopBalanceSnapshot | None = None,
        card_title: str = "",
        control_text: str = "",
        control_target: str = "",
        contents: tuple[str, ...] = (),
        preferred_planet_id: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code
        self.clicked = clicked
        self.after_html = after_html
        self.alert_text = alert_text
        self.balances_before = balances_before
        self.card_title = card_title
        self.control_text = control_text
        self.control_target = control_target
        self.contents = contents
        self.preferred_planet_id = preferred_planet_id


@dataclass(frozen=True)
class ShopFreeClaimResult:
    """Complete pre/post state for a dry-run or live `shop_claim_free` call."""

    executed: bool
    dry_run: bool
    item: str
    inspection: ShopFreeOfferInspection
    balances_before: ShopBalanceSnapshot
    balances_after: ShopBalanceSnapshot
    balance_unchanged: bool
    claimed_or_gone: bool
    confirm_handled: str
    confirm_text: str
    received: ShopClaimReceivedInfo
    after_html: str = ""
    preferred_planet_id: int | None = None


def is_shop_el_visible(el: WebElementLike) -> bool:
    """Safely check whether a WebElement is currently displayed."""
    try:
        return bool(el.is_displayed())
    except SELENIUM_NAV_ERRORS:
        return False


def scroll_and_click_once(driver: WebDriverLike, el: WebElementLike) -> None:
    """Scroll element into view and click it once via ordinary WebDriver click."""
    try:
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", el)
    except SELENIUM_NAV_ERRORS:
        pass
    el.click()


def _check_js_confirm(driver: WebDriverLike, snap_box: dict[str, str]) -> tuple[str, str] | None:
    try:
        alert = driver.switch_to.alert
    except (NoAlertPresentException, AttributeError):
        return None
    raw_txt = redact_text(str(alert.text or ""))
    snap_box["alert"] = raw_txt
    verdict = verify_shop_free_confirm_dialog(dialog_text=raw_txt)
    if not verdict.is_free_zero:
        alert.dismiss()
        raise ShopClaimError(
            f"Aborted unsafe JS confirm dialog: {verdict.reason}", error_code="shop_free_unsafe_confirm"
        )
    alert.accept()
    return "accepted_alert", raw_txt


def _read_first_visible_text(driver: WebDriverLike, modal: WebElementLike, selector: str) -> str:
    try:
        for el in modal.find_elements(By.CSS_SELECTOR, selector):
            return " ".join(str(el.text or "").split())
    except SELENIUM_NAV_ERRORS:
        pass
    try:
        el2 = driver.find_element(By.CSS_SELECTOR, selector)
        return " ".join(str(el2.text or "").split())
    except SELENIUM_NAV_ERRORS:
        return ""


def _check_inpage_modal(
    driver: WebDriverLike,
    *,
    balances_before: ShopBalanceSnapshot,
    mark_nav_fn: Callable[[str], str],
    already_claimed: bool,
) -> tuple[str, str, str | None] | None:
    try:
        modals = [
            m for m in driver.find_elements(By.CSS_SELECTOR, '#se-modal, [role="dialog"]') if is_shop_el_visible(m)
        ]
    except SELENIUM_NAV_ERRORS:
        return None
    active_modal = next((m for m in modals if str(m.get_attribute("id") or "") != "se-odds"), None)
    if active_modal is None:
        return None

    modal_id = str(active_modal.get_attribute("id") or "")
    price_txt = _read_first_visible_text(driver, active_modal, "#se-m-p")
    after_txt = _read_first_visible_text(driver, active_modal, "#se-m-after")
    ok_btns = [b for b in active_modal.find_elements(By.CSS_SELECTOR, "#se-m-ok, .se-btn--ok") if is_shop_el_visible(b)]
    ok_txt = " ".join(str(ok_btns[0].text or "").split()) if ok_btns else ""
    dlg_txt = redact_text(" ".join(str(active_modal.text or "").split()))

    # A post-claim result/thanks dialog has no confirm OK button and no price/after fields; leave for finally cleanup.
    if already_claimed and modal_id != "se-modal" and not ok_btns and not price_txt and not after_txt:
        return "thanks_dialog", dlg_txt, None

    verdict = verify_shop_free_confirm_dialog(
        price_text=price_txt,
        dialog_text=dlg_txt,
        button_text=ok_txt,
        after_text=after_txt,
        balances_before=balances_before,
    )
    if not verdict.is_free_zero or len(ok_btns) != 1:
        for close_el in active_modal.find_elements(By.CSS_SELECTOR, 'button[data-close="1"], button'):
            if is_shop_el_visible(close_el) and (
                "abort" in str(close_el.text or "").lower() or close_el.get_attribute("data-close")
            ):
                scroll_and_click_once(driver, close_el)
                break
        reason = verdict.reason or "Missing unique confirmation button inside shop modal."
        raise ShopClaimError(f"Aborted unsafe confirmation modal: {reason}", error_code="shop_free_unsafe_confirm")

    new_tok = mark_nav_fn("F_Hauptframe")
    scroll_and_click_once(driver, ok_btns[0])
    return "accepted_modal", dlg_txt, new_tok


def settle_after_claim_and_read(
    driver: WebDriverLike,
    guards: PageGuardChecker,
    frames: FrameNavigator,
    *,
    item: str,
    balances_before: ShopBalanceSnapshot,
    nav_token: str,
    snap_box: dict[str, str],
) -> tuple[str, str, str]:
    """Handle any post-click JS/modal confirmation safely, wait for settle, and validate HTML."""
    active_box: list[str | None] = [nav_token]

    def _step() -> tuple[bool, tuple[str, str]]:
        js_hit = _check_js_confirm(driver, snap_box)
        if js_hit is not None:
            return True, js_hit
        frames.switch_frame("F_Hauptframe")
        cur_html = str(driver.page_source or "")
        if cur_html:
            snap_box["html"] = cur_html
        cur_insp = inspect_shop_free_offer(cur_html, item)
        already_claimed = not cur_insp.card_present or cur_insp.claimed_hint or cur_insp.eligible_control_count == 0
        modal_hit = _check_inpage_modal(
            driver,
            balances_before=balances_before,
            mark_nav_fn=frames.mark_frame_navigation,
            already_claimed=already_claimed,
        )
        if modal_hit is not None:
            c_h, c_t, a_tok = modal_hit
            active_box[0] = a_tok
            return True, (c_h, c_t)
        try:
            cur_tok = driver.execute_script(
                "return (typeof window.__siNavToken === 'string') ? window.__siNavToken : null;"
            )
        except UnexpectedAlertPresentException:
            return False, ("none", "")
        except SELENIUM_NAV_ERRORS:
            cur_tok = None
        if (active_box[0] is not None and cur_tok != active_box[0]) or already_claimed:
            return True, ("none", "")
        return False, ("none", "")

    res, _ = run_bounded_poll(
        _step,
        timeout_s=2.5,
        poll_s=0.1,
        max_timeout_s=2.5,
        wait_label="shop.claim_settle",
        clock_fn=client_monotonic,
        sleep_fn=client_sleep,
        emit_timeout_event=False,
    )
    confirm_handled, confirm_text = res if res is not None else ("none", "")
    active_tok = active_box[0]

    if active_tok is not None:
        try:
            frames.switch_frame("F_Hauptframe")
            after_html = frames.wait_frame_ready("F_Hauptframe", expected_action="internalShop", nav_token=active_tok)
        except SpaceInvasionAuthError:
            after_html = str(driver.page_source or "")
    else:
        frames.switch_frame("F_Hauptframe")
        after_html = str(driver.page_source or "")
    if after_html:
        snap_box["html"] = after_html
    guards.check_page_guards(after_html)
    guards.check_portal_redirect(after_html, context_msg="Portal redirect while re-reading internalShop after claim.")
    return after_html, confirm_handled, confirm_text


__all__ = [
    "SHOP_CLAIM_ERRORS",
    "ShopClaimError",
    "ShopFreeClaimResult",
    "is_shop_el_visible",
    "scroll_and_click_once",
    "settle_after_claim_and_read",
]
