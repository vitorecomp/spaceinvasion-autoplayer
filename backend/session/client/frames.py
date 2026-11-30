"""Frame switching, navigation readiness polling, SID resolution, and menu navigation (`FrameNavigator`)."""

from __future__ import annotations

from collections.abc import Callable
import logging
import re
import secrets
from urllib.parse import urljoin

from selenium.common.exceptions import ElementClickInterceptedException, StaleElementReferenceException
from selenium.webdriver.common.by import By

from backend.core.bounded_poll import WAIT_FRAME_MAX_TIMEOUT_SECONDS, run_bounded_poll
from backend.core.coercion import cap_json_int, coerce_int
from backend.core.hostile_fast import is_p0_escape_fast_active
from backend.core.page_purpose import note_requested_page
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client._frames_inspect import (
    PageFramesSnapshot,
    find_menu_action_link_impl,
    frame_matches_expected_action,
    read_page_frames_impl,
)
from backend.session.client._frames_p0_fast import (
    FRAME_PROBE_JS,
    HF_SID_JS,
    frame_html_usable_after_probe,
    frame_ready_for_wait,
    resolve_wait_poll_interval,
)
from backend.session.client._guards_diag import is_renderer_timeout, recover_renderer_timeout
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, client_monotonic, client_sleep, safe_positive_timeout
from backend.session.client._state import ClientSessionState
from backend.session.client.guards import PageGuardChecker
from backend.session.limiter import RateLimitError

_LOGGER = logging.getLogger(__name__)
_SID_QUERY_RE: re.Pattern[str] = re.compile(r"\bsid=([0-9a-zA-Z_-]+)")
_SID_CLEAN_RE: re.Pattern[str] = re.compile(r"(?:sid=)?[0-9a-zA-Z_-]+", re.IGNORECASE)
_FRAME_PROBE_JS = FRAME_PROBE_JS
_HF_SID_JS = HF_SID_JS


def normalize_sid_query(raw_sid: str) -> str:
    """Normalize a raw SpaceInvasion session identifier into `sid=<token>` or empty string."""
    cleaned = str(raw_sid or "").strip().lstrip("?&")
    if not cleaned:
        return ""
    if cleaned.lower().startswith("sid="):
        token = cleaned[4:].strip()
        return f"sid={token}" if token else ""
    return f"sid={cleaned}"


class FrameNavigator:
    """Manages SpaceInvasion 3-iframe navigation, readiness polling, SID lookup, and menu clicks."""

    def __init__(self, state: ClientSessionState, guards: PageGuardChecker) -> None:
        self._state = state
        self._guards = guards

    def switch_frame_impl(self, frame_id: str) -> None:
        refresh_fn = self._state.hooks.read_planets_overview if self._state.hooks else (lambda **_kw: None)

        def _switch() -> None:
            with self._state.driver_lock:
                self._state.driver.switch_to.default_content()
                self._state.driver.switch_to.frame(self._state.driver.find_element(By.ID, frame_id))

        self._guards.run_with_cached_shell_frame_recovery(frame_id, _switch, refresh_planets_fn=refresh_fn)

    def switch_frame(self, frame_id: str) -> None:
        if self._state.hooks is not None:
            self._state.hooks._switch_frame(frame_id)
            return
        self.switch_frame_impl(frame_id)

    def mark_frame_navigation(self, frame_id: str) -> str:
        token = secrets.token_hex(6)
        self.switch_frame(frame_id)
        try:
            self._state.driver.execute_script("window.__siNavToken = arguments[0];", token)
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

    def _probe_frame_state(self, frame_id: str) -> tuple[object, str, object]:
        self.switch_frame(frame_id)
        probe: object = None
        try:
            probe = self._state.driver.execute_script(_FRAME_PROBE_JS)
        except SELENIUM_NAV_ERRORS as probe_exc:
            if is_renderer_timeout(probe_exc):
                raise
            probe = None
        if isinstance(probe, dict):
            return probe.get("ready"), str(probe.get("href") or ""), probe.get("token")
        ready = self._state.driver.execute_script("return document.readyState;")
        href = str(self._state.driver.execute_script("return location.href;") or "")
        return ready, href, None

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
        wait_budget = safe_positive_timeout(
            self._state.timeout, 20.0, min_val=0.05, max_val=WAIT_FRAME_MAX_TIMEOUT_SECONDS
        )
        if max_wait_seconds is not None:
            wait_budget = min(wait_budget, max(0.05, float(max_wait_seconds)))
        recovered_timeout, skip_sleep = [False], [False]

        def _step() -> tuple[bool, str | None]:
            skip_sleep[0] = False
            try:
                ready, href, cur_token = self._probe_frame_state(frame_id)
                p0_fast = is_p0_escape_fast_active() and frame_id == "F_Hauptframe"
                is_ready = frame_ready_for_wait(ready, recovered_timeout=recovered_timeout[0], p0_fast=p0_fast)
                if is_ready and (nav_token is None or cur_token != nav_token):
                    html = self._state.driver.page_source or ""
                    self._guards.check_page_guards(html)
                    self._guards.check_portal_redirect(
                        html, context_msg="Browser redirected to BitMeUp portal/login while waiting for game frame."
                    )
                    if frame_html_usable_after_probe(
                        ready,
                        recovered_timeout=recovered_timeout[0],
                        p0_fast=p0_fast,
                        expected_action=expected_action,
                        href=href,
                        html=html,
                    ) and frame_matches_expected_action(expected_action, href, html):
                        return True, html
            except (RateLimitError, SpaceInvasionAuthError):
                raise
            except SELENIUM_NAV_ERRORS as wait_exc:
                if not is_renderer_timeout(wait_exc):
                    raise
                if recovered_timeout[0]:
                    raise SpaceInvasionAuthError(
                        f"Renderer timed out waiting for frame {frame_id} ({expected_action or 'ready'})."
                    ) from wait_exc
                recovered_timeout[0] = True
                self.recover_renderer_timeout()
                landed = self.try_read_landed_frame(frame_id, expected_action, nav_token=nav_token)
                if landed is not None:
                    return True, landed
                skip_sleep[0] = True
            return False, None

        html_out, timed_out = run_bounded_poll(
            _step,
            timeout_s=wait_budget,
            poll_s=resolve_wait_poll_interval(),
            max_timeout_s=WAIT_FRAME_MAX_TIMEOUT_SECONDS,
            wait_label=f"wait_frame_ready:{frame_id}",
            clock_fn=client_monotonic,
            sleep_fn=client_sleep,
            sleep_step_fn=lambda _v: not skip_sleep[0],
            emit_timeout_event=True,
        )
        if not timed_out and isinstance(html_out, str):
            return html_out
        raise SpaceInvasionAuthError(f"Timed out waiting for frame {frame_id} ({expected_action or 'ready'}).")

    def _extract_sid_from_hauptframe(self) -> str:
        try:
            self.switch_frame("F_Hauptframe")
            hf_sid = self._state.driver.execute_script(_HF_SID_JS)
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
        for frame_id in ("F_Hauptframe", "F_Navi"):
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
                top_url = str(self._state.driver.current_url or "")
                if top_url.startswith(("http://", "https://")):
                    base_href = top_url
            except SELENIUM_NAV_ERRORS as exc:
                _LOGGER.debug("Top URL fallback read failed: %s", exc)
        if not base_href:
            base_href = "https://spaceinvasion.bitmeup.com/indexInternal.es"
        return urljoin(base_href, f"indexInternal.es?{query}")

    def open_frame_url_with_retry(
        self, target_url: str, *, expected_action: str, frame_id: str = "F_Hauptframe"
    ) -> str:
        if self._state.hooks is not None:
            return self._state.hooks._open_frame_url_with_retry(
                target_url, expected_action=expected_action, frame_id=frame_id
            )
        return self.open_frame_url_with_retry_impl(target_url, expected_action=expected_action, frame_id=frame_id)

    def open_frame_url_with_retry_impl(
        self,
        target_url: str,
        *,
        expected_action: str,
        frame_id: str = "F_Hauptframe",
    ) -> str:
        """Navigate `frame_id` to `target_url` via `location.href`, recovering once on renderer timeout."""
        note_requested_page(expected_action or target_url)
        with self._state.track_frame_nav(expected_action or target_url, client_monotonic):
            for attempt in range(2):
                nav_token: str | None = None
                try:
                    nav_token = self.mark_frame_navigation(frame_id)
                    self.switch_frame(frame_id)
                    self._state.driver.execute_script("location.href = arguments[0];", target_url)
                    return self.wait_frame_ready(frame_id, expected_action=expected_action, nav_token=nav_token)
                except (RateLimitError, SpaceInvasionAuthError):
                    raise
                except SELENIUM_NAV_ERRORS as nav_exc:
                    if not is_renderer_timeout(nav_exc):
                        raise
                    if attempt >= 1:
                        raise SpaceInvasionAuthError(f"Renderer timed out loading {expected_action}.") from nav_exc
                    self.recover_renderer_timeout()
                    landed = self.try_read_landed_frame(frame_id, expected_action, nav_token=nav_token)
                    if landed is not None:
                        return landed
            raise SpaceInvasionAuthError(f"Renderer timed out loading {expected_action}.")

    def navigate_menu(
        self,
        action: str,
        *,
        priority: str = "normal",
        open_galaxy_fn: Callable[..., str] | None = None,
    ) -> str:
        """Click a navigation link in `F_Navi` and wait for `F_Hauptframe` to load."""
        note_requested_page(action)
        if action == "internalGalaxy" and open_galaxy_fn is not None:
            return open_galaxy_fn(priority=priority)
        with self._state.track_frame_nav(action, client_monotonic):
            for attempt in range(2):
                self._state.pace(priority=priority)
                nav_token: str | None = None
                try:
                    nav_token = self.mark_frame_navigation("F_Hauptframe")
                    for click_attempt in range(2):
                        try:
                            self.switch_frame("F_Navi")
                            link = find_menu_action_link_impl(self._state.driver, action)
                            self._state.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", link)
                            try:
                                link.click()
                            except ElementClickInterceptedException:
                                self._state.driver.execute_script("arguments[0].click();", link)
                            break
                        except StaleElementReferenceException:
                            if click_attempt >= 1:
                                raise
                    return self.wait_frame_ready("F_Hauptframe", expected_action=action, nav_token=nav_token)
                except (RateLimitError, SpaceInvasionAuthError):
                    raise
                except SELENIUM_NAV_ERRORS as nav_exc:
                    if not is_renderer_timeout(nav_exc):
                        raise
                    if attempt >= 1:
                        raise SpaceInvasionAuthError(f"Renderer timed out navigating to {action}.") from nav_exc
                    self.recover_renderer_timeout()
                    landed = self.try_read_landed_frame("F_Hauptframe", action, nav_token=nav_token)
                    if landed is not None:
                        return landed
            raise SpaceInvasionAuthError(f"Renderer timed out navigating to {action}.")

    def open_building_detail(self, building_id: int, *, priority: str = "interactive") -> str:
        """Open `internalDetail&type=building&id=<building_id>` in `F_Hauptframe`."""
        bid = max(1, cap_json_int(coerce_int(building_id, 1)))
        note_requested_page(f"internalDetail:{bid}")
        self._state.pace(priority=priority)
        sid_query = self.resolve_sid_query()
        if sid_query:
            target_url = self.build_internal_url(f"action=internalDetail&type=building&id={bid}&{sid_query}")
            return self.open_frame_url_with_retry(target_url, expected_action="internalDetail")
        self.navigate_menu("internalBuildings", priority=priority)
        nav_token = self.mark_frame_navigation("F_Hauptframe")
        self.switch_frame("F_Hauptframe")
        link = self._state.driver.find_element(By.CSS_SELECTOR, f'a[href*="action=internalDetail"][href*="id={bid}"]')
        self._state.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", link)
        try:
            link.click()
        except ElementClickInterceptedException:
            self._state.driver.execute_script("arguments[0].click();", link)
        return self.wait_frame_ready("F_Hauptframe", expected_action="internalDetail", nav_token=nav_token)

    def page_source_safe(self) -> str:
        with self._state.driver_lock:
            html = str(self._state.driver.page_source or "")
        self._guards.check_page_guards(html)
        return html

    def read_page_frames(self, *, frame: str | None = None, include_html: bool = False) -> PageFramesSnapshot:
        """Inspect all frames in the game window without loading any page."""
        return read_page_frames_impl(self._state, frame=frame, include_html=include_html)
