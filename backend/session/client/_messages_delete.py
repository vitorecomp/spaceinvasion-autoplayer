"""Pure Selenium WebDriver batched deletion for SpaceInvasion `internalMessages`."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
import logging
import re
import time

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
_DEFAULT_MAX_CHECKBOX_CLICKS: int = 20
_SELECT_ALL_TOKENS: tuple[str, ...] = (
    "checktop",
    "js-msg-all",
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
    if nm in ("check", "checktop") or cid in ("check", "checktop"):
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
            if cand.find_elements(
                By.CSS_SELECTOR, 'select[name="todo_top"], select[name="todo"], input[name^="check_"]'
            ):
                return cand
        except SELENIUM_NAV_ERRORS:
            continue
    return None


def _select_deleted_option_in_el(driver: WebDriverLike, sel_el: WebElementLike) -> tuple[bool, str]:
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


def _select_delete_marked_option(driver: WebDriverLike, form: WebElementLike) -> tuple[bool, bool, str]:
    named: Sequence[WebElementLike] = ()
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        named = form.find_elements(By.CSS_SELECTOR, 'select[name="todo_top"], select[name="todo"]')
    targets: list[WebElementLike] = []
    for cand in named:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            if cand.is_displayed() and cand not in targets:
                targets.append(cand)
    if not targets:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            for cand in form.find_elements(By.CSS_SELECTOR, "select"):
                with contextlib.suppress(*SELENIUM_NAV_ERRORS):
                    if cand.is_displayed():
                        targets.append(cand)
                        break
    if not targets:
        return False, False, "messages: delete action dropdown not visible"
    prefer_top = False
    for sel_el in targets:
        ok, warn = _select_deleted_option_in_el(driver, sel_el)
        if not ok:
            return False, False, warn
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            if str(sel_el.get_attribute("name") or "").strip() == "todo_top":
                prefer_top = True
    return True, prefer_top, ""


def _find_visible_select_all(
    driver: WebDriverLike,
    preferred: WebElementLike | None = None,
) -> WebElementLike | None:
    if preferred is not None:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            pname = str(preferred.get_attribute("name") or "").strip()
            pid = str(preferred.get_attribute("id") or "").strip()
            if pname:
                hit = first_visible_element(driver, f'input[type="checkbox"][name="{pname}"]')
                if hit is not None:
                    return hit
            if pid == "check":
                hit = first_visible_element(driver, 'form[name="messages"] input#check', "input#check")
                if hit is not None:
                    return hit
            if preferred.is_displayed():
                return preferred
    return first_visible_element(
        driver,
        'form[name="messages"] input[name="checkTop"]',
        'input[name="checkTop"]',
        "input.js-msg-all-top",
        "input.js-msg-all",
        'form[name="messages"] input#check',
        'input[name="check"]',
        "input#check",
    )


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


def _pick_preferred_select_all(candidates: Sequence[WebElementLike]) -> WebElementLike | None:
    if not candidates:
        return None
    for cand in candidates:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            nm = str(cand.get_attribute("name") or "").strip().lower()
            cls = str(cand.get_attribute("class") or "").lower()
            if nm == "checktop" or "js-msg-all" in cls:
                return cand
    return candidates[0]


def _click_checkboxes_for_delete(
    driver: WebDriverLike,
    form: WebElementLike,
    *,
    clean_ids: set[str],
    all_on_page_persisted: bool,
    max_checkbox_clicks: int = _DEFAULT_MAX_CHECKBOX_CLICKS,
    deadline_mono: float | None = None,
    clock_fn: Callable[[], float] | None = None,
) -> tuple[int, int, tuple[str, ...], str]:
    now_fn = time.monotonic if clock_fn is None else clock_fn
    try:
        cbs = list(form.find_elements(By.CSS_SELECTOR, 'input[type="checkbox"]'))
    except SELENIUM_NAV_ERRORS:
        return 0, 0, (), "messages: unable to query checkboxes"
    select_all_cands: list[WebElementLike] = []
    row_cbs: list[WebElementLike] = []
    for cb in cbs:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            if not cb.is_displayed():
                continue
            if _is_select_all_el(cb):
                select_all_cands.append(cb)
            else:
                row_cbs.append(cb)
    if not row_cbs:
        return 0, 0, (), ""

    select_all_cb = _pick_preferred_select_all(select_all_cands)
    if all_on_page_persisted and select_all_cb is not None:
        if deadline_mono is not None and now_fn() >= deadline_mono:
            return 0, 0, (), ""
        if not select_all_cb.is_selected():
            ok, warn = click_with_scroll_retry(
                driver,
                lambda: _find_visible_select_all(driver, select_all_cb),
                label="messages:select_all",
            )
            if not ok:
                return 0, 0, (), warn
        all_ids = tuple(mid for cb in row_cbs if (mid := _checkbox_msg_id(cb))) or tuple(sorted(clean_ids))
        return len(row_cbs), 0, all_ids, ""

    matched = 0
    single_clicks = 0
    checked_ids: list[str] = []
    click_cap = max(0, int(max_checkbox_clicks))
    for cb in row_cbs:
        mid = _checkbox_msg_id(cb)
        want = all_on_page_persisted or (bool(mid) and mid in clean_ids)
        try:
            is_sel = cb.is_selected()
        except SELENIUM_NAV_ERRORS:
            is_sel = False
        if want == is_sel:
            if want:
                matched += 1
                if mid:
                    checked_ids.append(mid)
            continue
        if single_clicks >= click_cap or (deadline_mono is not None and now_fn() >= deadline_mono):
            break
        cb_name = str(cb.get_attribute("name") or "").strip()
        single_clicks += 1
        ok, warn = click_with_scroll_retry(
            driver,
            _make_checkbox_finder(driver, cb, cb_name),
            label=f"messages:checkbox:{mid or cb_name}",
        )
        if not ok:
            return 0, single_clicks, (), warn
        if want:
            matched += 1
            if mid:
                checked_ids.append(mid)
    return matched, single_clicks, tuple(checked_ids), ""


def _find_visible_submit(scope: WebElementLike | WebDriverLike, *, prefer_top: bool = False) -> WebElementLike | None:
    if prefer_top:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            for btn in scope.find_elements(By.CSS_SELECTOR, 'input[name="todoTopGo"], button[name="todoTopGo"]'):
                with contextlib.suppress(*SELENIUM_NAV_ERRORS):
                    if btn.is_displayed() and btn.is_enabled():
                        return btn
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
    max_checkbox_clicks: int = _DEFAULT_MAX_CHECKBOX_CLICKS,
    deadline_mono: float | None = None,
    clock_fn: Callable[[], float] | None = None,
    priority: str = "normal",
) -> tuple[bool, str, tuple[str, ...]]:
    """Delete persisted messages via ordinary checkbox clicks, dropdown select, and submit click."""
    state.last_delete_single_clicks = 0
    state.last_deleted_server_msg_ids = ()
    clean_ids = {str(mid).strip() for mid in (server_msg_ids or ()) if str(mid).strip() and str(mid).strip().isascii()}
    if not clean_ids and not all_on_page_persisted:
        return (False, "", ())

    now_fn = time.monotonic if clock_fn is None else clock_fn
    driver = state.driver
    current_html = ""
    prefer_top = False
    with state.driver_lock:
        try:
            frames.switch_frame("F_Hauptframe")
            current_html = str(driver.page_source or "")
            if deadline_mono is not None and now_fn() >= deadline_mono:
                return (False, current_html, ())
            form = _find_messages_form(driver)
            if form is None:
                return (False, current_html, ())
            if _find_visible_submit(form) is None:
                return (False, current_html, ("messages: delete submit button not visible",))
            checked_count, single_clicks, checked_ids, cb_warn = _click_checkboxes_for_delete(
                driver,
                form,
                clean_ids=clean_ids,
                all_on_page_persisted=all_on_page_persisted,
                max_checkbox_clicks=max_checkbox_clicks,
                deadline_mono=deadline_mono,
                clock_fn=now_fn,
            )
            state.last_delete_single_clicks = single_clicks
            if cb_warn:
                return (False, current_html, (cb_warn,))
            if checked_count <= 0:
                return (False, current_html, ())
            sel_ok, prefer_top, sel_warn = _select_delete_marked_option(driver, form)
            if not sel_ok:
                return (False, current_html, (sel_warn,))
            state.last_deleted_server_msg_ids = checked_ids
        except SELENIUM_NAV_ERRORS as exc:
            return (False, current_html, (f"messages: delete setup failed ({type(exc).__name__})",))

    state.pace(priority=priority)
    nav_token = frames.mark_frame_navigation("F_Hauptframe")
    with state.driver_lock:
        frames.switch_frame("F_Hauptframe")
        ok_sub, sub_warn = click_with_scroll_retry(
            driver,
            lambda: _find_visible_submit(_find_messages_form(driver) or driver, prefer_top=prefer_top),
            label="messages:delete_submit",
        )
        if not ok_sub:
            state.last_deleted_server_msg_ids = ()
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
