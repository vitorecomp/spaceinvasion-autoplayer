"""Ordinary WebDriver visible-link navigation from an allowed parent page to a read-only subpage."""

from __future__ import annotations

from collections.abc import Callable
import contextlib
import re

from selenium.webdriver.common.by import By

from backend.core.coercion import cap_json_int, coerce_int
from backend.core.page_purpose import note_requested_page
from backend.core.page_timing import begin_page_load, dom_ipc_scope, page_nav_trigger_scope
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._frames_inspect import frame_matches_expected_action
from backend.session.client._guards_diag import is_renderer_timeout
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    client_monotonic,
)
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.limiter import RateLimitError

_LINK_LOOKUP_ERRORS: tuple[type[BaseException], ...] = (AttributeError, *SELENIUM_NAV_ERRORS)


def find_visible_action_link_impl(driver: WebDriverLike, action: str) -> WebElementLike | None:
    """Return the first displayed `<a>` in the active frame matching exact `action=<action>`."""
    selector = f'a[href*="action={action}"]'
    exact_re = re.compile(rf"(?:[?&])action={re.escape(action)}(?:[&#]|$)")
    try:
        candidates = list(driver.find_elements(By.CSS_SELECTOR, selector) or ())
    except _LINK_LOOKUP_ERRORS:
        candidates = []
    for cand in candidates:
        try:
            href = str(cand.get_attribute("href") or "")
            if not exact_re.search(href):
                continue
            if not bool(cand.is_displayed()):
                continue
            return cand
        except _LINK_LOOKUP_ERRORS:
            continue
    return None


def _current_main_frame_matches(state: ClientSessionState, frames: FrameNavigator, parent_action: str) -> bool:
    try:
        frames.switch_frame("F_Hauptframe")
        cur_href = str(state.driver.execute_script("return location.href;") or "")
        return frame_matches_expected_action(parent_action, cur_href)
    except _LINK_LOOKUP_ERRORS:
        return False


def open_linked_page_impl(
    state: ClientSessionState,
    frames: FrameNavigator,
    *,
    parent_action: str,
    target_action: str,
    priority: str = "interactive",
    link_validator: Callable[[str], None] | None = None,
) -> str:
    """Open `target_action` by an ordinary WebDriver click on its visible link on `parent_action`."""
    already_on_parent = _current_main_frame_matches(state, frames, parent_action)
    if not already_on_parent or find_visible_action_link_impl(state.driver, target_action) is None:
        frames.navigate_menu(parent_action, priority=priority)
        frames.switch_frame("F_Hauptframe")

    link = find_visible_action_link_impl(state.driver, target_action)
    if link is None:
        raise LookupError(f"No visible link for {target_action!r} found on {parent_action!r}.")
    if link_validator is not None:
        link_text = ""
        with contextlib.suppress(*_LINK_LOOKUP_ERRORS):
            link_text = str(link.text or "")
        link_validator(link_text)

    note_requested_page(target_action)
    for attempt in range(2):
        begin_page_load(target_action)
        state.pace(priority=priority)
        nav_token: str | None = None
        try:
            nav_token = frames.mark_frame_navigation("F_Hauptframe")
            with dom_ipc_scope():
                frames.switch_frame("F_Hauptframe")
                click_target = find_visible_action_link_impl(state.driver, target_action)
            if click_target is None:
                raise LookupError(f"Visible link for {target_action!r} disappeared on {parent_action!r}.")
            with page_nav_trigger_scope(target_action, clock_fn=client_monotonic):
                click_target.click()
            return frames.wait_frame_ready("F_Hauptframe", expected_action=target_action, nav_token=nav_token)
        except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError, LookupError):
            raise
        except SELENIUM_NAV_ERRORS as nav_exc:
            if not is_renderer_timeout(nav_exc):
                raise
            if attempt >= 1:
                raise SpaceInvasionAuthError(
                    f"Renderer timed out opening {target_action} from {parent_action}."
                ) from nav_exc
            frames.recover_renderer_timeout()
            landed = frames.try_read_landed_frame("F_Hauptframe", target_action, nav_token=nav_token)
            if landed is not None:
                return landed
    raise SpaceInvasionAuthError(f"Renderer timed out opening {target_action} from {parent_action}.")


def open_internal_fleet_impl(
    state: ClientSessionState,
    frames: FrameNavigator,
    planet_id: int | None = None,
    *,
    priority: str = "normal",
) -> str:
    """Open `internalFleet` directly on `planet_id` via `newPlanet=<id>` in one GET when `sid` is available."""
    pid = cap_json_int(coerce_int(planet_id, 0)) if planet_id is not None else 0
    if pid > 0:
        sid_query = frames.resolve_sid_query()
        if sid_query:
            note_requested_page("internalFleet")
            state.pace(priority=priority)
            target_url = frames.build_internal_url(f"action=internalFleet&newPlanet={pid}&{sid_query}")
            return frames.open_frame_url_with_retry(target_url, expected_action="internalFleet")
    return frames.navigate_menu("internalFleet", priority=priority)


__all__ = ["find_visible_action_link_impl", "open_internal_fleet_impl", "open_linked_page_impl"]
