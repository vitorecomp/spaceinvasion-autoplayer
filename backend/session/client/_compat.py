"""Backwards-compatible private method delegates for `GameBrowserClient`."""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
import threading
from typing import TYPE_CHECKING

from backend.core.page_purpose import RANK_PAGE_KIND, page_purpose
from backend.core.page_timing import flush_active_page_load
from backend.session._browser_driver import is_fatal_driver_error
from backend.session.client._frames_focus import mark_tracked_frame
from backend.session.client._frames_linked import open_linked_page_impl
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, client_monotonic
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.client.galaxy import GalaxyNavigator
from backend.session.client.guards import PageGuardChecker
from backend.session.client.reader import extract_selected_planet_id

if TYPE_CHECKING:
    from backend.session.client.messages import MessageInboxOps


class ClientCompatMixin:
    """Exposes legacy private helper methods on `GameBrowserClient` for runtime and test parity."""

    _state: ClientSessionState
    _guards: PageGuardChecker
    _frames: FrameNavigator
    _galaxy: GalaxyNavigator
    _messages: MessageInboxOps

    @property
    def last_message_ui_warnings(self) -> tuple[str, ...]:
        return self._state.last_message_ui_warnings

    @property
    def last_galaxy_coords(self) -> tuple[int, int] | None:
        return self._state.last_galaxy_coords

    @last_galaxy_coords.setter
    def last_galaxy_coords(self, value: tuple[int, int] | None) -> None:
        self._state.last_galaxy_coords = value

    @property
    def last_galaxy_max_galaxies(self) -> int | None:
        return self._state.last_galaxy_max_galaxies

    @last_galaxy_max_galaxies.setter
    def last_galaxy_max_galaxies(self, value: int | None) -> None:
        self._state.last_galaxy_max_galaxies = value

    @property
    def last_galaxy_max_system(self) -> int | None:
        return self._state.last_galaxy_max_system

    @last_galaxy_max_system.setter
    def last_galaxy_max_system(self, value: int | None) -> None:
        self._state.last_galaxy_max_system = value

    @property
    def last_expand_fetch_count(self) -> int:
        return self._state.last_expand_fetch_count

    @property
    def last_expand_attempted_server_msg_ids(self) -> tuple[str, ...]:
        return self._state.last_expand_attempted_server_msg_ids

    @property
    def last_expand_failed_server_msg_ids(self) -> tuple[str, ...]:
        return self._state.last_expand_failed_server_msg_ids

    @property
    def last_delete_single_clicks(self) -> int:
        return self._state.last_delete_single_clicks

    @property
    def last_deleted_server_msg_ids(self) -> tuple[str, ...]:
        return self._state.last_deleted_server_msg_ids

    @property
    def last_tutorial_escape_capture(self) -> dict[str, object] | None:
        return self._state.last_tutorial_escape_capture

    @last_tutorial_escape_capture.setter
    def last_tutorial_escape_capture(self, value: dict[str, object] | None) -> None:
        self._state.last_tutorial_escape_capture = value

    @property
    def last_snapshot_observed_home(self) -> bool:
        return self._state.last_snapshot_observed_home

    @last_snapshot_observed_home.setter
    def last_snapshot_observed_home(self, value: bool) -> None:
        self._state.last_snapshot_observed_home = value

    @property
    def last_galaxy_nav_method(self) -> str:
        return self._state.last_galaxy_nav_method

    @last_galaxy_nav_method.setter
    def last_galaxy_nav_method(self, value: str) -> None:
        self._state.last_galaxy_nav_method = value

    @property
    def last_galaxy_step_clicks(self) -> int:
        return self._state.last_galaxy_step_clicks

    @last_galaxy_step_clicks.setter
    def last_galaxy_step_clicks(self, value: int) -> None:
        self._state.last_galaxy_step_clicks = value

    @property
    def last_snapshot_short_circuited_for_hostile(self) -> bool:
        return self._state.last_snapshot_short_circuited_for_hostile

    @property
    def last_snapshot_observed_active_planet(self) -> bool:
        return self._state.last_snapshot_observed_active_planet

    @last_snapshot_observed_active_planet.setter
    def last_snapshot_observed_active_planet(self, value: bool) -> None:
        self._state.last_snapshot_observed_active_planet = value

    @property
    def last_home_daily_bonus_present(self) -> bool | None:
        return self._state.last_home_daily_bonus_present

    @last_home_daily_bonus_present.setter
    def last_home_daily_bonus_present(self, value: bool | None) -> None:
        self._state.last_home_daily_bonus_present = value

    @property
    def last_home_daily_bonus_info(self) -> dict[str, object] | None:
        return self._state.last_home_daily_bonus_info

    @last_home_daily_bonus_info.setter
    def last_home_daily_bonus_info(self, value: dict[str, object] | None) -> None:
        self._state.last_home_daily_bonus_info = value

    @property
    def last_home_advent_status(self) -> object | None:
        return self._state.last_home_advent_status

    @last_home_advent_status.setter
    def last_home_advent_status(self, value: object | None) -> None:
        self._state.last_home_advent_status = value

    @property
    def last_header_gifts(self) -> dict[str, int] | None:
        return self._state.last_header_gifts

    @last_header_gifts.setter
    def last_header_gifts(self, value: dict[str, int] | None) -> None:
        self._state.last_header_gifts = value

    @property
    def last_observed_urplasma_balance(self) -> int | None:
        return self._state.last_observed_urplasma_balance

    @property
    def last_observed_urplasma_source(self) -> str | None:
        return self._state.last_observed_urplasma_source

    @property
    def last_building_upgrades(self) -> dict[int, dict[str, object]] | None:
        return self._state.last_building_upgrades

    @last_building_upgrades.setter
    def last_building_upgrades(self, value: dict[int, dict[str, object]] | None) -> None:
        self._state.last_building_upgrades = value

    @property
    def _dom_healthy_epoch(self) -> int:
        return self._state.dom_healthy_epoch

    @_dom_healthy_epoch.setter
    def _dom_healthy_epoch(self, value: int) -> None:
        self._state.dom_healthy_epoch = value

    @property
    def main_window_handle(self) -> str:
        return self._state.main_window_handle

    @main_window_handle.setter
    def main_window_handle(self, value: str) -> None:
        self._state.main_window_handle = str(value or "")

    @property
    def _driver_lock(self) -> threading.RLock:
        return self._state.driver_lock

    @_driver_lock.setter
    def _driver_lock(self, value: threading.RLock) -> None:
        self._state.driver_lock = value

    def _pace(self, *, priority: str = "normal", cost: int = 1) -> float:
        return self._state.pace(priority=priority, cost=cost)

    def _check_page_guards(self, html: str) -> None:
        self._guards.check_page_guards_impl(html)

    def _is_antibot_visible_in_live_dom(self) -> bool | None:
        return self._guards.is_antibot_visible_in_live_dom_impl()

    def _capture_dom_diag(self, html: str = "") -> dict[str, object]:
        return self._guards.capture_dom_diag(html)

    def _switch_frame(self, frame_id: str) -> None:
        self._frames.switch_frame_impl(frame_id)

    def _mark_frame_navigation(self, frame_id: str = "F_Hauptframe") -> str:
        return self._frames.mark_frame_navigation(frame_id)

    def _resolve_sid_query(self) -> str:
        return self._frames.resolve_sid_query_impl()

    def _build_internal_url(self, query: str) -> str:
        return self._frames.build_internal_url_impl(query)

    def _wait_frame_ready(
        self,
        frame_id: str,
        expected_action: str | None = None,
        *,
        nav_token: str | None = None,
    ) -> str:
        return self._frames.wait_frame_ready(frame_id, expected_action=expected_action, nav_token=nav_token)

    def _try_read_landed_frame(
        self,
        frame_id: str,
        expected_action: str | None = None,
        *,
        nav_token: str | None = None,
    ) -> str | None:
        return self._frames.try_read_landed_frame(frame_id, expected_action, nav_token=nav_token)

    def _open_frame_url_with_retry(
        self,
        target_url: str,
        *,
        expected_action: str,
        frame_id: str = "F_Hauptframe",
    ) -> str:
        return self._frames.open_frame_url_with_retry_impl(
            target_url,
            expected_action=expected_action,
            frame_id=frame_id,
        )

    def _recover_renderer_timeout(self) -> None:
        self._frames.recover_renderer_timeout_impl()

    def _wait_galaxy_ajax_ready(self, html: str) -> str:
        return self._galaxy._dom.wait_galaxy_ajax_ready_impl(html)

    def _record_galaxy_universe_bounds(
        self,
        *,
        max_galaxies: object = None,
        max_system: object = None,
        html: str = "",
    ) -> tuple[int | None, int | None]:
        return self._galaxy._dom.record_universe_bounds_impl(
            max_galaxies=max_galaxies,
            max_system=max_system,
            html=html,
        )

    def _submit_galaxy_coords_form(
        self,
        *,
        galaxy: int | None = None,
        system: int | None = None,
        priority: str = "interactive",
    ) -> str | None:
        return self._galaxy._dom.submit_galaxy_coords_form_impl(
            galaxy=galaxy,
            system=system,
            priority=priority,
        )

    def _sync_galaxy_json_textarea(self) -> None:
        self._galaxy._dom.sync_galaxy_json_textarea()

    def _finalize_galaxy_arrow_click(self, res: object, *, fallback_js: str, step_dir: int) -> str:
        return self._galaxy._dom._finalize_arrow_click(res, fallback_js=fallback_js, step_dir=step_dir)

    def open_linked_page(
        self,
        parent_action: str,
        action: str,
        *,
        priority: str = "interactive",
        link_validator: Callable[[str], None] | None = None,
    ) -> str:
        """Open `action` by clicking its visible link on `parent_action` via ordinary WebDriver click."""
        return open_linked_page_impl(
            self._state,
            self._frames,
            parent_action=parent_action,
            target_action=action,
            priority=priority,
            link_validator=link_validator,
        )

    def expand_collapsed_messages_on_page(
        self,
        *,
        max_fetches: int = 4,
        folder_type: str = "",
        known_server_msg_ids: Collection[str] = (),
        priority: str = "normal",
        deadline_mono: float | None = None,
        clock_fn: Callable[[], float] | None = None,
    ) -> str | None:
        with page_purpose("messages", rank=RANK_PAGE_KIND):
            return self._messages.expand_collapsed_messages_on_page(
                max_fetches=max_fetches,
                folder_type=folder_type,
                known_server_msg_ids=known_server_msg_ids,
                priority=priority,
                deadline_mono=deadline_mono,
                clock_fn=clock_fn,
            )

    def delete_messages_on_current_page(
        self,
        server_msg_ids: Sequence[str] = (),
        *,
        all_on_page_persisted: bool = False,
        max_checkbox_clicks: int = 20,
        deadline_mono: float | None = None,
        clock_fn: Callable[[], float] | None = None,
        priority: str = "normal",
    ) -> tuple[bool, str]:
        with page_purpose("messages", rank=RANK_PAGE_KIND):
            return self._messages.delete_messages_on_current_page(
                server_msg_ids,
                all_on_page_persisted=all_on_page_persisted,
                max_checkbox_clicks=max_checkbox_clicks,
                deadline_mono=deadline_mono,
                clock_fn=clock_fn,
                priority=priority,
            )

    @staticmethod
    def extract_selected_planet_id(html: str, url: str = "") -> int | None:
        return extract_selected_planet_id(html, url)

    @property
    def last_economy_stacking_reading(self) -> dict[str, object] | None:
        return self._state.last_economy_stacking_reading

    @staticmethod
    def _extract_selected_planet_id(html: str, url: str = "") -> int | None:
        return extract_selected_planet_id(html, url)

    def set_shell_verify_ttl(self, ttl_s: float) -> None:
        """Enable/configure recent game-shell skip TTL for persistent pooled drivers."""
        self._state.shell_verify_ttl_s = max(0.0, float(ttl_s))

    def invalidate_shell_cache(self) -> None:
        """Clear shell verification and frame-action caches before forced health/login probes."""
        self._state.invalidate_shell_health()

    def mark_hauptframe_action(self, action: str) -> None:
        """Record the last known `F_Hauptframe` action to skip redundant page checks."""
        self._state.mark_hauptframe_action(action, client_monotonic())

    def clear_hauptframe_cache(self) -> None:
        """Forget the cached `F_Hauptframe` action marker."""
        self._state.clear_hauptframe_action()

    def should_skip_hauptframe_reuse(self, menu_action: str) -> bool:
        """Return True when `F_Hauptframe` was recently seen on a different known action."""
        return self._state.is_recent_other_hauptframe_action(menu_action, client_monotonic())

    def was_last_ensure_cached(self) -> bool:
        """Return True if the last `ensure_in_game()` call short-circuited via fresh cache."""
        return bool(self._state.last_ensure_in_game_cached)

    def release_pooled_checkout(self) -> bool:
        """Restore `default_content()` frame focus after a pooled checkout; return False if driver died."""
        flush_active_page_load()
        mark_tracked_frame(self._state, None)
        reset_needed = bool(self._state.reset_frame_on_close)
        self._state.reset_frame_on_close = True
        if reset_needed:
            try:
                self._state.driver.switch_to.default_content()
            except SELENIUM_NAV_ERRORS as exc:
                self._state.invalidate_shell_health()
                return not is_fatal_driver_error(exc, self._state.driver)
        mark_tracked_frame(self._state, None)
        return True
