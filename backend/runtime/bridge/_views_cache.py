"""Memoized dashboard plan, static telemetry, and action-graph cache builders."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
import json
import time

from backend.combat.points import build_combat_overview, build_ranking_evolution, estimate_planet_hourly_economy
from backend.core.model import GameState, PlannedAction
from backend.planner.eta import build_buildings_eta
from backend.planner.graph import build_action_graph
from backend.planner.heuristics import plan_actions, plan_fleet_and_attack_actions
from backend.runtime.bridge._alien_status import get_alien_status
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._event_calendar import attach_combat_planner_summaries
from backend.runtime.bridge._gate_probation import (
    build_bot_control_probation_fields,
    is_ctx_gate_probation_active,
)
from backend.runtime.bridge._helpers import sanitize_finite_json, sanitize_json_dict
from backend.runtime.bridge._helpers_sig import (
    dashboard_state_sig,
    freeze_sig_tree,
    redact_action_graph_strings,
    safe_sig_eq,
    summary_without_elapsed,
    supports_kwarg,
)
from backend.runtime.bridge._space_pass import get_space_pass_status
from backend.runtime.bridge._views_health import ViewHooks, build_dashboard_embedded_health
from backend.runtime.bridge._views_telemetry import compute_current_hourly_production, count_active_builders
from backend.runtime.bridge.browser_restart import build_browser_restart_status
from backend.runtime.bridge.merchant_status import get_merchant_public_status, get_merchant_status
from backend.runtime.bridge.planet_names import PlanetNameService


def _build_plan_cache_key(
    ctx: BridgeContext,
    *,
    dash_sig: object,
    custom_names_sig: object,
    cfg_sig: object,
    eff_mode: str,
    db_tok: tuple[int, int, int] | None,
    mq_sig: object,
    now_mono: float,
    now_wall: float,
) -> tuple[object, ...]:
    with ctx.planner_jobs_lock:
        ai_job_sig = (ctx.ai_planner_job.get("run_id"), ctx.ai_planner_job.get("updated_ts"))
    scanned_vals = list(ctx.scanned_systems.values())
    scanned_sig: object = (
        (len(scanned_vals), max(scanned_vals, default=0.0))
        if db_tok is not None
        else tuple(sorted(list(ctx.scanned_systems.items())))
    )
    throttle_sig = tuple(sorted((int(pid), round(float(ts), 1)) for pid, ts in list(ctx.throttle_timestamps.items())))
    overflow_sig = tuple(sorted(int(pid) for pid in list(ctx.metal_overflow_paused_planets)))
    fleet_cd_sig = tuple(sorted(int(pid) for pid, ts in list(ctx.fleet_slot_cooldown_until.items()) if ts > now_mono))
    target_blk_sig = tuple(
        sorted((str(c), round(float(u), 1), str(r)) for c, (u, r) in list(ctx.target_blocks.items()) if u > now_wall)
    )
    ai_mem_sig = None if db_tok is not None else freeze_sig_tree(ctx.active_ai_plan_mem)
    bu_mem_sig = None if db_tok is not None else freeze_sig_tree(ctx.building_upgrade_state_mem)
    merch_pub = get_merchant_public_status(ctx, now_ts=now_wall)
    raw_sweep_ts = merch_pub.get("sweep_from_ts")
    in_sweep = (
        isinstance(raw_sweep_ts, (int, float)) and not isinstance(raw_sweep_ts, bool) and now_wall >= raw_sweep_ts
    )
    merch_sig = (
        bool(merch_pub.get("active")),
        merch_pub.get("cooldown_until_ts"),
        merch_pub.get("started_ts"),
        merch_pub.get("ends_ts_estimate"),
        in_sweep,
        freeze_sig_tree(merch_pub.get("rates")),
    )
    sp_st = get_space_pass_status(ctx, now_ts=now_wall)
    sp_sig = (
        sp_st.get("today_day_key"),
        sp_st.get("read_ts"),
        freeze_sig_tree(sp_st.get("claimed_keys")),
        freeze_sig_tree(sp_st.get("attempted_claims")),
    )
    return (
        dash_sig,
        custom_names_sig,
        cfg_sig,
        eff_mode,
        db_tok,
        mq_sig,
        ai_job_sig,
        ai_mem_sig,
        bu_mem_sig,
        merch_sig,
        sp_sig,
        scanned_sig,
        throttle_sig,
        overflow_sig,
        fleet_cd_sig,
        ctx.observed_fleet_slot_base_offset,
        tuple(sorted(list(ctx.observed_fleet_slots_by_pid.items()))),
        tuple(sorted(list(ctx.observed_fleet_slots_filled_by_pid.items()))),
        target_blk_sig,
        is_ctx_gate_probation_active(ctx, now_ts=now_wall),
        plan_actions,
        plan_fleet_and_attack_actions,
        round(float(ctx.transport_realized_utilization), 4),
    )


def resolve_cached_plan_for_dashboard(
    ctx: BridgeContext,
    hooks: ViewHooks,
    dash_state: GameState | None,
    display_state: GameState | None,
    *,
    dash_sig: object,
    custom_names_sig: object,
    cfg_sig: object,
    eff_mode: str,
    mq_pre_sig: object,
    refresh: bool,
) -> tuple[list[PlannedAction], dict[str, object] | None, bool]:
    """Compute or retrieve memoized dashboard action plan."""
    if dash_state is None:
        return [], None, False
    db_tok = ctx.db_total_changes_token()
    now_mono = time.monotonic()
    now_wall = time.time()
    plan_key = _build_plan_cache_key(
        ctx,
        dash_sig=dash_sig,
        custom_names_sig=custom_names_sig,
        cfg_sig=cfg_sig,
        eff_mode=eff_mode,
        db_tok=db_tok,
        mq_sig=mq_pre_sig,
        now_mono=now_mono,
        now_wall=now_wall,
    )
    plan_state_in = display_state if display_state is not None else dash_state
    if not refresh and ctx.dash_plan_cache_val is not None and safe_sig_eq(ctx.dash_plan_cache_key, plan_key):
        cached_acts, opt_summary, cached_early = ctx.dash_plan_cache_val
        if cached_early:
            ctx.last_early_transport_needs = {int(k): dict(v) for k, v in cached_early.items()}
            ctx.last_early_transport_needs_sig = id(plan_state_in)
        return list(cached_acts), opt_summary, True

    if hooks.on_plan_with_summary is not None:
        fn = hooks.on_plan_with_summary
        if supports_kwarg(fn, "already_enriched"):
            actions, opt_summary = fn(plan_state_in, already_enriched=True)
        elif supports_kwarg(fn, "_already_enriched"):
            actions, opt_summary = fn(plan_state_in, _already_enriched=True)
        else:
            actions, opt_summary = fn(plan_state_in)
    else:
        actions, opt_summary = (
            plan_actions(
                plan_state_in,
                config=ctx.strategy_config,
                now_ts=now_wall,
                alien_status=get_alien_status(ctx),
                merchant_status=get_merchant_status(ctx, now_ts=now_wall),
                space_pass_status=get_space_pass_status(ctx, now_ts=now_wall),
            ),
            None,
        )

    early_copy = (
        {int(k): dict(v) for k, v in ctx.last_early_transport_needs.items()}
        if ctx.last_early_transport_needs_sig == id(plan_state_in)
        else {}
    )
    post_db_tok = ctx.db_total_changes_token()
    post_mq_sig = (
        freeze_sig_tree(ctx.db.get_manual_queue(status="pending", limit=200))
        if (post_db_tok != db_tok and ctx.db is not None)
        else mq_pre_sig
    )
    ctx.dash_plan_cache_key = _build_plan_cache_key(
        ctx,
        dash_sig=dash_sig,
        custom_names_sig=custom_names_sig,
        cfg_sig=cfg_sig,
        eff_mode=eff_mode,
        db_tok=post_db_tok,
        mq_sig=post_mq_sig,
        now_mono=now_mono,
        now_wall=now_wall,
    )
    ctx.dash_plan_cache_val = (list(actions), opt_summary, early_copy)
    return list(actions), opt_summary, False


def resolve_cached_static_for_dashboard(
    ctx: BridgeContext,
    names: PlanetNameService,
    dash_state: GameState | None,
    display_state: GameState | None,
    *,
    custom_names: Mapping[str, str],
    cfg_raw: dict[str, object],
    dash_sig: object,
    cfg_sig: object,
    custom_names_sig: object,
) -> dict[str, object]:
    """Compute or load memoized static telemetry (state, ranking, buildings_eta, combat, economies)."""
    static_key = (
        dash_sig,
        cfg_sig,
        custom_names_sig,
        build_ranking_evolution,
        build_buildings_eta,
        build_combat_overview,
        estimate_planet_hourly_economy,
        attach_combat_planner_summaries,
    )
    if ctx.dash_static_cache_json is None or not safe_sig_eq(ctx.dash_static_cache_key, static_key):
        rank_samples_snap = list(ctx.rank_samples)
        ranking = build_ranking_evolution(display_state, rank_samples_snap) if display_state is not None else None
        buildings_eta = build_buildings_eta(display_state) if display_state is not None else None
        planet_economies = (
            {str(p.planet_id): estimate_planet_hourly_economy(display_state, p) for p in display_state.planets}
            if display_state is not None
            else {}
        )
        combat = (
            build_combat_overview(
                display_state,
                safety_margin=ctx.strategy_config.combat_safety_margin,
                history=rank_samples_snap,
            )
            if display_state is not None
            else None
        )
        if isinstance(combat, dict) and display_state is not None:
            attach_combat_planner_summaries(combat, display_state, ctx.strategy_config, now_ts=time.time())
        static_clean = sanitize_finite_json(
            {
                "config": cfg_raw,
                "state": (
                    names.serialize_state_with_custom_names(dash_state, display_state, custom_names)
                    if dash_state is not None
                    else None
                ),
                "buildings_eta": buildings_eta,
                "planet_economies": planet_economies,
                "current_hourly_production_base": compute_current_hourly_production(dash_state),
                "combat": combat,
                "ranking": ranking,
            }
        )
        ctx.dash_cache_state_ref = ctx.last_state
        ctx.dash_static_cache_key = static_key
        ctx.dash_static_cache_json = json.dumps(static_clean, allow_nan=False)
    loaded = json.loads(ctx.dash_static_cache_json)
    return dict(loaded) if isinstance(loaded, Mapping) else {}


def resolve_cached_action_graph_for_dashboard(
    ctx: BridgeContext,
    hooks: ViewHooks,
    dash_state: GameState | None,
    display_state: GameState | None,
    actions: list[PlannedAction],
    planner_status: Mapping[str, object],
    *,
    dash_sig: object,
    cfg_sig: object,
    custom_names_sig: object,
    eff_mode: str,
    mq_sig: object,
) -> dict[str, object]:
    """Compute or load memoized serialized plan, action graph, and building resource requests."""
    ag_opt = None
    ag_opt_sig = freeze_sig_tree(summary_without_elapsed(ag_opt))
    early_needs_map: dict[int, dict[str, object]] = (
        ctx.last_early_transport_needs
        if (
            dash_state is not None
            and planner_status.get("effective_planner_mode") == "ai_planner"
            and ctx.last_early_transport_needs_sig in (id(dash_state), id(display_state))
        )
        else {}
    )
    ai_job = planner_status.get("ai_planner_job")
    ai_run_id = ai_job.get("run_id") if isinstance(ai_job, Mapping) else None
    ag_key = (
        dash_sig,
        cfg_sig,
        custom_names_sig,
        eff_mode,
        planner_status.get("effective_planner_mode"),
        ai_run_id,
        ag_opt_sig,
        mq_sig,
        freeze_sig_tree(early_needs_map),
        tuple(actions),
        build_action_graph,
    )
    if ctx.dash_ag_cache_json is None or not safe_sig_eq(ctx.dash_ag_cache_key, ag_key):
        eff_state = display_state if display_state is not None else dash_state
        if hooks.on_serialize_action is not None:
            fn_ser = hooks.on_serialize_action
            plan_json = [fn_ser(a) for a in actions]
        else:
            plan_json = [sanitize_json_dict(asdict(a)) for a in actions]
        raw_ag = build_action_graph(
            eff_state,
            actions,
            effective_config=ctx.strategy_config,
            active_config=ctx.strategy_config,
            simulated=False,
            optimizer_summary=ag_opt,
            sanitize=False,
        )
        ag_json = sanitize_finite_json(redact_action_graph_strings(raw_ag))
        raw_reqs = (
            hooks.on_build_building_resource_requests(eff_state, actions, early_needs_map)
            if hooks.on_build_building_resource_requests is not None
            else []
        )
        ag_clean = {
            "plan": plan_json,
            "action_graph": ag_json,
            "building_resource_requests": sanitize_finite_json(raw_reqs),
        }
        ctx.dash_cache_state_ref = ctx.last_state
        ctx.dash_ag_cache_key = ag_key
        ctx.dash_ag_cache_json = json.dumps(ag_clean, allow_nan=False)
    loaded = json.loads(ctx.dash_ag_cache_json)
    return dict(loaded) if isinstance(loaded, Mapping) else {}


def build_fast_dashboard_cache_key(
    ctx: BridgeContext,
    names: PlanetNameService,
    *,
    port_open: bool,
    in_game: bool,
    rate_limited: bool,
) -> tuple[object, ...]:
    """Build a lightweight memoization key for repeated `dashboard(refresh=False)` reads."""
    with ctx.planner_jobs_lock:
        jobs_sig = (
            ctx.ai_planner_job.get("status"),
            ctx.ai_planner_job.get("run_id"),
            ctx.config_opt_job.get("status"),
            ctx.config_opt_job.get("run_id"),
        )
    now_mono, now_wall = time.monotonic(), time.time()
    return (
        ctx.db_total_changes_token(),
        dashboard_state_sig(ctx.last_state, ctx.last_state, ctx.rank_samples),
        freeze_sig_tree(asdict(ctx.strategy_config)),
        tuple(sorted(names.get_custom_planet_names_locked().items())),
        freeze_sig_tree(dict(ctx.bot_control)),
        bool(ctx.sweep_in_progress),
        port_open,
        in_game,
        rate_limited,
        ctx.last_url,
        ctx.dash_cache_state_ref is not None,
        int(now_wall // 3600),
        jobs_sig,
        len(ctx.scanned_systems),
        sum(1 for ts in list(ctx.fleet_slot_cooldown_until.values()) if ts > now_mono),
        sum(1 for u, _ in list(ctx.target_blocks.values()) if u > now_wall),
        len(ctx.metal_overflow_paused_planets),
        freeze_sig_tree(ctx.game_statistics_mem),
        bool(ctx.browser_restart.in_progress),
        ctx.browser_restart.last_attempt_ts,
        ctx.browser_restart.last_standing_save_launch_ts,
    )


def refresh_cached_dashboard_envelope(
    ctx: BridgeContext, cached_json: str, *, port_open: bool, in_game: bool
) -> dict[str, object]:
    """Return a fresh mutation-isolated copy of a memoized dashboard payload with live health/clock fields."""
    loaded = json.loads(cached_json)
    out: dict[str, object] = dict(loaded) if isinstance(loaded, Mapping) else {}
    out["health"] = sanitize_json_dict(
        build_dashboard_embedded_health(ctx, port_open=port_open, in_game=in_game, current_url=ctx.last_url)
    )
    out["bot_control"] = sanitize_finite_json({**dict(ctx.bot_control), **build_bot_control_probation_fields(ctx)})
    out["browser_restart"] = sanitize_finite_json(build_browser_restart_status(ctx, mem_only=bool(ctx.lock.locked())))
    if isinstance((raw_prod := out.get("current_hourly_production")), Mapping):
        now_ts = time.time()
        prod = dict(raw_prod)
        prod["minute_bucket"] = int(now_ts // 60) * 60
        prod["recorded_at"] = round(now_ts, 3)
        prod["active_builders"] = count_active_builders(ctx.last_state, now_ts=now_ts)
        out["current_hourly_production"] = prod
    ctx.last_dashboard_payload = out
    return out
