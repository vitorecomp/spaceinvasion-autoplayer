"""Pure Selenium WebDriver batched deletion for SpaceInvasion `internalMessages`."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
import logging
import re

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import Select

from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._messages_dom import (
    click_with_scroll_retry,
    first_visible_element,
    scroll_into_view,
)
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebDriverLike, WebElementLike
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.limiter import RateLimitError

_LOGGER = logging.getLogger(__name__)
_DELETE_WAIT_FALLBACK_ERRORS: tuple[type[BaseException], ...] = (SpaceInvasionAuthError,) + SELENIUM_NAV_ERRORS
_CHECK_ID_RE = re.compile(r"(?:^check[_-]|(?:del|delete|msg|message|id)\[)(\d{1,20})", re.IGNORECASE | re.ASCII)
_SELECT_ALL_TOKENS: tuple[str, ...] = (
    "allmessages",
    "checkall",
    "selectall",
    "markall",
    "toggleall",
    "all_msg",
    "setall",
)


def _is_select_all_el(cb: WebElementLike) -> bool:
    nm = str(cb.get_attribute("name") or "").strip().lower()
    cid = str(cb.get_attribute("id") or "").strip().lower()
    if nm == "check" or cid == "check":
        return True
    for attr in ("name", "id", "class", "onclick", "onchange", "title"):
        txt = str(cb.get_attribute(attr) or "").lower()
        if any(tok in txt for tok in _SELECT_ALL_TOKENS):
            return True
    return False


def _checkbox_msg_id(cb: WebElementLike) -> str:
    for attr in ("name", "id"):
        raw = str(cb.get_attribute(attr) or "").strip()
        m = _CHECK_ID_RE.search(raw)
        if m:
            return m.group(1)
    val = str(cb.get_attribute("value") or "").strip()
    if val.isascii() and val.isdigit() and val not in ("0", "1"):
        return val
    return ""


def _find_messages_form(driver: WebDriverLike) -> WebElementLike | None:
    form = first_visible_element(driver, 'form[name="messages"]')
    if form is not None:
        return form
    try:
        forms = driver.find_elements(By.TAG_NAME, "form")
    except SELENIUM_NAV_ERRORS:
        return None
    for cand in forms:
        try:
            if cand.find_elements(By.CSS_SELECTOR, 'select[name="todo"], input[name^="check_"]'):
                return cand
        except SELENIUM_NAV_ERRORS:
            continue
    return None


def _select_delete_marked_option(driver: WebDriverLike, form: WebElementLike) -> tuple[bool, str]:
    selects: Sequence[WebElementLike] = ()
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        selects = form.find_elements(By.CSS_SELECTOR, 'select[name="todo"], select')
    sel_el: WebElementLike | None = None
    for cand in selects:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            if cand.is_displayed():
                sel_el = cand
                break
    if sel_el is None:
        return False, "messages: delete action dropdown not visible"
    scroll_into_view(driver, sel_el)
    try:
        selector = Select(sel_el)  # type: ignore[arg-type]
        for opt in selector.options:
            val = str(opt.get_attribute("value") or "").strip().upper()
            if val in ("DELETED", "DELETE", "DEL"):
                selector.select_by_value(str(opt.get_attribute("value") or ""))
                return True, ""
        for opt in selector.options:
            val = str(opt.get_attribute("value") or "").strip().upper()
            txt = str(opt.text or "").strip().lower()
            if "ALL" in val or "all " in txt or "alle " in txt:
                continue
            if any(tok in txt for tok in ("delete marked", "markierte löschen", "markierte loeschen", "delete")):
                opt.click()
                return True, ""
    except SELENIUM_NAV_ERRORS as exc:
        return False, f"messages: failed to select delete option ({type(exc).__name__})"
    return False, "messages: delete option not found in dropdown"


def _make_checkbox_finder(
    driver: WebDriverLike,
    fallback_cb: WebElementLike,
    cb_name: str,
) -> Callable[[], WebElementLike | None]:
    def _find() -> WebElementLike | None:
        if cb_name:
            found = first_visible_element(driver, f'input[type="checkbox"][name="{cb_name}"]')
            if found is not None:
                return found
        return fallback_cb

    return _find


def _click_checkboxes_for_delete(
    driver: WebDriverLike,
    form: WebElementLike,
    *,
    clean_ids: set[str],
    all_on_page_persisted: bool,
) -> tuple[int, str]:
    try:
        cbs = list(form.find_elements(By.CSS_SELECTOR, 'input[type="checkbox"]'))
    except SELENIUM_NAV_ERRORS:
        return 0, "messages: unable to query checkboxes"
    select_all_cb: WebElementLike | None = None
    row_cbs: list[WebElementLike] = []
    for cb in cbs:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            if not cb.is_displayed():
                continue
            if _is_select_all_el(cb):
                if select_all_cb is None:
                    select_all_cb = cb
            else:
                row_cbs.append(cb)
    if not row_cbs:
        return 0, ""

    if all_on_page_persisted and select_all_cb is not None:
        if not select_all_cb.is_selected():
            ok, warn = click_with_scroll_retry(
                driver,
                lambda: first_visible_element(
                    driver, 'form[name="messages"] input#check', 'input[name="check"]', "input#check"
                ),
                label="messages:select_all",
            )
            if not ok:
                return 0, warn
        return len(row_cbs), ""

    matched = 0
    for cb in row_cbs:
        mid = _checkbox_msg_id(cb)
        want = all_on_page_persisted or (bool(mid) and mid in clean_ids)
        if want:
            matched += 1
        try:
            is_sel = cb.is_selected()
        except SELENIUM_NAV_ERRORS:
            is_sel = False
        if want == is_sel:
            continue
        cb_name = str(cb.get_attribute("name") or "").strip()
        ok, warn = click_with_scroll_retry(
            driver,
            _make_checkbox_finder(driver, cb, cb_name),
            label=f"messages:checkbox:{mid or cb_name}",
        )
        if not ok:
            return 0, warn
    return matched, ""


def _find_visible_submit(scope: WebElementLike | WebDriverLike) -> WebElementLike | None:
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        for btn in scope.find_elements(By.CSS_SELECTOR, 'input[type="submit"], button[type="submit"], button'):
            with contextlib.suppress(*SELENIUM_NAV_ERRORS):
                if btn.is_displayed() and btn.is_enabled():
                    return btn
    return None


def delete_messages_webdriver(
    state: ClientSessionState,
    frames: FrameNavigator,
    *,
    server_msg_ids: Sequence[str] = (),
    all_on_page_persisted: bool = False,
    priority: str = "normal",
) -> tuple[bool, str, tuple[str, ...]]:
    """Delete persisted messages via ordinary checkbox clicks, dropdown select, and submit click."""
    clean_ids = {str(mid).strip() for mid in (server_msg_ids or ()) if str(mid).strip() and str(mid).strip().isascii()}
    if not clean_ids and not all_on_page_persisted:
        return (False, "", ())

    driver = state.driver
    current_html = ""
    with state.driver_lock:
        try:
            frames.switch_frame("F_Hauptframe")
            current_html = str(driver.page_source or "")
            form = _find_messages_form(driver)
            if form is None:
                return (False, current_html, ())
            submit_btn = _find_visible_submit(form)
            if submit_btn is None:
                return (False, current_html, ("messages: delete submit button not visible",))
            checked_count, cb_warn = _click_checkboxes_for_delete(
                driver,
                form,
                clean_ids=clean_ids,
                all_on_page_persisted=all_on_page_persisted,
            )
            if cb_warn:
                return (False, current_html, (cb_warn,))
            if checked_count <= 0:
                return (False, current_html, ())
            sel_ok, sel_warn = _select_delete_marked_option(driver, form)
            if not sel_ok:
                return (False, current_html, (sel_warn,))
        except SELENIUM_NAV_ERRORS as exc:
            return (False, current_html, (f"messages: delete setup failed ({type(exc).__name__})",))

    state.pace(priority=priority)
    nav_token = frames.mark_frame_navigation("F_Hauptframe")
    with state.driver_lock:
        frames.switch_frame("F_Hauptframe")
        ok_sub, sub_warn = click_with_scroll_retry(
            driver,
            lambda: _find_visible_submit(_find_messages_form(driver) or driver),
            label="messages:delete_submit",
        )
        if not ok_sub:
            return (False, current_html, (sub_warn,))

    try:
        new_html = frames.wait_frame_ready("F_Hauptframe", expected_action="internalMessages", nav_token=nav_token)
        return (True, new_html, ())
    except (RateLimitError, AntiBotChallengeError):
        raise
    except _DELETE_WAIT_FALLBACK_ERRORS:
        with state.driver_lock:
            try:
                frames.switch_frame("F_Hauptframe")
                return (True, str(driver.page_source or ""), ())
            except SELENIUM_NAV_ERRORS:
                return (True, current_html, ())
