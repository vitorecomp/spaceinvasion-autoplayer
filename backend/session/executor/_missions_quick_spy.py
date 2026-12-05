"""2D Galaxy quick-spy execution and confirmation handling for `MissionRunner`."""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
import re
import types
from typing import Protocol, runtime_checkable

from backend.core import catalog
from backend.core.coords import normalize_coords
from backend.core.model import PlannedAction
from backend.core.target_blocks import cant_be_attacked_block_seconds
from backend.parsing.galaxy import parse_galaxy_system_html
from backend.parsing.models import GalaxySlot, GameState
from backend.session.client._galaxy_compact_dom import (
    CompactGalaxyProbe,
    can_use_compact_galaxy_html,
    probe_compact_galaxy_dom,
    read_hauptframe_compact_or_full,
    synthesize_compact_galaxy_html,
)
from backend.session.client._galaxy_spy import preflight_2d_probe_scope
from backend.session.client._protocols import SELENIUM_NAV_ERRORS
from backend.session.executor._dom import find_newplanet_switch_target
from backend.session.executor._fleet_errors import is_unattackable_target_html
from backend.session.executor._fleet_step1 import (
    BuildUpdatedStateFn,
    NavigateAndSelectFn,
    confirmed_mismatch_pid,
    mismatch_abort_result,
)
from backend.session.executor._missions_galaxy import (
    build_quick_spy_updated_state,
    evaluate_free_slot_ecology,
)
from backend.session.executor._missions_helpers import find_origin_planet
from backend.session.executor._planet_nav import select_planet_if_needed_impl
from backend.session.executor._planet_state import (
    extract_selected_planet_id,
    record_observed_planet,
    skip_menu_overlay_scope,
)
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import ExecutionResult, call_with_interactive_priority, safe_str

_TARGET_COORDS_RE = re.compile(r"(\d{1,2}):(\d{1,3}):(\d{1,2})", re.ASCII)
_ASTEROID_MARKER_RE = re.compile(r"\[\s*a\s*\]|\basteroid\b", re.IGNORECASE)
_PLANET_COORDS_SPAN_RE = re.compile(
    r'id=["\']planet-coords["\'][^>]*>\s*\[?\s*(\d{1,2}:\d{1,3}:\d{1,2})\s*\]?\s*<',
    re.IGNORECASE,
)
_FRAME_INSPECT_ERRORS: tuple[type[BaseException], ...] = SELENIUM_NAV_ERRORS + (AttributeError,)


@runtime_checkable
class _QuickSpyDispatchClient(Protocol):
    def dispatch_galaxy_spy(
        self,
        *,
        galaxy: int,
        system: int,
        position: int,
        quantity: int = 1,
        is_asteroid: bool = False,
        priority: str = "interactive",
    ) -> Mapping[str, object]: ...


def _is_spaceinvasion_callable(fn: object) -> bool:
    if isinstance(fn, types.MethodType):
        return fn.__func__.__module__.startswith("backend")
    return isinstance(fn, types.FunctionType) and fn.__module__.startswith("backend")


def overview_for_2d_dispatch_update(client: BrowserClientLike, state: GameState, planet_id: int) -> object:
    """Reuse `state` without leaving `F_Hauptframe` when `state.planets` already tracks `planet_id`."""
    if state.planets and find_origin_planet(state, planet_id) is not None:
        return state
    return call_with_interactive_priority(client.read_planets_overview, refresh=False)


def _build_quick_spy_success_result(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    qspy: Mapping[str, object],
    *,
    t_gal: int,
    t_sys: int,
    t_pos: int,
    probe_count: int,
    build_updated_state_fn: BuildUpdatedStateFn,
) -> ExecutionResult:
    ctx.executed_timestamps.append(ctx.clock())
    updated = overview_for_2d_dispatch_update(client, state, action.planet_id)
    with skip_menu_overlay_scope(True):
        merged_state = build_updated_state_fn(client, state, action, updated, is_fleet=True)
    updated_state = build_quick_spy_updated_state(
        state, action, merged_state, qspy, t_gal=t_gal, t_sys=t_sys, t_pos=t_pos, probe_count=probe_count
    )
    raw_max, raw_used = qspy.get("slots_max"), qspy.get("slots_used")
    obs_avail = int(raw_max) if isinstance(raw_max, int) and not isinstance(raw_max, bool) and raw_max >= 0 else None
    obs_filled = (
        int(raw_used) if isinstance(raw_used, int) and not isinstance(raw_used, bool) and raw_used >= 0 else None
    )
    return ExecutionResult(
        executed=True,
        dry_run=False,
        action=action,
        message=(
            f"Dispatched spy probe ({probe_count}x s10) via 2D Galaxy to "
            f"[{t_gal:02d}:{t_sys:03d}:{t_pos:02d}] from [{safe_str(action.planet_coords)}]."
        ),
        updated_state=updated_state,
        observed_fleet_slots_available=obs_avail,
        observed_fleet_slots_filled=obs_filled,
    )


def _handle_quick_spy_response(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    qspy: Mapping[str, object],
    *,
    t_gal: int,
    t_sys: int,
    t_pos: int,
    probe_count: int,
    build_updated_state_fn: BuildUpdatedStateFn,
) -> tuple[ExecutionResult | None, list[GalaxySlot] | None]:
    parsed_q_slots: list[GalaxySlot] = []
    q_html = str(qspy.get("html") or "")
    if q_html:
        with contextlib.suppress(ValueError, TypeError, KeyError, AttributeError):
            gal_i = catalog.safe_int(qspy.get("galaxy"), t_gal) or t_gal
            sys_i = catalog.safe_int(qspy.get("system"), t_sys) or t_sys
            parsed_q_slots = list(parse_galaxy_system_html(q_html, galaxy=gal_i, system=sys_i))
    slots_update: list[GalaxySlot] | None = parsed_q_slots if parsed_q_slots else None

    if qspy.get("started"):
        res = _build_quick_spy_success_result(
            ctx,
            client,
            state,
            action,
            qspy,
            t_gal=t_gal,
            t_sys=t_sys,
            t_pos=t_pos,
            probe_count=probe_count,
            build_updated_state_fn=build_updated_state_fn,
        )
        return res, slots_update

    eco_res = evaluate_free_slot_ecology(ctx, action, parsed_q_slots, t_gal=t_gal, t_sys=t_sys, t_pos=t_pos)
    if eco_res is not None:
        return eco_res, slots_update

    q_err = str(qspy.get("error") or "").strip()
    if q_err and is_unattackable_target_html(q_err):
        res_bad = ExecutionResult(
            executed=False,
            dry_run=False,
            action=action,
            message=f"Aborted: {q_err}.",
            target_cooldown_seconds=cant_be_attacked_block_seconds(q_err),
            target_block_reason=q_err,
            validated=False,
            validation_error=q_err,
        )
        return res_bad, slots_update

    if bool(qspy.get("submitted", False)):
        notice_txt = q_err or "2D Galaxy spy click submitted without confirmation; skipping fleet resend."
        ctx.add_fallback_notice(notice_txt)
        res_sub = ExecutionResult(
            executed=False,
            dry_run=False,
            action=action,
            message=f"Aborted: {q_err}." if q_err else f"Aborted: {notice_txt}.",
            validated=True,
            validation_error=q_err or notice_txt,
        )
        return res_sub, slots_update

    if qspy.get("supported", True) is not False or q_err:
        ctx.add_fallback_notice(
            f"2D Galaxy quick-spy skipped ({q_err or 'control unavailable'}); falling back to internalFleet once."
        )
    return None, slots_update


def read_2d_hauptframe_preflight(
    client: BrowserClientLike, *, include_hits: bool = True
) -> tuple[str, str, CompactGalaxyProbe | None]:
    """Switch once to `F_Hauptframe` and probe 2D Galaxy so `dispatch_galaxy_*` can reuse clean 2D probes."""
    try:
        client._switch_frame("F_Hauptframe")
        probe = probe_compact_galaxy_dom(client.driver, include_hits=include_hits)
        if probe is not None:
            if can_use_compact_galaxy_html(probe, require_json=True):
                return probe.href, synthesize_compact_galaxy_html(probe), probe
            if probe.is_2d and can_use_compact_galaxy_html(probe, require_json=False):
                return probe.href, synthesize_compact_galaxy_html(probe), None
            raw_html = client.driver.page_source
            return (probe.href, raw_html, None) if isinstance(raw_html, str) else ("", "", None)
        url, html = read_hauptframe_compact_or_full(client.driver)
        return url, html, None
    except _FRAME_INSPECT_ERRORS:
        return "", "", None


def _has_2d_galaxy_markup(html: str) -> bool:
    low = (html or "").lower()
    return any(
        t in low for t in ('id="flight-spy"', "id='flight-spy'", 'id="galaxy-bar"', "id='galaxy-bar'", "planet-hit")
    )


def _is_non_2d_galaxy_frame(url: str, html: str) -> bool:
    if (not url and not html) or _has_2d_galaxy_markup(html):
        return False
    return "internalgalaxy" in url.lower() or ("p_galaxy" in html.lower() and "<table" in html.lower())


def _has_confirmed_2d_coords(cur_html: str, state: GameState, planet_id: int) -> bool | None:
    """Return True/False if 2D Galaxy `#planet-coords` explicitly confirms or refutes `planet_id`, else None."""
    if not _has_2d_galaxy_markup(cur_html):
        return None
    orig = find_origin_planet(state, planet_id)
    orig_coords = normalize_coords(orig.coords if orig is not None else "")
    m_coords = _PLANET_COORDS_SPAN_RE.search(cur_html)
    if not orig_coords or m_coords is None:
        return None
    return normalize_coords(m_coords.group(1)) == orig_coords


def _already_on_target_planet(
    ctx: ExecutorContext,
    state: GameState,
    planet_id: int,
    *,
    cur_html: str,
    active_planet_confirmed: bool,
) -> bool:
    matched_2d = _has_confirmed_2d_coords(cur_html, state, planet_id)
    if matched_2d is False:
        return False
    if matched_2d is True:
        record_observed_planet(ctx, planet_id, confirmed=True)
        return True
    if ctx.observed_active_planet_confirmed is True and ctx.observed_active_planet_id == planet_id:
        return True
    if (
        active_planet_confirmed
        and state.active_planet_id == planet_id
        and ctx.observed_active_planet_id in (None, planet_id)
    ):
        return True
    if cur_html and extract_selected_planet_id(cur_html) == planet_id:
        record_observed_planet(ctx, planet_id, confirmed=True)
        return True
    return False


def _try_switch_current_header(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    planet_id: int,
    *,
    cur_html: str,
) -> bool:
    if not cur_html:
        return False
    needs_hdr, target_hdr = find_newplanet_switch_target(cur_html, planet_id)
    if not (needs_hdr or target_hdr is not None):
        return False
    switched, _ = select_planet_if_needed_impl(ctx, client, planet_id, html=cur_html, require_confirm=True)
    return bool(
        switched or (ctx.observed_active_planet_id == planet_id and ctx.observed_active_planet_confirmed is True)
    )


def ensure_planet_for_spy_preflight(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    active_planet_confirmed: bool,
) -> bool:
    """Switch off-origin colony on current header (or `internalHome`) BEFORE opening preflight `internalGalaxy`."""
    cur_url, cur_html, _ = read_2d_hauptframe_preflight(client, include_hits=False)
    if _already_on_target_planet(
        ctx, state, action.planet_id, cur_html=cur_html, active_planet_confirmed=active_planet_confirmed
    ):
        return True
    if not cur_url and not cur_html:
        return False
    if _try_switch_current_header(ctx, client, action.planet_id, cur_html=cur_html):
        return True
    if not _is_spaceinvasion_callable(client.navigate_menu):
        return False
    home_html = str(call_with_interactive_priority(client.navigate_menu, "internalHome") or "")
    if home_html and extract_selected_planet_id(home_html) == action.planet_id:
        record_observed_planet(ctx, action.planet_id, confirmed=True)
        return True
    return _try_switch_current_header(ctx, client, action.planet_id, cur_html=home_html)


def prepare_planet_for_2d_dispatch(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    cur_html: str,
    active_planet_confirmed: bool,
    navigate_and_select_fn: NavigateAndSelectFn,
) -> tuple[bool, ExecutionResult | None]:
    """Ensure `action.planet_id` is active; return `(stayed_on_planet, abort_res)`."""
    if _already_on_target_planet(
        ctx, state, action.planet_id, cur_html=cur_html, active_planet_confirmed=active_planet_confirmed
    ):
        return True, None
    if _try_switch_current_header(ctx, client, action.planet_id, cur_html=cur_html):
        return False, None
    mismatch_pid = confirmed_mismatch_pid(ctx, action.planet_id)
    if mismatch_pid is not None:
        return False, mismatch_abort_result(action, mismatch_pid, ctx=ctx)
    navigate_and_select_fn(
        client, state, "internalHome", action.planet_id, active_planet_confirmed=active_planet_confirmed
    )
    mismatch_pid = confirmed_mismatch_pid(ctx, action.planet_id)
    return (False, mismatch_abort_result(action, mismatch_pid, ctx=ctx)) if mismatch_pid is not None else (False, None)


def try_quick_galaxy_spy(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    probe_count: int,
    active_planet_confirmed: bool,
    navigate_and_select_fn: NavigateAndSelectFn,
    build_updated_state_fn: BuildUpdatedStateFn,
) -> tuple[ExecutionResult | None, list[GalaxySlot] | None]:
    """Attempt 2D Galaxy quick-spy via visible `#galaxy-bar` -> `#flight-spy`; return `(result, parsed_slots)`."""
    tname_s, reason_s = safe_str(action.target_name), safe_str(action.reason)
    m_coords = _TARGET_COORDS_RE.search(tname_s)
    if (
        m_coords is None
        or not isinstance(client, _QuickSpyDispatchClient)
        or not _is_spaceinvasion_callable(client.dispatch_galaxy_spy)
    ):
        return None, None
    cur_url, cur_html, cur_probe = read_2d_hauptframe_preflight(client)
    if _is_non_2d_galaxy_frame(cur_url, cur_html):
        return None, None
    t_gal, t_sys, t_pos = int(m_coords.group(1)), int(m_coords.group(2)), int(m_coords.group(3))
    stayed, abort_res = prepare_planet_for_2d_dispatch(
        ctx,
        client,
        state,
        action,
        cur_html=cur_html,
        active_planet_confirmed=active_planet_confirmed,
        navigate_and_select_fn=navigate_and_select_fn,
    )
    if abort_res is not None:
        return abort_res, None
    is_ast = bool(_ASTEROID_MARKER_RE.search(f"{tname_s} {reason_s}"))
    with preflight_2d_probe_scope(client.driver, cur_probe if stayed else None, cur_html if stayed else ""):
        qspy = client.dispatch_galaxy_spy(
            galaxy=t_gal, system=t_sys, position=t_pos, quantity=probe_count, is_asteroid=is_ast, priority="interactive"
        )
    if not isinstance(qspy, Mapping):
        return None, None
    return _handle_quick_spy_response(
        ctx,
        client,
        state,
        action,
        qspy,
        t_gal=t_gal,
        t_sys=t_sys,
        t_pos=t_pos,
        probe_count=probe_count,
        build_updated_state_fn=build_updated_state_fn,
    )
