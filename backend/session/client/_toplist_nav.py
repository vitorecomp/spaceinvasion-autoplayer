"""Ordinary navigation helper for ``action=internalToplist`` pagination (`place` offset)."""

from __future__ import annotations

from selenium.webdriver.common.by import By

from backend.core.page_purpose import note_requested_page
from backend.parsing.toplist import build_toplist_page_query
from backend.session.client._protocols import SELENIUM_NAV_ERRORS
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator


def _open_via_select_fallback(
    state: ClientSessionState,
    frames: FrameNavigator,
    *,
    boot_html: str,
    place: int,
    point_type: str,
    priority: str,
) -> str:
    html = boot_html
    if point_type != "1":
        state.pace(priority=priority)
        nav_token = frames.mark_frame_navigation("F_Hauptframe")
        frames.switch_frame("F_Hauptframe")
        sel_pt = state.driver.find_element(By.CSS_SELECTOR, 'select[name="pointType"]')
        try:
            sel_pt.find_element(By.CSS_SELECTOR, f'option[value="{point_type}"]').click()
        except SELENIUM_NAV_ERRORS:
            state.driver.execute_script(
                "arguments[0].value = arguments[1]; "
                "if (typeof change === 'function') { change(arguments[1], 'pointType'); }",
                sel_pt,
                point_type,
            )
        html = frames.wait_frame_ready("F_Hauptframe", expected_action="internalToplist", nav_token=nav_token)
    if place > 0:
        state.pace(priority=priority)
        nav_token = frames.mark_frame_navigation("F_Hauptframe")
        frames.switch_frame("F_Hauptframe")
        sel = state.driver.find_element(By.CSS_SELECTOR, 'select[name="place"]')
        try:
            sel.find_element(By.CSS_SELECTOR, f'option[value="{place}"]').click()
        except SELENIUM_NAV_ERRORS:
            state.driver.execute_script(
                "arguments[0].value = arguments[1]; if (typeof change === 'function') { change(arguments[1], 'place'); }",
                sel,
                str(place),
            )
        html = frames.wait_frame_ready("F_Hauptframe", expected_action="internalToplist", nav_token=nav_token)
    return html


def open_toplist_page_impl(
    state: ClientSessionState,
    frames: FrameNavigator,
    *,
    place: int = 0,
    point_type: str = "1",
    player_type: str = "1",
    priority: str = "normal",
    force_get: bool = False,
) -> str:
    """Open `internalToplist` via menu click (`place=0, pointType=1`) or ordinary GET URL navigation."""
    eff_place = max(0, int(place))
    eff_pt = str(point_type or "1").strip() or "1"
    eff_pl = str(player_type or "1").strip() or "1"
    if not force_get and eff_place <= 0 and eff_pt == "1" and eff_pl == "1":
        return frames.navigate_menu("internalToplist", priority=priority)

    note_requested_page(f"internalToplist:pointType={eff_pt}:place={eff_place}")
    sid_query = frames.resolve_sid_query()
    if sid_query:
        state.pace(priority=priority)
        q_str = f"{build_toplist_page_query(eff_place, point_type=eff_pt, player_type=eff_pl)}&{sid_query}"
        return frames.open_frame_url_with_retry(
            frames.build_internal_url(q_str),
            expected_action="internalToplist",
        )

    boot_html = frames.navigate_menu("internalToplist", priority=priority)
    if eff_place <= 0 and eff_pt == "1" and eff_pl == "1":
        return boot_html
    sid_query = frames.resolve_sid_query()
    if sid_query:
        state.pace(priority=priority)
        q_str = f"{build_toplist_page_query(eff_place, point_type=eff_pt, player_type=eff_pl)}&{sid_query}"
        return frames.open_frame_url_with_retry(
            frames.build_internal_url(q_str),
            expected_action="internalToplist",
        )
    return _open_via_select_fallback(
        state,
        frames,
        boot_html=boot_html,
        place=eff_place,
        point_type=eff_pt,
        priority=priority,
    )


__all__ = ["open_toplist_page_impl"]
