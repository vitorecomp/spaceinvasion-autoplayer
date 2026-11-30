"""Live DOM click helper for zero-Urplasma Advent Calendar doors (`xmasCalender=<N>`) on `internalHome`."""

from __future__ import annotations

import contextlib
import re

from selenium.common.exceptions import NoAlertPresentException, UnexpectedAlertPresentException
from selenium.webdriver.common.by import By

from backend.core.page_timing import begin_page_load, page_nav_trigger_scope
from backend.session.client._event_nav import is_login_accept_overlay_blocking
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebDriverLike, WebElementLike
from backend.session.executor._dom import mark_frame_nav, safe_click
from backend.session.executor._planet_state import pace_client_action
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext

_XMAS_DOOR_RE = re.compile(r"xmasCalen(?:de|da)r=(\d{1,2})\b", re.IGNORECASE | re.ASCII)
_FORBIDDEN_DOOR_RE = re.compile(
    r"\b(?:urplasma|buy|purchase|spend|pay|price|cost|shop)\b|[€$£]",
    re.IGNORECASE | re.ASCII,
)
_LOOKUP_ERRORS: tuple[type[BaseException], ...] = (AttributeError, *SELENIUM_NAV_ERRORS)


class DailyLoginBonusBlockingError(RuntimeError):
    """Raised when `#login-accept` blocks `internalHome` so Advent yields until bonus collection."""


def find_visible_advent_door_element(driver: WebDriverLike, door: int) -> WebElementLike | None:
    """Locate the displayed clickable Advent door element for `door` (`1..24`) rejecting shop/Urplasma links."""
    css = f'[onclick*="={door}"], a[href*="={door}"]'
    try:
        candidates = list(driver.find_elements(By.CSS_SELECTOR, css) or ())
    except _LOOKUP_ERRORS:
        return None
    for cand in candidates:
        try:
            onclick = str(cand.get_attribute("onclick") or "")
            href = str(cand.get_attribute("href") or "")
            combined = f"{onclick} {href}"
            m = _XMAS_DOOR_RE.search(combined)
            if m is None or int(m.group(1)) != int(door):
                continue
            txt = str(cand.text or "")
            if _FORBIDDEN_DOOR_RE.search(f"{combined} {txt}"):
                continue
            if not bool(cand.is_displayed()):
                continue
            return cand
        except _LOOKUP_ERRORS:
            continue
    return None


def _dismiss_any_post_click_alert(driver: WebDriverLike) -> str:
    try:
        alert = driver.switch_to.alert
    except (NoAlertPresentException, AttributeError):
        return ""
    txt = ""
    with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError):
        txt = str(alert.text or "").strip()
    with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError):
        alert.dismiss()
    return txt


def click_advent_door_on_home_impl(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    door: int,
    *,
    before_html: str = "",
) -> tuple[str, str, str]:
    """Verify `#login-accept` is absent, click visible `xmasCalender=<door>`, return `(before_html, after_html, alert_text)`."""
    eff_before = before_html
    with contextlib.suppress(AttributeError):
        client._switch_frame("F_Hauptframe")
    driver = client.driver
    if driver is None:
        raise RuntimeError("Browser driver not attached.")
    if is_login_accept_overlay_blocking(driver):
        raise DailyLoginBonusBlockingError("Daily login bonus overlay is blocking internalHome Advent door.")

    target = find_visible_advent_door_element(driver, door)
    if target is None:
        raise LookupError(f"Advent Calendar door {door} element was not visible/clickable on internalHome.")

    begin_page_load("internalHome")
    pace_client_action(ctx, client, priority="interactive")
    nav_tok = mark_frame_nav(client, "F_Hauptframe")
    alert_txt = ""
    try:
        with page_nav_trigger_scope("internalHome", clock_fn=ctx.clock):
            safe_click(client, target)
    except UnexpectedAlertPresentException:
        alert_txt = _dismiss_any_post_click_alert(client.driver)

    try:
        after_html = str(
            client._wait_frame_ready("F_Hauptframe", expected_action="internalHome", nav_token=nav_tok) or ""
        )
    except UnexpectedAlertPresentException:
        if not alert_txt:
            alert_txt = _dismiss_any_post_click_alert(client.driver)
        after_html = str(client.driver.page_source or "")
    except AttributeError:
        after_html = str(client.driver.page_source or "")
    return eff_before, after_html, alert_txt


__all__ = [
    "DailyLoginBonusBlockingError",
    "click_advent_door_on_home_impl",
    "find_visible_advent_door_element",
]
