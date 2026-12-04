"""Shared lazy browser session, snapshot cache, and error boundary for browser-capable handlers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import contextlib
from dataclasses import replace
import logging
import time

from backend.core.hostile_fast import is_urgent_hostile_escape_command
from backend.core.model import FleetAlert, GameState, PlannedAction, QueueJob, SpeedBonusStatus, TutorialStatus
from backend.parsing import home_origin_coords, parse_home_metadata, parse_speed_bonus, parse_tutorial_from_home
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._fresh_login import (
    recover_bridge_self_restart_locked,
    run_with_single_fresh_login_recovery,
)
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, GalaxyScanInProgressError, sanitize_json_dict
from backend.runtime.bridge._helpers_sig import (
    AutomationPausedAbort,
    build_paused_abort_response,
    call_with_optional_priority,
    is_commander_automation_request,
)
from backend.runtime.bridge._hostile_watch import read_client_snapshot_flags
from backend.runtime.bridge._ledgers_plan_eval import bind_bridge_bounded_wait_sink
from backend.runtime.bridge._runtime_stats_flush import record_first_browser_call_for_ctx
from backend.runtime.bridge._session_loss_breadcrumb import run_with_auth_url_capture
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked, raise_if_automation_blocked
from backend.runtime.logs import append_crash_debug_log
from backend.session.auth import (
    AntiBotChallengeError,
    LoginRejectedError,
    SpaceInvasionAuthError,
    TwoFactorRequiredError,
)
from backend.session.client import GameBrowserClient, RateLimitError, is_server_rate_limit_html

_LOGGER = logging.getLogger(__name__)
_READONLY_LIVE_CMDS = frozenset(
    (
        "plan action_graph buildings_eta combat_overview fleetsave_plan "
        "page_frames menu_refresh shop_inspect missions_inspect inventory_inspect home_check"
    ).split()
)
_CMD_CRASH_ERRORS: tuple[type[Exception], ...] = (SpaceInvasionAuthError, *BRIDGE_RUNTIME_ERRORS)


class BrowserCommandSession:
    """Manages lazy Chrome client attach and cached/live state resolution inside a browser-locked command."""

    def __init__(
        self,
        bridge: BrowserBridgeFacade,
        *,
        cmd: str,
        dry_run: bool,
        force_refresh: bool,
        now_mono: float,
        stack: contextlib.ExitStack,
    ) -> None:
        self._bridge = bridge
        self.cmd = cmd
        self.dry_run = dry_run
        self.force_refresh = force_refresh
        self.now_mono = now_mono
        self._stack = stack
        self._client: GameBrowserClient | None = None

    def __enter__(self) -> BrowserCommandSession:
        return self

    def __exit__(self, exc_type: object, _exc: object, _tb: object) -> None:
        if exc_type is not AutomationPausedAbort and not self.dry_run and self.cmd not in _READONLY_LIVE_CMDS:
            self._bridge.ctx.last_live_command_mono = time.monotonic()

    def _abort_if_commander_paused(self) -> None:
        if (
            not self.dry_run
            and self.cmd not in _READONLY_LIVE_CMDS
            and is_commander_automation_request()
            and bool(self._bridge.ctx.bot_control.get("paused"))
        ):
            raise AutomationPausedAbort(self.cmd)

    def get_client(self) -> GameBrowserClient:
        """Lazily open and return the Selenium `GameBrowserClient`, enforcing CAPTCHA & sweep guards."""
        self._abort_if_commander_paused()
        ctx = self._bridge.ctx
        raise_if_automation_blocked(ctx)
        if ctx.bot_control.get("login_blocked"):
            raise SpaceInvasionAuthError(
                str(ctx.bot_control.get("login_message") or "Log in / join universe in the browser, then Resume.")
            )
        if self._bridge.is_galaxy_scan_blocking_locked() and not (self.cmd == "escape_flight" and not self.dry_run):
            raise GalaxyScanInProgressError(self._bridge.galaxy_scan_busy_error_message())
        if self._client is None:
            recover_bridge_self_restart_locked(self._bridge)
            record_first_browser_call_for_ctx(ctx, command_fallback=self.cmd)
            self._client = self._stack.enter_context(ctx.client_factory(ctx.debug_port))
        if self._client.driver is not None:
            cur_u = str(self._client.driver.current_url or "")
            if cur_u:
                ctx.last_url = cur_u
        if not self.dry_run and self.cmd not in _READONLY_LIVE_CMDS:
            ctx.last_live_command_mono = time.monotonic()
        return self._client

    def exec_client(self, planned: PlannedAction) -> GameBrowserClient | None:
        """Return a live client only when `planned` can and is permitted to execute now."""
        if self.dry_run or not planned.executable_now:
            return None
        self._abort_if_commander_paused()
        live_exec = self._bridge.ctx.live_executor
        if planned.kind == "ATTACK" and not live_exec.allow_raids:
            return None
        if planned.kind in ("ESCAPE_FLIGHT", "RECALL_FLEET") and not live_exec.allow_fleetsave:
            return None
        if planned.kind in ("COLONIZE", "ABANDON_COLONY") and not live_exec.allow_colonize:
            return None
        if planned.kind in ("TRANSPORT", "STATION") and not live_exec.allow_transport:
            return None
        if planned.kind == "SYNTH_PLACE_NODES" and not live_exec.allow_synth_nodes:
            return None
        return self.get_client()

    def cached_or_fetch(
        self,
        *,
        include_buildings: bool,
        include_research: bool,
        include_shipyard: bool,
        include_home: bool = True,
        priority: str = "interactive",
        research_planet_id: int | None = None,
    ) -> GameState:
        """Return a fresh cached `GameState` or read a live browser snapshot."""
        ctx = self._bridge.ctx
        sc = self._bridge.state_cache
        if is_universe_mismatch_blocked(ctx):
            raise_if_automation_blocked(ctx)
        if (
            ctx.bot_control.get("captcha_blocked") or ctx.bot_control.get("login_blocked")
        ) and ctx.last_state is not None:
            return sc.refresh_cached_economy(ctx.last_state)
        if self._bridge.is_galaxy_scan_blocking_locked() and not self.force_refresh and ctx.last_state is not None:
            return sc.refresh_cached_economy(ctx.last_state)
        last_active = ctx.last_state.active_planet() if ctx.last_state is not None else None
        all_light = not (include_buildings or include_research or include_shipyard or include_home)
        cmd_warm_ttl = 120.0 if (is_commander_automation_request() and not self.dry_run and all_light) else 15.0
        if (
            not self.force_refresh
            and ctx.last_state is not None
            and (self.now_mono - ctx.last_snapshot_at) <= cmd_warm_ttl
            and (not include_buildings or ctx.last_buildings_fetched)
            and (not include_research or (bool(ctx.last_state.research_offers) and not ctx.research_offers_stale))
            and (not include_shipyard or bool(last_active is not None and last_active.ship_offers))
            and (not include_home or sc.is_home_fresh(self.now_mono))
        ):
            return sc.refresh_cached_economy(ctx.last_state)
        live_client = self.get_client()
        snap = sc.read_snapshot(
            live_client,
            include_buildings=include_buildings,
            include_research=include_research,
            include_shipyard=include_shipyard,
            include_home=include_home,
            return_home=False,
            priority=priority,
            research_planet_id=research_planet_id,
        )
        obs_active, obs_home = read_client_snapshot_flags(live_client)
        return sc.record_state(
            snap,
            fetched_buildings=include_buildings,
            fetched_research=include_research,
            fetched_shipyard=include_shipyard,
            fetched_home=bool(include_home and obs_home),
            observed_active_planet=obs_active,
        )

    def resolve_fleet_command_state(
        self,
        target_pid: int | None,
        *,
        is_spy: bool,
        allow_warm_hostile: bool = False,
    ) -> GameState:
        """Resolve state cheaply for fleet commands, falling back to lightweight overview read on cold start."""
        ctx = self._bridge.ctx
        sc = self._bridge.state_cache
        if is_universe_mismatch_blocked(ctx):
            raise_if_automation_blocked(ctx)
        if self._bridge.is_galaxy_scan_blocking_locked() and not self.force_refresh and ctx.last_state is not None:
            return sc.refresh_cached_economy(ctx.last_state)
        if self.dry_run or self.force_refresh:
            return self._fetch_minimal_state()
        if ctx.last_state is not None and ctx.last_snapshot_at >= 0.0:
            warm_ttl = 120.0 if is_commander_automation_request() else 15.0
            is_warm = (self.now_mono - ctx.last_snapshot_at) <= warm_ttl
            is_cross = target_pid is not None and target_pid != ctx.last_state.active_planet_id
            unconfirmed_multi = not ctx.active_planet_confirmed and len(ctx.last_state.planets) > 1
            urgent_warm = allow_warm_hostile and is_urgent_hostile_escape_command(ctx.last_state, target_pid)
            if is_warm or is_cross or unconfirmed_multi or urgent_warm or (is_spy and target_pid is None):
                return sc.refresh_cached_economy(ctx.last_state)
            return self._fetch_minimal_state()
        return self._read_cold_fleet_overview()

    def _fetch_minimal_state(self) -> GameState:
        return self.cached_or_fetch(
            include_buildings=False,
            include_research=False,
            include_shipyard=False,
            include_home=False,
            priority="interactive",
        )

    def _read_cold_fleet_overview(self) -> GameState:
        sc = self._bridge.state_cache
        live_client = self.get_client()
        call_with_optional_priority(live_client.ensure_in_game, priority="interactive")
        ov_obj: object = None
        try:
            ov_obj = call_with_optional_priority(
                live_client.read_planets_overview, refresh=False, priority="interactive"
            )
        except TypeError:
            ov_obj = None
        if not isinstance(ov_obj, GameState):
            return self._fetch_minimal_state()
        unread, account_points, account_rank = _read_menu_overlay(live_client, ov_obj)
        active_pid, obs_active, fetched_home, tutorial, speedup, speed_bonus, newbie, queues, alerts = (
            _inspect_live_frame_meta(live_client, ov_obj)
        )
        ov = replace(
            ov_obj,
            active_planet_id=active_pid or ov_obj.active_planet_id,
            unread_messages=unread,
            tutorial=tutorial,
            active_queues=queues,
            fleet_alerts=alerts,
            speedup_factor=speedup,
            speed_bonus=speed_bonus,
            newbie_protection=newbie,
            account_points=account_points,
            account_rank=account_rank,
        )
        return sc.record_state(ov, fetched_home=fetched_home, observed_active_planet=obs_active)


def _read_menu_overlay(client: GameBrowserClient, ov: GameState) -> tuple[dict[str, int], int | None, int | None]:
    unread = dict(ov.unread_messages)
    account_points = ov.account_points
    account_rank = ov.account_rank
    try:
        menu_res = client.read_menu_status()
        if isinstance(menu_res, tuple) and len(menu_res) == 3 and isinstance(menu_res[0], dict):
            unread = dict(menu_res[0])
            account_points = menu_res[1]
            account_rank = menu_res[2]
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Menu status overlay skipped during cold fleet read", exc_info=True)
    return unread, account_points, account_rank


def _inspect_live_frame_meta(
    client: GameBrowserClient,
    ov: GameState,
) -> tuple[
    int | None,
    bool,
    bool,
    TutorialStatus | None,
    float | None,
    SpeedBonusStatus | None,
    bool,
    tuple[QueueJob, ...],
    tuple[FleetAlert, ...],
]:
    planet_ids = {p.planet_id for p in ov.planets}
    active_pid: int | None = None
    obs_active, fetched_home = False, False
    tutorial, speedup, speed_bonus, newbie = ov.tutorial, ov.speedup_factor, ov.speed_bonus, ov.newbie_protection
    queues, alerts = ov.active_queues, ov.fleet_alerts
    drv = client.driver
    if drv is None:
        return active_pid, obs_active, fetched_home, tutorial, speedup, speed_bonus, newbie, queues, alerts
    try:
        with client._driver_lock:
            client._switch_frame("F_Hauptframe")
            cur_url = str(drv.execute_script("return location.href;") or "")
            cur_html = str(drv.page_source or "")
            try:
                drv.switch_to.default_content()
            except BRIDGE_RUNTIME_ERRORS:
                _LOGGER.debug("Ignoring default_content switch failure", exc_info=True)
        if "action=internalHome" in cur_url and cur_html:
            low_h = cur_html.lower()
            if (
                not is_server_rate_limit_html(cur_html)
                and "bitmeup-login" not in low_h
                and "sip-tab-universe" not in low_h
            ):
                home_orig = home_origin_coords(cur_html, ov.planets)
                home_pid, h_spd, h_newbie, h_q, h_al = parse_home_metadata(
                    cur_html,
                    origin_coords=home_orig,
                    now_ts=time.time(),
                )
                if home_pid is not None and home_pid in planet_ids:
                    active_pid = home_pid
                    obs_active = True
                tutorial = parse_tutorial_from_home(cur_html)
                speedup = h_spd
                speed_bonus = parse_speed_bonus(cur_html)
                newbie = h_newbie
                queues = h_q
                alerts = h_al
                fetched_home = True
        elif cur_html:
            sel_pid = GameBrowserClient._extract_selected_planet_id(cur_html, cur_url)
            if sel_pid is not None and sel_pid in planet_ids:
                active_pid = sel_pid
                obs_active = True
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Live frame inspection skipped during cold fleet read", exc_info=True)
    return active_pid, obs_active, fetched_home, tutorial, speedup, speed_bonus, newbie, queues, alerts


def run_browser_command(
    bridge: BrowserBridgeFacade,
    cmd: str,
    payload: Mapping[str, object],
    fn: Callable[[BrowserCommandSession], dict[str, object]],
) -> dict[str, object]:
    """Run a browser-locked command body with standardized rate-limit, anti-bot, and crash handling."""
    ctx = bridge.ctx
    ctx.raise_if_rate_limited()
    if ctx.last_state is None:
        ctx.active_planet_confirmed = False
        ctx.last_home_fetched = False
        ctx.last_home_at = None
    dry_run = bool(payload.get("dry_run", False))
    force_refresh = bool(payload.get("refresh", False))
    now_mono = time.monotonic()

    def _run_once() -> dict[str, object]:
        with contextlib.ExitStack() as stack:
            stack.enter_context(bind_bridge_bounded_wait_sink(ctx, command=cmd))
            session = BrowserCommandSession(
                bridge, cmd=cmd, dry_run=dry_run, force_refresh=force_refresh, now_mono=now_mono, stack=stack
            )
            session._abort_if_commander_paused()
            stack.enter_context(session)
            return run_with_auth_url_capture(ctx, lambda: fn(session), client_getter=lambda: session._client)

    try:
        return run_with_single_fresh_login_recovery(
            bridge, _run_once, retry_fatal_driver=(dry_run or cmd in _READONLY_LIVE_CMDS)
        )
    except AutomationPausedAbort:
        return sanitize_json_dict(build_paused_abort_response(cmd))
    except RateLimitError as exc:
        ctx.record_server_rate_limit(exc)
        if ctx.log_dir is not None:
            append_crash_debug_log(
                component="api_server.handle_command",
                event=f"rate_limit:{cmd}",
                error=exc,
                details={"command": cmd, "payload": dict(payload)},
            )
        raise
    except AntiBotChallengeError as exc:
        bridge.lifecycle.record_antibot_pause(exc)
        bridge.publish_snapshot()
        if ctx.log_dir is not None:
            append_crash_debug_log(
                component="api_server.handle_command",
                event=f"antibot_challenge:{cmd}",
                error=exc,
                details={"command": cmd, "payload": dict(payload)},
            )
        raise
    except (TwoFactorRequiredError, LoginRejectedError) as exc:
        bridge.lifecycle.record_login_pause(exc)
        bridge.publish_snapshot()
        raise
    except _CMD_CRASH_ERRORS as exc:
        if ctx.log_dir is not None and not isinstance(exc, (ApiRequestError, GalaxyScanInProgressError)):
            append_crash_debug_log(
                component="api_server.handle_command",
                event=f"command_error:{cmd}",
                error=exc,
                details={"command": cmd, "payload": dict(payload)},
            )
        raise
