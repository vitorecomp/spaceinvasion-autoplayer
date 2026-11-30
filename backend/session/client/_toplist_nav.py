"""Ordinary navigation helper for ``action=internalToplist`` pagination (`place` offset)."""

from __future__ import annotations

from selenium.webdriver.common.by import By

from backend.core.page_purpose import note_requested_page
from backend.parsing.toplist import build_toplist_page_query
from backend.session.client._protocols import SELENIUM_NAV_ERRORS
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator


def open_toplist_page_impl(
    state: ClientSessionState,
    frames: FrameNavigator,
    *,
    place: int = 0,
    point_type: str = "1",
    player_type: str = "1",
    priority: str = "normal",
) -> str:
    """Open `internalToplist` page 1 via menu click, or `place > 0` via ordinary GET URL navigation."""
    eff_place = max(0, int(place))
    if eff_place <= 0:
        return frames.navigate_menu("internalToplist", priority=priority)

    note_requested_page(f"internalToplist:place={eff_place}")
    state.pace(priority=priority)
    sid_query = frames.resolve_sid_query()
    if sid_query:
        q_str = f"{build_toplist_page_query(eff_place, point_type=point_type, player_type=player_type)}&{sid_query}"
        return frames.open_frame_url_with_retry(
            frames.build_internal_url(q_str),
            expected_action="internalToplist",
        )

    nav_token = frames.mark_frame_navigation("F_Hauptframe")
    frames.switch_frame("F_Hauptframe")
    sel = state.driver.find_element(By.CSS_SELECTOR, 'select[name="place"]')
    try:
        sel.find_element(By.CSS_SELECTOR, f'option[value="{eff_place}"]').click()
    except SELENIUM_NAV_ERRORS:
        state.driver.execute_script(
            "arguments[0].value = arguments[1]; if (typeof change === 'function') { change(arguments[1], 'place'); }",
            sel,
            str(eff_place),
        )
    return frames.wait_frame_ready("F_Hauptframe", expected_action="internalToplist", nav_token=nav_token)


__all__ = ["open_toplist_page_impl"]
