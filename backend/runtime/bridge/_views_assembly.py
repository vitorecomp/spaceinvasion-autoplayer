"""Full dashboard payload assembly and Phase 4.2/4.3 snapshot section extraction."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
import time

from backend.core.catalog.json_sanitize import PreSanitizedJsonDict
from backend.core.config import normalize_planner_mode
from backend.core.model import GameState
from backend.planner._save_cargo import summarize_hub_pad_reserve
from backend.planner.starbase_program import summarize_starbases
from backend.runtime.bridge._alien_status import get_alien_status
from backend.runtime.bridge._boost_prep import get_boost_prep_dashboard_summary
from backend.runtime.bridge._christmas_state import get_christmas_event_status
from backend.runtime.bridge._commander_flow import get_commander_flow_summary
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._event_calendar import assemble_dashboard_event_statuses, attach_combat_planner_summaries
from backend.runtime.bridge._gate_probation import build_bot_control_probation_fields
from backend.runtime.bridge._helpers import SERVER_BOOT_ID, sanitize_finite_json, sanitize_json_dict
from backend.runtime.bridge._helpers_sig import compute_ui_assets_state, dashboard_state_sig, freeze_sig_tree
from backend.runtime.bridge._hostile_history import get_hostile_attack_history
from backend.runtime.bridge._ledgers_universe import get_universe_status
from backend.runtime.bridge._lifecycle_gates import get_latest_gate_event, sync_gate_resuming_state
from backend.runtime.bridge._research_queue_view import build_research_queue_list
from backend.runtime.bridge._shop_purchase_counts import enrich_christmas_offers_with_purchases
from backend.runtime.bridge._space_pass import get_space_pass_status
from backend.runtime.bridge._space_pass_hold import attach_space_pass_claim_hold
from backend.runtime.bridge._views_cache import (
    resolve_cached_action_graph_for_dashboard,
    resolve_cached_plan_for_dashboard,
    resolve_cached_static_for_dashboard,
)
from backend.runtime.bridge._views_health import ViewHooks, build_dashboard_embedded_health
from backend.runtime.bridge._views_telemetry import (
    build_planner_status_for_dashboard,
    compute_current_hourly_production,
    count_active_builders,
    get_db_summary_cached,
    get_hourly_production_history_for_dashboard,
    get_loot_recycle_for_dashboard,
)
from backend.runtime.bridge.browser_restart import build_browser_restart_status
from backend.runtime.bridge.lifecycle import BridgeLifecycleService
from backend.runtime.bridge.merchant_status import get_merchant_public_status
from backend.runtime.bridge.operator_alerts import get_operator_alerts_status
from backend.runtime.bridge.planet_names import PlanetNameService
from backend.runtime.bridge.specialization import get_specialization_dashboard_status
from backend.runtime.bridge.state_cache import StateCacheService
from backend.runtime.bridge.teleporter_status import get_teleporter_status
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked
from backend.runtime.bridge.urplasma_status import get_urplasma_dashboard_status

_SNAPSHOT_SECTION_KEYS: tuple[str, ...] = tuple(
    (
        "state config plan action_graph building_resource_requests manual_queue notifications transmitter_status "
        "building_upgrades synth_status universe_status urplasma game_statistics starbases pad_reserve "
        "space_pass_status specialization christmas_event advent_calendar gold_shop merchant_status teleporter "
        "operator_alerts latest_gate galaxy_sweep hostile_attack_history universe_research_max "
        "current_hourly_production loot_recycle_summary optimizer_summary config_optimizer_goals "
        "buildings_eta planet_economies furnace_toggles_24h commander_flow combat ranking db_summary "
        "planner_status custom_planet_names browser_restart boost_prep research_queue"
    ).split()
)


def _resolve_hook_or_mem(
    hook: Callable[[], dict[str, object] | None] | None,
    mem: Mapping[str, object] | None,
    *,
    allow_none: bool = False,
) -> dict[str, object] | None:
    if hook is not None:
        return hook()
    return dict(mem) if isinstance(mem, Mapping) else (None if allow_none else {})


def _assemble_dashboard_envelope(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    lifecycle: BridgeLifecycleService,
    hooks: ViewHooks,
    dash_state: GameState | None,
    *,
    custom_names: Mapping[str, str],
    eff_mode: str,
    planner_status: Mapping[str, object],
    manual_queue_pending: list[dict[str, object]],
    port_open: bool,
    in_game: bool,
    current_url: object,
) -> dict[str, object]:
    tm_status = _resolve_hook_or_mem(hooks.on_get_transmitter_status, ctx.transmitter_state_mem)
    bu_status = _resolve_hook_or_mem(hooks.on_get_building_upgrade_status, ctx.building_upgrade_state_mem)
    synth_status = _resolve_hook_or_mem(hooks.on_get_synth_status, ctx.synth_state_mem)
    game_stats = _resolve_hook_or_mem(hooks.on_get_game_statistics, ctx.game_statistics_mem, allow_none=True)
    sw_state = _resolve_hook_or_mem(hooks.on_get_galaxy_sweep_state, ctx.galaxy_sweep_mem)
    ai_rec = _resolve_hook_or_mem(hooks.on_get_active_ai_planner, ctx.active_ai_cache, allow_none=True)
    raw_ai_sum = ai_rec.get("summary") if isinstance(ai_rec, Mapping) else None
    ai_sum = raw_ai_sum if isinstance(raw_ai_sum, Mapping) else None
    m_pub_status = get_merchant_public_status(ctx)
    sp_status = get_space_pass_status(ctx)
    attach_space_pass_claim_hold(ctx, dash_state, ai_rec=ai_rec, merchant_status=m_pub_status, sp_status=sp_status)
    sync_gate_resuming_state(ctx)
    health = build_dashboard_embedded_health(ctx, port_open=port_open, in_game=in_game, current_url=current_url)
    bp_summary = get_boost_prep_dashboard_summary(ctx, dash_state)
    envelope: dict[str, object] = {
        "ok": True,
        "server_boot_id": SERVER_BOOT_ID,
        "health": health,
        "bot_control": {**dict(ctx.bot_control), **build_bot_control_probation_fields(ctx)},
        "custom_planet_names": dict(custom_names),
        "planner_mode": eff_mode,
        "effective_planner_mode": planner_status["effective_planner_mode"],
        "fallback_reason": planner_status["fallback_reason"],
        "live_ai_unlocked": planner_status["live_ai_unlocked"],
        "planner_status": planner_status,
        "optimizer_summary": None,
        "manual_queue": manual_queue_pending,
        "notifications": lifecycle.get_notifications_summary_locked(),
        "transmitter_status": tm_status,
        "building_upgrades": bu_status,
        "synth_status": synth_status,
        "universe_status": get_universe_status(ctx),
        "urplasma": get_urplasma_dashboard_status(ctx, dash_state, space_pass_status=sp_status),
        "research_queue": build_research_queue_list(ctx, dash_state),
        "alien_status": get_alien_status(ctx),
        "merchant_status": m_pub_status,
        "game_statistics": game_stats,
        "starbases": summarize_starbases(dash_state, ctx.strategy_config, ai_planner_summary=ai_sum),
        "space_pass_status": sp_status,
        "specialization": get_specialization_dashboard_status(ctx),
        "christmas_event": enrich_christmas_offers_with_purchases(ctx, get_christmas_event_status(ctx)),
        **assemble_dashboard_event_statuses(ctx),
        "teleporter": get_teleporter_status(ctx),
        "operator_alerts": get_operator_alerts_status(ctx),
        "browser_restart": build_browser_restart_status(ctx, mem_only=bool(ctx.lock.locked()), latch_if_blocked=False),
        "galaxy_sweep": sw_state,
        "universe_research_max": state_cache.get_universe_research_max_locked(dash_state),
        "novnc_url": ctx.novnc_url,
    }
    if bp_summary is not None:
        envelope["boost_prep"] = bp_summary
    return sanitize_json_dict(envelope)


def _assemble_dashboard_result(
    ctx: BridgeContext,
    hooks: ViewHooks,
    *,
    envelope: Mapping[str, object],
    static_val: Mapping[str, object],
    ag_val: Mapping[str, object],
    hourly_prod_hist: list[dict[str, object]],
    current_hourly_prod: dict[str, object],
    loot_rec: Mapping[str, object],
    db_summary_clean: dict[str, object] | None,
    pad_reserve: Mapping[str, object] | None = None,
) -> dict[str, object]:
    ui_assets_clean = sanitize_json_dict(compute_ui_assets_state())
    co_goals_raw = hooks.on_get_co_building_goals() if hooks.on_get_co_building_goals is not None else None
    toggles_raw = hooks.on_get_furnace_toggles_24h() if hooks.on_get_furnace_toggles_24h is not None else {}
    toggles_24h = {str(int(k)): max(0, int(v)) for k, v in sorted(toggles_raw.items()) if int(k) > 0 and int(v) > 0}
    raw_econ = static_val.get("planet_economies", {})
    econ_src = raw_econ if isinstance(raw_econ, Mapping) else {}
    planet_economies = {
        str(k): {**dict(v), "furnace_toggles_24h": toggles_24h.get(str(k), 0)}
        for k, v in econ_src.items()
        if isinstance(v, Mapping)
    }
    res: dict[str, object] = {
        **envelope,
        **ui_assets_clean,
        "config": static_val.get("config"),
        "state": static_val.get("state"),
        "plan": ag_val.get("plan", []),
        "action_graph": ag_val.get("action_graph"),
        "building_resource_requests": ag_val.get("building_resource_requests", []),
        "commander_flow": get_commander_flow_summary(ctx),
        "latest_gate": get_latest_gate_event(ctx),
        "hourly_production_history": hourly_prod_hist,
        "current_hourly_production": current_hourly_prod,
        "loot_recycle_history": loot_rec.get("history", []),
        "loot_recycle_summary": loot_rec.get("summary", {}),
        "config_optimizer_goals": sanitize_finite_json(co_goals_raw),
        "buildings_eta": static_val.get("buildings_eta"),
        "planet_economies": planet_economies,
        "furnace_toggles_24h": toggles_24h,
        "combat": static_val.get("combat"),
        "ranking": static_val.get("ranking"),
        "db_summary": db_summary_clean,
        "db_backend": ctx.build_db_backend_status(include_ping=False),
    }
    if pad_reserve is not None:
        res["pad_reserve"] = dict(pad_reserve)
    if hostile_history := get_hostile_attack_history(ctx, ctx.last_state):
        res["hostile_attack_history"] = hostile_history
    return res


def _compute_live_hourly_prod(static_val: Mapping[str, object], dash_state: GameState | None) -> dict[str, object]:
    now_ts = time.time()
    cur_base = static_val.get("current_hourly_production_base")
    if isinstance(cur_base, Mapping):
        out: dict[str, object] = dict(cur_base)
        out["minute_bucket"] = int(now_ts // 60) * 60
        out["recorded_at"] = round(now_ts, 3)
        out["active_builders"] = count_active_builders(dash_state, now_ts=now_ts)
        return out
    return compute_current_hourly_production(dash_state, now_ts=now_ts)


def _sync_plan_cache_db_token(ctx: BridgeContext, dash_state: GameState | None, plan_cache_hit: bool) -> None:
    cached_key = ctx.dash_plan_cache_key
    if dash_state is not None and not plan_cache_hit and isinstance(cached_key, tuple) and len(cached_key) >= 5:
        final_db_tok = ctx.db_total_changes_token()
        if cached_key[4] != final_db_tok and ctx.dash_plan_cache_key is cached_key:
            ctx.dash_plan_cache_key = cached_key[:4] + (final_db_tok,) + cached_key[5:]


_DerivedSections = tuple[
    dict[str, object], dict[str, object], dict[str, object], list[dict[str, object]], bool, dict[str, object] | None
]


def _resolve_dashboard_derived_sections(
    ctx: BridgeContext,
    names: PlanetNameService,
    hooks: ViewHooks,
    dash_state: GameState | None,
    display_state: GameState | None,
    *,
    custom_names: Mapping[str, str],
    eff_mode: str,
    refresh: bool,
) -> _DerivedSections:
    custom_names_sig = tuple(sorted(custom_names.items()))
    dash_sig = dashboard_state_sig(ctx.last_state, dash_state, ctx.rank_samples)
    cfg_raw: dict[str, object] = asdict(ctx.strategy_config)
    cfg_sig = freeze_sig_tree(cfg_raw)
    mq_pre = ctx.db.get_manual_queue(status="pending", limit=200) if ctx.db is not None else []
    mq_pre_sig = freeze_sig_tree(mq_pre)

    actions, _opt_summary, plan_cache_hit = resolve_cached_plan_for_dashboard(
        ctx,
        hooks,
        dash_state,
        display_state,
        dash_sig=dash_sig,
        custom_names_sig=custom_names_sig,
        cfg_sig=cfg_sig,
        eff_mode=eff_mode,
        mq_pre_sig=mq_pre_sig,
        refresh=refresh,
    )
    static_val = resolve_cached_static_for_dashboard(
        ctx,
        names,
        dash_state,
        display_state,
        custom_names=custom_names,
        cfg_raw=cfg_raw,
        dash_sig=dash_sig,
        cfg_sig=cfg_sig,
        custom_names_sig=custom_names_sig,
    )
    combat_obj = static_val.get("combat")
    if isinstance(combat_obj, dict) and display_state is not None:
        attach_combat_planner_summaries(
            combat_obj, display_state, ctx.strategy_config, actions=actions, include_raid_cargo=False
        )
    planner_status = build_planner_status_for_dashboard(ctx, hooks, dash_state)
    manual_queue_pending = (
        mq_pre
        if plan_cache_hit
        else (ctx.db.get_manual_queue(status="pending", limit=200) if ctx.db is not None else [])
    )
    ag_val = resolve_cached_action_graph_for_dashboard(
        ctx,
        hooks,
        dash_state,
        display_state,
        actions,
        planner_status,
        dash_sig=dash_sig,
        cfg_sig=cfg_sig,
        custom_names_sig=custom_names_sig,
        eff_mode=eff_mode,
        mq_sig=mq_pre_sig if plan_cache_hit else freeze_sig_tree(manual_queue_pending),
    )
    pad_reserve = summarize_hub_pad_reserve(dash_state, actions, ctx.strategy_config, manual_queue=manual_queue_pending)
    return static_val, planner_status, ag_val, manual_queue_pending, plan_cache_hit, pad_reserve


def build_dashboard_payload_from_state(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    names: PlanetNameService,
    lifecycle: BridgeLifecycleService,
    hooks: ViewHooks,
    *,
    refresh: bool,
    port_open: bool,
    in_game: bool,
    current_url: object,
) -> dict[str, object]:
    """Assemble the complete 36-key legacy dashboard payload from current `ctx` state."""
    dash_state = (
        hooks.on_attach_raid_stats(ctx.last_state)
        if (ctx.last_state is not None and hooks.on_attach_raid_stats is not None)
        else ctx.last_state
    )
    if (
        refresh
        and dash_state is not None
        and hooks.on_record_hourly_production is not None
        and not is_universe_mismatch_blocked(ctx)
    ):
        hooks.on_record_hourly_production(dash_state)
    custom_names = names.get_custom_planet_names_locked()
    display_state = (
        names.apply_custom_planet_names_to_state(dash_state, custom_names) if dash_state is not None else None
    )
    eff_mode = normalize_planner_mode(ctx.strategy_config.planner_mode)
    static_val, planner_status, ag_val, manual_queue_pending, plan_cache_hit, pad_reserve = (
        _resolve_dashboard_derived_sections(
            ctx, names, hooks, dash_state, display_state, custom_names=custom_names, eff_mode=eff_mode, refresh=refresh
        )
    )
    envelope = _assemble_dashboard_envelope(
        ctx,
        state_cache,
        lifecycle,
        hooks,
        dash_state,
        custom_names=custom_names,
        eff_mode=eff_mode,
        planner_status=planner_status,
        manual_queue_pending=manual_queue_pending,
        port_open=port_open,
        in_game=in_game,
        current_url=current_url,
    )
    result = _assemble_dashboard_result(
        ctx,
        hooks,
        envelope=envelope,
        static_val=static_val,
        ag_val=ag_val,
        hourly_prod_hist=get_hourly_production_history_for_dashboard(ctx, hooks, limit=1440),
        current_hourly_prod=_compute_live_hourly_prod(static_val, dash_state),
        loot_rec=get_loot_recycle_for_dashboard(ctx, hooks, hours=24),
        db_summary_clean=get_db_summary_cached(ctx),
        pad_reserve=pad_reserve,
    )
    _sync_plan_cache_db_token(ctx, dash_state, plan_cache_hit)
    ctx.last_dashboard_payload = result
    return result


_UI_META_KEYS: tuple[str, ...] = tuple(
    "server_boot_id ui_version code_version css_version planner_mode effective_planner_mode "
    "fallback_reason live_ai_unlocked novnc_url".split()
)


def _extract_mapping_rows(raw: object) -> list[Mapping[str, object]]:
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return [r for r in raw if isinstance(r, Mapping)]
    return []


def extract_snapshot_sections(
    dash_payload: Mapping[str, object],
) -> tuple[dict[str, object], list[Mapping[str, object]], list[Mapping[str, object]]]:
    """Partition a full dashboard dict into named sections plus incremental time-series rows."""
    sections: dict[str, object] = {k: dash_payload[k] for k in _SNAPSHOT_SECTION_KEYS if k in dash_payload}
    sections["ui_meta"] = {k: dash_payload.get(k) for k in _UI_META_KEYS}
    return (
        sections,
        _extract_mapping_rows(dash_payload.get("hourly_production_history")),
        _extract_mapping_rows(dash_payload.get("loot_recycle_history")),
    )


def build_busy_dashboard_overlay(ctx: BridgeContext, base: Mapping[str, object]) -> PreSanitizedJsonDict:
    """Build lock-free busy `/dashboard` response preserving already-sanitized published sections."""
    return PreSanitizedJsonDict(
        {
            **base,
            "bot_control": sanitize_finite_json(
                {**dict(ctx.bot_control), **build_bot_control_probation_fields(ctx, mem_only=True)}
            ),
            "browser_restart": sanitize_finite_json(
                build_browser_restart_status(ctx, mem_only=True, use_cached_inputs=True, latch_if_blocked=False)
            ),
            "busy": True,
        }
    )
