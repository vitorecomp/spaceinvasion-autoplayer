"""Live DOM executor for free `internalEventShop` Gift-O-Mat (`#robot` / `form[name='hrobot']`) cycles."""

from __future__ import annotations

import contextlib
import re
import time

from selenium.common.exceptions import NoAlertPresentException, UnexpectedAlertPresentException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import Select

from backend.core.christmas_event import GIFT_O_MAT_HOURS_TO_OPTION, normalize_gift_o_mat_hours
from backend.core.page_timing import begin_page_load, page_nav_trigger_scope
from backend.parsing.christmas_event import is_confirmed_event_shop_html, parse_gift_o_mat_card
from backend.session.client._event_nav import open_header_bar_action_impl
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebDriverLike, WebElementLike
from backend.session.executor._dom import mark_frame_nav, safe_click
from backend.session.executor._planet_state import pace_client_action
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext

_FORBIDDEN_SHOP_RE = re.compile(
    r"\b(?:urplasma|buy_pack|gotoshop|globalcollect|purchase|spend|pay|price|cost|santa)\b|[€$£]",
    re.IGNORECASE | re.ASCII,
)
_COLLECT_TEXT_RE = re.compile(
    r"\b(?:collect|abholen|einsammeln|claim|reward|empty|leeren|haul|finish)\b",
    re.IGNORECASE | re.ASCII,
)
_LOOKUP_ERRORS: tuple[type[BaseException], ...] = (AttributeError, *SELENIUM_NAV_ERRORS)


def _dismiss_alert_if_any(driver: WebDriverLike) -> str:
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


def _find_robot_root(driver: WebDriverLike) -> WebElementLike | None:
    try:
        roots = list(driver.find_elements(By.ID, "robot") or ())
    except _LOOKUP_ERRORS:
        roots = []
    for root in roots:
        with contextlib.suppress(*_LOOKUP_ERRORS):
            if bool(root.is_displayed()):
                return root
    return None


def _is_safe_robot_control(el: WebElementLike) -> bool:
    parts = [
        str(el.get_attribute("value") or ""),
        str(el.get_attribute("onclick") or ""),
        str(el.get_attribute("href") or ""),
        str(el.text or ""),
    ]
    combined = " ".join(parts).strip()
    if not combined or _FORBIDDEN_SHOP_RE.search(combined):
        return False
    return bool(el.is_displayed())


def _find_collect_button_in_robot(driver: WebDriverLike) -> WebElementLike | None:
    css = '#robot input[type="submit"], #robot input[type="button"], #robot button, #robot a[href], #robot [onclick]'
    try:
        cands = list(driver.find_elements(By.CSS_SELECTOR, css) or ())
    except _LOOKUP_ERRORS:
        return None
    for cand in cands:
        try:
            if str(cand.get_attribute("name") or "") == "hsendBtn":
                continue
            if (
                cand.get_attribute("disabled") is not None
                or str(cand.get_attribute("aria-disabled") or "").lower() == "true"
            ):
                continue
            if not _is_safe_robot_control(cand):
                continue
            typ = str(cand.get_attribute("type") or "").lower()
            lbl = " ".join(
                (str(cand.get_attribute("value") or ""), str(cand.text or ""), str(cand.get_attribute("onclick") or ""))
            )
            if typ in ("submit", "button") or _COLLECT_TEXT_RE.search(lbl):
                return cand
        except _LOOKUP_ERRORS:
            continue
    return None


def _wait_submit_after_click(
    ctx: ExecutorContext, client: BrowserClientLike, target: WebElementLike
) -> tuple[str, str]:
    begin_page_load("internalEventShop")
    pace_client_action(ctx, client, priority="interactive")
    nav_tok = mark_frame_nav(client, "F_Hauptframe")
    alert_txt = ""
    try:
        with page_nav_trigger_scope("internalEventShop", clock_fn=ctx.clock):
            safe_click(client, target)
    except UnexpectedAlertPresentException:
        alert_txt = _dismiss_alert_if_any(client.driver)
    try:
        after_html = str(
            client._wait_frame_ready("F_Hauptframe", expected_action="internalEventShop", nav_token=nav_tok) or ""
        )
    except UnexpectedAlertPresentException:
        if not alert_txt:
            alert_txt = _dismiss_alert_if_any(client.driver)
        after_html = str(client.driver.page_source or "")
    except AttributeError:
        after_html = str(client.driver.page_source or "")
    return after_html, alert_txt


def _start_hrobot_cycle(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    driver: WebDriverLike,
    *,
    hours: int,
) -> tuple[str, str]:
    eff_hours = normalize_gift_o_mat_hours(hours)
    opt_val = GIFT_O_MAT_HOURS_TO_OPTION[eff_hours]
    sel_el = next(
        (
            el
            for el in (
                driver.find_elements(
                    By.CSS_SELECTOR, '#robot select[name="htime"], form[name="hrobot"] select[name="htime"]'
                )
                or ()
            )
        ),
        None,
    )
    opt_css = f'#robot select[name="htime"] option[value="{opt_val}"], form[name="hrobot"] select[name="htime"] option[value="{opt_val}"]'
    opt_el = next((el for el in (driver.find_elements(By.CSS_SELECTOR, opt_css) or ())), None)
    btn_el = next(
        (
            el
            for el in (
                driver.find_elements(
                    By.CSS_SELECTOR,
                    '#robot input[name="hsendBtn"], form[name="hrobot"] input[name="hsendBtn"], #robot #hsendBtn, form[name="hrobot"] #hsendBtn',
                )
                or ()
            )
            if bool(el.is_displayed())
        ),
        None,
    )
    if (sel_el is None and opt_el is None) or btn_el is None or not _is_safe_robot_control(btn_el):
        raise LookupError("Gift-O-Mat idle form controls (htime / hsendBtn) not found or unsafe.")
    if sel_el is not None:
        Select(sel_el).select_by_value(opt_val)  # type: ignore[arg-type]
    elif opt_el is not None and opt_el.get_attribute("selected") is None:
        opt_el.click()
    deadline = time.monotonic() + 0.4
    while btn_el.get_attribute("disabled") is not None and time.monotonic() < deadline:
        time.sleep(0.05)
    if btn_el.get_attribute("disabled") is not None:
        raise RuntimeError("Gift-O-Mat submit button (hsendBtn) stayed disabled after selecting htime.")
    return _wait_submit_after_click(ctx, client, btn_el)


def execute_gift_o_mat_on_event_shop_impl(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    *,
    hours: int = 2,
    inspect_only: bool = False,
) -> tuple[str, str, str, str]:
    """Open `internalEventShop` safely, then inspect, collect ready haul, or start free Gift-O-Mat run.

    Returns `(before_html, after_html, outcome, alert_text)` where `outcome` is one of
    `'started'`, `'collected'`, `'running'`, `'idle'`, or `'unavailable'`.
    """
    before_html = str(open_header_bar_action_impl(client, "internalEventShop", priority="interactive") or "")  # type: ignore[arg-type]
    if not is_confirmed_event_shop_html(before_html):
        raise RuntimeError("Unexpected non-event-shop HTML returned while opening internalEventShop.")
    parsed = parse_gift_o_mat_card(before_html)
    if inspect_only or parsed.state in ("running", "unavailable"):
        return before_html, before_html, parsed.state, ""
    driver = client.driver
    if driver is None:
        raise RuntimeError("Browser driver not attached.")
    if _find_robot_root(driver) is None and parsed.state != "idle":
        return before_html, before_html, "unavailable", ""
    if parsed.state == "ready":
        btn = _find_collect_button_in_robot(driver)
        if btn is None:
            raise LookupError("Gift-O-Mat finished state detected without a safe collect button inside #robot.")
        after_html, alert_txt = _wait_submit_after_click(ctx, client, btn)
        return before_html, after_html, "collected", alert_txt
    if parsed.state == "idle":
        after_html, alert_txt = _start_hrobot_cycle(ctx, client, driver, hours=hours)
        return before_html, after_html, "started", alert_txt
    return before_html, before_html, parsed.state, ""


__all__ = ["execute_gift_o_mat_on_event_shop_impl"]
