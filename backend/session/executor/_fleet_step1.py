"""Step 1 (`internalFleet`) origin verification, form scoping, ship filling, and submit helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import contextlib
from dataclasses import replace

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By

from backend.core import catalog
from backend.core.coords import normalize_coords
from backend.core.hostile_fast import is_p0_escape_fast_active, p0_escape_fast_scope
from backend.core.model import PlannedAction
from backend.core.page_purpose import note_requested_page
from backend.core.page_timing import begin_page_load, timed_deliberate_sleep
from backend.parsing.fleet_page import extract_internal_fleet_planet_coords, parse_internal_fleet_slot_status
from backend.parsing.models import GameState
from backend.session.client._protocols import WebElementLike, supports_direct_dom_selectors
from backend.session.executor._dom import mark_frame_nav, safe_click, set_text_input_value, timed_nav_safe_click
from backend.session.executor._escape_fuel_ops import (
    refresh_step1_live_ships,
    resolve_live_escape_ships,
    sync_eff_ships_out,
)
from backend.session.executor._fleet_p0_fast import run_step1_fast_phase
from backend.session.executor._fleet_step1_dom import (
    Step1Dom,
    field_needs_scoping,
    map_step1_submit_exception,
    parse_step1_dom,
    scoped_field_css,
)
from backend.session.executor._planet_overlay import build_mismatch_abort_result, build_missing_ships_abort
from backend.session.executor._planet_state import confirmed_planet_mismatch_id, record_observed_planet
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import ExecutionResult

type NavigateAndSelectFn = Callable[..., str | tuple[str, bool, str]]
type SelectPlanetFn = Callable[..., tuple[bool, str | None]]
type BuildUpdatedStateFn = Callable[..., GameState | None]
_field_needs_scoping = field_needs_scoping
_scoped_field_css = scoped_field_css


def normalize_nav_html(nav_result: str | tuple[str, bool, str] | None) -> str:
    """Extract the HTML payload from either legacy `str` or `(html, ok, msg)` navigation callbacks."""
    if isinstance(nav_result, tuple):
        return str(nav_result[0] or "") if nav_result else ""
    return str(nav_result or "")


def confirmed_mismatch_pid(ctx: ExecutorContext, target_planet_id: int) -> int | None:
    """Return the confirmed active planet ID when it differs from `target_planet_id` or foreign-hand detected."""
    return confirmed_planet_mismatch_id(ctx, target_planet_id)


def mismatch_abort_result(
    action: PlannedAction,
    mismatch_pid: int,
    *,
    ctx: ExecutorContext | None = None,
) -> ExecutionResult:
    """Build the canonical abort result when active origin planet differs from `action.planet_id`."""
    if ctx is not None:
        return build_mismatch_abort_result(ctx, action, mismatch_pid, fleet_origin=True)
    msg = f"Aborted: active planet is {mismatch_pid}, not requested origin {catalog.fmt_compact_int(action.planet_id)}."
    return ExecutionResult(
        False, False, action, msg, observed_active_planet_id=mismatch_pid, observed_active_planet_confirmed=True
    )


def pace_and_mark_nav(ctx: ExecutorContext, client: BrowserClientLike, *, page_kind: str = "") -> str | None:
    """Acquire interactive limiter pacing, stamp pre-nav token, and apply non-P0 jitter."""
    if page_kind:
        begin_page_load(page_kind)
    ctx.pace_action(client)
    nav_token = mark_frame_nav(client)
    if not is_p0_escape_fast_active():
        low, high = ctx.action_delay_range
        if high > 0:
            timed_deliberate_sleep(ctx.sleeper, ctx.rng(low, high), clock_fn=ctx.clock)
    return nav_token


def _find_step1_field(client: BrowserClientLike, dom: Step1Dom, fname: str) -> WebElementLike:
    if _field_needs_scoping(dom, fname):
        return client.driver.find_element(By.CSS_SELECTOR, _scoped_field_css(dom, fname))
    return client.driver.find_element(By.NAME, fname)


def _fill_step1_ships(client: BrowserClientLike, dom: Step1Dom, ships_to_send: Mapping[str, int]) -> bool:
    filled_any = False
    for skey, qty in ships_to_send.items():
        num = skey[1:]
        candidates = (f"ship_{num}", f"ship[{num}]", f"s{num}", f"ship{num}")
        matched_in_html = next((c for c in candidates if c in dom.soup_input_names), None)
        if matched_in_html is not None:
            els = (
                client.driver.find_elements(By.CSS_SELECTOR, _scoped_field_css(dom, matched_in_html))
                if _field_needs_scoping(dom, matched_in_html)
                else client.driver.find_elements(By.NAME, matched_in_html)
            )
        else:
            els = []
            for cname in candidates:
                els = client.driver.find_elements(By.NAME, cname)
                if els:
                    break
        if els:
            qty_safe = max(1, catalog.cap_json_int(catalog.safe_int(qty, 1)))
            set_text_input_value(client, els[0], str(qty_safe))
            filled_any = True
    return filled_any


def _fill_step1_target_controls(
    client: BrowserClientLike,
    dom: Step1Dom,
    *,
    t_gal: int,
    t_sys: int,
    t_pos: int,
    is_asteroid: bool,
    mission_kind: str,
) -> None:
    for fname, fval in (("gal", str(t_gal)), ("sun", str(t_sys)), ("pla", str(t_pos))):
        set_text_input_value(client, _find_step1_field(client, dom, fname), fval)
    if is_asteroid and "astro" in dom.soup_input_names:
        astro_cb = _find_step1_field(client, dom, "astro")
        if not astro_cb.is_selected():
            safe_click(client, astro_cb)
    if mission_kind == "RECYCLE":
        for rb_name in ("rubblefield", "rubble", "debris", "tf"):
            if rb_name in dom.soup_input_names:
                rb_cb = _find_step1_field(client, dom, rb_name)
                if str(rb_cb.get_attribute("type") or "").strip().lower() == "checkbox" and not rb_cb.is_selected():
                    safe_click(client, rb_cb)
                break


def _record_observed_from_fleet_html(ctx: ExecutorContext, state: GameState, fleet_html: str) -> int | None:
    obs_coords = extract_internal_fleet_planet_coords(fleet_html)
    if not obs_coords:
        return None
    obs_planet = next((p for p in state.planets if normalize_coords(p.coords) == obs_coords), None)
    if obs_planet is None:
        return None
    record_observed_planet(ctx, obs_planet.planet_id, confirmed=True)
    return obs_planet.planet_id


def _open_internal_fleet_html(
    navigate_and_select_fn: NavigateAndSelectFn,
    client: BrowserClientLike,
    state: GameState,
    planet_id: int,
    *,
    confirmed: bool,
) -> str:
    return normalize_nav_html(
        navigate_and_select_fn(client, state, "internalFleet", planet_id, active_planet_confirmed=confirmed)
    )


def ensure_fleet_origin_planet(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    navigate_and_select_fn: NavigateAndSelectFn,
    active_planet_confirmed: bool,
) -> tuple[str, bool, ExecutionResult | None]:
    """Navigate to `internalFleet` on `action.planet_id`, reconfirming on multi-planet mismatch."""
    did_force_reconfirm = not active_planet_confirmed
    fleet_html = _open_internal_fleet_html(
        navigate_and_select_fn, client, state, action.planet_id, confirmed=active_planet_confirmed
    )
    if len(state.planets) > 1 and ctx.last_planet_mismatch_case is None:
        obs_pid = _record_observed_from_fleet_html(ctx, state, fleet_html)
        if obs_pid is not None and obs_pid != action.planet_id and not did_force_reconfirm:
            did_force_reconfirm = True
            fleet_html = _open_internal_fleet_html(
                navigate_and_select_fn, client, state, action.planet_id, confirmed=False
            )
            _record_observed_from_fleet_html(ctx, state, fleet_html)
    mismatch_pid = confirmed_mismatch_pid(ctx, action.planet_id)
    if mismatch_pid is not None:
        return fleet_html, did_force_reconfirm, mismatch_abort_result(action, mismatch_pid, ctx=ctx)
    return fleet_html, did_force_reconfirm, None


def _handle_missing_step1_ships(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    attempt: int,
    did_force_reconfirm: bool,
    slot_status: tuple[int, int] | None,
    coords_s: str,
    navigate_and_select_fn: NavigateAndSelectFn,
    build_updated_state_fn: BuildUpdatedStateFn,
) -> tuple[Step1Dom | None, tuple[int, int] | None, bool, ExecutionResult | None]:
    slots_full = slot_status is not None and slot_status[1] >= slot_status[0]
    can_retry = not slots_full and not did_force_reconfirm and ctx.last_planet_mismatch_case is None
    if can_retry and len(state.planets) > 1 and attempt == 0:
        re_html = _open_internal_fleet_html(navigate_and_select_fn, client, state, action.planet_id, confirmed=False)
        mismatch_retry = confirmed_mismatch_pid(ctx, action.planet_id)
        if mismatch_retry is not None:
            return None, slot_status, True, mismatch_abort_result(action, mismatch_retry, ctx=ctx)
        client._switch_frame("F_Hauptframe")
        return parse_step1_dom(re_html), parse_internal_fleet_slot_status(re_html), True, None
    abort = build_missing_ships_abort(
        client, state, action, coords_s=coords_s, slot_status=slot_status, build_updated_state_fn=build_updated_state_fn
    )
    return None, slot_status, did_force_reconfirm, abort


def _populate_step1_attempt(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    dom: Step1Dom,
    cur_ships: dict[str, int],
    attempt: int,
    did_force_reconfirm: bool,
    slot_status: tuple[int, int] | None,
    t_gal: int,
    t_sys: int,
    t_pos: int,
    is_asteroid: bool,
    mission_kind: str,
    coords_s: str,
    navigate_and_select_fn: NavigateAndSelectFn,
    build_updated_state_fn: BuildUpdatedStateFn,
    all_docked_on_dispatch: bool,
    eff_ships_out: dict[str, int] | None,
) -> tuple[bool, Step1Dom, dict[str, int], tuple[int, int] | None, bool, ExecutionResult | None]:
    if not _fill_step1_ships(client, dom, cur_ships):
        new_dom, slot_status, did_force_reconfirm, abort = _handle_missing_step1_ships(
            ctx,
            client,
            state,
            action,
            attempt=attempt,
            did_force_reconfirm=did_force_reconfirm,
            slot_status=slot_status,
            coords_s=coords_s,
            navigate_and_select_fn=navigate_and_select_fn,
            build_updated_state_fn=build_updated_state_fn,
        )
        if abort is not None:
            if mission_kind == "ESCAPE" and cur_ships:
                abort = replace(abort, details={**(abort.details or {}), "ships": dict(cur_ships)})
            return False, dom, cur_ships, slot_status, did_force_reconfirm, abort
        if new_dom is not None:
            cur_ships = refresh_step1_live_ships(
                str(client.driver.page_source or ""),
                cur_ships,
                all_docked_on_dispatch=all_docked_on_dispatch,
                eff_ships_out=eff_ships_out,
            )
            return True, new_dom, cur_ships, slot_status, did_force_reconfirm, None
    _fill_step1_target_controls(
        client, dom, t_gal=t_gal, t_sys=t_sys, t_pos=t_pos, is_asteroid=is_asteroid, mission_kind=mission_kind
    )
    return False, dom, cur_ships, slot_status, did_force_reconfirm, None


def _click_step1_continue(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    dom: Step1Dom,
    fast_submit_el: WebElementLike | None,
    *,
    paced1: bool,
    nav_token1: str | None,
) -> tuple[str | None, bool]:
    cont_btn = fast_submit_el or client.driver.find_element(By.CSS_SELECTOR, dom.step1_submit_css)
    if not paced1:
        note_requested_page("internalSendFleet")
        nav_token1 = pace_and_mark_nav(ctx, client, page_kind="internalSendFleet")
        paced1 = True
    timed_nav_safe_click(
        client,
        cont_btn,
        page_kind="internalSendFleet",
        clock_fn=ctx.clock,
        already_scrolled=(fast_submit_el is not None),
    )
    return nav_token1, paced1


def submit_step1_form(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    fleet_html: str,
    did_force_reconfirm: bool,
    ships_to_send: Mapping[str, int],
    t_gal: int,
    t_sys: int,
    t_pos: int,
    is_asteroid: bool,
    mission_kind: str,
    coords_s: str,
    navigate_and_select_fn: NavigateAndSelectFn,
    build_updated_state_fn: BuildUpdatedStateFn,
    all_docked_on_dispatch: bool = False,
    eff_ships_out: dict[str, int] | None = None,
) -> tuple[str | None, tuple[int, int] | None, ExecutionResult | None]:
    """Fill Step 1 ship counts, target coords, checkboxes, and click Continue (with stale retry)."""
    cur_ships = resolve_live_escape_ships(fleet_html, ships_to_send, all_docked_on_dispatch=all_docked_on_dispatch)
    sync_eff_ships_out(eff_ships_out, cur_ships)
    slot_status = parse_internal_fleet_slot_status(fleet_html)
    if all_docked_on_dispatch and not cur_ships:
        msg = f"Aborted: no stationed mobile ships on [{coords_s}]."
        return None, slot_status, ExecutionResult(False, False, action, msg)
    dom = parse_step1_dom(fleet_html)
    client._switch_frame("F_Hauptframe")
    nav_token1: str | None = None
    is_p0_fast = is_p0_escape_fast_active() and mission_kind == "ESCAPE"
    paced1, use_batch_js, did_fallback = False, (is_p0_fast or supports_direct_dom_selectors(client.driver)), False

    for attempt in range(2):
        try:
            with p0_escape_fast_scope(False) if did_fallback else contextlib.nullcontext():
                fast_ok, fast_submit_el = False, None
                if use_batch_js:
                    fast_ok, dom, cur_ships, fast_submit_el, f_abort = run_step1_fast_phase(
                        ctx,
                        client,
                        action,
                        dom=dom,
                        cur_ships=cur_ships,
                        t_gal=t_gal,
                        t_sys=t_sys,
                        t_pos=t_pos,
                        is_asteroid=is_asteroid,
                        all_docked_on_dispatch=all_docked_on_dispatch,
                        eff_ships_out=eff_ships_out,
                        mission_kind=mission_kind,
                        is_p0_fast=is_p0_fast,
                    )
                    if f_abort is not None:
                        return None, slot_status, f_abort
                    if not fast_ok:
                        use_batch_js, did_fallback = False, (did_fallback or is_p0_fast)
                if not fast_ok:
                    should_retry, dom, cur_ships, slot_status, did_force_reconfirm, step_abort = (
                        _populate_step1_attempt(
                            ctx,
                            client,
                            state,
                            action,
                            dom=dom,
                            cur_ships=cur_ships,
                            attempt=attempt,
                            did_force_reconfirm=did_force_reconfirm,
                            slot_status=slot_status,
                            t_gal=t_gal,
                            t_sys=t_sys,
                            t_pos=t_pos,
                            is_asteroid=is_asteroid,
                            mission_kind=mission_kind,
                            coords_s=coords_s,
                            navigate_and_select_fn=navigate_and_select_fn,
                            build_updated_state_fn=build_updated_state_fn,
                            all_docked_on_dispatch=all_docked_on_dispatch,
                            eff_ships_out=eff_ships_out,
                        )
                    )
                    if step_abort is not None:
                        return None, slot_status, step_abort
                    if should_retry:
                        continue
                nav_token1, paced1 = _click_step1_continue(
                    ctx, client, dom, fast_submit_el, paced1=paced1, nav_token1=nav_token1
                )
                return nav_token1, slot_status, None
        except WebDriverException as exc:
            err_res = map_step1_submit_exception(client, action, exc, attempt=attempt)
            if err_res is not None:
                return None, slot_status, err_res
    return nav_token1, slot_status, None
