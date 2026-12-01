"""Pure Selenium WebDriver batched deletion for SpaceInvasion `internalMessages`."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
import logging
import time

from selenium.webdriver.common.by import By

from backend.core.page_timing import begin_page_load, dom_ipc_scope, page_nav_trigger_scope
from backend.parsing.inbox import is_confirmed_messages_page_html
from backend.session.auth import (
    AntiBotChallengeError,
    LoginRejectedError,
    SpaceInvasionAuthError,
    TwoFactorRequiredError,
)
from backend.session.client import _messages_delete_dom as _del_dom
from backend.session.client._frames_focus import mark_tracked_frame
from backend.session.client._messages_dom import click_with_scroll_retry, first_visible_element
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebDriverLike, WebElementLike, client_monotonic
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.limiter import RateLimitError

_LOGGER = logging.getLogger(__name__)
_DEFAULT_MAX_CHECKBOX_CLICKS: int = 20


def _click_select_all_fast(
    driver: WebDriverLike,
    form: WebElementLike,
    *,
    clean_ids: set[str],
    html_rows: Sequence[tuple[str, str]],
    deadline_mono: float | None,
    now_fn: Callable[[], float],
) -> tuple[int, int, tuple[str, ...], str] | None:
    """Try targeted `select_all` lookup + HTML row IDs before falling back to scanning all inputs."""
    select_all_cb = _del_dom.find_visible_select_all(form)
    if select_all_cb is None:
        return None
    if deadline_mono is not None and now_fn() >= deadline_mono:
        return 0, 0, (), ""
    if not _del_dom.has_visible_row_checkbox(form, html_rows):
        return 0, 0, (), ""
    if deadline_mono is not None and now_fn() >= deadline_mono:
        return 0, 0, (), ""
    if not select_all_cb.is_selected():
        ok, warn = click_with_scroll_retry(
            driver, _del_dom.make_select_all_finder(form, select_all_cb), label="messages:select_all"
        )
        if not ok:
            return 0, 0, (), warn
    if live_warn := _del_dom.verify_live_select_all_rows(driver, form, html_rows):
        return 0, 0, (), live_warn
    if html_rows:
        all_ids = tuple(mid for _nm, mid in html_rows if mid) or tuple(sorted(clean_ids))
        return len(html_rows), 0, all_ids, ""
    try:
        cbs = list(form.find_elements(By.CSS_SELECTOR, 'input[type="checkbox"]'))
    except SELENIUM_NAV_ERRORS:
        return len(clean_ids), 0, tuple(sorted(clean_ids)), ""
    row_ids: list[str] = []
    row_count = 0
    for cb in cbs:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            nm = str(cb.get_attribute("name") or "").strip()
            if not cb.is_displayed() or _del_dom.is_select_all_el(cb, known_name=nm):
                continue
            row_count += 1
            if mid := _del_dom.checkbox_msg_id(cb, known_name=nm):
                row_ids.append(mid)
    all_ids = tuple(row_ids) or tuple(sorted(clean_ids))
    return row_count, 0, all_ids, ""


def _click_html_targets_partial(
    driver: WebDriverLike,
    form: WebElementLike,
    *,
    clean_ids: set[str],
    html_rows: Sequence[tuple[str, str]],
    click_cap: int,
    deadline_mono: float | None,
    now_fn: Callable[[], float],
) -> tuple[int, int, tuple[str, ...], str] | None:
    """Click targeted row checkboxes identified directly from `current_html` without O(N) RPCs."""
    targets = [(nm, mid) for nm, mid in html_rows if nm and mid in clean_ids]
    if not targets:
        return None
    matched = 0
    single_clicks = 0
    checked_ids: list[str] = []
    for cb_name, mid in targets:
        if deadline_mono is not None and now_fn() >= deadline_mono:
            break
        cb = first_visible_element(form, f'input[type="checkbox"][name="{cb_name}"]')
        if cb is None:
            continue
        try:
            is_sel = cb.is_selected()
        except SELENIUM_NAV_ERRORS:
            is_sel = False
        if is_sel:
            matched += 1
            checked_ids.append(mid)
            continue
        if single_clicks >= click_cap or (deadline_mono is not None and now_fn() >= deadline_mono):
            break
        single_clicks += 1
        ok, warn = click_with_scroll_retry(
            driver,
            _del_dom.make_checkbox_finder(form, driver, cb, cb_name),
            label=f"messages:checkbox:{mid or cb_name}",
        )
        if not ok:
            return 0, single_clicks, (), warn
        matched += 1
        checked_ids.append(mid)
    return matched, single_clicks, tuple(checked_ids), ""


def _click_checkboxes_fallback_scan(
    driver: WebDriverLike,
    form: WebElementLike,
    *,
    clean_ids: set[str],
    all_on_page_persisted: bool,
    click_cap: int,
    deadline_mono: float | None,
    now_fn: Callable[[], float],
) -> tuple[int, int, tuple[str, ...], str]:
    try:
        cbs = list(form.find_elements(By.CSS_SELECTOR, 'input[type="checkbox"]'))
    except SELENIUM_NAV_ERRORS:
        return 0, 0, (), "messages: unable to query checkboxes"
    select_all_cands: list[WebElementLike] = []
    row_items: list[tuple[WebElementLike, str, str]] = []
    for cb in cbs:
        if deadline_mono is not None and now_fn() >= deadline_mono:
            break
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            cb_name = str(cb.get_attribute("name") or "").strip()
            if not all_on_page_persisted:
                if cb_name.lower() in ("check", "checktop"):
                    continue
                quick_mid = _del_dom.extract_msg_id_fields(name=cb_name, elem_id="", value="")
                if quick_mid and quick_mid not in clean_ids and not _del_dom.is_select_all_fields(name=cb_name):
                    continue
            if not cb.is_displayed():
                continue
            if _del_dom.is_select_all_el(cb, known_name=cb_name):
                select_all_cands.append(cb)
            else:
                mid = _del_dom.checkbox_msg_id(cb, known_name=cb_name)
                if all_on_page_persisted or (mid and mid in clean_ids):
                    row_items.append((cb, cb_name, mid))
    if not row_items:
        return 0, 0, (), ""

    select_all_cb = _del_dom.pick_preferred_select_all(select_all_cands)
    if all_on_page_persisted and select_all_cb is not None:
        if deadline_mono is not None and now_fn() >= deadline_mono:
            return 0, 0, (), ""
        if not select_all_cb.is_selected():
            ok, warn = click_with_scroll_retry(
                driver,
                _del_dom.make_select_all_finder(form, select_all_cb),
                label="messages:select_all",
            )
            if not ok:
                return 0, 0, (), warn
        all_ids = tuple(mid for _cb, _nm, mid in row_items if mid) or tuple(sorted(clean_ids))
        return len(row_items), 0, all_ids, ""

    matched = 0
    single_clicks = 0
    checked_ids: list[str] = []
    for cb, cb_name, mid in row_items:
        try:
            is_sel = cb.is_selected()
        except SELENIUM_NAV_ERRORS:
            is_sel = False
        if is_sel:
            matched += 1
            if mid:
                checked_ids.append(mid)
            continue
        if single_clicks >= click_cap or (deadline_mono is not None and now_fn() >= deadline_mono):
            break
        single_clicks += 1
        ok, warn = click_with_scroll_retry(
            driver,
            _del_dom.make_checkbox_finder(form, driver, cb, cb_name),
            label=f"messages:checkbox:{mid or cb_name}",
        )
        if not ok:
            return 0, single_clicks, (), warn
        matched += 1
        if mid:
            checked_ids.append(mid)
    return matched, single_clicks, tuple(checked_ids), ""


def _click_checkboxes_for_delete(
    driver: WebDriverLike,
    form: WebElementLike,
    *,
    clean_ids: set[str],
    all_on_page_persisted: bool,
    current_html: str = "",
    max_checkbox_clicks: int = _DEFAULT_MAX_CHECKBOX_CLICKS,
    deadline_mono: float | None = None,
    clock_fn: Callable[[], float] | None = None,
    start_mono: float | None = None,
) -> tuple[int, int, tuple[str, ...], str]:
    now_fn = time.monotonic if clock_fn is None else clock_fn
    t_now = start_mono if start_mono is not None else now_fn()
    if deadline_mono is not None and t_now >= deadline_mono:
        return 0, 0, (), ""
    click_cap = max(0, int(max_checkbox_clicks))
    click_deadline = (
        deadline_mono - min(2.0, 0.5 * (deadline_mono - t_now))
        if (deadline_mono is not None and not all_on_page_persisted)
        else deadline_mono
    )
    html_rows = _del_dom.collect_html_row_checkboxes(current_html)
    if all_on_page_persisted:
        fast_all = _click_select_all_fast(
            driver,
            form,
            clean_ids=clean_ids,
            html_rows=html_rows,
            deadline_mono=deadline_mono,
            now_fn=now_fn,
        )
        if fast_all is not None:
            return fast_all
    elif clean_ids and html_rows:
        fast_partial = _click_html_targets_partial(
            driver,
            form,
            clean_ids=clean_ids,
            html_rows=html_rows,
            click_cap=click_cap,
            deadline_mono=click_deadline,
            now_fn=now_fn,
        )
        if fast_partial is not None:
            return fast_partial
    return _click_checkboxes_fallback_scan(
        driver,
        form,
        clean_ids=clean_ids,
        all_on_page_persisted=all_on_page_persisted,
        click_cap=click_cap,
        deadline_mono=click_deadline,
        now_fn=now_fn,
    )


def _wait_post_delete_html(
    state: ClientSessionState,
    frames: FrameNavigator,
    *,
    nav_token: str,
    current_html: str,
    checked_ids: tuple[str, ...],
    clean_ids: set[str],
    wait_cap: float | None,
) -> tuple[bool, str, tuple[str, ...]]:
    timeout_exc: SpaceInvasionAuthError | None = None
    try:
        new_html = frames.wait_frame_ready(
            "F_Hauptframe", expected_action="internalMessages", nav_token=nav_token, max_wait_seconds=wait_cap
        )
        if not is_confirmed_messages_page_html(new_html):
            state.last_deleted_server_msg_ids = ()
            return (False, new_html, ("messages: post-delete page is not internalMessages",))
        return (True, new_html, ())
    except (RateLimitError, AntiBotChallengeError, TwoFactorRequiredError, LoginRejectedError):
        raise
    except SpaceInvasionAuthError as exc:
        if not _del_dom.is_frame_wait_timeout_auth_error(exc):
            raise
        timeout_exc = exc
    except SELENIUM_NAV_ERRORS:
        timeout_exc = None

    with state.driver_lock:
        try:
            mark_tracked_frame(state, None)
            frames.switch_frame("F_Hauptframe")
            fb_html = str(state.driver.page_source or "")
        except SELENIUM_NAV_ERRORS:
            state.last_deleted_server_msg_ids = ()
            return (False, current_html, ("messages: post-delete frame wait failed",))
    ok, out_html, warns = _del_dom.verify_post_delete_fallback_html(
        current_html, fb_html, checked_ids=checked_ids, clean_ids=clean_ids, timeout_exc=timeout_exc
    )
    if not ok:
        state.last_deleted_server_msg_ids = ()
    return (ok, out_html, warns)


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
    with state.driver_lock, dom_ipc_scope():
        try:
            frames.switch_frame("F_Hauptframe")
            current_html = str(driver.page_source or "")
            t_start = now_fn()
            if deadline_mono is not None and t_start >= deadline_mono:
                return (False, current_html, ())
            form = _del_dom.find_messages_form(driver)
            if form is None:
                return (False, current_html, ())
            if _del_dom.find_visible_submit(form) is None:
                return (False, current_html, ("messages: delete submit button not visible",))
            checked_count, single_clicks, checked_ids, cb_warn = _click_checkboxes_for_delete(
                driver,
                form,
                clean_ids=clean_ids,
                all_on_page_persisted=all_on_page_persisted,
                current_html=current_html,
                max_checkbox_clicks=max_checkbox_clicks,
                deadline_mono=deadline_mono,
                clock_fn=now_fn,
                start_mono=t_start,
            )
            state.last_delete_single_clicks = single_clicks
            if cb_warn:
                return (False, current_html, (cb_warn,))
            if checked_count <= 0:
                return (False, current_html, ())
            sel_ok, prefer_top, sel_warn = _del_dom.select_delete_marked_option(driver, form)
            if not sel_ok:
                return (False, current_html, (sel_warn,))
            state.last_deleted_server_msg_ids = checked_ids
        except SELENIUM_NAV_ERRORS as exc:
            return (False, current_html, (f"messages: delete setup failed ({type(exc).__name__})",))

    begin_page_load("internalMessages")
    if not state.pace_within_deadline(priority=priority, deadline_mono=deadline_mono, now_fn=now_fn):
        state.last_deleted_server_msg_ids = ()
        return (False, current_html, ())
    with state.driver_lock:
        nav_token = frames.mark_frame_navigation("F_Hauptframe")
        frames.switch_frame("F_Hauptframe")
        with page_nav_trigger_scope("internalMessages", clock_fn=client_monotonic):
            ok_sub, sub_warn = click_with_scroll_retry(
                driver,
                lambda: _del_dom.find_visible_submit(
                    _del_dom.find_messages_form(driver) or driver, prefer_top=prefer_top
                ),
                label="messages:delete_submit",
            )
        if not ok_sub:
            state.last_deleted_server_msg_ids = ()
            return (False, current_html, (sub_warn,))

    wait_cap = max(0.05, float(deadline_mono) - now_fn()) if deadline_mono is not None else None
    return _wait_post_delete_html(
        state,
        frames,
        nav_token=nav_token,
        current_html=current_html,
        checked_ids=checked_ids,
        clean_ids=clean_ids,
        wait_cap=wait_cap,
    )
