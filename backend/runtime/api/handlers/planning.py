"""Planning, session verification, fleetsave plan, and tick_once API handlers."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import time

from backend.combat.cargo import plan_escape_flight
from backend.core.config import StrategyConfig, normalize_planner_mode
from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.model import GameState
from backend.planner.research_program import select_lab_planet
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.handlers._planning_views import (
    ActionGraphParams,
    PlanetViewParams,
    handle_action_graph,
    handle_buildings_eta,
    handle_combat_overview,
    parse_planner_mode_override,
    resolve_plan_fetch_flags,
    resolve_tick_once_fetch_flags,
    run_tick_once_post_syncs,
)
from backend.runtime.api.handlers._research_queue import (
    ResearchQueueParams,
    handle_research_queue,
    maybe_refresh_post_run_research,
)
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._fresh_login import (
    clear_fresh_login_attempt_latch,
    detect_and_recover_self_restart_locked,
)
from backend.runtime.bridge._gate_hygiene import (
    PostGateSyncPermit,
    build_post_gate_sync_eligibility,
    has_post_gate_deferred_syncs,
    plan_post_gate_tick_sync,
    post_gate_sync_scope,
)
from backend.runtime.bridge._helpers import (
    GalaxyScanInProgressError,
    bounded_api_str,
    parse_command_int,
    sanitize_json_dict,
)
from backend.runtime.bridge._hostile_watch import read_client_snapshot_fetch_flags, read_client_snapshot_flags
from backend.runtime.bridge._lifecycle_gates import is_post_gate_fast_resume
from backend.runtime.bridge._resume_safe import (
    complete_stale_resume_observe_tick,
    is_awaiting_fresh_post_resume_ai_plan,
    is_stale_resume_observe_only,
)
from backend.runtime.bridge._session_relogin import run_ensure_session_with_tracking
from backend.runtime.bridge._tick_sync_budget import tick_sync_budget_scope
from backend.session.auth import (
    AntiBotChallengeError,
    LoginRejectedError,
    SpaceInvasionAuthError,
    TwoFactorRequiredError,
)
from backend.session.client import RateLimitError


@dataclass(frozen=True)
class EnsureSessionParams:
    """Parameters for `ensure_session`."""


@dataclass(frozen=True)
class PlanParams:
    """Parameters for `plan`."""

    planner_mode: object = None
    refresh: object = None
    dry_run: bool = False


@dataclass(frozen=True)
class FleetsavePlanParams:
    """Parameters for `fleetsave_plan`."""

    planet_id: object = None
    fuel_reserve_spice: object = None
    target_coords: object = None
    refresh: bool = False


@dataclass(frozen=True)
class TickOnceParams:
    """Parameters for `tick_once`."""

    dry_run: bool = False


def _build_plan_response(
    bridge: BrowserBridgeFacade,
    state: GameState,
    *,
    override_cfg: StrategyConfig | None,
    serialize_with_state: bool,
) -> dict[str, object]:
    effective_cfg = override_cfg or bridge.ctx.strategy_config
    effective_mode = normalize_planner_mode(effective_cfg.planner_mode)
    disp_state = bridge.names.apply_custom_planet_names_to_state(state) or state
    actions, opt_summary = bridge.plan_with_summary(disp_state, config=override_cfg)
    gate = bridge.evaluate_ai_planner_gate_locked(disp_state, cfg=effective_cfg)
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "plan",
            "planner_mode": effective_mode,
            "effective_planner_mode": gate["effective_planner_mode"],
            "fallback_reason": gate["fallback_reason"],
            "live_ai_unlocked": gate["live_ai_unlocked"],
            "colonies_owned": gate["colonies_owned"],
            "max_planets": gate["max_planets"],
            "actions": [bridge.serialize_action(a, disp_state if serialize_with_state else None) for a in actions],
            "optimizer_summary": opt_summary,
            "stale_resume_observe_only": is_stale_resume_observe_only(bridge.ctx),
            "stale_resume_awaiting_fresh_plan": is_awaiting_fresh_post_resume_ai_plan(bridge.ctx),
        }
    )


def _cmd_ensure_session(bridge: BrowserBridgeFacade, _params: EnsureSessionParams) -> dict[str, object]:
    if bridge.is_galaxy_scan_blocking_locked():
        raise GalaxyScanInProgressError(bridge.galaxy_scan_busy_error_message())
    bridge.ctx.raise_if_rate_limited()
    fresh_mode = bool(bridge.ctx.strategy_config.browser_fresh_login_on_restart)
    try:
        recovered = detect_and_recover_self_restart_locked(
            bridge.ctx, bridge.state_cache, bridge.lifecycle, reason="self_restart"
        )
        if not recovered:
            run_ensure_session_with_tracking(
                bridge.ctx, bridge.lifecycle, fresh_mode=fresh_mode, clear_latch_fn=clear_fresh_login_attempt_latch
            )
    except AntiBotChallengeError as exc:
        bridge.lifecycle.record_antibot_pause(exc)
        bridge.publish_snapshot()
        raise
    except RateLimitError as exc:
        bridge.ctx.record_server_rate_limit(exc)
        raise
    except SpaceInvasionAuthError as exc:
        if fresh_mode or isinstance(exc, (TwoFactorRequiredError, LoginRejectedError)):
            bridge.lifecycle.record_login_pause(exc)
            bridge.publish_snapshot()
        raise
    return sanitize_json_dict({"ok": True, "command": "ensure_session", "message": "Session verified."})


def _cmd_plan(bridge: BrowserBridgeFacade, params: PlanParams) -> dict[str, object]:
    req_mode = parse_planner_mode_override(params.planner_mode)
    if params.refresh is False:
        with bridge.ctx.state_lock:
            cached = bridge.ctx.last_state
            base_cfg = bridge.ctx.strategy_config
        override_cfg = replace(base_cfg, planner_mode=req_mode) if req_mode is not None else None
        if cached is None:
            empty_state = GameState(
                universe_id=0,
                user_id=0,
                nickname="",
                timestamp=time.time(),
                planets=(),
                active_planet_id=None,
                researches={},
            )
            return _build_plan_response(bridge, empty_state, override_cfg=override_cfg, serialize_with_state=False)
        fast_state = bridge.state_cache.refresh_cached_economy(cached)
        return _build_plan_response(bridge, fast_state, override_cfg=override_cfg, serialize_with_state=False)
    override_cfg = replace(bridge.ctx.strategy_config, planner_mode=req_mode) if req_mode is not None else None

    def _run_live(session: BrowserCommandSession) -> dict[str, object]:
        fast_resume, eff_inc_b, eff_inc_h, safety_lab_pid = resolve_plan_fetch_flags(
            bridge.ctx, force_refresh=session.force_refresh, now_mono=session.now_mono
        )
        with tick_sync_budget_scope() as budget:
            state = session.cached_or_fetch(
                include_buildings=eff_inc_b,
                include_research=safety_lab_pid is not None,
                include_shipyard=False,
                include_home=eff_inc_h,
                priority="normal",
                research_planet_id=safety_lab_pid,
            )
            if (
                not fast_resume
                and not has_active_hostile_attack(state)
                and budget.run_messages(
                    bridge.ctx,
                    state,
                    lambda: bridge.sync_spio_if_unread_ex(
                        None,
                        state,
                        priority="normal",
                        get_client=session.get_client,
                        ignore_auth_error=not session.force_refresh,
                    ),
                )
                > 0
            ):
                state = bridge.state_cache.record_state(
                    state,
                    fetched_buildings=bridge.ctx.last_buildings_fetched,
                    fetched_home=False,
                    observed_active_planet=False,
                    update_snapshot_ts=False,
                )
        return _build_plan_response(bridge, state, override_cfg=override_cfg, serialize_with_state=True)

    return run_browser_command(bridge, "plan", {"refresh": bool(params.refresh), "dry_run": params.dry_run}, _run_live)


def _cmd_fleetsave_plan(bridge: BrowserBridgeFacade, params: FleetsavePlanParams) -> dict[str, object]:
    pid = parse_command_int("planet_id", params.planet_id, allow_none=True, min_val=1, max_val=2**63 - 1)
    reserve_ov = parse_command_int(
        "fuel_reserve_spice", params.fuel_reserve_spice, allow_none=True, min_val=0, max_val=10**200
    )

    def _run_live(session: BrowserCommandSession) -> dict[str, object]:
        state = session.cached_or_fetch(
            include_buildings=False, include_research=False, include_shipyard=False, include_home=False
        )
        planet = bridge.ctx.resolve_planet(state, pid)
        if params.target_coords is None:
            target_coords = ""
        elif not isinstance(params.target_coords, str):
            raise ApiRequestError("'fleetsave_plan' field 'target_coords' must be a string.")
        else:
            target_coords = params.target_coords.strip()
        if not target_coords:
            target_coords = next((p.coords for p in state.planets if p.planet_id != planet.planet_id), planet.coords)
        fuel_reserve = (
            reserve_ov if reserve_ov is not None else bridge.ctx.strategy_config.fleet_save_fuel_reserve_spice
        )
        escape = plan_escape_flight(planet, target_coords=target_coords, fuel_reserve_spice=fuel_reserve)
        return sanitize_json_dict({"ok": True, "command": "fleetsave_plan", "escape_plan": asdict(escape)})

    return run_browser_command(bridge, "fleetsave_plan", {"refresh": params.refresh}, _run_live)


def _cmd_tick_once(bridge: BrowserBridgeFacade, params: TickOnceParams) -> dict[str, object]:
    def _run_live(session: BrowserCommandSession) -> dict[str, object]:
        ctx = bridge.ctx
        fast_resume = is_post_gate_fast_resume(ctx)
        permit = (
            plan_post_gate_tick_sync(ctx, eligible_syncs=build_post_gate_sync_eligibility(ctx))
            if (not fast_resume and has_post_gate_deferred_syncs(ctx))
            else PostGateSyncPermit()
        )
        eff_inc_b, eff_inc_h, inc_r, inc_s = resolve_tick_once_fetch_flags(
            ctx, fast_resume=fast_resume, permit=permit, now_mono=session.now_mono
        )
        client = session.get_client()
        lab_hint = select_lab_planet(ctx.last_state) if (inc_r and ctx.last_state is not None) else None
        req_res_pid = int(lab_hint.planet_id) if lab_hint is not None else None
        with post_gate_sync_scope(permit), tick_sync_budget_scope() as budget:
            state = bridge.state_cache.read_snapshot(
                client,
                include_buildings=eff_inc_b,
                include_research=inc_r,
                include_shipyard=inc_s,
                include_home=eff_inc_h,
                return_home=False,
                priority="normal",
                research_planet_id=req_res_pid,
            )
            obs_active, obs_home = read_client_snapshot_flags(client)
            act_b, act_r, act_s = read_client_snapshot_fetch_flags(
                client, requested_buildings=eff_inc_b, requested_research=inc_r, requested_shipyard=inc_s
            )
            state = bridge.state_cache.record_state(
                state,
                fetched_buildings=act_b,
                fetched_research=act_r,
                fetched_shipyard=act_s,
                fetched_home=bool(eff_inc_h and obs_home),
                observed_active_planet=obs_active,
            )
            state, act_r = maybe_refresh_post_run_research(
                bridge,
                client,
                state,
                act_r=act_r,
                fast_resume=fast_resume,
                act_b=act_b,
                act_s=act_s,
                eff_inc_h=eff_inc_h,
                obs_home=obs_home,
                obs_active=obs_active,
            )
            state = run_tick_once_post_syncs(
                bridge,
                client,
                state,
                fast_resume=fast_resume,
                act_r=act_r,
                act_s=act_s,
                dry_run=params.dry_run,
                permit=permit,
                budget=budget,
            )
        actions = bridge.plan_with_context(state)
        ready = next((a for a in actions if a.executable_now), None)
        try:
            if ready is None:
                msg = (
                    f"Waiting: {bounded_api_str(actions[0].target_name, default='')} "
                    f"({bounded_api_str(actions[0].reason, default='')})"
                    if actions
                    else "No pending actions."
                )
                return sanitize_json_dict(
                    {
                        "ok": True,
                        "command": "tick_once",
                        "executed": False,
                        "dry_run": params.dry_run,
                        "message": msg,
                        "action": bridge.serialize_action(actions[0], state) if actions else None,
                        "next_action": bridge.serialize_action(actions[1], state) if len(actions) > 1 else None,
                    }
                )
            return bridge.execute_and_summarize_browser("tick_once", client, state, ready, dry_run=params.dry_run)
        finally:
            complete_stale_resume_observe_tick(ctx)

    return run_browser_command(bridge, "tick_once", {"dry_run": params.dry_run}, _run_live)


def register_planning_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register all session/planning/read-view API commands on `registry`."""
    registry.command(
        "research_queue",
        needs_browser=False,
        needs_browser_fn=lambda p: bool(p.refresh),
        mutates=False,
        summary="Return the ordered, numbered Class A/B research queue and Urplasma lab-share ledger.",
        params=ResearchQueueParams,
    )(handle_research_queue)
    registry.command(
        "ensure_session",
        needs_browser=True,
        mutates=False,
        summary="Verify Chrome debug port and logged-in SpaceInvasion game session.",
        params=EnsureSessionParams,
    )(_cmd_ensure_session)
    registry.command(
        "plan",
        needs_browser=True,
        needs_browser_fn=lambda p: p.refresh is not False,
        mutates=False,
        summary="Compute prioritized next actions for the active planner mode.",
        params=PlanParams,
    )(_cmd_plan)
    registry.command(
        "action_graph",
        needs_browser=False,
        mutates=False,
        summary="Build the Kahn dependency DAG for current or simulated strategy settings.",
        params=ActionGraphParams,
    )(handle_action_graph)
    registry.command(
        "buildings_eta",
        needs_browser=False,
        mutates=False,
        summary="Compute building upgrade ETAs and Config Optimizer goals for a planet.",
        params=PlanetViewParams,
    )(handle_buildings_eta)
    registry.command(
        "combat_overview",
        needs_browser=False,
        mutates=False,
        summary="Summarize planet fleet/defense combat strength and raid targets.",
        params=PlanetViewParams,
    )(handle_combat_overview)
    registry.command(
        "fleetsave_plan",
        needs_browser=True,
        mutates=False,
        summary="Compute an Escape Flight packing plan for a planet.",
        params=FleetsavePlanParams,
    )(_cmd_fleetsave_plan)
    registry.command(
        "tick_once",
        needs_browser=True,
        mutates=True,
        summary="Refresh live state and execute the highest-priority ready action once.",
        params=TickOnceParams,
    )(_cmd_tick_once)
