"""Action-graph, buildings-ETA, and combat-overview view handlers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from backend.combat.points import build_combat_overview
from backend.core.config import normalize_planner_mode
from backend.core.hostile_fast import has_active_hostile_attack, has_docked_hostile_escape_target
from backend.core.model import GameState
from backend.core.research_queue_state import is_research_slot_busy
from backend.planner.eta import build_buildings_eta
from backend.planner.graph import build_action_graph, merge_strategy_config_overrides
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._context_init import BridgeConstants
from backend.runtime.bridge._event_calendar import attach_combat_planner_summaries
from backend.runtime.bridge._gate_hygiene import (
    PostGateSyncPermit,
    consume_post_gate_tick_sync,
    is_post_gate_sync_allowed,
)
from backend.runtime.bridge._helpers import parse_command_int, redact_api_payload, sanitize_json_dict
from backend.runtime.bridge._helpers_sig import redact_action_graph_strings
from backend.runtime.bridge._helpers_validation import validate_config_patch
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge._lifecycle_gates import can_use_fast_resume_planets_only, is_post_gate_fast_resume
from backend.runtime.bridge._lock_hold_meter import browser_lock_context
from backend.runtime.bridge._space_pass import sync_space_pass_if_due
from backend.runtime.bridge._state_freshness import (
    should_fetch_expired_research,
    should_fetch_home_page,
    should_fetch_planet_buildings,
    should_fetch_safety_research,
)
from backend.runtime.bridge._tick_sync_budget import TickSyncBudget
from backend.runtime.bridge.teleporter_status import sync_teleporter_status_if_due
from backend.session.client import GameBrowserClient


@dataclass(frozen=True)
class ActionGraphParams:
    """Parameters for `action_graph`."""

    config: object = None
    planner_mode: object = None
    simulated: object = None
    planet_id: object = None
    refresh: object = False


@dataclass(frozen=True)
class PlanetViewParams:
    """Parameters for `buildings_eta` and `combat_overview`."""

    planet_id: object = None
    refresh: bool = False


def parse_planner_mode_override(raw_mode: object) -> str | None:
    """Strictly validate an optional `planner_mode` override string."""
    if raw_mode is None:
        return None
    if not isinstance(raw_mode, str) or not raw_mode.strip():
        raise ApiRequestError("'planner_mode' override must be a non-empty string ('priority' or 'ai_planner').")
    try:
        return str(normalize_planner_mode(raw_mode, strict=True))
    except ValueError as exc:
        raise ApiRequestError(str(redact_api_payload(exc))) from exc


def handle_action_graph(bridge: BrowserBridgeFacade, params: ActionGraphParams) -> dict[str, object]:
    """Handle `action_graph` using cached state when `refresh=False` and Chrome only when `refresh=True`."""
    raw_ag_cfg = params.config
    if raw_ag_cfg is not None:
        if not isinstance(raw_ag_cfg, Mapping):
            raise ApiRequestError("'action_graph' field 'config' must be a dictionary.")
        validate_config_patch(raw_ag_cfg)
    ag_req_mode = parse_planner_mode_override(params.planner_mode)
    has_overrides = bool(raw_ag_cfg) or (ag_req_mode is not None)
    if params.simulated is not None:
        if not isinstance(params.simulated, bool):
            raise ApiRequestError("'action_graph' field 'simulated' must be a boolean.")
        ag_simulated = params.simulated
    else:
        ag_simulated = has_overrides
    ag_pid = parse_command_int("planet_id", params.planet_id, allow_none=True, min_val=1, max_val=2**63 - 1)
    if params.refresh is not None and not isinstance(params.refresh, bool):
        raise ApiRequestError("'action_graph' field 'refresh' must be a boolean.")
    if not bool(params.refresh):
        return _cached_action_graph(
            bridge,
            raw_ag_cfg=raw_ag_cfg if isinstance(raw_ag_cfg, Mapping) else None,
            ag_req_mode=ag_req_mode,
            ag_simulated=ag_simulated,
            has_overrides=has_overrides,
            ag_pid=ag_pid,
        )

    def _run_refresh(session: BrowserCommandSession) -> dict[str, object]:
        effective_cfg, _ = merge_strategy_config_overrides(
            bridge.ctx.strategy_config,
            raw_ag_cfg if isinstance(raw_ag_cfg, Mapping) else None,
            planner_mode_override=ag_req_mode,
        )
        state = session.cached_or_fetch(
            include_buildings=True, include_research=False, include_shipyard=False, priority="normal"
        )
        custom_names = bridge.names.get_custom_planet_names_locked()
        disp_state = bridge.names.apply_custom_planet_names_to_state(state, custom_names) or state
        if ag_pid is not None:
            bridge.ctx.resolve_planet(disp_state, ag_pid)
        actions, ag_opt_summary = bridge.plan_with_summary_ex(
            disp_state, config=effective_cfg, record_summary=(not ag_simulated and not has_overrides)
        )
        graph_obj = build_action_graph(
            disp_state,
            actions,
            effective_config=effective_cfg,
            active_config=bridge.ctx.strategy_config,
            simulated=ag_simulated,
            optimizer_summary=ag_opt_summary,
            planet_filter=ag_pid,
        )
        return sanitize_json_dict(
            {"ok": True, "command": "action_graph", "action_graph": graph_obj, "custom_planet_names": custom_names}
        )

    with browser_lock_context("action_graph"), bridge.ctx.tracked_browser_lock:
        return run_browser_command(bridge, "action_graph", {"refresh": True}, _run_refresh)


def _cached_action_graph(
    bridge: BrowserBridgeFacade,
    *,
    raw_ag_cfg: Mapping[str, object] | None,
    ag_req_mode: str | None,
    ag_simulated: bool,
    has_overrides: bool,
    ag_pid: int | None,
) -> dict[str, object]:
    with bridge.ctx.state_lock:
        effective_cfg, _ = merge_strategy_config_overrides(
            bridge.ctx.strategy_config, raw_ag_cfg, planner_mode_override=ag_req_mode
        )
        custom_names = bridge.names.get_custom_planet_names_locked()
        raw_state = bridge.attach_raid_stats(bridge.ctx.last_state) if bridge.ctx.last_state is not None else None
        ag_state = bridge.names.apply_custom_planet_names_to_state(raw_state, custom_names) if raw_state else None
        if ag_state is not None and ag_pid is not None:
            bridge.ctx.resolve_planet(ag_state, ag_pid)
        if ag_state is not None:
            ag_actions, ag_opt_summary = bridge.plan_with_summary_ex(
                ag_state,
                config=effective_cfg,
                record_summary=(not ag_simulated and not has_overrides),
                already_enriched=True,
            )
        else:
            ag_actions, ag_opt_summary = [], None
        graph_obj = redact_action_graph_strings(
            build_action_graph(
                ag_state,
                ag_actions,
                effective_config=effective_cfg,
                active_config=bridge.ctx.strategy_config,
                simulated=ag_simulated,
                optimizer_summary=ag_opt_summary,
                planet_filter=ag_pid,
                sanitize=False,
            )
        )
        return sanitize_json_dict(
            {"ok": True, "command": "action_graph", "action_graph": graph_obj, "custom_planet_names": custom_names}
        )


def handle_buildings_eta(bridge: BrowserBridgeFacade, params: PlanetViewParams) -> dict[str, object]:
    """Handle `buildings_eta` from cache when warm or live browser when `refresh=True`."""
    pid = parse_command_int("planet_id", params.planet_id, allow_none=True, min_val=1, max_val=2**63 - 1)
    if not params.refresh and bridge.ctx.last_state is not None:
        with bridge.ctx.state_lock:
            disp_st = bridge.names.apply_custom_planet_names_to_state(bridge.ctx.last_state) or bridge.ctx.last_state
            planet = bridge.ctx.resolve_planet(disp_st, pid) if pid is not None else disp_st.active_planet()
            eta_payload = build_buildings_eta(disp_st, planet)
            co_goals = bridge.get_config_optimizer_building_goals_locked()
            if isinstance(eta_payload, dict):
                eta_payload["config_optimizer_goals"] = co_goals
            return sanitize_json_dict(
                {
                    "ok": True,
                    "command": "buildings_eta",
                    "buildings_eta": eta_payload,
                    "config_optimizer_goals": co_goals,
                }
            )

    def _run_live(session: BrowserCommandSession) -> dict[str, object]:
        state = session.cached_or_fetch(
            include_buildings=True, include_research=False, include_shipyard=False, priority="normal"
        )
        disp_st = bridge.names.apply_custom_planet_names_to_state(state) or state
        planet = bridge.ctx.resolve_planet(disp_st, pid) if pid is not None else disp_st.active_planet()
        eta_payload = build_buildings_eta(disp_st, planet)
        co_goals = bridge.get_config_optimizer_building_goals_locked()
        if isinstance(eta_payload, dict):
            eta_payload["config_optimizer_goals"] = co_goals
        return sanitize_json_dict(
            {
                "ok": True,
                "command": "buildings_eta",
                "buildings_eta": eta_payload,
                "config_optimizer_goals": co_goals,
            }
        )

    with browser_lock_context("buildings_eta"), bridge.ctx.tracked_browser_lock:
        return run_browser_command(bridge, "buildings_eta", {"refresh": params.refresh}, _run_live)


def handle_combat_overview(bridge: BrowserBridgeFacade, params: PlanetViewParams) -> dict[str, object]:
    """Handle `combat_overview` from cache when warm or live browser when `refresh=True`."""
    pid = parse_command_int("planet_id", params.planet_id, allow_none=True, min_val=1, max_val=2**63 - 1)
    if not params.refresh and bridge.ctx.last_state is not None:
        with bridge.ctx.state_lock:
            raw_st = bridge.attach_raid_stats(bridge.ctx.last_state)
            disp_st = bridge.names.apply_custom_planet_names_to_state(raw_st) or raw_st
            planet = bridge.ctx.resolve_planet(disp_st, pid) if pid is not None else disp_st.active_planet()
            combat = build_combat_overview(
                disp_st,
                planet,
                safety_margin=bridge.ctx.strategy_config.combat_safety_margin,
                history=bridge.ctx.rank_samples,
            )
            if isinstance(combat, dict):
                attach_combat_planner_summaries(combat, disp_st, bridge.ctx.strategy_config)
            return sanitize_json_dict({"ok": True, "command": "combat_overview", "combat": combat})

    def _run_live(session: BrowserCommandSession) -> dict[str, object]:
        state = bridge.attach_raid_stats(
            session.cached_or_fetch(
                include_buildings=False, include_research=False, include_shipyard=True, priority="normal"
            )
        )
        disp_st = bridge.names.apply_custom_planet_names_to_state(state) or state
        planet = bridge.ctx.resolve_planet(disp_st, pid) if pid is not None else disp_st.active_planet()
        combat = build_combat_overview(
            disp_st,
            planet,
            safety_margin=bridge.ctx.strategy_config.combat_safety_margin,
            history=bridge.ctx.rank_samples,
        )
        if isinstance(combat, dict):
            attach_combat_planner_summaries(combat, disp_st, bridge.ctx.strategy_config)
        return sanitize_json_dict({"ok": True, "command": "combat_overview", "combat": combat})

    with browser_lock_context("combat_overview"), bridge.ctx.tracked_browser_lock:
        return run_browser_command(bridge, "combat_overview", {"refresh": params.refresh}, _run_live)


def resolve_plan_fetch_flags(
    ctx: BridgeContext,
    *,
    force_refresh: bool,
    now_mono: float,
) -> tuple[bool, bool, bool, int | None]:
    """Return `(fast_resume, inc_buildings, inc_home, safety_research_pid)` for `plan`."""
    fast_resume = is_post_gate_fast_resume(ctx)
    from backend.runtime.bridge._resume_safe import is_stale_resume_observe_only

    if is_stale_resume_observe_only(ctx, now_mono=now_mono) and not force_refresh:
        return fast_resume, False, should_fetch_home_page(ctx, now_mono=now_mono), None
    planets_only = fast_resume and not force_refresh and can_use_fast_resume_planets_only(ctx)
    hostile_docked = (
        not force_refresh and ctx.last_state is not None and has_docked_hostile_escape_target(ctx.last_state)
    )
    inc_b = (
        False
        if (planets_only or hostile_docked)
        else (True if force_refresh else should_fetch_planet_buildings(ctx, include_buildings=True, now_mono=now_mono))
    )
    inc_h = False if planets_only else (True if force_refresh else should_fetch_home_page(ctx, now_mono=now_mono))
    safety_pid = (
        None
        if (planets_only or hostile_docked)
        else (
            should_fetch_safety_research(ctx, now_mono=now_mono)
            or should_fetch_expired_research(ctx, now_mono=now_mono)
        )
    )
    return fast_resume, inc_b, inc_h, safety_pid


def resolve_tick_once_fetch_flags(
    ctx: BridgeContext,
    *,
    fast_resume: bool,
    permit: PostGateSyncPermit,
    now_mono: float,
) -> tuple[bool, bool, bool, bool]:
    """Return `(inc_buildings, inc_home, inc_research, inc_shipyard)` for `tick_once`."""
    from backend.runtime.bridge._resume_safe import is_stale_resume_observe_only

    if is_stale_resume_observe_only(ctx, now_mono=now_mono):
        return False, should_fetch_home_page(ctx, now_mono=now_mono), False, False
    planets_only = fast_resume and can_use_fast_resume_planets_only(ctx)
    hostile_docked = ctx.last_state is not None and has_docked_hostile_escape_target(ctx.last_state)
    inc_b = (
        False
        if (planets_only or hostile_docked)
        else should_fetch_planet_buildings(ctx, include_buildings=True, now_mono=now_mono)
    )
    inc_h = False if planets_only else should_fetch_home_page(ctx, now_mono=now_mono)
    res_busy_cached = ctx.last_state is not None and is_research_slot_busy(
        ctx.last_state, now_ts=resolve_bridge_now_wall(ctx, ctx.last_state)
    )
    exp_res_due = should_fetch_expired_research(ctx, now_mono=now_mono) is not None
    stale_idle_res = (
        ctx.strategy_config.allow_research and (ctx.research_offers_stale or exp_res_due) and not res_busy_cached
    )
    inc_r = (
        False
        if (fast_resume or hostile_docked)
        else (
            permit.allowed_sync == "research"
            if permit.active
            else (
                stale_idle_res
                or ctx.last_research_sync_at <= 0.0
                or (now_mono - ctx.last_research_sync_at) >= BridgeConstants.RESEARCH_SYNC_TTL_S
            )
        )
    )
    inc_s = (
        False if (fast_resume or hostile_docked) else (permit.allowed_sync == "shipyard" if permit.active else False)
    )
    return inc_b, inc_h, inc_r, inc_s


def run_tick_once_post_syncs(
    bridge: BrowserBridgeFacade,
    client: GameBrowserClient,
    state: GameState,
    *,
    fast_resume: bool,
    act_r: bool,
    act_s: bool,
    dry_run: bool,
    permit: PostGateSyncPermit,
    budget: TickSyncBudget,
) -> GameState:
    """Run budgeted post-snapshot spio/panel syncs for `tick_once`, skipping when hostile."""
    ctx = bridge.ctx
    if fast_resume or has_active_hostile_attack(state):
        return state
    if budget.run_messages(ctx, state, lambda: bridge.sync_spio_if_unread(client, state, priority="normal")) > 0:
        state = bridge.state_cache.record_state(
            state,
            fetched_buildings=ctx.last_buildings_fetched,
            fetched_research=act_r,
            fetched_shipyard=act_s,
            fetched_home=False,
            observed_active_planet=False,
            update_snapshot_ts=False,
        )
    if not dry_run and not has_active_hostile_attack(state):
        from backend.runtime.bridge._stacking_check import sync_stacking_check_if_due
        from backend.runtime.bridge.specialization import sync_specialization_if_due

        sp_read = bool(
            is_post_gate_sync_allowed("space_pass")
            and budget.run_panel(
                ctx,
                state,
                lambda: sync_space_pass_if_due(ctx, client, priority="normal"),
                counts_toward_panel_cap=False,
            )
        )
        spec_read = budget.run_panel(
            ctx, state, lambda: sync_specialization_if_due(ctx, client, state, priority="normal")
        )
        tp_read = bool(
            is_post_gate_sync_allowed("teleporter")
            and budget.run_panel(
                ctx, state, lambda: sync_teleporter_status_if_due(ctx, client, state, priority="normal")
            )
        )
        stack_read = budget.run_panel(
            ctx,
            state,
            lambda: sync_stacking_check_if_due(ctx, client, state, priority="normal"),
            counts_toward_panel_cap=False,
        )
        if sp_read or spec_read or tp_read or stack_read:
            bridge.publish_snapshot()
    if permit.active:
        consume_post_gate_tick_sync(ctx, permit)
        bridge.lifecycle.persist_runtime_state()
    return state
