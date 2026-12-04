"""Shared helper protocols, pacing, settings-nav fallback, and post-action state builder for `exec_ops`."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
import contextlib
from contextvars import ContextVar
from dataclasses import replace
import json
import logging
import time
from typing import Protocol, cast

from selenium.common.exceptions import StaleElementReferenceException

from backend.core import catalog
from backend.core.coercion import coerce_int
from backend.core.hostile_fast import is_p0_escape_fast_active
from backend.core.model import PlannedAction, normalize_planet_type
from backend.core.page_timing import begin_page_load, page_nav_trigger_scope, timed_deliberate_sleep
from backend.core.planet_switch_hold import MISMATCH_CASE_SWITCH_FAILED
from backend.core.redaction import redact_text
from backend.parsing._header import (
    apply_action_page_offers_and_queues,
    apply_header_overlay_to_state,
    apply_page_header_overlay_to_planets,
    parse_header_resources,
)
from backend.parsing.models import GameState, PlanetState
from backend.parsing.overview import home_origin_coords, parse_home_metadata
from backend.parsing.speed_bonus import parse_speed_bonus
from backend.parsing.tutorial import parse_tutorial_from_home
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client._protocols import SELENIUM_NAV_ERRORS
from backend.session.client._reader_enrich import extract_selected_planet_id as _extract_selected_planet_id
from backend.session.executor._protocols import (
    BrowserClientLike,
    ExecutorContext,
    PlannedActionLike,
    coerce_planned_action,
)
from backend.session.executor._types import call_with_interactive_priority
from backend.session.limiter import PageViewLimiter, RateLimitError

type ActionInput = PlannedAction | PlannedActionLike


def as_planned_action(action: ActionInput) -> PlannedAction:
    """Return a canonical `core.model.PlannedAction` from either canonical or legacy action objects."""
    return action if isinstance(action, PlannedAction) else coerce_planned_action(action)


_LOGGER = logging.getLogger(__name__)
_SECURITY_ERR_TOKENS: tuple[str, ...] = ("captcha", "antibot", "ratelimit", "auth")
_OPTIONAL_CALL_ERRORS: tuple[type[BaseException], ...] = (AttributeError, *SELENIUM_NAV_ERRORS)


class HasReadMenuStatus(Protocol):
    """Optional `client.read_menu_status()` capability."""

    def read_menu_status(self) -> tuple[dict[str, int], int | None, int | None]: ...


class HasInternalUrlBuilder(Protocol):
    """Optional `client._build_internal_url` + `client._resolve_sid_query` capability."""

    def _build_internal_url(self, query: str) -> str: ...

    def _resolve_sid_query(self) -> str: ...


class HasSelectPlanet(Protocol):
    """Optional `client.select_planet()` capability."""

    def select_planet(self, planet_id: int, *, priority: str = "normal") -> object: ...


def extract_selected_planet_id(html: str, url: str = "") -> int | None:
    """Extract the selected `newPlanet=<id>` from header planet selector controls."""
    return _extract_selected_planet_id(html, url)


def record_observed_planet(ctx: ExecutorContext, planet_id: int | None, *, confirmed: bool | None) -> None:
    """Update `ctx` observed active-planet tracking with exact legacy semantics."""
    if isinstance(planet_id, int) and not isinstance(planet_id, bool):
        ctx.observed_active_planet_id = planet_id
    elif confirmed is False:
        ctx.observed_active_planet_id = None
    ctx.observed_active_planet_confirmed = confirmed


def confirmed_planet_mismatch_id(ctx: ExecutorContext, planet_id: int) -> int | None:
    """Return observed/sentinel planet ID when confirmed active planet mismatches or switch verification failed."""
    if ctx.last_planet_mismatch_case == MISMATCH_CASE_SWITCH_FAILED:
        return ctx.observed_active_planet_id if ctx.observed_active_planet_id is not None else 0
    return ctx.observed_active_planet_id if ctx.confirmed_planet_mismatch(planet_id) else None


def pace_client_action(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    *,
    priority: str = "interactive",
    cost: int = 1,
) -> None:
    """Pace an interactive action using `ctx` / `client` page-view limiter safely."""
    eff_prio = "P0" if is_p0_escape_fast_active() else priority
    try:
        limiter: object = client.page_limiter
    except AttributeError:
        limiter = None
    if isinstance(limiter, PageViewLimiter) or isinstance(ctx.page_limiter, PageViewLimiter):
        ctx.pace_action(client, cost=cost, priority=eff_prio)
        return
    try:
        client._pace(priority=eff_prio, cost=cost)
    except AttributeError:
        ctx.pace_action(None, cost=cost, priority=eff_prio)
        return
    ctx.last_action_at = ctx.clock()


def sleep_action_delay(ctx: ExecutorContext) -> None:
    """Sleep a randomized human-like pre-click delay using `ctx`'s injectable RNG and sleeper."""
    if is_p0_escape_fast_active():
        return
    low, high = ctx.action_delay_range
    if high > 0:
        timed_deliberate_sleep(ctx.sleeper, ctx.rng(low, high), clock_fn=ctx.clock)


def homeworld_planet_id_from_state(state: GameState) -> int | None:
    """Return the Pos. 1 Homeworld `planet_id` (first normal planet in `state.planets`)."""
    for planet in state.planets:
        if normalize_planet_type(planet) == "normal":
            pid = coerce_int(planet.planet_id, 0)
            if pid > 0:
                return pid
    if state.planets:
        pid0 = coerce_int(state.planets[0].planet_id, 0)
        if pid0 > 0:
            return pid0
    return None


def read_planets_overview_safe(client: BrowserClientLike, *, refresh: bool = True) -> object:
    """Call `client.read_planets_overview(refresh=refresh, priority='interactive')` safely."""
    return call_with_interactive_priority(client.read_planets_overview, refresh=refresh)


def read_overview_from_action_page(
    client: BrowserClientLike,
    prev_state: GameState | None,
    planet_id: int,
    page_html: str,
    *,
    deduct_ships: Mapping[str, int] | None = None,
) -> object:
    """Reuse action-page header resources instead of reloading `F_planets` when header stocks are present."""
    header_res = parse_header_resources(page_html)
    if header_res is None:
        return read_planets_overview_safe(client, refresh=True)
    try:
        cached = read_planets_overview_safe(client, refresh=False)
    except (json.JSONDecodeError, ValueError, StaleElementReferenceException) as exc:
        if not isinstance(prev_state, GameState):
            raise
        kind = "stale DOM read" if isinstance(exc, StaleElementReferenceException) else "JSON decode"
        _LOGGER.warning(
            "Transient F_planets overview %s failure after confirmed action; "
            "falling back to prev_state + header overlay (planet_id=%s): %s",
            kind,
            planet_id,
            redact_text(str(exc)),
        )
        cached = None
    base = cached if isinstance(cached, GameState) else prev_state
    if not isinstance(base, GameState):
        return cached
    return apply_header_overlay_to_state(base, planet_id, header_res, deduct_ships=deduct_ships)


def try_build_internal_url(client: BrowserClientLike, query: str) -> str | None:
    """Invoke optional `client._build_internal_url(query)` safely on real clients or mocks."""
    try:
        res = cast(HasInternalUrlBuilder, client)._build_internal_url(query)
    except _OPTIONAL_CALL_ERRORS:
        return None
    return res if isinstance(res, str) and res else None


def try_resolve_sid_query(client: BrowserClientLike) -> str:
    """Invoke optional `client._resolve_sid_query()` safely on real clients or mocks."""
    try:
        res = cast(HasInternalUrlBuilder, client)._resolve_sid_query()
    except _OPTIONAL_CALL_ERRORS:
        return ""
    return res if isinstance(res, str) else ""


def try_select_planet_on_client(client: BrowserClientLike, planet_id: int) -> None:
    """Invoke optional `client.select_planet(planet_id)` safely on real clients or mocks."""
    with contextlib.suppress(AttributeError, *SELENIUM_NAV_ERRORS):
        call_with_interactive_priority(cast(HasSelectPlanet, client).select_planet, planet_id)


def navigate_settings_with_fallback(client: BrowserClientLike) -> str:
    """Navigate to `internalSettings`, falling back to direct frame URL only on non-security nav errors."""
    try:
        res = call_with_interactive_priority(client.navigate_menu, "internalSettings")
        return res if isinstance(res, str) else ""
    except (SpaceInvasionAuthError, RateLimitError):
        raise
    except SELENIUM_NAV_ERRORS as nav_exc:
        low_exc = type(nav_exc).__name__.lower()
        if any(tok in low_exc for tok in _SECURITY_ERR_TOKENS):
            raise
        try:
            sid_q = str(cast(HasInternalUrlBuilder, client)._resolve_sid_query() or "")
            q_str = "action=internalSettings" + (f"&{sid_q}" if sid_q else "")
            tgt_url = cast(HasInternalUrlBuilder, client)._build_internal_url(q_str)
            begin_page_load("internalSettings")
            tok = client._mark_frame_navigation("F_Hauptframe")
            client._switch_frame("F_Hauptframe")
            with page_nav_trigger_scope("internalSettings"):
                client.driver.execute_script("location.href = arguments[0];", tgt_url)
            html = client._wait_frame_ready("F_Hauptframe", expected_action="internalSettings", nav_token=tok)
        except AttributeError:
            raise nav_exc from None
        return html if isinstance(html, str) else ""


_SKIP_MENU_OVERLAY: ContextVar[bool] = ContextVar("si_skip_menu_overlay", default=False)


@contextlib.contextmanager
def skip_menu_overlay_scope(enabled: bool = True) -> Iterator[None]:
    """Temporarily enable or disable skipping `F_Navi` menu overlay reads in this context."""
    tok = _SKIP_MENU_OVERLAY.set(bool(enabled))
    try:
        yield
    finally:
        _SKIP_MENU_OVERLAY.reset(tok)


def _read_menu_status_overlay(
    client: BrowserClientLike,
    prev_state: GameState | None,
    *,
    skip_menu_overlay: bool = False,
) -> tuple[dict[str, int], int | None, int | None]:
    unread: dict[str, int] = dict(prev_state.unread_messages) if prev_state is not None else {}
    pts = prev_state.account_points if prev_state is not None else None
    rank = prev_state.account_rank if prev_state is not None else None
    if skip_menu_overlay or is_p0_escape_fast_active() or _SKIP_MENU_OVERLAY.get():
        return unread, pts, rank
    with contextlib.suppress(AttributeError, *SELENIUM_NAV_ERRORS):
        menu_res = cast(HasReadMenuStatus, client).read_menu_status()
        if isinstance(menu_res, tuple) and len(menu_res) == 3 and isinstance(menu_res[0], dict):
            unread = dict(menu_res[0])
            if menu_res[1] is not None:
                pts = menu_res[1]
            if menu_res[2] is not None:
                rank = menu_res[2]
    return unread, pts, rank


def _resolve_active_planet_id(
    ctx: ExecutorContext,
    prev_state: GameState | None,
    action: ActionInput,
    updated_overview: GameState,
    planet_ids: set[int],
    parsed_pid: int | None,
) -> int | None:
    if parsed_pid is not None and parsed_pid in planet_ids:
        return parsed_pid
    obs_pid = ctx.observed_active_planet_id
    if isinstance(obs_pid, int) and not isinstance(obs_pid, bool) and obs_pid in planet_ids:
        return obs_pid
    if action.planet_id in planet_ids:
        return action.planet_id
    if prev_state is not None and prev_state.active_planet_id in planet_ids:
        return prev_state.active_planet_id
    return updated_overview.active_planet_id


def _apply_economy_rates_cache(
    planets: list[PlanetState],
    prev_state: GameState | None,
    last_economy_rates: Mapping[int, dict[str, int]],
) -> None:
    if prev_state is None:
        return
    prev_rates = {p.planet_id: p.economy_rates for p in prev_state.planets if p.economy_rates}
    for i, planet in enumerate(planets):
        rates = last_economy_rates.get(planet.planet_id) or prev_rates.get(planet.planet_id)
        if rates and not planet.economy_rates:
            planets[i] = replace(planet, economy_rates=dict(rates))


def build_updated_state_impl(
    ctx: ExecutorContext,
    last_economy_rates: Mapping[int, dict[str, int]],
    client: BrowserClientLike,
    prev_state: GameState | None,
    action: ActionInput,
    updated_overview: object,
    *,
    page_html: str = "",
    is_home: bool = False,
    is_fleet: bool = False,
    include_buildings: bool = False,
    include_research: bool = False,
    include_shipyard: bool = False,
    skip_menu_overlay: bool = False,
) -> GameState | None:
    """Merge refreshed overview with current page offers, queues, menu status, and cached rates."""
    if not isinstance(updated_overview, GameState):
        return None
    planets = list(updated_overview.planets)
    planet_ids = {p.planet_id for p in planets}
    unread, account_points, account_rank = _read_menu_status_overlay(
        client, prev_state, skip_menu_overlay=skip_menu_overlay
    )
    tutorial = prev_state.tutorial if prev_state is not None else None
    speedup = prev_state.speedup_factor if prev_state is not None else None
    speed_bonus = prev_state.speed_bonus if prev_state is not None else None
    newbie = prev_state.newbie_protection if prev_state is not None else False
    merged_queues = list(prev_state.active_queues) if prev_state is not None else []
    alerts = prev_state.fleet_alerts if prev_state is not None else ()
    research_offers = prev_state.research_offers if prev_state is not None else ()
    parsed_pid: int | None = None
    eff_now = time.time()
    if is_home and page_html:
        home_orig = home_origin_coords(page_html, planets, fallback_planet_id=extract_selected_planet_id(page_html))
        home_pid, h_speedup, h_newbie, h_queues, h_alerts = parse_home_metadata(
            page_html, origin_coords=home_orig, now_ts=eff_now
        )
        parsed_pid = home_pid
        speedup = h_speedup if h_speedup is not None else speedup
        h_speed_bonus = parse_speed_bonus(page_html)
        speed_bonus = h_speed_bonus if h_speed_bonus is not None else speed_bonus
        newbie, merged_queues, alerts = bool(h_newbie), list(h_queues), h_alerts
        tutorial = parse_tutorial_from_home(page_html)
    else:
        from backend.core.hostile_alerts import merge_hostile_attack_alerts

        alerts = merge_hostile_attack_alerts((), alerts, fetched_home=False, now_ts=eff_now)
        if not is_fleet and page_html:
            parsed_pid = extract_selected_planet_id(page_html)

    active_pid = _resolve_active_planet_id(ctx, prev_state, action, updated_overview, planet_ids, parsed_pid)
    active_idx = next((i for i, p in enumerate(planets) if p.planet_id == active_pid), 0 if planets else None)
    apply_page_header_overlay_to_planets(planets, active_idx, unread, page_html)
    updated_overview, merged_queues, tut_out, res_off_out = apply_action_page_offers_and_queues(
        planets,
        active_idx,
        updated_overview,
        action_kind=str(action.kind or ""),
        action_target_id=action.target_id,
        page_html=page_html,
        merged_queues=merged_queues,
        include_buildings=include_buildings,
        include_research=include_research,
        include_shipyard=include_shipyard,
        tutorial=tutorial,
        research_offers=research_offers,
    )
    _apply_economy_rates_cache(planets, prev_state, last_economy_rates)
    return replace(
        updated_overview,
        planets=tuple(planets),
        active_planet_id=active_pid,
        unread_messages=unread,
        tutorial=tut_out,
        active_queues=tuple(merged_queues),
        fleet_alerts=alerts,
        research_offers=res_off_out,
        speedup_factor=speedup,
        speed_bonus=speed_bonus,
        newbie_protection=newbie,
        account_points=account_points,
        account_rank=account_rank,
        raid_targets=prev_state.raid_targets if prev_state is not None else updated_overview.raid_targets,
        raid_stats=prev_state.raid_stats if prev_state is not None else updated_overview.raid_stats,
    )


def format_planet_mismatch_message(mismatch_pid: int, requested_planet_id: int) -> str:
    """Format the standard active-planet mismatch abort message."""
    return f"Aborted: active planet is {mismatch_pid}, not requested planet {catalog.fmt_compact_int(requested_planet_id)}."
