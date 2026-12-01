"""Read-only frame snapshot inspection preserving browser frame focus."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import re
import secrets

from selenium.webdriver.common.by import By

from backend.core.page_purpose import note_requested_page
from backend.core.page_timing import begin_page_load, dom_ipc_scope, page_nav_trigger_scope
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client._frames_focus import read_target_frame_snapshot_batch
from backend.session.client._page_timing_hooks import run_timed_navi_reload
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    client_find_and_switch_game_tab,
    client_monotonic,
    is_real_selenium_driver,
)
from backend.session.client._state import ClientSessionState
from backend.session.client.guards import PageGuardChecker

_LOGGER = logging.getLogger(__name__)
_NAV_OR_ATTR_ERRORS: tuple[type[BaseException], ...] = (AttributeError, *SELENIUM_NAV_ERRORS)

_CAPTURE_FOCUS_JS: str = (
    "try {"
    "  if (!window.frameElement) return [];"
    "  var path = [];"
    "  var w = window;"
    "  for (var d = 0; d < 8 && w && w.frameElement; d++) {"
    "    var el = w.frameElement;"
    "    var list = w.parent.document.querySelectorAll('iframe, frame');"
    "    var idx = -1;"
    "    for (var i = 0; i < list.length; i++) { if (list[i] === el) { idx = i; break; } }"
    "    path.unshift({id: String(el.id || ''), name: String(el.name || ''), index: idx});"
    "    w = w.parent;"
    "  }"
    "  return path;"
    "} catch (e) { return null; }"
)


@dataclass(frozen=True)
class CapturedFrame:
    """Raw snapshot of a single frame in the browser window."""

    name: str
    url: str
    html_bytes: int


@dataclass(frozen=True)
class PageFramesSnapshot:
    """Collected frame metadata and optional matched-frame HTML."""

    frames: tuple[CapturedFrame, ...]
    selected_frame: str | None = None
    selected_html_bytes: int | None = None
    selected_html: str | None = None


def _capture_frame_focus(driver: WebDriverLike) -> object:
    if is_real_selenium_driver(driver):
        try:
            raw_path = driver.execute_script(_CAPTURE_FOCUS_JS)
        except SELENIUM_NAV_ERRORS:
            return None
        return raw_path if isinstance(raw_path, list) and raw_path else None
    try:
        drv_dict = driver.__dict__
    except AttributeError:
        return None
    cur = drv_dict.get("_current_frame")
    if isinstance(cur, str) and cur:
        return cur
    active_fr = drv_dict.get("active_frame")
    if active_fr is None:
        return None
    try:
        fid = active_fr.__dict__.get("frame_id")
    except AttributeError:
        return None
    return fid if isinstance(fid, str) and fid else None


def _find_frame_step_element(driver: WebDriverLike, step: dict[object, object]) -> WebElementLike | None:
    step_id = step.get("id")
    if isinstance(step_id, str) and step_id:
        try:
            return driver.find_element(By.ID, step_id)
        except SELENIUM_NAV_ERRORS:
            pass
    step_name = step.get("name")
    if isinstance(step_name, str) and step_name:
        try:
            return driver.find_element(By.NAME, step_name)
        except SELENIUM_NAV_ERRORS:
            pass
    step_idx = step.get("index")
    if isinstance(step_idx, int) and not isinstance(step_idx, bool) and step_idx >= 0:
        try:
            candidates = list(driver.find_elements(By.CSS_SELECTOR, "iframe, frame"))
        except SELENIUM_NAV_ERRORS:
            return None
        if step_idx < len(candidates):
            return candidates[step_idx]
    return None


def _restore_frame_focus(driver: WebDriverLike, saved_focus: object) -> None:
    try:
        driver.switch_to.default_content()
        if isinstance(saved_focus, list):
            for step in saved_focus:
                if not isinstance(step, dict):
                    break
                target_el = _find_frame_step_element(driver, step)
                if target_el is None:
                    break
                driver.switch_to.frame(target_el)
            return
        if isinstance(saved_focus, str) and saved_focus:
            for by in (By.ID, By.NAME):
                try:
                    el = driver.find_element(by, saved_focus)
                    driver.switch_to.frame(el)
                    return
                except SELENIUM_NAV_ERRORS:
                    pass
            driver.switch_to.frame(saved_focus)
    except SELENIUM_NAV_ERRORS as exc:
        _LOGGER.debug("Restoring browser frame focus failed: %s", exc)


def _read_frame_attrs(el: WebElementLike, idx: int) -> tuple[str, str, str, str]:
    raw_name = str(el.get_attribute("name") or "").strip()
    raw_id = str(el.get_attribute("id") or "").strip()
    raw_src = str(el.get_attribute("src") or "").strip()
    return raw_name or raw_id or f"frame_{idx}", raw_id, raw_name, raw_src


def _read_single_frame(driver: WebDriverLike, el: WebElementLike, frame_name: str, raw_src: str) -> tuple[str, str]:
    frame_url, frame_html = raw_src, ""
    try:
        driver.switch_to.frame(el)
        try:
            if isinstance((loc := driver.execute_script("return location.href;")), str) and loc:
                frame_url = loc
        except SELENIUM_NAV_ERRORS as exc:
            _LOGGER.debug("Reading location.href failed for frame %s: %s", frame_name, exc)
        try:
            frame_html = str(driver.page_source or "")
        except SELENIUM_NAV_ERRORS as exc:
            _LOGGER.debug("Reading page_source failed for frame %s: %s", frame_name, exc)
    except SELENIUM_NAV_ERRORS as exc:
        _LOGGER.debug("Switching to frame %s failed: %s", frame_name, exc)
    finally:
        try:
            driver.switch_to.default_content()
        except SELENIUM_NAV_ERRORS as exc:
            _LOGGER.debug("Returning to default_content failed after frame %s: %s", frame_name, exc)
    return frame_url, frame_html


def read_page_frames_impl(
    state: ClientSessionState,
    *,
    frame: str | None = None,
    include_html: bool = False,
) -> PageFramesSnapshot:
    """Inspect all frames of the current game window without loading any page."""
    driver = state.driver
    target_frame = frame.strip() if frame is not None else None
    captured: list[CapturedFrame] = []
    selected_name: str | None = None
    selected_bytes: int | None = None
    selected_html: str | None = None

    with state.driver_lock:
        saved_focus = _capture_frame_focus(driver)
        try:
            driver.switch_to.default_content()
            if target_frame is not None and is_real_selenium_driver(driver):
                if batch_rows := read_target_frame_snapshot_batch(
                    driver, target_frame, include_html=bool(include_html)
                ):
                    for row in batch_rows:
                        raw_len = row.get("len")
                        rn = str(row.get("name") or "")
                        ru = str(row.get("url") or "")
                        rl = int(raw_len) if isinstance(raw_len, (int, float)) else 0
                        captured.append(CapturedFrame(name=rn, url=ru, html_bytes=rl))
                        if row.get("hit") and selected_name is None:
                            selected_name, selected_bytes = rn, rl
                            if include_html and isinstance(row.get("html"), str):
                                selected_html = str(row["html"])
                    if selected_name is not None:
                        return PageFramesSnapshot(
                            frames=tuple(captured),
                            selected_frame=selected_name,
                            selected_html_bytes=selected_bytes,
                            selected_html=selected_html,
                        )
                    captured.clear()
            elements = list(driver.find_elements(By.CSS_SELECTOR, "iframe, frame"))
            if not elements:
                try:
                    handles = list(driver.window_handles or ())
                except _NAV_OR_ATTR_ERRORS:
                    handles = []
                if len(handles) > 1 and client_find_and_switch_game_tab(driver):
                    saved_focus = None
                    driver.switch_to.default_content()
                    elements = list(driver.find_elements(By.CSS_SELECTOR, "iframe, frame"))

            for idx, el in enumerate(elements):
                frame_name, raw_id, raw_name, raw_src = _read_frame_attrs(el, idx)
                aliases = {val for val in (frame_name, raw_id, raw_name) if val}
                if target_frame is not None and target_frame not in aliases:
                    captured.append(CapturedFrame(name=frame_name, url=raw_src, html_bytes=0))
                    continue
                frame_url, frame_html = _read_single_frame(driver, el, frame_name, raw_src)
                html_len = len(frame_html)
                captured.append(CapturedFrame(name=frame_name, url=frame_url, html_bytes=html_len))
                if target_frame is not None and selected_name is None and target_frame in aliases:
                    selected_name = frame_name
                    selected_bytes = html_len
                    if include_html:
                        selected_html = frame_html
        finally:
            _restore_frame_focus(driver, saved_focus)
            # Keep the restored frame focus intact when `BrowserCommandSession` closes this client.
            state.reset_frame_on_close = False

    return PageFramesSnapshot(
        frames=tuple(captured),
        selected_frame=selected_name,
        selected_html_bytes=selected_bytes,
        selected_html=selected_html,
    )


def find_menu_action_link_impl(driver: WebDriverLike, action: str) -> WebElementLike:
    """Find the `F_Navi` anchor matching exact `action=<action>` query parameter."""
    selector = f'a[href*="action={action}"]'
    try:
        candidates = list(driver.find_elements(By.CSS_SELECTOR, selector) or ())
    except _NAV_OR_ATTR_ERRORS:
        candidates = []
    if len(candidates) > 1:
        exact_re = re.compile(rf"(?:[?&])action={re.escape(action)}(?:[&#]|$)")
        for cand in candidates:
            try:
                href = str(cand.get_attribute("href") or "")
            except _NAV_OR_ATTR_ERRORS:
                continue
            if exact_re.search(href):
                return cand
        return candidates[0]
    if len(candidates) == 1:
        return candidates[0]
    return driver.find_element(By.CSS_SELECTOR, selector)


_MENU_FRAME_SELECTORS: tuple[tuple[str, str], ...] = (
    (By.ID, "F_Navi"),
    (By.NAME, "Navi"),
    (By.ID, "Navi"),
    (By.NAME, "F_Navi"),
)
_NAVI_PROBE_JS: str = (
    "return {"
    "ready: String(document.readyState || ''), "
    "token: (typeof window.__siNavToken === 'string') ? window.__siNavToken : null"
    "};"
)


@dataclass(frozen=True)
class MenuRefreshSnapshot:
    """Raw `Navi` frame HTML captured immediately before and after reloading only that frame."""

    before_html: str
    after_html: str


def _switch_to_navi_frame(driver: WebDriverLike) -> bool:
    for retry_tab in (False, True):
        if retry_tab:
            try:
                handles = list(driver.window_handles or ())
            except _NAV_OR_ATTR_ERRORS:
                handles = []
            if len(handles) <= 1 or not client_find_and_switch_game_tab(driver):
                return False
        driver.switch_to.default_content()
        for by, value in _MENU_FRAME_SELECTORS:
            try:
                el = driver.find_element(by, value)
                driver.switch_to.frame(el)
                return True
            except SELENIUM_NAV_ERRORS:
                continue
    return False


def _probe_navi_reload_state(driver: WebDriverLike) -> tuple[object, object]:
    probe = driver.execute_script(_NAVI_PROBE_JS)
    if isinstance(probe, dict):
        return probe.get("ready"), probe.get("token")
    ready = driver.execute_script("return document.readyState;")
    return ready, None


def _wait_navi_reload_ready(
    state: ClientSessionState,
    guards: PageGuardChecker,
    *,
    nav_token: str,
) -> str:
    return run_timed_navi_reload(
        state,
        nav_token=nav_token,
        switch_navi_fn=_switch_to_navi_frame,
        probe_navi_fn=_probe_navi_reload_state,
        check_guards_fn=guards.check_page_guards,
        check_portal_redirect_fn=guards.check_portal_redirect,
    )


def frame_matches_expected_action(expected_action: str | None, current_href: str, html: str = "") -> bool:
    """Return True when the frame URL/HTML corresponds to exact `expected_action`."""
    if not expected_action:
        return True
    exp = str(expected_action).strip().lower()
    if not exp:
        return True
    href_l = str(current_href or "").lower()
    if exp == "internalsendfleet" and "fleeterr." in href_l:
        return True
    if (
        exp == "internalsendfleet"
        and "indexinternal.es" in href_l
        and "action=" not in href_l
        and ('id="send_fleet_form"' in html or "action=internalSendFleet" in html)
    ):
        return True
    if (
        exp == "internaltransmitter"
        and "indexinternal.es" in href_l
        and ('id="tm.form"' in html or 'value="internalTransmitter"' in html or "action=internalTransmitter" in html)
    ):
        return True
    pattern = r"(?:^|[/?=&#])" + re.escape(exp) + r"(?:$|[&#/?])"
    return re.search(pattern, href_l) is not None


def refresh_menu_frame_impl(
    state: ClientSessionState,
    guards: PageGuardChecker,
    *,
    priority: str = "interactive",
) -> MenuRefreshSnapshot:
    """Reload only the `Navi` menu frame via `location.reload()` and return before/after HTML."""
    note_requested_page("menu_refresh")
    begin_page_load("menu_refresh")
    driver = state.driver
    with state.driver_lock, dom_ipc_scope():
        saved_focus = _capture_frame_focus(driver)
    try:
        with state.driver_lock, dom_ipc_scope():
            if not _switch_to_navi_frame(driver):
                raise SpaceInvasionAuthError("Menu frame 'Navi' is not present in the current browser window.")
            before_html = str(driver.page_source or "")
        state.pace(priority=priority)
        nav_token = secrets.token_hex(6)
        with state.driver_lock:
            with dom_ipc_scope():
                if not _switch_to_navi_frame(driver):
                    raise SpaceInvasionAuthError("Menu frame 'Navi' disappeared before reload.")
            with page_nav_trigger_scope("menu_refresh", clock_fn=client_monotonic):
                driver.execute_script("window.__siNavToken = arguments[0]; location.reload();", nav_token)
        after_html = _wait_navi_reload_ready(state, guards, nav_token=nav_token)
        return MenuRefreshSnapshot(before_html=before_html, after_html=after_html)
    finally:
        with state.driver_lock, dom_ipc_scope():
            _restore_frame_focus(driver, saved_focus)
            state.reset_frame_on_close = False
