"""Alien Wave page navigation helper (`internalAlien*`) for `GameBrowserClient`."""

from __future__ import annotations

from selenium.common.exceptions import ElementClickInterceptedException
from selenium.webdriver.common.by import By

from backend.core.page_purpose import note_requested_page
from backend.core.page_timing import begin_page_load, page_nav_trigger_scope
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebElementLike, client_monotonic
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator


def _find_link_in_frame(
    state: ClientSessionState,
    frames: FrameNavigator,
    frame_id: str,
    action: str,
) -> WebElementLike | None:
    """Return the first link in `frame_id` targeting `action=<action>`, or `None`."""
    try:
        frames.switch_frame(frame_id)
        matches = state.driver.find_elements(By.CSS_SELECTOR, f'a[href*="action={action}"]')
    except SELENIUM_NAV_ERRORS:
        return None
    for link in matches:
        href = str(link.get_attribute("href") or "")
        if f"action={action}" in href:
            return link
    return None


def open_alien_page_impl(
    state: ClientSessionState,
    frames: FrameNavigator,
    action: str = "internalAlien",
    *,
    priority: str = "interactive",
) -> str:
    """Open an `internalAlien*` page in `F_Hauptframe` using one paced view."""
    clean_action = str(action or "internalAlien").strip() or "internalAlien"
    note_requested_page(clean_action)
    begin_page_load(clean_action)
    state.pace(priority=priority)
    sid_query = frames.resolve_sid_query()
    if sid_query:
        target_url = frames.build_internal_url(f"action={clean_action}&{sid_query}")
        return frames.open_frame_url_with_retry(target_url, expected_action=clean_action)

    for frame_id in ("F_Navi", "F_Hauptframe"):
        link = _find_link_in_frame(state, frames, frame_id, clean_action)
        if link is None:
            continue
        nav_token = frames.mark_frame_navigation("F_Hauptframe")
        frames.switch_frame(frame_id)
        state.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", link)
        with page_nav_trigger_scope(clean_action, clock_fn=client_monotonic):
            try:
                link.click()
            except ElementClickInterceptedException:
                state.driver.execute_script("arguments[0].click();", link)
        return frames.wait_frame_ready("F_Hauptframe", expected_action=clean_action, nav_token=nav_token)

    fallback_url = frames.build_internal_url(f"action={clean_action}")
    return frames.open_frame_url_with_retry(fallback_url, expected_action=clean_action)


__all__ = ["open_alien_page_impl"]
