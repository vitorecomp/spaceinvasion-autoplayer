"""Guarded visible-click `internalShop` free-offer inspection & claiming flow."""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import parse_qs, urlparse

from selenium.common.exceptions import UnexpectedAlertPresentException
from selenium.webdriver.common.by import By

from backend.parsing.missions import parse_header_planet_options
from backend.parsing.shop_free import (
    SUPPORTED_FREE_SHOP_ITEMS,
    ShopBalanceSnapshot,
    ShopClaimReceivedInfo,
    ShopFreeControlSpec,
    ShopFreeOfferInspection,
    balances_changed,
    inspect_shop_free_offer,
    is_free_exp_shop_buy_onclick,
    parse_shop_claim_received_info,
    read_shop_balances,
)
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebDriverLike, WebElementLike
from backend.session.client._shop_claim_modal import (
    SHOP_CLAIM_ERRORS,
    ShopClaimError,
    ShopFreeClaimResult,
    is_shop_el_visible,
    scroll_and_click_once,
    settle_after_claim_and_read,
)
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.client.guards import PageGuardChecker
from backend.session.limiter import RateLimitError

_OFFERS_TAB_SELECTORS: tuple[str, ...] = (
    '#se-menu button.se-mi[data-sec="angebote"]',
    'button.se-mi[data-sec="angebote"]',
    '#se-menu button[data-sec="angebote"]',
    'button[data-sec="angebote"]',
)


def _find_visible_offers_tab_button(driver: WebDriverLike) -> WebElementLike:
    for sel in _OFFERS_TAB_SELECTORS:
        try:
            hits = [c for c in driver.find_elements(By.CSS_SELECTOR, sel) if is_shop_el_visible(c)]
        except SELENIUM_NAV_ERRORS:
            hits = []
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise ShopClaimError(
                "Multiple visible 'Offers' tab buttons found on internalShop.", error_code="shop_offers_tab_ambiguous"
            )
    try:
        menu_btns = [b for b in driver.find_elements(By.CSS_SELECTOR, "#se-menu button") if is_shop_el_visible(b)]
    except SELENIUM_NAV_ERRORS:
        menu_btns = []
    text_hits = [b for b in menu_btns if " ".join(str(b.text or "").split()).lower() == "offers"]
    if len(text_hits) == 1:
        return text_hits[0]
    raise ShopClaimError(
        "Visible 'Offers' tab button was not found on internalShop.", error_code="shop_offers_tab_not_found"
    )


def _locate_live_free_control(driver: WebDriverLike, ctrl: ShopFreeControlSpec) -> WebElementLike:
    if ctrl.kind == "blackfriday_anchor":
        candidates = [
            el for el in driver.find_elements(By.CSS_SELECTOR, 'a[href*="blackfriday=free"]') if is_shop_el_visible(el)
        ]
        verified: list[WebElementLike] = []
        for el in candidates:
            href = str(el.get_attribute("href") or "")
            txt = " ".join(str(el.text or "").split())
            qs = parse_qs(urlparse(href).query)
            if "claim" in txt.lower() and "free" in [v.lower() for v in qs.get("blackfriday", ())]:
                if not any(k in qs for k in ("price", "cost", "urplasma", "amount", "bits", "eur", "usd")):
                    verified.append(el)
        if len(verified) == 1:
            return verified[0]
        raise ShopClaimError(
            f"Expected 1 live free Black Friday control, found {len(verified)}.",
            error_code="shop_free_ambiguous_control" if len(verified) > 1 else "shop_free_control_not_found",
        )

    candidates = [
        el
        for el in driver.find_elements(By.CSS_SELECTOR, '.expz [onclick*="expShopBuy"], .expz[onclick*="expShopBuy"]')
        if is_shop_el_visible(el)
    ]
    verified_exp = [el for el in candidates if is_free_exp_shop_buy_onclick(str(el.get_attribute("onclick") or ""))]
    if len(verified_exp) == 1:
        return verified_exp[0]
    raise ShopClaimError(
        f"Expected 1 live free Expansion Tier I control, found {len(verified_exp)}.",
        error_code="shop_free_ambiguous_control" if len(verified_exp) > 1 else "shop_free_control_not_found",
    )


def _safe_capture_shop_html(driver: WebDriverLike, snap_box: dict[str, str]) -> str:
    if snap_box.get("html"):
        return snap_box["html"]
    try:
        return str(driver.page_source or "")
    except SHOP_CLAIM_ERRORS:
        return ""


def _run_live_claim_click(
    driver: WebDriverLike,
    guards: PageGuardChecker,
    frames: FrameNavigator,
    *,
    item: str,
    inspection: ShopFreeOfferInspection,
    balances_before: ShopBalanceSnapshot,
    preferred_pid: int | None,
) -> ShopFreeClaimResult:
    assert inspection.control is not None
    target_el = _locate_live_free_control(driver, inspection.control)
    nav_tok = frames.mark_frame_navigation("F_Hauptframe")
    frames.switch_frame("F_Hauptframe")
    clicked = False
    snap_box: dict[str, str] = {"html": "", "alert": ""}
    try:
        try:
            scroll_and_click_once(driver, target_el)
            clicked = True
        except UnexpectedAlertPresentException:
            clicked = True
        after_html, confirm_handled, confirm_text = settle_after_claim_and_read(
            driver,
            guards,
            frames,
            item=item,
            balances_before=balances_before,
            nav_token=nav_tok,
            snap_box=snap_box,
        )
        balances_after = read_shop_balances(after_html)
        after_insp = inspect_shop_free_offer(after_html, item)
        claimed_or_gone = (
            (not after_insp.card_present) or after_insp.claimed_hint or (after_insp.eligible_control_count == 0)
        )
        received = parse_shop_claim_received_info(after_html, before_contents=inspection.contents)
        return ShopFreeClaimResult(
            executed=True,
            dry_run=False,
            item=item,
            inspection=inspection,
            balances_before=balances_before,
            balances_after=balances_after,
            balance_unchanged=(not balances_changed(balances_before, balances_after)),
            claimed_or_gone=claimed_or_gone,
            confirm_handled=confirm_handled,
            confirm_text=confirm_text,
            received=received,
            after_html=after_html,
            preferred_planet_id=preferred_pid,
        )
    except (AntiBotChallengeError, RateLimitError, SpaceInvasionAuthError):
        raise
    except ShopClaimError as exc:
        if clicked and not exc.clicked:
            raise ShopClaimError(
                str(exc),
                error_code=exc.error_code,
                status_code=exc.status_code,
                clicked=True,
                after_html=_safe_capture_shop_html(driver, snap_box),
                alert_text=snap_box["alert"],
                balances_before=balances_before,
                card_title=inspection.card_title,
                control_text=inspection.control.text,
                control_target=inspection.control.safe_target,
                contents=inspection.contents,
                preferred_planet_id=preferred_pid,
            ) from exc
        raise
    except SHOP_CLAIM_ERRORS as exc:
        if not clicked:
            raise
        raise ShopClaimError(
            f"Post-click error claiming {inspection.card_title!r}: {type(exc).__name__}: {exc}",
            error_code="shop_claim_post_click_error",
            status_code=500,
            clicked=True,
            after_html=_safe_capture_shop_html(driver, snap_box),
            alert_text=snap_box["alert"],
            balances_before=balances_before,
            card_title=inspection.card_title,
            control_text=inspection.control.text,
            control_target=inspection.control.safe_target,
            contents=inspection.contents,
            preferred_planet_id=preferred_pid,
        ) from exc


def claim_free_shop_offer_impl(
    state: ClientSessionState,
    guards: PageGuardChecker,
    frames: FrameNavigator,
    *,
    navigate_menu_fn: Callable[..., str],
    item: str,
    dry_run: bool = True,
) -> ShopFreeClaimResult:
    """Open `internalShop`, open Offers tab via visible click, verify free/0 guards, and optionally claim once."""
    if item not in SUPPORTED_FREE_SHOP_ITEMS:
        raise ShopClaimError(
            f"Unsupported free shop item {item!r}; allowed: {', '.join(SUPPORTED_FREE_SHOP_ITEMS)}.",
            error_code="unsupported_shop_free_item",
            status_code=400,
        )

    driver = state.driver
    shop_html = str(navigate_menu_fn("internalShop", priority="interactive") or "")
    guards.check_page_guards(shop_html)
    guards.check_portal_redirect(shop_html, context_msg="Portal redirect while opening internalShop.")

    frames.switch_frame("F_Hauptframe")
    pre_insp = inspect_shop_free_offer(shop_html, item)
    if not pre_insp.offers_section_active:
        tab_btn = _find_visible_offers_tab_button(driver)
        scroll_and_click_once(driver, tab_btn)
        frames.switch_frame("F_Hauptframe")
        offers_html = str(driver.page_source or "")
        guards.check_page_guards(offers_html)
        guards.check_portal_redirect(offers_html, context_msg="Portal redirect while opening internalShop Offers tab.")
    else:
        offers_html = shop_html

    preferred_pid = next((o.planet_id for o in parse_header_planet_options(offers_html) if o.selected), None)
    balances_before = read_shop_balances(offers_html)
    inspection = inspect_shop_free_offer(offers_html, item)
    if inspection.blocked_reason is not None or inspection.control is None:
        raise ShopClaimError(
            inspection.blocked_reason or f"Free item {item!r} is not claimable on internalShop.",
            error_code=inspection.blocked_code or "shop_free_blocked",
            status_code=409,
        )

    if dry_run:
        return ShopFreeClaimResult(
            executed=False,
            dry_run=True,
            item=item,
            inspection=inspection,
            balances_before=balances_before,
            balances_after=balances_before,
            balance_unchanged=True,
            claimed_or_gone=False,
            confirm_handled="none",
            confirm_text="",
            received=ShopClaimReceivedInfo(items=inspection.contents, transmitter_games=0),
            preferred_planet_id=preferred_pid,
        )

    return _run_live_claim_click(
        driver,
        guards,
        frames,
        item=item,
        inspection=inspection,
        balances_before=balances_before,
        preferred_pid=preferred_pid,
    )


__all__ = ["ShopClaimError", "ShopFreeClaimResult", "claim_free_shop_offer_impl"]
