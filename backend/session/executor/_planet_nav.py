"""Decomposed planet-dropdown switching and menu navigation helpers for `PlanetSelector`."""

from __future__ import annotations

import re

from selenium.common.exceptions import (
    ElementNotInteractableException,
    NoSuchElementException,
    NoSuchFrameException,
    StaleElementReferenceException,
    WebDriverException,
)

from backend.core import catalog
from backend.core.hostile_fast import is_p0_escape_fast_active
from backend.core.page_purpose import note_requested_page
from backend.core.page_timing import begin_page_load, page_nav_trigger_scope
from backend.parsing.models import GameState
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebElementLike,
    invalidate_client_shell_cache,
    supports_direct_dom_selectors,
    was_client_ensure_cached,
)
from backend.session.executor._dom import (
    click_visible_element,
    find_header_select_element,
    find_newplanet_switch_target,
    mark_frame_nav,
    resolve_chooser_target_cell,
    scan_planet_options,
    scan_planet_options_from_html,
)
from backend.session.executor._planet_overlay import (
    extract_verified_header_planet_id,
    switch_planet_with_single_retry,
    try_reuse_current_hauptframe,
)
from backend.session.executor._planet_state import (
    confirmed_planet_mismatch_id,
    extract_selected_planet_id,
    pace_client_action,
    record_observed_planet,
)
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext, SupportsDirectFleetOpen
from backend.session.executor._types import call_with_interactive_priority


def _trigger_option_switch(
    client: BrowserClientLike,
    select_el: WebElementLike,
    chosen_val: str | None,
    chosen_opt: WebElementLike | None,
) -> tuple[bool, bool]:
    """Attempt ordinary WebDriver `Select.select_by_value` or direct `<option>` click."""
    switched = False
    stale_during_switch = False
    if chosen_val is not None:
        try:
            import backend.session.executor as exec_pkg

            exec_pkg.Select(select_el).select_by_value(chosen_val)  # type: ignore[arg-type]
            switched = True
        except StaleElementReferenceException:
            stale_during_switch = True
        except SELENIUM_NAV_ERRORS:
            switched = False
    if not switched and chosen_opt is not None:
        try:
            click_visible_element(client, chosen_opt)
            switched = True
            stale_during_switch = False
        except SELENIUM_NAV_ERRORS as exc:
            stale_during_switch = isinstance(exc, StaleElementReferenceException)
    return switched, stale_during_switch


def _record_fallback_pid(ctx: ExecutorContext, dom_selected_pid: int | None, obs_html_pid: int | None) -> None:
    if (fallback_pid := dom_selected_pid if dom_selected_pid is not None else obs_html_pid) is not None:
        record_observed_planet(ctx, fallback_pid, confirmed=True)


def _current_page_or(client: BrowserClientLike, updated_html: str | None) -> str | None:
    cur_page_html = str(client.driver.page_source or "")
    return cur_page_html if cur_page_html.strip() else updated_html


def _await_confirm_switch(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    pid: int,
    nav_token: str | None,
) -> tuple[bool | None, str]:
    """Wait for `F_Hauptframe` reload and confirm `obs_after == pid`; `None` means retry needed."""
    updated_html = client._wait_frame_ready("F_Hauptframe", nav_token=nav_token) or ""
    obs_after = extract_verified_header_planet_id(updated_html)
    if obs_after is not None:
        record_observed_planet(ctx, obs_after, confirmed=True)
        return (True if obs_after == pid else None), updated_html
    record_observed_planet(ctx, None, confirmed=False)
    return None, updated_html


def _prepare_planet_switch_nav(
    ctx: ExecutorContext, client: BrowserClientLike, *, paced: bool
) -> tuple[bool, str | None]:
    if not paced:
        begin_page_load("planet_switch")
        pace_client_action(ctx, client, priority="interactive")
        paced = True
    record_observed_planet(ctx, None, confirmed=False)
    return paced, mark_frame_nav(client)


def _try_chooser_attempt(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    pid: int,
    target_re: re.Pattern[str],
    *,
    paced: bool,
) -> tuple[str, bool, str | None]:
    """Return `(status, paced, updated_html)` where status is `ok`, `retry`, `abort`, or `skip`."""
    cell, chooser_stale = resolve_chooser_target_cell(client, target_re, target_pid=pid)
    if cell is None:
        return ("retry" if chooser_stale else "skip"), paced, None
    paced, nav_token = _prepare_planet_switch_nav(ctx, client, paced=paced)
    try:
        with page_nav_trigger_scope("planet_switch", clock_fn=ctx.clock):
            click_visible_element(client, cell)
    except StaleElementReferenceException:
        return "retry", paced, None
    except SELENIUM_NAV_ERRORS:
        return "skip", paced, None
    ok, updated_html = _await_confirm_switch(ctx, client, pid, nav_token)
    return ("ok" if ok is True else "retry"), paced, updated_html


def _trigger_option_with_fallback(
    client: BrowserClientLike,
    select_el: WebElementLike,
    scan_val: str | None,
    scan_opt: WebElementLike | None,
    matched_in_html: bool,
    target_re: re.Pattern[str],
    target_value: str | None,
) -> tuple[bool, bool, bool]:
    switched, stale_during_switch = _trigger_option_switch(client, select_el, scan_val, scan_opt)
    if not switched and not stale_during_switch and scan_opt is None and matched_in_html:
        try:
            live_scan = scan_planet_options(select_el, target_re, target_value)
        except StaleElementReferenceException:
            return False, True, False
        except SELENIUM_NAV_ERRORS:
            return False, False, False
        if live_scan.already_selected:
            return False, False, True
        if (opt := live_scan.chosen_opt) is not None:
            switched, stale_during_switch = _trigger_option_switch(client, select_el, live_scan.chosen_val, opt)
    return switched, stale_during_switch, False


def select_planet_if_needed_impl(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    planet_id: int,
    *,
    html: str = "",
    require_confirm: bool = False,
    max_attempts: int = 2,
) -> tuple[bool, str | None]:
    """Switch active planet in `F_Hauptframe` via `#planet-chooser` or visible `<select name='planet'>`."""
    _ = require_confirm
    obs_html_pid = extract_selected_planet_id(html)
    if obs_html_pid is not None:
        record_observed_planet(ctx, obs_html_pid, confirmed=True)
    pid = catalog.safe_optional_int(planet_id, None)
    if pid is None or pid < 0 or pid > catalog.MAX_JSON_SAFE_INT:
        return False, None
    needs_switch, target_value = find_newplanet_switch_target(html, pid)
    if html and not needs_switch and target_value is None:
        return False, None

    client._switch_frame("F_Hauptframe")
    target_re = re.compile(rf"newplanet={pid}(?!\d)", re.IGNORECASE | re.ASCII)
    paced = False
    updated_html: str | None = None
    dom_selected_pid: int | None = None
    attempts = max(1, int(max_attempts))

    for attempt in range(attempts):
        client._switch_frame("F_Hauptframe")
        eff_html = updated_html if attempt > 0 and updated_html else html
        raw_ps = eff_html if eff_html else client.driver.page_source
        eff_html_str = raw_ps if isinstance(raw_ps, str) else ""
        if eff_html_str and attempt > 0:
            needs_now, target_value = find_newplanet_switch_target(eff_html_str, pid)
            if extract_selected_planet_id(eff_html_str) == pid and not needs_now:
                record_observed_planet(ctx, pid, confirmed=True)
                return True, _current_page_or(client, updated_html)

        if "planet-chooser" in eff_html_str.lower():
            c_status, paced, c_html = _try_chooser_attempt(ctx, client, pid, target_re, paced=paced)
            updated_html = c_html if c_html is not None else updated_html
            if c_status == "ok":
                return True, updated_html
            if c_status == "retry":
                if attempt + 1 < attempts:
                    continue
                return False, updated_html

        try:
            select_el = find_header_select_element(client, eff_html_str)
            use_html_scan = attempt == 0 and bool(eff_html_str) and supports_direct_dom_selectors(client.driver)
            html_scan = scan_planet_options_from_html(eff_html_str, target_re, target_value) if use_html_scan else None
            scan = html_scan if html_scan is not None else scan_planet_options(select_el, target_re, target_value)
            dom_selected_pid = scan.dom_selected_pid
        except NoSuchElementException:
            return False, updated_html
        except (StaleElementReferenceException, ElementNotInteractableException, WebDriverException) as exc:
            if isinstance(exc, StaleElementReferenceException) and attempt + 1 < attempts:
                continue
            _record_fallback_pid(ctx, dom_selected_pid, obs_html_pid)
            return False, updated_html

        if scan.already_selected:
            record_observed_planet(ctx, pid, confirmed=True)
            return (True, _current_page_or(client, updated_html)) if attempt > 0 else (False, None)
        if dom_selected_pid is not None:
            record_observed_planet(ctx, dom_selected_pid, confirmed=True)
        has_opt = (scan.chosen_opt is not None) or scan.matched_in_html
        if (scan.chosen_val is None and not has_opt) or (scan.dom_has_newplanet and not has_opt):
            return False, updated_html
        if not has_opt and dom_selected_pid == pid:
            return (True, _current_page_or(client, updated_html)) if attempt > 0 else (False, None)

        paced, nav_token = _prepare_planet_switch_nav(ctx, client, paced=paced)
        with page_nav_trigger_scope("planet_switch", clock_fn=ctx.clock):
            switched, stale_during_switch, already_sel = _trigger_option_with_fallback(
                client, select_el, scan.chosen_val, scan.chosen_opt, scan.matched_in_html, target_re, target_value
            )
        if already_sel:
            record_observed_planet(ctx, pid, confirmed=True)
            return True, _current_page_or(client, updated_html)
        if switched:
            ok, updated_html = _await_confirm_switch(ctx, client, pid, nav_token)
            if ok is True:
                return True, updated_html
            if attempt + 1 < attempts:
                continue
            return False, updated_html
        if not (stale_during_switch and attempt + 1 < attempts):
            break

    _record_fallback_pid(ctx, dom_selected_pid, obs_html_pid)
    return False, updated_html


def _fallback_buildings_fleet_switch(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    planet_id: int,
) -> str:
    ctx.add_fallback_notice(
        "Planet switch control unavailable on internalFleet; falling back to internalBuildings once."
    )
    b_raw = call_with_interactive_priority(client.navigate_menu, "internalBuildings")
    b_html_str = b_raw if isinstance(b_raw, str) else ""
    obs_pid = extract_selected_planet_id(b_html_str, "internalBuildings")
    if obs_pid is not None:
        record_observed_planet(ctx, obs_pid, confirmed=True)
    switched, _ = select_planet_if_needed_impl(ctx, client, planet_id, html=b_html_str, require_confirm=True)
    confirmed_target = ctx.observed_active_planet_id == planet_id and ctx.observed_active_planet_confirmed is True
    if confirmed_planet_mismatch_id(ctx, planet_id) is not None or not confirmed_target:
        return ""
    fleet_res = call_with_interactive_priority(client.navigate_menu, "internalFleet")
    return fleet_res if isinstance(fleet_res, str) else ""


def _navigate_fleet_planet(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    planet_id: int,
    *,
    active_planet_confirmed: bool,
    reuse_current: bool = True,
) -> str:
    fleet_html = try_reuse_current_hauptframe(client, "internalFleet", allow_fake_driver=True) if reuse_current else ""
    if fleet_html:
        note_requested_page("internalFleet")
    else:
        need_switch = len(state.planets) > 1 and (state.active_planet_id != planet_id or not active_planet_confirmed)
        use_direct = ctx.fleet_direct_planet_open and need_switch and supports_direct_dom_selectors(client.driver)
        if use_direct and isinstance(client, SupportsDirectFleetOpen):
            record_observed_planet(ctx, None, confirmed=False)
            fleet_res = call_with_interactive_priority(client.open_internal_fleet, planet_id)
        else:
            fleet_res = call_with_interactive_priority(client.navigate_menu, "internalFleet")
        fleet_html = fleet_res if isinstance(fleet_res, str) else ""
    if not fleet_html:
        return ""
    return switch_planet_with_single_retry(
        ctx,
        client,
        state,
        "internalFleet",
        planet_id,
        fleet_html,
        active_planet_confirmed=active_planet_confirmed,
        select_fn=select_planet_if_needed_impl,
        fallback_fleet_fn=_fallback_buildings_fleet_switch,
    )


def _navigate_non_fleet_planet(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    menu_action: str,
    planet_id: int,
    *,
    active_planet_confirmed: bool,
    reuse_current: bool,
) -> str:
    html_str = try_reuse_current_hauptframe(client, menu_action) if reuse_current else ""
    if not html_str:
        nav_res = call_with_interactive_priority(client.navigate_menu, menu_action)
        html_str = nav_res if isinstance(nav_res, str) else ""
    if not html_str:
        return ""
    return switch_planet_with_single_retry(
        ctx,
        client,
        state,
        menu_action,
        planet_id,
        html_str,
        active_planet_confirmed=active_planet_confirmed,
        select_fn=select_planet_if_needed_impl,
    )


def navigate_and_select_planet_impl(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    menu_action: str,
    planet_id: int,
    *,
    active_planet_confirmed: bool = True,
    reuse_current: bool = True,
) -> str:
    """Navigate `F_Hauptframe` to `menu_action` and switch to `planet_id` if needed."""
    if menu_action == "internalFleet" and is_p0_escape_fast_active():
        from backend.session.executor._fleet_p0_fast import is_p0_client_dom_warm, navigate_fleet_p0_warm

        if is_p0_client_dom_warm(client):
            return navigate_fleet_p0_warm(
                ctx,
                client,
                state,
                planet_id,
                active_planet_confirmed=active_planet_confirmed,
                reuse_current=reuse_current,
                navigate_fleet_fn=_navigate_fleet_planet,
            )
    call_with_interactive_priority(client.ensure_in_game)
    for attempt in range(2):
        try:
            if menu_action == "internalFleet":
                return _navigate_fleet_planet(
                    ctx,
                    client,
                    state,
                    planet_id,
                    active_planet_confirmed=active_planet_confirmed,
                    reuse_current=reuse_current,
                )
            return _navigate_non_fleet_planet(
                ctx,
                client,
                state,
                menu_action,
                planet_id,
                active_planet_confirmed=active_planet_confirmed,
                reuse_current=reuse_current,
            )
        except (NoSuchElementException, NoSuchFrameException):
            if attempt == 0 and was_client_ensure_cached(client):
                invalidate_client_shell_cache(client)
                call_with_interactive_priority(client.ensure_in_game)
                continue
            raise
    return ""
