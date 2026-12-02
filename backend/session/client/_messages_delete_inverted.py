"""Inverted select-all + fail-closed DOM verification helpers for inbox message deletion."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
from typing import cast

from selenium.webdriver.common.by import By

from backend.session.client import _messages_delete_dom as _del_dom
from backend.session.client._messages_batch_js import VERIFY_INVERTED_STATE_JS
from backend.session.client._messages_dom import click_with_scroll_retry, first_visible_element
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebDriverLike, WebElementLike

INVERTED_ABORT_UNSTORED_WARN: str = "messages: inverted select_all aborted — unstored row remained checked"
INVERTED_ABORT_EMPTY_WARN: str = "messages: inverted select_all left zero persisted rows checked"


def should_use_inverted_select_all(*, row_count: int, keep_count: int, click_cap: int) -> bool:
    """Return True iff inverted select-all strictly beats direct clicks within `click_cap`."""
    if row_count <= 0 or click_cap <= 0:
        return False
    persisted_on_page = row_count - keep_count
    return 0 < keep_count <= click_cap and persisted_on_page > keep_count and persisted_on_page > click_cap


def _el_finder(el: WebElementLike) -> Callable[[], WebElementLike]:
    return lambda: el


def best_effort_clear_select_all(
    driver: WebDriverLike,
    sa_el: WebElementLike | None,
    sa_fb: WebElementLike | None = None,
) -> None:
    """Uncheck an active select-all control on fail-closed abort without ever re-checking rows."""
    for cand in (sa_el, sa_fb):
        if cand is None:
            continue
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            if cand.is_selected():
                click_with_scroll_retry(driver, _el_finder(cand), label="messages:select_all_abort_clear")
                return


def _scan_visible_row_checkboxes(
    form: WebElementLike, *, clean_ids: set[str]
) -> tuple[bool, list[str], list[tuple[WebElementLike, str, str]]]:
    """Inspect EVERY visible row checkbox in `form`; return `(ok, checked_persisted, checked_unsafe)`."""
    try:
        cbs = list(form.find_elements(By.CSS_SELECTOR, 'input[type="checkbox"]'))
    except SELENIUM_NAV_ERRORS:
        return False, [], []
    checked_persisted: list[str] = []
    checked_unsafe: list[tuple[WebElementLike, str, str]] = []
    for cb in cbs:
        try:
            if not cb.is_displayed():
                continue
            nm = str(cb.get_attribute("name") or "").strip()
            if _del_dom.is_select_all_el(cb, known_name=nm):
                continue
            if not cb.is_selected():
                continue
            mid = _del_dom.checkbox_msg_id(cb, known_name=nm)
        except SELENIUM_NAV_ERRORS:
            return False, [], []
        if not mid or mid not in clean_ids:
            checked_unsafe.append((cb, nm, mid))
        else:
            checked_persisted.append(mid)
    return True, checked_persisted, checked_unsafe


def click_inverted_select_all_legacy(
    driver: WebDriverLike,
    form: WebElementLike,
    *,
    clean_ids: set[str],
    html_rows: Sequence[tuple[str, str]],
    click_cap: int,
    deadline_mono: float | None,
    now_fn: Callable[[], float],
) -> tuple[int, int, tuple[str, ...], str] | None:
    """Click select-all, uncheck only unstored/unknown rows, and fail-closed verify every visible checkbox."""
    keep_rows = [(nm, mid) for nm, mid in html_rows if not mid or mid not in clean_ids]
    if not should_use_inverted_select_all(row_count=len(html_rows), keep_count=len(keep_rows), click_cap=click_cap):
        return None
    select_all_cb = _del_dom.find_visible_select_all(form)
    if select_all_cb is None:
        return None
    if deadline_mono is not None and now_fn() >= deadline_mono:
        return 0, 0, (), ""
    if not select_all_cb.is_selected():
        ok, warn = click_with_scroll_retry(
            driver, _del_dom.make_select_all_finder(form, select_all_cb), label="messages:select_all"
        )
        if not ok:
            return 0, 0, (), warn
    if live_warn := _del_dom.verify_live_select_all_rows(driver, form, html_rows):
        best_effort_clear_select_all(driver, select_all_cb)
        return 0, 0, (), live_warn

    scan_ok, checked_p, checked_unsafe = _scan_visible_row_checkboxes(form, clean_ids=clean_ids)
    if not scan_ok:
        best_effort_clear_select_all(driver, select_all_cb)
        return 0, 0, (), "messages: inverted select_all failed to inspect checkboxes"
    if not checked_p and not checked_unsafe:
        bot_cb = first_visible_element(form, "input#check", 'input[name="check"]')
        if bot_cb is not None and bot_cb is not select_all_cb and not bot_cb.is_selected():
            click_with_scroll_retry(driver, _del_dom.make_select_all_finder(form, bot_cb), label="messages:check_all")
            scan_ok, checked_p, checked_unsafe = _scan_visible_row_checkboxes(form, clean_ids=clean_ids)
        if not scan_ok or (not checked_p and not checked_unsafe):
            best_effort_clear_select_all(driver, select_all_cb, bot_cb)
            return 0, 0, (), "messages: select_all did not check row checkboxes"
    if len(checked_unsafe) > click_cap:
        best_effort_clear_select_all(driver, select_all_cb)
        return 0, 0, (), INVERTED_ABORT_UNSTORED_WARN

    single_clicks = 0
    for cb, cb_name, mid in checked_unsafe:
        if deadline_mono is not None and now_fn() >= deadline_mono:
            break
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            if not cb.is_selected():
                continue
        single_clicks += 1
        ok_u, warn_u = click_with_scroll_retry(
            driver,
            _del_dom.make_checkbox_finder(form, driver, cb, cb_name),
            label=f"messages:uncheck:{mid or cb_name}",
        )
        if not ok_u:
            best_effort_clear_select_all(driver, select_all_cb)
            return 0, single_clicks, (), warn_u

    ver_ok, ver_checked, ver_unsafe = _scan_visible_row_checkboxes(form, clean_ids=clean_ids)
    if not ver_ok or ver_unsafe:
        best_effort_clear_select_all(driver, select_all_cb)
        return 0, single_clicks, (), INVERTED_ABORT_UNSTORED_WARN
    if not ver_checked:
        best_effort_clear_select_all(driver, select_all_cb)
        return 0, single_clicks, (), INVERTED_ABORT_EMPTY_WARN
    return len(ver_checked), single_clicks, tuple(ver_checked), ""


def verify_inverted_dom_state(
    driver: WebDriverLike,
    form_el: WebElementLike | None,
    sorted_ids: list[str],
) -> tuple[bool, list[str], list[WebElementLike], list[str]]:
    """Read-only JS DOM scan confirming which persisted and non-persisted checkboxes are checked."""
    try:
        res = driver.execute_script(VERIFY_INVERTED_STATE_JS, form_el, sorted_ids)
    except SELENIUM_NAV_ERRORS:
        return False, [], [], []
    if not isinstance(res, dict) or not res.get("ok"):
        return False, [], [], []
    raw_checked, raw_u_els, raw_u_ids = res.get("checked_ids"), res.get("unsafe_els"), res.get("unsafe_ids")
    checked = [str(x) for x in raw_checked if str(x)] if isinstance(raw_checked, list) else []
    u_els = [cast(WebElementLike, el) for el in raw_u_els] if isinstance(raw_u_els, list) else []
    u_ids = [str(x) for x in raw_u_ids] if isinstance(raw_u_ids, list) else []
    return True, checked, u_els, u_ids


def run_inverted_select_all_from_batch(
    driver: WebDriverLike,
    prep: dict[str, object],
    *,
    clean_ids: set[str],
    click_cap: int,
    deadline_mono: float | None,
    now_fn: Callable[[], float],
    verify_row_fn: Callable[[WebDriverLike, WebElementLike | None], bool],
    uncheck_fn: Callable[
        [WebDriverLike, Sequence[WebElementLike], Sequence[str], float | None, Callable[[], float]], tuple[int, str]
    ],
) -> tuple[int, int, tuple[str, ...], str]:
    """Click `select_all`, uncheck only unstored/unknown rows via `uncheck_fn`, and fail-closed verify."""
    sa_el = cast(WebElementLike | None, prep.get("select_all_el"))
    sa_fb = cast(WebElementLike | None, prep.get("select_all_fallback_el"))
    first_row = cast(WebElementLike | None, prep.get("first_row_el"))
    form_el = cast(WebElementLike | None, prep.get("form_el"))
    if sa_el is None or (deadline_mono is not None and now_fn() >= deadline_mono):
        return 0, 0, (), ""
    if not bool(prep.get("select_all_checked", False)):
        ok, warn = click_with_scroll_retry(driver, _el_finder(sa_el), label="messages:select_all")
        if not ok:
            return 0, 0, (), warn
    if not verify_row_fn(driver, first_row):
        if sa_fb is not None:
            ok_fb, warn_fb = click_with_scroll_retry(driver, _el_finder(sa_fb), label="messages:select_all_fallback")
            if not ok_fb:
                best_effort_clear_select_all(driver, sa_el, sa_fb)
                return 0, 0, (), warn_fb
        if not verify_row_fn(driver, first_row):
            best_effort_clear_select_all(driver, sa_el, sa_fb)
            return 0, 0, (), "messages: select_all did not check row checkboxes"

    sorted_ids = sorted(clean_ids)
    pre_ok, _pre_chk, unsafe_els, unsafe_ids = verify_inverted_dom_state(driver, form_el, sorted_ids)
    if not pre_ok or len(unsafe_els) > click_cap:
        best_effort_clear_select_all(driver, sa_el, sa_fb)
        return 0, 0, (), INVERTED_ABORT_UNSTORED_WARN
    pad_ids = unsafe_ids if len(unsafe_ids) == len(unsafe_els) else [""] * len(unsafe_els)
    single_clicks, uncheck_warn = uncheck_fn(driver, unsafe_els, pad_ids, deadline_mono, now_fn)
    if uncheck_warn:
        best_effort_clear_select_all(driver, sa_el, sa_fb)
        return 0, single_clicks, (), uncheck_warn

    ver_ok, ver_checked, ver_u_els, ver_u_ids = verify_inverted_dom_state(driver, form_el, sorted_ids)
    if not ver_ok or ver_u_els or ver_u_ids:
        best_effort_clear_select_all(driver, sa_el, sa_fb)
        return 0, single_clicks, (), INVERTED_ABORT_UNSTORED_WARN
    confirmed_ids = tuple(mid for mid in ver_checked if mid in clean_ids)
    if not confirmed_ids:
        best_effort_clear_select_all(driver, sa_el, sa_fb)
        return 0, single_clicks, (), INVERTED_ABORT_EMPTY_WARN
    return len(confirmed_ids), single_clicks, confirmed_ids, ""


__all__ = [
    "INVERTED_ABORT_EMPTY_WARN",
    "INVERTED_ABORT_UNSTORED_WARN",
    "best_effort_clear_select_all",
    "click_inverted_select_all_legacy",
    "run_inverted_select_all_from_batch",
    "should_use_inverted_select_all",
    "verify_inverted_dom_state",
]
