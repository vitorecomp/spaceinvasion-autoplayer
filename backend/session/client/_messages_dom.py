"""Pure Selenium WebDriver helpers for reading collapsed SpaceInvasion inbox messages."""

from __future__ import annotations

from collections.abc import Callable
import contextlib
from dataclasses import replace
import logging
from typing import Protocol, cast, runtime_checkable

from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.remote.webelement import WebElement

from backend.core.page_timing import (
    begin_page_load,
    dom_ipc_scope,
    nav_wait_scope,
    page_nav_trigger_scope,
    pause_nav_wait_for_dom_read,
)
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._frames_p0_fast import poll_client_bounded
from backend.session.client._messages_plan import MessageExpandTask, extract_opened_read_body
from backend.session.client._page_timing_hooks import make_poll_sleep_tracker, timed_client_sleep
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    client_monotonic,
    client_sleep,
    is_real_selenium_driver,
)
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.client.guards import PageGuardChecker
from backend.session.limiter import RateLimitError

_LOGGER = logging.getLogger(__name__)
_BSUM_READY_TOKENS: tuple[str, ...] = ("wins", "gewinnt", "draw", "unentschieden", "rounds", "runden", "loot", "beute")


@runtime_checkable
class _SupportsCurrentWindowHandle(Protocol):
    @property
    def current_window_handle(self) -> str: ...


@runtime_checkable
class _SupportsWindowClose(Protocol):
    def close(self) -> None: ...


class _SupportsDriverExecute(Protocol):
    def execute(self, driver_command: str, params: dict[str, object] | None = None) -> object: ...


def scroll_into_view(driver: WebDriverLike, el: WebElementLike) -> None:
    """Scroll `el` into the viewport using `scrollIntoView` only (no synthetic click/submit)."""
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", el)


def first_visible_element(driver: WebDriverLike | WebElementLike, *selectors: str) -> WebElementLike | None:
    """Return the first displayed element matching any CSS selector in `selectors`."""
    for css in selectors:
        if not css:
            continue
        try:
            els = driver.find_elements(By.CSS_SELECTOR, css)
        except SELENIUM_NAV_ERRORS:
            continue
        for el in els:
            try:
                if el.is_displayed():
                    return el
            except SELENIUM_NAV_ERRORS:
                continue
    return None


def click_with_scroll_retry(
    driver: WebDriverLike,
    find_fn: Callable[[], WebElementLike | None],
    *,
    label: str,
) -> tuple[bool, str]:
    """Operate a visible control via scrollIntoView + ordinary `.click()` with at most 1 retry."""
    el = find_fn()
    if el is None:
        return False, f"{label}: visible control not found"
    scroll_into_view(driver, el)
    try:
        el.click()
        return True, ""
    except SELENIUM_NAV_ERRORS as first_exc:
        _LOGGER.debug("First click failed for %s (%s); scrolling and retrying once", label, type(first_exc).__name__)
    timed_client_sleep(0.2)
    retry_el = find_fn()
    if retry_el is None:
        return False, f"{label}: control disappeared before retry"
    scroll_into_view(driver, retry_el)
    try:
        retry_el.click()
        return True, ""
    except SELENIUM_NAV_ERRORS as retry_exc:
        return False, f"{label}: click failed after retry ({type(retry_exc).__name__})"


def hover_element(driver: WebDriverLike, el: WebElementLike) -> None:
    """Move mouse pointer onto `el` via Selenium `ActionChains` (or test-driver hover hook)."""
    if is_real_selenium_driver(driver) and isinstance(el, WebElement):
        ActionChains(cast(WebDriver, driver)).move_to_element(el).perform()
        return
    with contextlib.suppress(AttributeError, *SELENIUM_NAV_ERRORS):
        cast(_SupportsDriverExecute, driver).execute("moveToElement", {"element": el})


def _current_window_handle(driver: WebDriverLike) -> str:
    if isinstance(driver, _SupportsCurrentWindowHandle):
        with contextlib.suppress(AttributeError, *SELENIUM_NAV_ERRORS):
            val = driver.current_window_handle
            if isinstance(val, str):
                return val.strip()
    return ""


def _list_window_handles(driver: WebDriverLike) -> list[str]:
    with contextlib.suppress(AttributeError, *SELENIUM_NAV_ERRORS):
        raw = driver.window_handles
        if isinstance(raw, (list, tuple)):
            return [h for h in raw if isinstance(h, str) and h.strip()]
    return []


def resolve_main_window_handle(state: ClientSessionState) -> str:
    """Return the session's pinned main game window handle, recording it once on first read."""
    handles = _list_window_handles(state.driver)
    saved = str(state.main_window_handle or "").strip()
    if saved and (not handles or saved in handles):
        return saved
    cur = _current_window_handle(state.driver)
    if cur and (not handles or cur in handles):
        state.main_window_handle = cur
        return cur
    if handles:
        state.main_window_handle = handles[0]
        return handles[0]
    return ""


def ensure_main_window_focused(state: ClientSessionState) -> str:
    """Switch WebDriver focus back to the pinned main game window when it drifted elsewhere."""
    main_handle = resolve_main_window_handle(state)
    if main_handle and _current_window_handle(state.driver) != main_handle:
        with contextlib.suppress(AttributeError, *SELENIUM_NAV_ERRORS):
            state.driver.switch_to.window(main_handle)
    return main_handle


def _close_current_if_popup(driver: WebDriverLike, *, popup_handle: str, main_handle: str) -> bool:
    """Close active window ONLY when WebDriver is focused on `popup_handle` and never `main_handle`."""
    if not popup_handle or not main_handle or popup_handle == main_handle:
        return False
    if not isinstance(driver, _SupportsWindowClose):
        return False
    cur = _current_window_handle(driver)
    if not cur or cur != popup_handle or cur == main_handle:
        return False
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        driver.close()
        return True
    return False


def close_stray_popup_windows(state: ClientSessionState, frames: FrameNavigator, *, main_handle: str) -> int:
    """Close any leftover non-main popup windows before a message read, guarding `main_handle`."""
    if not main_handle:
        return 0
    driver = state.driver
    handles = _list_window_handles(driver)
    if main_handle not in handles or len(handles) <= 1:
        return 0
    closed = 0
    try:
        for handle in handles:
            if handle == main_handle:
                continue
            try:
                driver.switch_to.window(handle)
            except SELENIUM_NAV_ERRORS:
                continue
            if _close_current_if_popup(driver, popup_handle=handle, main_handle=main_handle):
                closed += 1
    finally:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            driver.switch_to.window(main_handle)
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            frames.switch_frame("F_Hauptframe")
    return closed


def read_report_popup(
    state: ClientSessionState,
    frames: FrameNavigator,
    guards: PageGuardChecker,
    *,
    task: MessageExpandTask,
    priority: str = "normal",
    pace: bool = True,
) -> tuple[str, str]:
    """Open a spy/battle report popup via ordinary link click, read HTML, and close only the popup."""
    begin_page_load("messages_popup")
    if pace:
        state.pace(priority=priority)
    driver = state.driver
    with state.driver_lock:
        with dom_ipc_scope():
            main_handle = ensure_main_window_focused(state)
            frames.switch_frame("F_Hauptframe")
            before_handles = _list_window_handles(driver)
            selectors = tuple(s for s in (task.selector, task.fallback_selector) if s)
        with page_nav_trigger_scope("messages_popup", clock_fn=client_monotonic):
            ok, warn = click_with_scroll_retry(
                driver,
                lambda: first_visible_element(driver, *selectors),
                label=f"messages:{task.kind}:{task.server_msg_id}",
            )
        if not ok:
            return "", warn

        tracked_sleep, slept_box = make_poll_sleep_tracker(client_sleep)
        with nav_wait_scope("messages_popup", clock_fn=client_monotonic) as nav_st:

            def _find_popup() -> tuple[bool, str]:
                for handle in _list_window_handles(driver):
                    if handle != main_handle and handle not in before_handles:
                        return True, handle
                return False, ""

            popup_handle, _ = poll_client_bounded(
                _find_popup,
                timeout_s=min(4.0, max(0.5, state.timeout)),
                poll_s=0.1,
                max_timeout_s=4.0,
                wait_label="messages.popup_open",
                sleep_fn=tracked_sleep,
            )
            if not popup_handle:
                return "", f"messages:{task.kind}:{task.server_msg_id}: popup did not open"

            popup_html, popup_warn = "", ""
            try:
                driver.switch_to.window(popup_handle)

                def _read_ready() -> tuple[bool, str]:
                    ready = ""
                    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
                        ready = str(driver.execute_script("return String(document.readyState || '');") or "")
                    with pause_nav_wait_for_dom_read():
                        html_now = str(driver.page_source or "")
                    return (ready == "complete" and len(html_now.strip()) >= 40), html_now

                popup_html, timed_p = poll_client_bounded(
                    _read_ready,
                    timeout_s=min(6.0, max(0.5, state.timeout)),
                    poll_s=0.1,
                    max_timeout_s=6.0,
                    wait_label="messages.popup_ready",
                    sleep_fn=tracked_sleep,
                )
                with pause_nav_wait_for_dom_read():
                    guards.check_page_guards(popup_html)
                if not timed_p:
                    nav_st.poll_sleep_s = slept_box[0]
                    nav_st.succeeded = True
            except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
                raise
            except SELENIUM_NAV_ERRORS as exc:
                popup_html, popup_warn = (
                    "",
                    f"messages:{task.kind}:{task.server_msg_id}: popup read failed ({type(exc).__name__})",
                )
            finally:
                with pause_nav_wait_for_dom_read():
                    _close_current_if_popup(driver, popup_handle=popup_handle, main_handle=main_handle)
                    if main_handle:
                        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
                            driver.switch_to.window(main_handle)
                    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
                        frames.switch_frame("F_Hauptframe")
        return popup_html, popup_warn


def _read_visible_battle_overlay(driver: WebDriverLike) -> str:
    overlay = first_visible_element(driver, "#battle-overlay")
    if overlay is None:
        return ""
    try:
        raw_html = str(overlay.get_attribute("outerHTML") or "")
        low = raw_html.lower()
        if "bsum__head" in low or any(tok in low for tok in _BSUM_READY_TOKENS):
            return raw_html
    except SELENIUM_NAV_ERRORS:
        return ""
    return ""


def _move_pointer_off_bsum(driver: WebDriverLike) -> None:
    neutral = first_visible_element(driver, "th", "input#check", 'select[name="todo"]', "body")
    if neutral is not None:
        hover_element(driver, neutral)


def read_battle_hover(
    state: ClientSessionState,
    frames: FrameNavigator,
    guards: PageGuardChecker,
    *,
    task: MessageExpandTask,
    priority: str = "normal",
) -> tuple[str, str]:
    """Hover `[data-bsum]` so page's own `battleSummary.js` loads `#battle-overlay` (popup fallback)."""
    begin_page_load("messages_hover")
    state.pace(priority=priority)
    driver = state.driver
    with state.driver_lock:
        with dom_ipc_scope():
            frames.switch_frame("F_Hauptframe")
            prev_overlay = _read_visible_battle_overlay(driver)
            if prev_overlay:
                _move_pointer_off_bsum(driver)
        if prev_overlay:
            timed_client_sleep(0.1)
            with dom_ipc_scope():
                if not _read_visible_battle_overlay(driver):
                    prev_overlay = ""
        with dom_ipc_scope():
            cell = first_visible_element(driver, task.selector)
        if cell is not None:
            scroll_into_view(driver, cell)
            tracked_sleep, slept_box = make_poll_sleep_tracker(client_sleep)
            with nav_wait_scope("messages_hover", clock_fn=client_monotonic) as nav_st:
                hover_element(driver, cell)

                def _poll_hover() -> tuple[bool, str]:
                    cand = _read_visible_battle_overlay(driver)
                    return (True, cand) if (cand and cand != prev_overlay) else (False, "")

                captured, timed_h = poll_client_bounded(
                    _poll_hover,
                    timeout_s=min(2.5, max(0.6, state.timeout)),
                    poll_s=0.12,
                    max_timeout_s=2.5,
                    wait_label="messages.battle_hover",
                    sleep_fn=tracked_sleep,
                )
                with pause_nav_wait_for_dom_read():
                    _move_pointer_off_bsum(driver)
                    if captured:
                        guards.check_page_guards(captured)
                if not timed_h and captured:
                    nav_st.poll_sleep_s = slept_box[0]
                    nav_st.succeeded = True
                    return captured, ""

    if task.fallback_selector:
        popup_task = replace(task, kind="battle_popup", selector=task.fallback_selector)
        return read_report_popup(state, frames, guards, task=popup_task, priority=priority, pace=False)
    return "", f"messages:battle_hover:{task.server_msg_id}: battle overlay did not appear"


def read_inpage_message_link(
    state: ClientSessionState,
    frames: FrameNavigator,
    *,
    task: MessageExpandTask,
    priority: str = "normal",
) -> tuple[str, str]:
    """Click a visible `read=<id>` link in `F_Hauptframe` and return the opened message text."""
    begin_page_load("internalMessages")
    state.pace(priority=priority)
    driver = state.driver
    with state.driver_lock:
        frames.switch_frame("F_Hauptframe")
        nav_token = frames.mark_frame_navigation("F_Hauptframe")
        selectors = tuple(s for s in (task.selector, task.fallback_selector) if s)
        with page_nav_trigger_scope("internalMessages", clock_fn=client_monotonic):
            ok, warn = click_with_scroll_retry(
                driver, lambda: first_visible_element(driver, *selectors), label=f"messages:read:{task.server_msg_id}"
            )
        if not ok:
            return "", warn
    new_html = frames.wait_frame_ready("F_Hauptframe", expected_action="internalMessages", nav_token=nav_token)
    body = extract_opened_read_body(new_html)
    if not body:
        return "", f"messages:read:{task.server_msg_id}: opened message body empty"
    return body, ""
