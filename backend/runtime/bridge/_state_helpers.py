"""Sync-flag calculation, universe research max query, and raid-target refresh helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace

from backend.combat.points import record_rank_snapshot
from backend.core import catalog as game_data
from backend.core.hostile_fast import has_docked_hostile_escape_target
from backend.core.model import GameState
from backend.core.research_queue_state import is_research_slot_busy
from backend.runtime.bridge._boot_probation import is_snapshot_cache_fresh, note_snapshot_wall_ts
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._context_init import BridgeConstants
from backend.runtime.bridge._economy_rates import merge_economy_rates_with_heal
from backend.runtime.bridge._gate_hygiene import (
    PostGateSyncPermit,
    build_post_gate_sync_eligibility,
    has_post_gate_deferred_syncs,
    plan_post_gate_tick_sync,
)
from backend.runtime.bridge._helpers import safe_api_int
from backend.runtime.bridge._helpers_sig import supports_kwarg
from backend.runtime.bridge._hostile_battle_events import has_due_hostile_battle_sync
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge._p0_deferred_persist import is_p0_defer_db_persist_active, queue_p0_deferred_persist
from backend.runtime.bridge._standing_save_hub_read import (
    has_cache_blocking_matured_fleet_or_save,
    should_run_standing_save_hub_read,
)
from backend.runtime.bridge._state_freshness import (
    PLANET_REFRESH_COOLDOWN_SECONDS,
    has_matured_research_queue,
    should_fetch_expired_research,
    should_fetch_home_page,
    should_fetch_planet_buildings,
    should_fetch_safety_research,
)
from backend.runtime.bridge._state_offers import enrich_raid_target_rows
from backend.runtime.bridge._state_raid_targets import load_ranked_raid_targets_for_ctx
from backend.session.client import GameBrowserClient


def resolve_state_read_plan(
    ctx: BridgeContext, *, include_buildings: bool, now: float
) -> tuple[bool, bool, bool, bool, bool, PostGateSyncPermit]:
    """Resolve `(eff_buildings, eff_home, need_research, need_shipyard, fast_resume, permit)`."""
    from backend.runtime.bridge._lifecycle_gates import can_use_fast_resume_planets_only, is_post_gate_fast_resume
    from backend.runtime.bridge._resume_safe import is_stale_resume_observe_only

    if (not include_buildings) and is_stale_resume_observe_only(ctx, now_mono=now):
        return False, True, False, False, True, PostGateSyncPermit()
    fast_resume = is_post_gate_fast_resume(ctx)
    if (not fast_resume) and should_run_standing_save_hub_read(ctx, now_mono=now):
        return False, False, False, False, False, PostGateSyncPermit()
    if fast_resume and can_use_fast_resume_planets_only(ctx):
        return False, False, False, False, True, PostGateSyncPermit()
    eff_home = should_fetch_home_page(ctx, now_mono=now)
    if ctx.last_state is not None and has_docked_hostile_escape_target(ctx.last_state):
        return False, eff_home, False, False, fast_resume, PostGateSyncPermit()
    eff_buildings = should_fetch_planet_buildings(ctx, include_buildings=include_buildings, now_mono=now)
    if fast_resume:
        return eff_buildings, eff_home, False, False, True, PostGateSyncPermit()
    if has_post_gate_deferred_syncs(ctx):
        permit = plan_post_gate_tick_sync(ctx, eligible_syncs=build_post_gate_sync_eligibility(ctx))
        p_res, p_ship = (permit.allowed_sync == "research"), (permit.allowed_sync == "shipyard")
        return eff_buildings, eff_home, p_res, p_ship, False, permit
    need_res, need_ship = compute_snapshot_sync_flags(ctx, include_buildings=include_buildings, now=now)
    return eff_buildings, eff_home, need_res, need_ship, False, PostGateSyncPermit()


def compute_snapshot_sync_flags(ctx: BridgeContext, *, include_buildings: bool, now: float) -> tuple[bool, bool]:
    """Determine whether live research and shipyard pages should be fetched on this state read."""
    batch_iv = max(5.0, float(ctx.strategy_config.action_batch_interval_seconds))
    has_cached_res = bool(ctx.last_state is not None and ctx.last_state.research_offers)
    last_active = ctx.last_state.active_planet() if ctx.last_state is not None else None
    has_cached_ships = bool(last_active is not None and last_active.ship_offers)
    eff_res_ttl = (
        max(PLANET_REFRESH_COOLDOWN_SECONDS, BridgeConstants.RESEARCH_SYNC_TTL_S, batch_iv * 3.0)
        if has_cached_res
        else BridgeConstants.RESEARCH_SYNC_TTL_S
    )
    eff_ship_ttl = (
        max(PLANET_REFRESH_COOLDOWN_SECONDS, BridgeConstants.SHIPYARD_SYNC_TTL_S, batch_iv * 3.0)
        if has_cached_ships
        else BridgeConstants.SHIPYARD_SYNC_TTL_S
    )
    research_due = ctx.last_research_sync_at <= 0.0 or (now - ctx.last_research_sync_at) >= eff_res_ttl
    shipyard_due = ctx.last_shipyard_sync_at <= 0.0 or (now - ctx.last_shipyard_sync_at) >= eff_ship_ttl
    cold_boot = ctx.last_state is None or ctx.last_snapshot_at < 0.0
    need_research = bool(
        include_buildings
        and ((cold_boot and not has_cached_res) or (ctx.strategy_config.allow_research and research_due))
    )
    need_shipyard = bool(
        include_buildings
        and ((cold_boot and not has_cached_ships) or (ctx.strategy_config.allow_shipyard and shipyard_due))
    )
    if ctx.last_state is not None and include_buildings:
        cur_pid = safe_api_int(last_active.planet_id) if last_active is not None else 0
        cur_b8 = last_active.building_level(8) if last_active is not None else 0
        cur_b9 = last_active.building_level(9) if last_active is not None else 0
        cur_res_sig = tuple(
            sorted((game_data.safe_key(k), safe_api_int(v)) for k, v in (ctx.last_state.researches or {}).items())
        )
        cur_res_busy = is_research_slot_busy(ctx.last_state, now_ts=resolve_bridge_now_wall(ctx, ctx.last_state))
        if cur_b8 <= 0 or cur_res_busy:
            need_research = False
        elif ctx.research_offers_stale and ctx.strategy_config.allow_research:
            need_research = True
        if cur_b9 <= 0:
            need_shipyard = False
        if (
            last_active is not None
            and cur_b9 > 0
            and not last_active.ship_offers
            and ctx.last_shipyard_sync_sig != (cur_pid, cur_b9, cur_res_sig)
        ):
            need_shipyard = True
        if (
            cur_b8 > 0
            and not ctx.last_state.research_offers
            and ctx.last_research_sync_sig != (cur_b8, cur_res_sig, cur_res_busy)
        ):
            need_research = True
    if not need_research and should_fetch_expired_research(ctx, now_mono=now) is not None:
        need_research = True
    if not need_research and should_fetch_safety_research(ctx, now_mono=now) is not None:
        need_research = True
    return need_research, need_shipyard


def refresh_raid_targets_for_ctx(
    ctx: BridgeContext,
    *,
    limit: int | None = None,
    debris_limit: int = 200,
    state_override: GameState | None = None,
) -> tuple[dict[str, object], ...]:
    """Load, enrich, and rank all reachable raid/spy/debris/colony targets without `limit=100`."""
    db = ctx.db
    if db is None:
        ctx.raid_targets = enrich_raid_target_rows(ctx, ctx.raid_targets)
        return ctx.raid_targets
    st = state_override if state_override is not None else ctx.last_state
    own_coords = [str(p.coords or "") for p in (st.planets if st is not None else ()) if p.coords]
    tok = ctx.db_total_changes_token()
    allow_pvp = bool(ctx.strategy_config.allow_pvp_in_az)
    res_sig = tuple(sorted((k, safe_api_int(v)) for k, v in (st.researches or {}).items())) if st else ()
    rt_ckey = (
        (
            tok,
            limit,
            int(debris_limit),
            allow_pvp,
            tuple(own_coords),
            res_sig,
            tuple(sorted(ctx.target_blocks.items())),
        )
        if tok is not None
        else None
    )
    if rt_ckey is not None and ctx.raid_targets_cache_key == rt_ckey:
        return ctx.raid_targets
    ctx.raid_targets = load_ranked_raid_targets_for_ctx(
        ctx,
        state=st,
        limit=limit,
        debris_limit=debris_limit,
    )
    ctx.raid_targets_cache_key = rt_ckey
    return ctx.raid_targets


def build_universe_research_max(
    ctx: BridgeContext,
    state: GameState | None = None,
) -> list[dict[str, object]]:
    """Return universe-wide max observed research levels merged with own levels."""
    eff_state = state if state is not None else ctx.last_state
    own_res = eff_state.researches if eff_state is not None else None
    own_nick = eff_state.nickname if eff_state is not None else ""
    if ctx.db is not None:
        return [
            dict(row)
            for row in ctx.db.get_universe_research_max(own_researches=own_res, own_nick=own_nick)
            if isinstance(row, Mapping)
        ]
    rows: list[dict[str, object]] = []
    own_map = dict(own_res) if isinstance(own_res, Mapping) else {}
    for slug, info in sorted(
        (game_data.RESEARCHES or {}).items(),
        key=lambda kv: safe_api_int((kv[1] or {}).get("id"), 999),
    ):
        if not isinstance(info, Mapping):
            continue
        rid = safe_api_int(info.get("id"), 0)
        if rid <= 0:
            continue
        rkey = f"r{rid}"
        own_l = max(0, safe_api_int(own_map.get(rkey, own_map.get(slug, 0)), 0))
        raw_levels = info.get("levels")
        levels_d: Mapping[object, object] = raw_levels if isinstance(raw_levels, Mapping) else {}
        cat_max = max((int(str(k)) for k in levels_d if str(k).isdigit()), default=0) or None
        rows.append(
            {
                "research_id": rid,
                "key": rkey,
                "slug": str(slug),
                "name": str(info.get("name") or slug),
                "own_level": own_l,
                "universe_max_level": own_l,
                "spied_max_level": 0,
                "server_record_level": None,
                "catalog_max_level": cat_max,
                "gap_to_max": 0,
                "holder": (own_nick or "You") if own_l > 0 else "",
                "holder_coords": "",
                "updated_ts": 0.0,
            }
        )
    return rows


def merge_economy_rates_for_ctx(ctx: BridgeContext, state: GameState) -> GameState:
    """Merge cached and executor-observed economy rates and raid targets onto `state`."""
    out_state, _ = merge_economy_rates_with_heal(ctx, state)
    if ctx.db is not None:
        refresh_raid_targets_for_ctx(ctx, state_override=state)
    if ctx.raid_targets and out_state.raid_targets != ctx.raid_targets:
        out_state = replace(out_state, raid_targets=ctx.raid_targets)
    return out_state


def sync_observed_active_planet_for_ctx(
    ctx: BridgeContext,
    fallback_state: GameState,
    *,
    obs_pid: int | None,
    obs_confirmed: bool | None,
) -> None:
    """Sync `active_planet_id` and confirmation flags after an action observes the browser planet."""
    target_state = ctx.last_state or fallback_state
    planet_ids = {p.planet_id for p in target_state.planets}
    if obs_confirmed is False:
        if len(target_state.planets) > 1:
            ctx.active_planet_confirmed = False
    elif obs_confirmed is True:
        ctx.active_planet_confirmed = True
        if (
            isinstance(obs_pid, int)
            and not isinstance(obs_pid, bool)
            and obs_pid in planet_ids
            and target_state.active_planet_id != obs_pid
        ):
            was_recorded = target_state is ctx.last_recorded_state_obj
            if len(target_state.planets) > 1:
                ctx.last_research_sync_sig = None
                ctx.last_state = replace(target_state, active_planet_id=obs_pid, research_offers=())
            else:
                ctx.last_state = replace(target_state, active_planet_id=obs_pid)
            if was_recorded:
                ctx.last_recorded_state_obj = ctx.last_state
            active_p = ctx.last_state.active_planet()
            if active_p is None or not active_p.building_offers:
                ctx.last_buildings_fetched = False
    elif len(target_state.planets) <= 1:
        ctx.active_planet_confirmed = True


def commit_recorded_state_metadata(
    ctx: BridgeContext,
    prev: GameState | None,
    merged: GameState,
    *,
    now: float,
    fetched_buildings: bool,
    fetched_research: bool,
    fetched_shipyard: bool,
    update_snapshot_ts: bool,
    persist_runtime_fn: Callable[[], None],
) -> None:
    """Update sync caches, record rank/state snapshots in DB, and persist runtime state."""
    ctx.last_state = merged
    ctx.last_recorded_state_obj = merged
    ctx.invalidate_dashboard_cache()
    if update_snapshot_ts:
        ctx.last_snapshot_at = now
        note_snapshot_wall_ts(ctx, now_wall=resolve_bridge_now_wall(ctx, merged))
    active_p = merged.active_planet()
    if fetched_buildings:
        ctx.last_buildings_fetched = True
    elif active_p is None or not active_p.building_offers:
        ctx.last_buildings_fetched = False

    b8_lvl = active_p.building_level(8) if active_p is not None else 0
    b9_lvl = active_p.building_level(9) if active_p is not None else 0
    pid_sig = safe_api_int(active_p.planet_id) if active_p is not None else 0
    res_sig = tuple(sorted((game_data.safe_key(k), safe_api_int(v)) for k, v in (merged.researches or {}).items()))
    res_busy = is_research_slot_busy(merged, now_ts=resolve_bridge_now_wall(ctx, merged))
    prev_res_busy = prev is not None and any(q.category == "research" for q in prev.active_queues)
    if res_busy:
        ctx.research_offers_stale = True
    elif fetched_research:
        ctx.research_offers_stale = False
    elif prev_res_busy or (merged.research_offers and not any(o.research_href for o in merged.research_offers)):
        ctx.research_offers_stale = True
    if fetched_research:
        ctx.last_research_sync_at = now
        ctx.last_research_sync_sig = (b8_lvl, res_sig, res_busy)
    elif not merged.research_offers and prev is not None and prev.active_planet_id != merged.active_planet_id:
        ctx.last_research_sync_sig = None
    if fetched_shipyard:
        ctx.last_shipyard_sync_at = now
        ctx.last_shipyard_sync_sig = (pid_sig, b9_lvl, res_sig)
    if ctx.db is not None:
        if is_p0_defer_db_persist_active():
            queue_p0_deferred_persist(ctx, merged_state=merged, runtime_needed=True, persist_fn=persist_runtime_fn)
        else:
            ctx.rank_samples = [dict(r) for r in ctx.db.record_state_snapshot(merged) if isinstance(r, Mapping)]
            ctx.db.record_full_state_snapshot(merged, (), source="bridge", min_interval_seconds=600.0)
            persist_runtime_fn()
    else:
        ctx.rank_samples = [
            dict(r) for r in record_rank_snapshot(ctx.rank_history_path, merged) if isinstance(r, Mapping)
        ]
    if prev is not None and prev.tutorial is not None and merged.tutorial is None:
        from backend.runtime.bridge.specialization import note_specialization_tutorial_completed

        note_specialization_tutorial_completed(ctx)


def run_post_snapshot_syncs(
    ctx: BridgeContext,
    client: GameBrowserClient,
    raw_snap: GameState,
    *,
    priority: str,
) -> None:
    """Record last seen browser URL and run throttled normal-priority universe and alien syncs."""
    try:
        if (drv := client.driver) is not None and (cur_u := str(drv.current_url or "")):
            ctx.last_url = cur_u
    except AttributeError:
        pass
    from backend.runtime.bridge._intel_messages_ops import record_session_main_window_handle
    from backend.runtime.bridge._ledgers_universe import run_post_snapshot_panel_syncs

    record_session_main_window_handle(ctx, client)
    run_post_snapshot_panel_syncs(ctx, client, raw_snap, priority=priority)


def resolve_get_state_cache_hit(
    ctx: BridgeContext, *, include_buildings: bool, now: float, home_fresh: bool
) -> tuple[bool, int | None]:
    """Return `(can_serve_cached, safety_lab_pid)` for `StateCacheService.get_state`."""
    safety_lab_pid = should_fetch_safety_research(ctx, now_mono=now) if include_buildings else None
    cached_state = ctx.last_state
    if cached_state is None:
        return False, safety_lab_pid
    wall_now = resolve_bridge_now_wall(ctx, cached_state)
    can_hit = (
        is_snapshot_cache_fresh(ctx, now_mono=now, now_wall=wall_now, ttl_s=BridgeConstants.SNAPSHOT_CACHE_TTL_S)
        and (not include_buildings or ctx.last_buildings_fetched or has_docked_hostile_escape_target(cached_state))
        and safety_lab_pid is None
        and (home_fresh or cached_state is not ctx.last_recorded_state_obj)
        and not has_due_hostile_battle_sync(ctx)
        and not has_cache_blocking_matured_fleet_or_save(ctx, cached_state, wall_now=wall_now, now_mono=now)
        and not has_matured_research_queue(cached_state, now_wall=wall_now)
    )
    return can_hit, safety_lab_pid


def notify_snapshot_client_hooks(
    client: GameBrowserClient,
    *,
    bonus_seen: object,
    bu_seen: object,
    on_note_daily_bonus: Callable[..., object] | None,
    on_note_building_upgrades: Callable[[Mapping[str, object] | Mapping[int, dict[str, object]]], None] | None,
) -> None:
    """Invoke snapshot daily-bonus and building-upgrade callback hooks from client metadata."""
    if bonus_seen is not None and on_note_daily_bonus is not None:
        try:
            b_info: object = client.last_home_daily_bonus_info
        except AttributeError:
            b_info = None
        if isinstance(b_info, Mapping) and supports_kwarg(on_note_daily_bonus, "daily_info"):
            on_note_daily_bonus(bonus_seen, daily_info=b_info)
        else:
            on_note_daily_bonus(bonus_seen)
    if isinstance(bu_seen, Mapping) and bu_seen and on_note_building_upgrades is not None:
        on_note_building_upgrades(bu_seen)
