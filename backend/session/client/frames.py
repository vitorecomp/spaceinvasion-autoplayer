"""Frame switching, navigation readiness polling, SID resolution, and menu navigation (`FrameNavigator`)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
import re
import secrets
from urllib.parse import urljoin

from selenium.common.exceptions import ElementClickInterceptedException, StaleElementReferenceException
from selenium.webdriver.common.by import By

from backend.core.bounded_poll import SyncBudgetTimeoutError
from backend.core.coercion import cap_json_int, coerce_int
from backend.core.page_purpose import note_requested_page
from backend.core.page_timing import begin_page_load, dom_ipc_scope, nav_wait_scope, page_nav_trigger_scope
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client import _frames_focus as _ff
from backend.session.client._frames_inspect import (
    PageFramesSnapshot,
    find_menu_action_link_impl,
    frame_matches_expected_action,
    read_page_frames_impl,
)
from backend.session.client._frames_nav_fast import try_navigate_menu_direct_url
from backend.session.client._frames_p0_fast import (
    FRAME_PROBE_JS,
    HF_SID_JS,
    get_tracked_frame,
    is_frame_switch_recovery_error,
    mark_tracked_frame,
    recover_nav_timeout,
)
from backend.session.client._frames_p0_fast import normalize_sid_query as normalize_sid_query
from backend.session.client._guards_diag import is_renderer_timeout, recover_renderer_timeout
from backend.session.client._page_timing_hooks import (
    extract_probe_nav_timing,
    resolve_wait_page_kind,
    run_timed_frame_wait,
)
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, client_monotonic, client_sleep
from backend.session.client._state import ClientSessionState
from backend.session.client.guards import PageGuardChecker
from backend.session.limiter import RateLimitError

_LOGGER = logging.getLogger(__name__)
_SID_QUERY_RE: re.Pattern[str] = re.compile(r"\bsid=([0-9a-zA-Z_-]+)")
_SID_CLEAN_RE: re.Pattern[str] = re.compile(r"(?:sid=)?[0-9a-zA-Z_-]+", re.IGNORECASE)


class FrameNavigator:
    """Manages SpaceInvasion 3-iframe navigation, readiness polling, SID lookup, and menu clicks."""

    def __init__(self, state: ClientSessionState, guards: PageGuardChecker) -> None:
        self._state = state
        self._guards = guards

    def switch_frame_impl(self, frame_id: str) -> None:
        if get_tracked_frame(self._state) == frame_id:
            return
        refresh_fn = self._state.hooks.read_planets_overview if self._state.hooks else (lambda **_kw: None)

        def _switch() -> None:
            mark_tracked_frame(self._state, None)
            with self._state.driver_lock, dom_ipc_scope():
                self._state.driver.switch_to.default_content()
                self._state.driver.switch_to.frame(self._state.driver.find_element(By.ID, frame_id))
            mark_tracked_frame(self._state, frame_id)

        self._guards.run_with_cached_shell_frame_recovery(frame_id, _switch, refresh_planets_fn=refresh_fn)

    def switch_frame(self, frame_id: str) -> None:
        if self._state.hooks is not None:
            self._state.hooks._switch_frame(frame_id)
            return
        self.switch_frame_impl(frame_id)

    def _exec_with_frame_retry(self, frame_id: str, script: str, *args: object, check_fid: bool = False) -> object:
        was_cached = get_tracked_frame(self._state) == frame_id
        self.switch_frame(frame_id)
        for attempt in range(2):
            try:
                res = self._state.driver.execute_script(script, *args)
            except SELENIUM_NAV_ERRORS as exc:
                if attempt == 0 and was_cached and is_frame_switch_recovery_error(exc):
                    mark_tracked_frame(self._state, None)
                    self.switch_frame(frame_id)
                    was_cached = False
                    continue
                raise
            if check_fid:
                fid = res.get("fid") if isinstance(res, dict) else (res if isinstance(res, str) else None)
                if isinstance(fid, str) and fid and fid != frame_id:
                    mark_tracked_frame(self._state, None)
                    if attempt == 0:
                        self.switch_frame(frame_id)
                        continue
            return res
        return None

    def mark_frame_navigation(self, frame_id: str) -> str:
        token = secrets.token_hex(6)
        js = (
            "var f = window.frameElement; var fid = f ? String(f.id || f.name || '') : '__top__'; "
            "if (fid !== arguments[1]) { return fid || '__unnamed__'; } "
            "window.__siNavToken = arguments[0]; return fid;"
        )
        with dom_ipc_scope():
            try:
                self._exec_with_frame_retry(frame_id, js, token, frame_id, check_fid=True)
            except SELENIUM_NAV_ERRORS as exc:
                _LOGGER.debug("Setting __siNavToken failed on %s: %s", frame_id, exc)
        return token

    def recover_renderer_timeout_impl(self) -> None:
        recover_renderer_timeout(self._state)

    def recover_renderer_timeout(self) -> None:
        if self._state.hooks is not None:
            self._state.hooks._recover_renderer_timeout()
            return
        self.recover_renderer_timeout_impl()

    def _probe_frame_state_with_nav(self, frame_id: str) -> tuple[object, str, object, Mapping[str, object] | None]:
        try:
            probe = self._exec_with_frame_retry(frame_id, FRAME_PROBE_JS, check_fid=True)
        except SELENIUM_NAV_ERRORS as probe_exc:
            if is_renderer_timeout(probe_exc):
                raise
            probe = None
        if isinstance(probe, dict):
            return probe.get("ready"), str(probe.get("href") or ""), probe.get("token"), extract_probe_nav_timing(probe)
        ready = self._state.driver.execute_script("return document.readyState;")
        href = str(self._state.driver.execute_script("return location.href;") or "")
        return ready, href, None, None

    def _probe_frame_state(self, frame_id: str) -> tuple[object, str, object]:
        ready, href, token, _nav = self._probe_frame_state_with_nav(frame_id)
        return ready, href, token

    def try_read_landed_frame(
        self,
        frame_id: str,
        expected_action: str | None,
        *,
        nav_token: str | None = None,
    ) -> str | None:
        """After `window.stop()`, return validated frame HTML if `expected_action` already landed."""
        try:
            ready, href, cur_token = self._probe_frame_state(frame_id)
            if str(ready or "") not in ("interactive", "complete"):
                return None
            if nav_token is not None and cur_token == nav_token:
                return None
            html = self._state.driver.page_source or ""
            if len(html) < 64 or not frame_matches_expected_action(expected_action, href, html):
                return None
        except (RateLimitError, SpaceInvasionAuthError):
            raise
        except SELENIUM_NAV_ERRORS:
            return None
        self._guards.check_page_guards(html)
        self._guards.check_portal_redirect(
            html, context_msg="Browser redirected to BitMeUp portal/login while waiting for game frame."
        )
        return html

    def wait_frame_ready(
        self,
        frame_id: str,
        expected_action: str | None = None,
        *,
        nav_token: str | None = None,
        max_wait_seconds: float | None = None,
    ) -> str:
        return run_timed_frame_wait(
            self._state,
            frame_id=frame_id,
            expected_action=expected_action,
            nav_token=nav_token,
            max_wait_seconds=max_wait_seconds,
            probe_with_nav_fn=self._probe_frame_state_with_nav,
            frame_matches_fn=frame_matches_expected_action,
            check_guards_fn=self._guards.check_page_guards,
            check_portal_redirect_fn=self._guards.check_portal_redirect,
            recover_timeout_fn=self.recover_renderer_timeout,
            try_landed_fn=self.try_read_landed_frame,
            clock_fn=client_monotonic,
            sleep_fn=client_sleep,
        )

    def _extract_sid_from_hauptframe(self) -> str:
        try:
            self.switch_frame("F_Hauptframe")
            hf_sid = self._state.driver.execute_script(HF_SID_JS)
        except SELENIUM_NAV_ERRORS:
            return ""
        if not isinstance(hf_sid, str) or not hf_sid.strip():
            return ""
        hf_clean = hf_sid.strip().lstrip("?&")
        match = _SID_QUERY_RE.search(hf_clean)
        if match:
            return f"sid={match.group(1)}"
        if _SID_CLEAN_RE.fullmatch(hf_clean):
            return normalize_sid_query(hf_clean)
        return ""

    def resolve_sid_query(self) -> str:
        if self._state.hooks is not None:
            return self._state.hooks._resolve_sid_query()
        return self.resolve_sid_query_impl()

    def resolve_sid_query_impl(self) -> str:
        with dom_ipc_scope():
            if fast_sid := _ff.try_read_shell_sid_without_switch(self._state.driver):
                return fast_sid
            self.switch_frame("F_Navi")
            try:
                raw_sid = self._state.driver.execute_script(
                    "return (window.SI_TPL && SI_TPL.menu && SI_TPL.menu.sid) ? SI_TPL.menu.sid : '';"
                )
            except SELENIUM_NAV_ERRORS:
                raw_sid = ""
            if isinstance(raw_sid, str) and (norm := normalize_sid_query(raw_sid)):
                return norm

            try:
                for link in self._state.driver.find_elements(By.CSS_SELECTOR, 'a[href*="sid="]'):
                    match = _SID_QUERY_RE.search(str(link.get_attribute("href") or ""))
                    if match:
                        return f"sid={match.group(1)}"
            except SELENIUM_NAV_ERRORS as exc:
                _LOGGER.debug("F_Navi link SID scan failed: %s", exc)

            for idx in range(2):
                try:
                    raw_url = (
                        str(self._state.driver.execute_script("return String(location.href || '');") or "")
                        if idx == 0
                        else str(self._state.driver.current_url or "")
                    )
                    if match := _SID_QUERY_RE.search(raw_url):
                        return f"sid={match.group(1)}"
                except SELENIUM_NAV_ERRORS as exc:
                    _LOGGER.debug("%s SID scan failed: %s", "F_Navi location.href" if idx == 0 else "Top URL", exc)

            return self._extract_sid_from_hauptframe()

    def build_internal_url(self, query: str) -> str:
        if self._state.hooks is not None:
            return self._state.hooks._build_internal_url(query)
        return self.build_internal_url_impl(query)

    def build_internal_url_impl(self, query: str) -> str:
        base_href = ""
        with dom_ipc_scope():
            cur = get_tracked_frame(self._state)
            order = (cur, "F_Hauptframe", "F_Navi") if cur in ("F_Navi", "F_Hauptframe") else ("F_Hauptframe", "F_Navi")
            for frame_id in dict.fromkeys(order):
                try:
                    self.switch_frame(frame_id)
                    href = str(self._state.driver.execute_script("return String(location.href || '');") or "")
                    if href.startswith(("http://", "https://")):
                        base_href = href
                        break
                except SELENIUM_NAV_ERRORS as exc:
                    _LOGGER.debug("Base href read failed on %s: %s", frame_id, exc)
            if not base_href:
                try:
                    if (top_url := str(self._state.driver.current_url or "")).startswith(("http://", "https://")):
                        base_href = top_url
                except SELENIUM_NAV_ERRORS as exc:
                    _LOGGER.debug("Top URL fallback read failed: %s", exc)
        return urljoin(base_href or "https://spaceinvasion.bitmeup.com/indexInternal.es", f"indexInternal.es?{query}")

    def open_frame_url_with_retry(
        self, target_url: str, *, expected_action: str, frame_id: str = "F_Hauptframe"
    ) -> str:
        if self._state.hooks is not None:
            return self._state.hooks._open_frame_url_with_retry(
                target_url, expected_action=expected_action, frame_id=frame_id
            )
        return self.open_frame_url_with_retry_impl(target_url, expected_action=expected_action, frame_id=frame_id)

    def open_frame_url_with_retry_impl(
        self, target_url: str, *, expected_action: str, frame_id: str = "F_Hauptframe"
    ) -> str:
        """Navigate `frame_id` to `target_url` via `location.href`, recovering once on renderer timeout."""
        note_requested_page(expected_action or target_url)
        kind_lbl = resolve_wait_page_kind(expected_action, target_url, frame_id)
        with self._state.track_frame_nav(expected_action or target_url, client_monotonic):
            for attempt in range(2):
                begin_page_load(kind_lbl)
                nav_token: str | None = None
                try:
                    nav_token = self.mark_frame_navigation(frame_id)
                    args = (self._state, self._state.driver, self.switch_frame, frame_id, target_url, kind_lbl)
                    _ff.navigate_frame_url_checked(*args)
                    return self.wait_frame_ready(frame_id, expected_action=expected_action, nav_token=nav_token)
                except (RateLimitError, SpaceInvasionAuthError, SyncBudgetTimeoutError):
                    mark_tracked_frame(self._state, None)
                    raise
                except SELENIUM_NAV_ERRORS as nav_exc:
                    mark_tracked_frame(self._state, None)
                    with nav_wait_scope(kind_lbl, clock_fn=client_monotonic) as nav_st:
                        landed = recover_nav_timeout(
                            self, frame_id, expected_action, nav_exc, attempt, nav_token, "loading"
                        )
                        if landed is not None:
                            nav_st.succeeded = True
                            return landed
            raise SpaceInvasionAuthError(f"Renderer timed out loading {expected_action}.")

    def navigate_menu(
        self, action: str, *, priority: str = "normal", open_galaxy_fn: Callable[..., str] | None = None
    ) -> str:
        """Navigate `F_Hauptframe` to `action` via direct URL on real Chrome, else click `F_Navi` link."""
        note_requested_page(action)
        if action == "internalGalaxy" and open_galaxy_fn is not None:
            return open_galaxy_fn(priority=priority)
        if (direct_html := try_navigate_menu_direct_url(self._state, self, action, priority=priority)) is not None:
            return direct_html
        with self._state.track_frame_nav(action, client_monotonic):
            for attempt in range(2):
                begin_page_load(action)
                self._state.pace(priority=priority)
                nav_token: str | None = None
                try:
                    nav_token = self.mark_frame_navigation("F_Hauptframe")
                    for click_attempt in range(2):
                        try:
                            with dom_ipc_scope():
                                self.switch_frame("F_Navi")
                                link = find_menu_action_link_impl(self._state.driver, action)
                                self._state.driver.execute_script(
                                    "arguments[0].scrollIntoView({block: 'center'});", link
                                )
                            with page_nav_trigger_scope(action, clock_fn=client_monotonic):
                                try:
                                    _ff.click_element_trusted_fast(self._state.driver, link)
                                except ElementClickInterceptedException:
                                    self._state.driver.execute_script("arguments[0].click();", link)
                            break
                        except StaleElementReferenceException:
                            mark_tracked_frame(self._state, None)
                            if click_attempt >= 1:
                                raise
                    return self.wait_frame_ready("F_Hauptframe", expected_action=action, nav_token=nav_token)
                except (RateLimitError, SpaceInvasionAuthError, SyncBudgetTimeoutError):
                    mark_tracked_frame(self._state, None)
                    raise
                except SELENIUM_NAV_ERRORS as nav_exc:
                    mark_tracked_frame(self._state, None)
                    with nav_wait_scope(action, clock_fn=client_monotonic) as nav_st:
                        landed = recover_nav_timeout(
                            self, "F_Hauptframe", action, nav_exc, attempt, nav_token, "navigating to"
                        )
                        if landed is not None:
                            nav_st.succeeded = True
                            return landed
            raise SpaceInvasionAuthError(f"Renderer timed out navigating to {action}.")

    def open_building_detail(self, building_id: int, *, priority: str = "interactive") -> str:
        """Open `internalDetail&type=building&id=<building_id>` in `F_Hauptframe`."""
        bid = max(1, cap_json_int(coerce_int(building_id, 1)))
        note_requested_page(f"internalDetail:{bid}")
        begin_page_load("internalDetail")
        self._state.pace(priority=priority)
        sid_query = self.resolve_sid_query()
        if sid_query:
            target_url = self.build_internal_url(f"action=internalDetail&type=building&id={bid}&{sid_query}")
            return self.open_frame_url_with_retry(target_url, expected_action="internalDetail")
        self.navigate_menu("internalBuildings", priority=priority)
        begin_page_load("internalDetail")
        nav_token = self.mark_frame_navigation("F_Hauptframe")
        with dom_ipc_scope():
            self.switch_frame("F_Hauptframe")
            link = self._state.driver.find_element(
                By.CSS_SELECTOR, f'a[href*="action=internalDetail"][href*="id={bid}"]'
            )
            self._state.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", link)
        with page_nav_trigger_scope("internalDetail", clock_fn=client_monotonic):
            try:
                _ff.click_element_trusted_fast(self._state.driver, link)
            except ElementClickInterceptedException:
                self._state.driver.execute_script("arguments[0].click();", link)
        return self.wait_frame_ready("F_Hauptframe", expected_action="internalDetail", nav_token=nav_token)

    def page_source_safe(self) -> str:
        with self._state.driver_lock, dom_ipc_scope():
            html = str(self._state.driver.page_source or "")
        self._guards.check_page_guards(html)
        return html

    def read_page_frames(self, *, frame: str | None = None, include_html: bool = False) -> PageFramesSnapshot:
        """Inspect all frames in the game window without loading any page."""
        return read_page_frames_impl(self._state, frame=frame, include_html=include_html)
