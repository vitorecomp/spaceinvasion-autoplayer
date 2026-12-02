"""Batched Selenium ActionChains execution and verification helpers for inbox deletion."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
from dataclasses import dataclass
from typing import cast

from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support.ui import Select

from backend.parsing.inbox import is_confirmed_messages_page_html
from backend.session.auth import (
    AntiBotChallengeError,
    LoginRejectedError,
    SpaceInvasionAuthError,
    TwoFactorRequiredError,
)
from backend.session.client import _messages_delete_dom as _del_dom
from backend.session.client._frames_focus import mark_tracked_frame
from backend.session.client._messages_batch_js import DELETE_PREP_JS, VERIFY_ROW_CHECKED_JS
from backend.session.client._messages_delete_inverted import (
    run_inverted_select_all_from_batch,
    should_use_inverted_select_all,
)
from backend.session.client._messages_dom import click_with_scroll_retry, scroll_into_view
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    is_real_selenium_driver,
)
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.limiter import RateLimitError

_BATCH_ACTION_CHUNK: int = 10


@dataclass(frozen=True)
class DeleteBatchResult:
    """Outcome from batched Selenium preparation and checkbox/select execution."""

    handled: bool
    ok: bool
    checked_count: int = 0
    single_clicks: int = 0
    checked_ids: tuple[str, ...] = ()
    prefer_top: bool = False
    submit_el: WebElementLike | None = None
    warn: str = ""


def _el_finder(el: WebElementLike) -> Callable[[], WebElementLike]:
    return lambda: el


def _verify_row_checked(driver: WebDriverLike, first_row_el: WebElementLike | None) -> bool:
    try:
        return bool(driver.execute_script(VERIFY_ROW_CHECKED_JS, first_row_el))
    except SELENIUM_NAV_ERRORS:
        return False


def _click_el_chunked_action_chains(
    driver: WebDriverLike,
    elements: Sequence[WebElementLike],
    ids: Sequence[str],
    *,
    already_checked: Sequence[str],
    deadline_mono: float | None,
    now_fn: Callable[[], float],
) -> tuple[int, int, tuple[str, ...], str]:
    matched = len(already_checked)
    single_clicks = 0
    checked_ids = list(already_checked)
    n, idx = len(elements), 0
    while idx < n:
        if deadline_mono is not None and now_fn() >= deadline_mono:
            break
        end = min(n, idx + _BATCH_ACTION_CHUNK)
        batch_els, batch_ids = elements[idx:end], ids[idx:end]
        try:
            actions = ActionChains(cast(WebDriver, driver), duration=0)
            for el in batch_els:
                actions.click(cast(WebElement, el))
            actions.perform()
            single_clicks += len(batch_els)
            matched += len(batch_els)
            checked_ids.extend(batch_ids)
            idx = end
        except SELENIUM_NAV_ERRORS:
            for cb, mid in zip(elements[idx:], ids[idx:], strict=True):
                if deadline_mono is not None and now_fn() >= deadline_mono:
                    break
                with contextlib.suppress(*SELENIUM_NAV_ERRORS):
                    if cb.is_selected():
                        matched += 1
                        checked_ids.append(mid)
                        continue
                single_clicks += 1
                ok, warn = click_with_scroll_retry(driver, _el_finder(cb), label=f"messages:checkbox:{mid}")
                if not ok:
                    return 0, single_clicks, (), warn
                matched += 1
                checked_ids.append(mid)
            break
    return matched, single_clicks, tuple(checked_ids), ""


def _select_deleted_from_batch(driver: WebDriverLike, selects: object) -> tuple[bool, str]:
    if not isinstance(selects, list) or not selects:
        return False, "messages: delete action dropdown not visible"
    for item in selects:
        if not isinstance(item, dict) or bool(item.get("already", False)):
            continue
        sel_el = cast(WebElementLike | None, item.get("el"))
        opt_el = cast(WebElementLike | None, item.get("opt_el"))
        val, exact = str(item.get("value") or ""), bool(item.get("exact", True))
        if sel_el is None:
            return False, "messages: delete action dropdown not visible"
        try:
            if opt_el is not None:
                opt_el.click()
            elif exact and val:
                Select(cast(WebElement, sel_el)).select_by_value(val)
            else:
                return False, "messages: delete option not found in dropdown"
        except SELENIUM_NAV_ERRORS:
            scroll_into_view(driver, sel_el)
            try:
                if exact and val:
                    Select(cast(WebElement, sel_el)).select_by_value(val)
                elif opt_el is not None:
                    opt_el.click()
                else:
                    return False, "messages: delete option not found in dropdown"
            except SELENIUM_NAV_ERRORS as exc:
                return False, f"messages: failed to select delete option ({type(exc).__name__})"
    return True, ""


def _select_all_from_batch(
    driver: WebDriverLike,
    prep: dict[str, object],
    *,
    clean_ids: set[str],
    deadline_mono: float | None,
    now_fn: Callable[[], float],
) -> tuple[int, tuple[str, ...], str] | None:
    sa_el = cast(WebElementLike | None, prep.get("select_all_el"))
    sa_fb = cast(WebElementLike | None, prep.get("select_all_fallback_el"))
    first_row = cast(WebElementLike | None, prep.get("first_row_el"))
    row_count = int(cast(int | str, prep.get("row_count") or 0))
    if sa_el is None or row_count <= 0:
        return None
    if deadline_mono is not None and now_fn() >= deadline_mono:
        return 0, (), ""
    if not bool(prep.get("select_all_checked", False)):
        ok, warn = click_with_scroll_retry(driver, lambda: sa_el, label="messages:select_all")
        if not ok:
            return 0, (), warn
    if not _verify_row_checked(driver, first_row):
        if sa_fb is not None:
            ok_fb, warn_fb = click_with_scroll_retry(driver, lambda: sa_fb, label="messages:select_all_fallback")
            if not ok_fb:
                return 0, (), warn_fb
        if not _verify_row_checked(driver, first_row):
            return 0, (), "messages: select_all did not check row checkboxes"
    raw_ids = prep.get("all_row_ids")
    row_ids = tuple(str(x) for x in raw_ids if str(x)) if isinstance(raw_ids, list) else ()
    return row_count, (row_ids or tuple(sorted(clean_ids))), ""


def _uncheck_els_chunked_action_chains(
    driver: WebDriverLike,
    elements: Sequence[WebElementLike],
    ids: Sequence[str],
    deadline_mono: float | None,
    now_fn: Callable[[], float],
) -> tuple[int, str]:
    """Uncheck ONLY the given unstored/unknown row checkboxes via ordinary Selenium interactions."""
    single_clicks, n, idx = 0, len(elements), 0
    while idx < n:
        if deadline_mono is not None and now_fn() >= deadline_mono:
            break
        end = min(n, idx + _BATCH_ACTION_CHUNK)
        batch_els = elements[idx:end]
        try:
            actions = ActionChains(cast(WebDriver, driver), duration=0)
            for el in batch_els:
                actions.click(cast(WebElement, el))
            actions.perform()
            single_clicks += len(batch_els)
            idx = end
        except SELENIUM_NAV_ERRORS:
            for cb, mid in zip(elements[idx:], ids[idx:], strict=True):
                if deadline_mono is not None and now_fn() >= deadline_mono:
                    break
                with contextlib.suppress(*SELENIUM_NAV_ERRORS):
                    if not cb.is_selected():
                        continue
                single_clicks += 1
                ok, warn = click_with_scroll_retry(driver, _el_finder(cb), label=f"messages:uncheck:{mid or 'unknown'}")
                if not ok:
                    return single_clicks, warn
            break
    return single_clicks, ""


def run_delete_messages_batch(
    driver: WebDriverLike,
    *,
    clean_ids: set[str],
    all_on_page_persisted: bool,
    max_checkbox_clicks: int,
    deadline_mono: float | None,
    now_fn: Callable[[], float],
) -> DeleteBatchResult:
    """Prepare form controls, select checkboxes via batched ActionChains, and pick `DELETED` option."""
    if not is_real_selenium_driver(driver):
        return DeleteBatchResult(handled=False, ok=False)
    click_cap = max(0, int(max_checkbox_clicks))
    try:
        prep = driver.execute_script(
            DELETE_PREP_JS,
            sorted(clean_ids),
            bool(all_on_page_persisted),
            click_cap,
        )
    except SELENIUM_NAV_ERRORS:
        return DeleteBatchResult(handled=False, ok=False)
    if not isinstance(prep, dict):
        return DeleteBatchResult(handled=False, ok=False)
    if not prep.get("ok"):
        warn_map = {
            "no_submit": "messages: delete submit button not visible",
            "no_select": "messages: delete action dropdown not visible",
            "no_deleted_option": "messages: delete option not found in dropdown",
        }
        return DeleteBatchResult(handled=True, ok=False, warn=warn_map.get(str(prep.get("reason") or ""), ""))

    checked_count, single_clicks, checked_ids = 0, 0, cast(tuple[str, ...], ())
    raw_keep = prep.get("keep_els")
    keep_count = len(raw_keep) if isinstance(raw_keep, list) else 0
    row_count = int(cast(int | str, prep.get("row_count") or 0))
    if all_on_page_persisted and prep.get("select_all_el") is not None:
        sa_out = _select_all_from_batch(driver, prep, clean_ids=clean_ids, deadline_mono=deadline_mono, now_fn=now_fn)
        if sa_out is None:
            return DeleteBatchResult(handled=False, ok=False)
        checked_count, checked_ids, sa_warn = sa_out
        if sa_warn:
            return DeleteBatchResult(handled=True, ok=False, warn=sa_warn)
    elif all_on_page_persisted:
        return DeleteBatchResult(handled=False, ok=False)
    elif prep.get("select_all_el") is not None and should_use_inverted_select_all(
        row_count=row_count, keep_count=keep_count, click_cap=click_cap
    ):
        checked_count, single_clicks, checked_ids, inv_warn = run_inverted_select_all_from_batch(
            driver,
            prep,
            clean_ids=clean_ids,
            click_cap=click_cap,
            deadline_mono=deadline_mono,
            now_fn=now_fn,
            verify_row_fn=_verify_row_checked,
            uncheck_fn=_uncheck_els_chunked_action_chains,
        )
        if inv_warn:
            return DeleteBatchResult(handled=True, ok=False, single_clicks=single_clicks, warn=inv_warn)
    else:
        raw_already = prep.get("already_checked_ids")
        already_ids = [str(x) for x in raw_already if str(x)] if isinstance(raw_already, list) else []
        raw_els, raw_ids = prep.get("to_click_els"), prep.get("to_click_ids")
        click_els = [cast(WebElementLike, el) for el in raw_els] if isinstance(raw_els, list) else []
        click_ids = [str(x) for x in raw_ids] if isinstance(raw_ids, list) else []
        checked_count, single_clicks, checked_ids, cb_warn = _click_el_chunked_action_chains(
            driver,
            click_els,
            click_ids,
            already_checked=already_ids,
            deadline_mono=deadline_mono,
            now_fn=now_fn,
        )
        if cb_warn:
            return DeleteBatchResult(handled=True, ok=False, single_clicks=single_clicks, warn=cb_warn)

    if checked_count <= 0:
        return DeleteBatchResult(handled=True, ok=False, single_clicks=single_clicks)
    sel_ok, sel_warn = _select_deleted_from_batch(driver, prep.get("selects"))
    if not sel_ok:
        return DeleteBatchResult(handled=True, ok=False, single_clicks=single_clicks, warn=sel_warn)
    return DeleteBatchResult(
        handled=True,
        ok=True,
        checked_count=checked_count,
        single_clicks=single_clicks,
        checked_ids=checked_ids,
        prefer_top=bool(prep.get("prefer_top", False)),
        submit_el=cast(WebElementLike | None, prep.get("submit_el")),
    )


def wait_post_delete_html(
    state: ClientSessionState,
    frames: FrameNavigator,
    *,
    nav_token: str,
    current_html: str,
    checked_ids: tuple[str, ...],
    clean_ids: set[str],
    wait_cap: float | None,
) -> tuple[bool, str, tuple[str, ...]]:
    """Wait for `internalMessages` reload after delete submit, verifying vanished rows on timeout."""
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


__all__ = ["DeleteBatchResult", "run_delete_messages_batch", "wait_post_delete_html"]
