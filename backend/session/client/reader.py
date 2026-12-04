"""Planets overview, menu status, and full empire snapshot reader (`StateSnapshotReader`)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import time
from typing import cast

from bs4 import BeautifulSoup
from selenium.common.exceptions import NoSuchElementException
from selenium.webdriver.common.by import By

from backend.core.hostile_fast import has_docked_hostile_escape_target
from backend.core.page_purpose import note_requested_page
from backend.core.page_timing import (
    begin_page_load,
    dom_ipc_scope,
    flush_active_page_load,
    page_nav_trigger_scope,
)
from backend.parsing._header import parse_header_unread_counts, parse_header_urplasma_balance
from backend.parsing.account_pages import parse_daily_login_bonus
from backend.parsing.advent import parse_advent_calendar
from backend.parsing.christmas_event import parse_header_gift_counters
from backend.parsing.models import FleetAlert, GameState, PlanetState, QueueJob, SpeedBonusStatus, TutorialStatus
from backend.parsing.overview import (
    build_tutorial_escape_capture,
    home_origin_coords,
    parse_home_metadata,
    parse_menu_status,
    parse_unread_banner_count,
)
from backend.parsing.speed_bonus import parse_speed_bonus
from backend.parsing.tutorial import parse_tutorial_from_home
from backend.session.auth import SpaceInvasionAuthError, detect_antibot_challenge
from backend.session.client import _reader_planets_retry as _rpr
from backend.session.client._frames_p0_fast import mark_tracked_frame
from backend.session.client._page_timing_hooks import run_timed_planets_reload
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    call_with_optional_priority,
    client_monotonic,
)
from backend.session.client._reader_enrich import enrich_economy, enrich_snapshot_panels, extract_selected_planet_id
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.client.guards import PageGuardChecker
from backend.session.limiter import is_server_rate_limit_html

__all__ = ["StateSnapshotReader", "extract_selected_planet_id"]


def _merge_header_unread(unread: dict[str, int], header_html: str) -> dict[str, int]:
    header_unread = parse_header_unread_counts(header_html)
    if header_unread:
        merged = dict(unread)
        for hkey, hval in header_unread.items():
            merged[hkey] = max(merged.get("total", 0), hval) if hkey == "total" else hval
        return merged
    banner_unread = parse_unread_banner_count(header_html)
    if banner_unread > 0:
        return {**unread, "total": max(unread.get("total", 0), banner_unread)}
    return unread


def _is_valid_observed_home_html(home_html: str, *, has_portal_redirect: bool) -> bool:
    if not home_html or has_portal_redirect:
        return False
    low = home_html.lower()
    if "bitmeup-login" in low or "sip-tab-universe" in low:
        return False
    return not is_server_rate_limit_html(home_html) and not detect_antibot_challenge(200, home_html)


class StateSnapshotReader:
    """Reads `F_planets`, `F_Navi`, and `F_Hauptframe` pages into a typed `GameState`."""

    def __init__(self, state: ClientSessionState, frames: FrameNavigator, guards: PageGuardChecker) -> None:
        self._state = state
        self._frames = frames
        self._guards = guards

    def _reload_planets_frame(self, *, frame_src: str, wrong_frame_page: bool, priority: str) -> str | None:
        return run_timed_planets_reload(
            self._state,
            switch_frame_fn=self._frames.switch_frame,
            check_guards_fn=self._guards.check_page_guards,
            check_portal_redirect_fn=self._guards.check_portal_redirect,
            frame_src=frame_src,
            wrong_frame_page=wrong_frame_page,
            priority=priority,
        )

    def _read_json_container_locked(self) -> _rpr.ContainerReadResult:
        return _rpr.read_json_container_locked(self._state)

    def _reread_planets_container(self) -> _rpr.ContainerReadResult:
        with self._state.driver_lock, dom_ipc_scope():
            mark_tracked_frame(self._state, None)
            self._frames.switch_frame("F_planets")
            return self._read_json_container_locked()

    def read_planets_overview(self, *, refresh: bool = False, priority: str = "normal") -> GameState:
        if self._state.hooks is not None:
            return cast(GameState, self._state.hooks.read_planets_overview(refresh=refresh, priority=priority))
        return self.read_planets_overview_impl(refresh=refresh, priority=priority)

    def read_planets_overview_impl(self, *, refresh: bool = False, priority: str = "normal") -> GameState:
        """Read `#json-container` from `F_planets`, optionally reloading the iframe first."""
        note_requested_page("F_planets")

        def _read_frame_once() -> tuple[str, _rpr.ContainerReadError | None, str, str, bool, bool]:
            with self._state.driver_lock, dom_ipc_scope():
                self._state.driver.switch_to.default_content()
                planets_frame = self._state.driver.find_element(By.ID, "F_planets")
                try:
                    fsrc = str(planets_frame.get_attribute("src") or "")
                except SELENIUM_NAV_ERRORS:
                    fsrc = ""
                self._state.driver.switch_to.frame(planets_frame)
                mark_tracked_frame(self._state, "F_planets")
                inner_href = str(self._state.driver.execute_script("return location.href;") or "")
                wrong = (
                    bool(fsrc)
                    and "internalplanetsoverview" not in inner_href.lower()
                    and "internalplanetsoverview" in fsrc.lower()
                )
                reload_req = bool(refresh or wrong)
                jtxt, m_exc, m_html = ("", None, "") if reload_req else self._read_json_container_locked()
                return jtxt, m_exc, m_html, fsrc, wrong, reload_req

        json_text, missing_exc, missing_html, frame_src, wrong_frame_page, need_reload = (
            self._guards.run_with_cached_shell_frame_recovery(
                "F_planets", _read_frame_once, refresh_planets_fn=self.read_planets_overview
            )
        )

        def _reload_frame() -> str | None:
            return self._reload_planets_frame(frame_src=frame_src, wrong_frame_page=wrong_frame_page, priority=priority)

        if need_reload:
            json_text, missing_exc, missing_html = _rpr.load_reloaded_planets_json(
                self._state, reload_frame_fn=_reload_frame, reread_container_fn=self._reread_planets_container
            )
            if missing_exc is not None:
                _rpr.raise_missing_planets_container(self._guards, missing_exc, missing_html)
        elif missing_exc is not None:
            json_text, need_reload = _rpr.recover_missing_planets_container(
                self._state,
                self._frames,
                self._guards,
                missing_exc=missing_exc,
                missing_html=missing_html,
                reread_container_fn=self._reread_planets_container,
                reload_frame_fn=_reload_frame,
            )
        return _rpr.parse_planets_overview_with_retry(
            self._state,
            self._frames,
            self._guards,
            json_text=json_text,
            already_reloaded=need_reload,
            reread_container_fn=self._reread_planets_container,
            reload_frame_fn=_reload_frame,
        )

    def read_menu_status(self) -> tuple[dict[str, int], int | None, int | None]:
        if self._state.hooks is not None:
            return self._state.hooks.read_menu_status()
        return self.read_menu_status_impl()

    def _note_urplasma_from_html(self, html: str, *, source: str) -> None:
        bal = parse_header_urplasma_balance(html)
        if bal is not None:
            self._state.last_observed_urplasma_balance = bal
            self._state.last_observed_urplasma_source = source

    def read_menu_status_impl(self) -> tuple[dict[str, int], int | None, int | None]:
        """Read unread message counters, server points, and rank from `F_Navi`."""
        with self._state.driver_lock, dom_ipc_scope():
            self._frames.switch_frame("F_Navi")
            html = self._state.driver.page_source or ""
        self._note_urplasma_from_html(html, source="menu")
        return parse_menu_status(html)

    def _resolve_home_html(
        self,
        main_url: str,
        raw_main_html: str,
        *,
        include_home: bool,
        priority: str,
    ) -> tuple[str, bool]:
        raw_low = raw_main_html.lower()
        has_portal_redirect = "bitmeup-login" in raw_low or "sip-tab-universe" in raw_low
        if "action=internalHome" in main_url:
            is_stale = (
                not raw_low.strip()
                or is_server_rate_limit_html(raw_main_html)
                or bool(detect_antibot_challenge(200, raw_main_html))
                or has_portal_redirect
            )
            if not is_stale:
                self._guards.check_page_guards(raw_main_html)
                return raw_main_html, has_portal_redirect
            if include_home:
                note_requested_page("internalHome")
                try:
                    return self._frames.navigate_menu("internalHome", priority=priority), has_portal_redirect
                except NoSuchElementException:
                    begin_page_load("internalHome")
                    sid_query = self._frames.resolve_sid_query()
                    nav_token = self._frames.mark_frame_navigation("F_Hauptframe")
                    with page_nav_trigger_scope("internalHome", clock_fn=client_monotonic):
                        if sid_query:
                            target_url = self._frames.build_internal_url(f"action=internalHome&{sid_query}")
                            self._state.driver.execute_script("location.href = arguments[0];", target_url)
                        else:
                            self._state.driver.execute_script("window.__siReloadPending = 1; location.reload();")
                    return (
                        self._frames.wait_frame_ready(
                            "F_Hauptframe", expected_action="internalHome", nav_token=nav_token
                        ),
                        has_portal_redirect,
                    )
            if raw_main_html.strip():
                self._guards.check_page_guards(raw_main_html)
                if has_portal_redirect:
                    raise SpaceInvasionAuthError(
                        "Browser redirected to BitMeUp portal/login while reading game snapshot."
                    )
            return "", has_portal_redirect

        if include_home:
            return self._frames.navigate_menu("internalHome", priority=priority), has_portal_redirect
        if raw_main_html.strip():
            self._guards.check_page_guards(raw_main_html)
            if has_portal_redirect:
                raise SpaceInvasionAuthError("Browser redirected to BitMeUp portal/login while reading game snapshot.")
        return "", has_portal_redirect

    def _read_main_frame_context(
        self,
        *,
        include_home: bool,
        priority: str,
    ) -> tuple[str, str, str, bool]:
        with self._state.driver_lock, dom_ipc_scope():
            self._frames.switch_frame("F_Hauptframe")
            main_url = str(self._state.driver.execute_script("return location.href;") or "")
            raw_main_html = str(self._state.driver.page_source or "")
        home_html, has_portal_redirect = self._resolve_home_html(
            main_url, raw_main_html, include_home=include_home, priority=priority
        )
        return main_url, raw_main_html, home_html, has_portal_redirect

    def _parse_home_fields(
        self,
        home_html: str,
        raw_main_html: str,
        main_url: str,
        planets: tuple[PlanetState, ...] = (),
    ) -> tuple[
        TutorialStatus | None,
        int | None,
        float | None,
        SpeedBonusStatus | None,
        bool,
        tuple[QueueJob, ...],
        tuple[FleetAlert, ...],
    ]:
        if home_html:
            home_soup = BeautifulSoup(home_html, "html.parser")
            self._state.last_header_gifts = parse_header_gift_counters(home_html, soup=home_soup)
            self._note_urplasma_from_html(home_html, source="home")
            tutorial = parse_tutorial_from_home(home_html, soup=home_soup)
            orig_c = home_origin_coords(home_html, planets)
            active_pid, speedup, newbie, queues, alerts = parse_home_metadata(
                home_html,
                origin_coords=orig_c,
                now_ts=time.time(),
                soup=home_soup,
            )
            speed_bonus = parse_speed_bonus(home_html, soup=home_soup)
            daily_info = parse_daily_login_bonus(home_html, soup=home_soup)
            self._state.last_home_daily_bonus_present = bool(daily_info.get("present", False))
            self._state.last_home_daily_bonus_info = dict(daily_info)
            self._state.last_home_advent_status = parse_advent_calendar(home_html, soup=home_soup)
            self._state.last_tutorial_escape_capture = build_tutorial_escape_capture(
                home_html, tutorial, origin_coords=orig_c, soup=home_soup
            )
            return tutorial, active_pid, speedup, speed_bonus, newbie, queues, alerts
        self._state.last_header_gifts = parse_header_gift_counters(raw_main_html)
        self._state.last_home_daily_bonus_present = None
        self._state.last_home_daily_bonus_info = None
        self._state.last_home_advent_status = None
        self._state.last_tutorial_escape_capture = None
        return None, extract_selected_planet_id(raw_main_html, main_url), None, None, False, (), ()

    def _enrich_economy_step(
        self, planets: list[PlanetState], active_pid: int | None, active_idx: int | None, priority: str
    ) -> tuple[int | None, int | None]:
        return enrich_economy(
            self._frames, planets, active_pid, active_idx, priority=priority, session_state=self._state
        )

    def read_full_snapshot(
        self,
        *,
        include_buildings: bool = True,
        include_research: bool = True,
        include_shipyard: bool = True,
        include_economy: bool = False,
        include_home: bool = True,
        return_home: bool = True,
        priority: str = "normal",
        ensure_in_game_fn: Callable[..., object] | None = None,
        research_planet_id: int | None = None,
    ) -> GameState:
        """Collect an empire snapshot across `F_planets`, `F_Navi`, and `F_Hauptframe`."""
        self._state.reset_snapshot_fetch_flags()
        if ensure_in_game_fn is not None:
            call_with_optional_priority(ensure_in_game_fn, priority=priority)
        else:
            self._guards.ensure_in_game(priority=priority, refresh_planets_fn=self.read_planets_overview)

        state = self.read_planets_overview(refresh=True, priority=priority)
        unread, account_points, account_rank = self.read_menu_status()
        main_url, raw_main_html, home_html, has_portal_redirect = self._read_main_frame_context(
            include_home=include_home, priority=priority
        )
        tutorial, active_pid, speedup, speed_bonus, newbie, queues, alerts = self._parse_home_fields(
            home_html, raw_main_html, main_url, state.planets
        )
        if has_docked_hostile_escape_target(replace(state, fleet_alerts=alerts)):
            self._state.last_snapshot_short_circuited_for_hostile = True
            include_buildings = include_economy = include_research = include_shipyard = return_home = False

        merged_queues = list(queues)
        planets = list(state.planets)
        target_pid = active_pid or (planets[0].planet_id if planets else None)
        active_idx: int | None = next(
            (i for i, p in enumerate(planets) if p.planet_id == target_pid), 0 if planets else None
        )
        b_html, active_pid, active_idx, merged_queues, tutorial, research_offers = enrich_snapshot_panels(
            self._state,
            self._frames,
            state,
            planets,
            active_pid,
            active_idx,
            main_url,
            raw_main_html,
            home_html,
            include_home=include_home,
            has_portal_redirect=has_portal_redirect,
            include_buildings=include_buildings,
            include_economy=include_economy,
            include_research=include_research,
            include_shipyard=include_shipyard,
            return_home=return_home,
            priority=priority,
            merged_queues=merged_queues,
            tutorial=tutorial,
            research_planet_id=research_planet_id,
            enrich_economy_fn=self._enrich_economy_step,
        )
        unread = _merge_header_unread(unread, b_html or home_html or raw_main_html)
        if b_html or raw_main_html:
            self._note_urplasma_from_html(b_html or raw_main_html, source="header")

        self._state.last_snapshot_observed_active_planet = active_pid is not None
        self._state.last_snapshot_observed_home = _is_valid_observed_home_html(
            home_html, has_portal_redirect=has_portal_redirect
        )
        try:
            with self._state.driver_lock, dom_ipc_scope():
                self._state.driver.switch_to.default_content()
            return replace(
                state,
                planets=tuple(planets),
                active_planet_id=(active_pid or target_pid) or state.active_planet_id,
                unread_messages=unread,
                tutorial=tutorial,
                active_queues=tuple(merged_queues),
                fleet_alerts=alerts,
                research_offers=research_offers,
                speedup_factor=speedup,
                speed_bonus=speed_bonus,
                newbie_protection=newbie,
                account_points=account_points,
                account_rank=account_rank,
            )
        finally:
            flush_active_page_load()
