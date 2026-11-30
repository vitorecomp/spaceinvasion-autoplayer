"""Decomposed planet-dropdown switching and menu navigation helpers for `PlanetSelector`."""

from __future__ import annotations

import re

from selenium.common.exceptions import (
    ElementNotInteractableException,
    NoSuchElementException,
    StaleElementReferenceException,
    WebDriverException,
)

from backend.core import catalog
from backend.core.hostile_fast import is_p0_escape_fast_active
from backend.parsing.fleet_page import extract_internal_fleet_planet_coords
from backend.parsing.models import GameState
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebElementLike,
    is_real_selenium_driver,
)
from backend.session.executor._dom import (
    click_visible_element,
    find_header_select_element,
    find_newplanet_switch_target,
    mark_frame_nav,
    resolve_chooser_target_cell,
    scan_planet_options,
)
from backend.session.executor._planet_state import (
    confirmed_planet_mismatch_id,
    extract_selected_planet_id,
    pace_client_action,
    record_observed_planet,
)
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import call_with_interactive_priority
from backend.session.limiter import is_server_rate_limit_html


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
        except (
            StaleElementReferenceException,
            NoSuchElementException,
            ElementNotInteractableException,
            WebDriverException,
        ) as exc:
            stale_during_switch = isinstance(exc, StaleElementReferenceException)
    return switched, stale_during_switch


def _record_fallback_pid(ctx: ExecutorContext, dom_selected_pid: int | None, obs_html_pid: int | None) -> None:
    fallback_pid = dom_selected_pid if dom_selected_pid is not None else obs_html_pid
    if fallback_pid is not None:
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
    """Wait for `F_Hauptframe` reload and check confirmed active planet; `None` means retry needed."""
    updated_html = client._wait_frame_ready("F_Hauptframe", nav_token=nav_token) or ""
    obs_after = extract_selected_planet_id(updated_html)
    if obs_after is not None:
        record_observed_planet(ctx, obs_after, confirmed=True)
        if obs_after == pid:
            return True, updated_html
        return None, updated_html
    record_observed_planet(ctx, pid, confirmed=True)
    return True, updated_html


def _try_chooser_attempt(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    pid: int,
    target_re: re.Pattern[str],
    *,
    paced: bool,
) -> tuple[str, bool, str | None]:
    """Return `(status, paced, updated_html)` where status is `ok`, `retry`, `abort`, or `skip`."""
    cell, chooser_stale = resolve_chooser_target_cell(client, target_re)
    if cell is None:
        return ("retry" if chooser_stale else "skip"), paced, None
    if not paced:
        pace_client_action(ctx, client, priority="interactive")
        paced = True
    record_observed_planet(ctx, None, confirmed=False)
    nav_token = mark_frame_nav(client)
    try:
        click_visible_element(client, cell)
    except StaleElementReferenceException:
        return "retry", paced, None
    except SELENIUM_NAV_ERRORS:
        return "skip", paced, None
    ok, updated_html = _await_confirm_switch(ctx, client, pid, nav_token)
    return ("ok" if ok is True else "retry"), paced, updated_html


def select_planet_if_needed_impl(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    planet_id: int,
    *,
    html: str = "",
    require_confirm: bool = False,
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

    for attempt in range(2):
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
            if c_html is not None:
                updated_html = c_html
            if c_status == "ok":
                return True, updated_html
            if c_status == "retry":
                if attempt == 0:
                    continue
                return False, updated_html

        try:
            select_el = find_header_select_element(client, eff_html_str)
            scan = scan_planet_options(select_el, target_re, target_value)
            dom_selected_pid = scan.dom_selected_pid
        except NoSuchElementException:
            return False, updated_html
        except (StaleElementReferenceException, ElementNotInteractableException, WebDriverException) as exc:
            if isinstance(exc, StaleElementReferenceException) and attempt == 0:
                continue
            _record_fallback_pid(ctx, dom_selected_pid, obs_html_pid)
            return False, updated_html

        if scan.already_selected:
            record_observed_planet(ctx, pid, confirmed=True)
            return (True, _current_page_or(client, updated_html)) if attempt > 0 else (False, None)
        if dom_selected_pid is not None:
            record_observed_planet(ctx, dom_selected_pid, confirmed=True)
        if (scan.chosen_val is None and scan.chosen_opt is None) or (
            scan.dom_has_newplanet and scan.chosen_opt is None
        ):
            return False, updated_html
        if scan.chosen_opt is None and dom_selected_pid == pid:
            return (True, _current_page_or(client, updated_html)) if attempt > 0 else (False, None)

        if not paced:
            pace_client_action(ctx, client, priority="interactive")
            paced = True
        record_observed_planet(ctx, None, confirmed=False)
        nav_token = mark_frame_nav(client)
        switched, stale_during_switch = _trigger_option_switch(client, select_el, scan.chosen_val, scan.chosen_opt)
        if switched:
            ok, updated_html = _await_confirm_switch(ctx, client, pid, nav_token)
            if ok is True:
                return True, updated_html
            if attempt == 0:
                continue
            return False, updated_html
        if not (stale_during_switch and attempt == 0):
            break

    _record_fallback_pid(ctx, dom_selected_pid, obs_html_pid)
    return False, updated_html


def _try_reuse_current_hauptframe(
    client: BrowserClientLike,
    menu_action: str,
    *,
    allow_fake_driver: bool = False,
) -> str:
    if not allow_fake_driver and not is_real_selenium_driver(client.driver):
        return ""
    try:
        client._switch_frame("F_Hauptframe")
        raw_url = client.driver.execute_script("return location.href;")
        raw_html = client.driver.page_source
        if not isinstance(raw_url, str) or not isinstance(raw_html, str):
            return ""
        cur_url_l = raw_url.lower()
        cur_html_l = raw_html.lower()
        if (
            f"action={menu_action}".lower() in cur_url_l
            and "internalbuilditem" not in cur_url_l
            and "internalsendfleetfinish" not in cur_html_l
            and raw_html.strip()
            and not is_server_rate_limit_html(raw_html)
            and "bitmeup-login" not in cur_html_l
        ):
            if menu_action.lower() == "internalfleet" and (
                'name="fleet"' not in cur_html_l and "internalsendfleet" not in cur_html_l
            ):
                return ""
            return raw_html
    except SELENIUM_NAV_ERRORS:
        return ""
    return ""


def _resolve_fleet_observed_pid(state: GameState, fleet_html: str) -> int | None:
    obs_pid = extract_selected_planet_id(fleet_html, "internalFleet")
    if obs_pid is not None:
        return obs_pid
    obs_coords = extract_internal_fleet_planet_coords(fleet_html)
    if obs_coords:
        for planet in state.planets:
            if planet.coords == obs_coords:
                return planet.planet_id
    return None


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
    b_needs_switch, _ = find_newplanet_switch_target(b_html_str, planet_id)
    switched, _ = select_planet_if_needed_impl(ctx, client, planet_id, html=b_html_str, require_confirm=True)
    confirmed_target = ctx.observed_active_planet_id == planet_id and ctx.observed_active_planet_confirmed is True
    if confirmed_planet_mismatch_id(ctx, planet_id) is not None or (
        b_needs_switch and not switched and not confirmed_target
    ):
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
    fleet_html = _try_reuse_current_hauptframe(client, "internalFleet", allow_fake_driver=True) if reuse_current else ""
    if not fleet_html:
        fleet_res = call_with_interactive_priority(client.navigate_menu, "internalFleet")
        fleet_html = fleet_res if isinstance(fleet_res, str) else ""
    if not fleet_html:
        return ""

    obs_pid = _resolve_fleet_observed_pid(state, fleet_html)
    if obs_pid is not None:
        record_observed_planet(ctx, obs_pid, confirmed=True)

    needs_confirm = (not active_planet_confirmed) and len(state.planets) > 1
    needs_by_state = state.active_planet_id != planet_id or needs_confirm
    header_needs_switch, header_target_val = find_newplanet_switch_target(fleet_html, planet_id)
    if not needs_by_state and not header_needs_switch:
        return fleet_html
    if obs_pid == planet_id and not header_needs_switch:
        return fleet_html

    if header_needs_switch or header_target_val is not None:
        switched, updated_fleet = select_planet_if_needed_impl(
            ctx, client, planet_id, html=fleet_html, require_confirm=True
        )
        if confirmed_planet_mismatch_id(ctx, planet_id) is not None:
            return ""
        confirmed_target = ctx.observed_active_planet_id == planet_id and ctx.observed_active_planet_confirmed is True
        if switched or confirmed_target:
            return updated_fleet if updated_fleet else fleet_html

    return _fallback_buildings_fleet_switch(ctx, client, planet_id)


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
    if menu_action == "internalFleet":
        return _navigate_fleet_planet(
            ctx,
            client,
            state,
            planet_id,
            active_planet_confirmed=active_planet_confirmed,
            reuse_current=reuse_current,
        )

    html_str = _try_reuse_current_hauptframe(client, menu_action) if reuse_current else ""
    if not html_str:
        nav_res = call_with_interactive_priority(client.navigate_menu, menu_action)
        html_str = nav_res if isinstance(nav_res, str) else ""
    html = html_str

    obs_pid = extract_selected_planet_id(html_str, menu_action)
    if obs_pid is not None:
        record_observed_planet(ctx, obs_pid, confirmed=True)
    needs_switch, _ = find_newplanet_switch_target(html_str, planet_id)
    switched = False
    if needs_switch or (state.active_planet_id != planet_id and "newplanet=" in html_str.lower()):
        switched, updated_html = select_planet_if_needed_impl(ctx, client, planet_id, html=html_str)
        if switched and updated_html:
            html = updated_html

    confirmed_target = ctx.observed_active_planet_id == planet_id and ctx.observed_active_planet_confirmed is True
    if confirmed_planet_mismatch_id(ctx, planet_id) is not None or (
        needs_switch and not switched and not confirmed_target
    ):
        return ""
    return html
