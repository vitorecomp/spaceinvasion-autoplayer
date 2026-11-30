"""Cached DB summary, raid stats, colony candidate merge, and state telemetry attachment helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import copy
from dataclasses import replace
import time
from weakref import WeakKeyDictionary

from backend.core.colony_escape_reserve import COLONY_RESERVE_LEDGER_META_KEY
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.escape_recall import ESCAPE_RECALL_CONFIRM_PENDING_META_KEY, PENDING_ESCAPE_RECALLS_META_KEY
from backend.core.hostile_alerts import (
    ENEMY_SPY_WATCH_UNTIL_META_KEY,
    HOSTILE_IMPACT_COOLDOWN_META_KEY,
    HOSTILE_WATCH_META_KEY,
    STARBASE_VALUE_WEIGHTS_META_KEY,
    coerce_resource_weights,
)
from backend.core.model import FLEET_SLOTS_FILLED_KEY, GameState, count_allocated_normal_planets
from backend.core.planet_limit import PROGRAM_PHASE_LATCH_META_KEY
from backend.core.starbase_hub_truth import HUB_TRUTH_META_KEY
from backend.core.starbase_value_plan import VALUE_PLAN_META_KEY
from backend.core.target_blocks import is_cant_be_attacked_reason, utc_hour_bounds
from backend.planner.heuristics import FLEET_SLOT_LIMITS_KEY, _tutorial_colonize_task
from backend.runtime._lock_timing import note_state_cache_stats, timed_state_phase
from backend.runtime.bridge._colony_refusal import get_colony_refusal_state
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_token_scope import read_raid_targets_change_token
from backend.runtime.bridge._escape_fuel_runtime import attach_escape_fuel_raid_stats
from backend.runtime.bridge._escape_recall import get_ready_escape_recalls, has_pending_escape_recall_confirmation
from backend.runtime.bridge._event_calendar import attach_event_rubble_stats
from backend.runtime.bridge._exec_preflight_slots import merge_spy_hygiene_raid_stats
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int, sanitize_json_dict
from backend.runtime.bridge._helpers_sig import supports_kwarg
from backend.runtime.bridge._hostile_lifecycle import (
    get_enemy_spy_watch_until_ts,
    get_hostile_impact_cooldowns,
    resolve_bridge_now_wall,
)
from backend.runtime.bridge._hub_truth import refresh_hub_truth_for_ctx
from backend.runtime.bridge._ledgers_building_upgrades import get_building_upgrade_status
from backend.runtime.bridge._ledgers_fleet import observed_fleet_slot_limits, observed_fleet_slots_filled_map
from backend.runtime.bridge._ledgers_queue_enrich import enrich_active_queues
from backend.runtime.bridge._ledgers_synth import get_synth_status
from backend.runtime.bridge._ledgers_transmitter import get_transmitter_status
from backend.runtime.bridge._ledgers_universe import (
    effective_max_planets,
    get_universe_status,
    sync_program_phase_latch,
)
from backend.runtime.bridge._planner_jobs_state import get_active_ai_planner
from backend.runtime.bridge._shipyard_ledger import (
    get_colony_reserve_orders_mem,
    get_shipyard_orders_mem,
    merge_colony_escape_reserve_ledgers,
    merge_shipyard_orders_maps,
)
from backend.runtime.bridge._space_pass import get_space_pass_status
from backend.runtime.bridge._starbase_cooldown import get_starbase_station_cooldowns
from backend.runtime.bridge._transmitter_multi import load_transmitter_multi_lock
from backend.runtime.bridge._value_plan import get_value_plan_dashboard_payload


def get_db_summary_cached(ctx: BridgeContext) -> dict[str, object] | None:
    """Return cached `db.summary()` keyed by telemetry database change token."""
    if ctx.db is None:
        return None
    tok = ctx.db_telemetry_changes_token()
    ckey = (tok, ctx.db.summary) if tok is not None else None
    if ckey is not None and ctx.db_summary_cache_key == ckey and ctx.db_summary_cache is not None:
        return dict(ctx.db_summary_cache)
    raw = ctx.db.summary()
    clean = sanitize_json_dict(raw) if isinstance(raw, Mapping) else None
    if ckey is not None and clean is not None:
        ctx.db_summary_cache_key = ckey
        ctx.db_summary_cache = clean
        return dict(clean)
    return clean


def get_raid_stats_cached(ctx: BridgeContext, *, include_telemetry_summary: bool = True) -> dict[str, object]:
    """Return cached raid stats with automatic 10-second `blocked_targets` remaining-time refresh."""
    if ctx.db is None:
        return {}
    get_stats = ctx.db.get_raid_stats
    tok = ctx.db_telemetry_changes_token()
    rs_ckey = (tok, get_stats) if tok is not None else None
    now_wall = time.time()
    if rs_ckey is not None and ctx.raid_stats_cache_key == rs_ckey and ctx.raid_stats_cache is not None:
        note_state_cache_stats(rs_hit=True)
        stats = ctx.raid_stats_cache
        raw_bt = stats.get("blocked_targets")
        raw_drs = stats.get("discovery_refusal_state")
        drs_stale = isinstance(raw_drs, Mapping) and (safe_api_float(raw_drs.get("utc_hour_end"), 0.0) <= now_wall)
        if drs_stale:
            h_start, h_end = utc_hour_bounds(now_wall)
            stats = dict(stats)
            stats["discovery_refusal_state"] = {
                "paused": False,
                "paused_until_ts": 0.0,
                "consecutive_refusals": 0,
                "utc_hour_start": h_start,
                "utc_hour_end": h_end,
                "event_recorded": False,
            }
            ctx.raid_stats_cache = stats
        if isinstance(raw_bt, Mapping) and raw_bt:
            needs_refresh = (now_wall - ctx.raid_stats_cache_ts) >= 10.0 or any(
                safe_api_float(v.get("blocked_until_ts", 0.0)) <= now_wall
                for v in raw_bt.values()
                if isinstance(v, Mapping)
            )
            if needs_refresh:
                fresh_bt: dict[str, dict[str, object]] = {}
                for bk, bv in raw_bt.items():
                    if not isinstance(bv, Mapping):
                        continue
                    b_until = safe_api_float(bv.get("blocked_until_ts", 0.0))
                    if b_until > now_wall or is_cant_be_attacked_reason(bv.get("reason")):
                        nbv = dict(bv)
                        nbv["remaining_seconds"] = round(max(0.0, b_until - now_wall), 1)
                        fresh_bt[str(bk)] = nbv
                stats = dict(stats)
                stats["blocked_targets"] = fresh_bt
                ctx.raid_stats_cache = stats
                ctx.raid_stats_cache_ts = now_wall
        out_stats = dict(stats)
        if not include_telemetry_summary:
            out_stats["telemetry_summary"] = {}
        return out_stats
    if not include_telemetry_summary:
        raw_rs = (
            get_stats(include_telemetry_summary=False)
            if supports_kwarg(get_stats, "include_telemetry_summary")
            else get_stats()
        )
        return dict(raw_rs) if isinstance(raw_rs, Mapping) else {}
    note_state_cache_stats(rs_hit=False)
    with timed_state_phase("rs_sql_s"):
        stats_raw = get_stats()
    stats_dict: dict[str, object] = dict(stats_raw) if isinstance(stats_raw, Mapping) else {}
    if rs_ckey is not None:
        ctx.raid_stats_cache_key = rs_ckey
        ctx.raid_stats_cache = dict(stats_dict)
        ctx.raid_stats_cache_ts = now_wall
    return stats_dict


def own_planet_coords(ctx: BridgeContext, state: GameState | None = None) -> set[str]:
    """Return normalized coordinates of all planets belonging to the player."""
    coords: set[str] = set()
    for src in (state, ctx.last_state):
        if src is None:
            continue
        for p in src.planets:
            nc = normalize_coords(p.coords)
            if nc:
                coords.add(nc)
    return coords


_COLONY_CAND_CACHE: WeakKeyDictionary[
    BridgeContext, tuple[tuple[object, ...], tuple[object, ...], tuple[dict[str, object], ...] | None]
] = WeakKeyDictionary()


def _merge_existing_colony_cand(
    cur_entry: dict[str, object],
    cand: Mapping[str, object],
    *,
    cand_blk: float,
    cand_rsn: str,
) -> bool:
    changed = False
    uf = cand.get("uninhabited_fields")
    if uf is not None and cur_entry.get("uninhabited_fields") is None:
        cur_entry["uninhabited_fields"] = safe_api_int(uf, 0)
        changed = True
    for ek in ("colonize_min_fields", "colonize_max_fields", "temperature"):
        ev = cand.get(ek)
        if ev is not None and cur_entry.get(ek) is None:
            cur_entry[ek] = safe_api_int(ev, 0)
            changed = True
    if cand_blk > safe_api_float(cur_entry.get("blocked_until_ts", 0.0)):
        cur_entry["blocked_until_ts"], cur_entry["block_reason"] = cand_blk, cand_rsn
        changed = True
    return changed


def merge_colony_candidates_if_needed(ctx: BridgeContext, state: GameState, cfg: StrategyConfig) -> GameState:
    """Merge uncolonized galaxy colony candidates into `state.raid_targets` when below `max_planets`."""
    if ctx.db is None or count_allocated_normal_planets(state) >= effective_max_planets(ctx, cfg=cfg):
        return state
    if not (cfg.allow_colonize or cfg.allow_galaxy_scan or _tutorial_colonize_task(state) is not None):
        return state
    ap = state.active_planet()
    origin_c = ap.coords if ap is not None else ""
    min_f = max(50, safe_api_int(cfg.min_colony_fields, 300))
    own_c = own_planet_coords(ctx, state)
    raid_tok = read_raid_targets_change_token(ctx.db)
    raw_rt = tuple(state.raid_targets)
    ckey = (
        raid_tok,
        tuple(sorted(own_c)),
        origin_c,
        min_f,
        tuple(sorted(ctx.target_blocks.items())),
    )
    if (
        raid_tok is not None
        and (hit := _COLONY_CAND_CACHE.get(ctx)) is not None
        and hit[0] == ckey
        and hit[1] == raw_rt
    ):
        if hit[2] is None:
            return state
        return replace(state, raid_targets=tuple(dict(item) for item in hit[2]))
    discarded_set = set(ctx.db.get_discarded_colony_coords())
    col_cands = ctx.db.get_colony_candidates(
        origin_coords=origin_c, min_fields_target=min_f, exclude_coords=own_c, limit=200
    )
    by_c: dict[str, dict[str, object]] = {}
    ordered_rt: list[dict[str, object]] = []
    changed_rt = False
    for r_item in state.raid_targets:
        if not isinstance(r_item, Mapping):
            continue
        d_item: dict[str, object] = dict(r_item)
        nc = normalize_coords(str(d_item.get("coords") or d_item.get("target_coords") or ""))
        if nc and nc in discarded_set and str(d_item.get("status_color") or "").lower() == "free":
            changed_rt = True
            continue
        if nc:
            by_c[nc] = d_item
        ordered_rt.append(d_item)
    if not col_cands:
        out_rt = tuple(ordered_rt) if changed_rt else None
        if raid_tok is not None:
            _COLONY_CAND_CACHE[ctx] = (ckey, copy.deepcopy(raw_rt), out_rt)
        return state if out_rt is None else replace(state, raid_targets=tuple(dict(item) for item in out_rt))
    added_any = changed_rt
    for cand in col_cands:
        if not isinstance(cand, Mapping):
            continue
        nc = normalize_coords(str(cand.get("coords") or ""))
        if not nc or nc in discarded_set:
            continue
        cand_blk = safe_api_float(cand.get("blocked_until_ts", 0.0))
        cand_rsn = str(cand.get("block_reason") or "")
        if nc in ctx.target_blocks and float(ctx.target_blocks[nc][0]) > cand_blk:
            cand_blk, cand_rsn = float(ctx.target_blocks[nc][0]), str(ctx.target_blocks[nc][1])
        if nc in by_c:
            added_any = _merge_existing_colony_cand(by_c[nc], cand, cand_blk=cand_blk, cand_rsn=cand_rsn) or added_any
            continue
        free_entry: dict[str, object] = {
            "coords": nc,
            "owner": "",
            "planet_name": "",
            "status_color": "free",
            "is_inactive": False,
            "is_spacia": False,
            "has_debris": False,
            "points": None,
            "uninhabited_fields": cand.get("uninhabited_fields"),
            "colonize_min_fields": cand.get("colonize_min_fields"),
            "colonize_max_fields": cand.get("colonize_max_fields"),
            "temperature": cand.get("temperature"),
            "last_scanned_ts": safe_api_float(cand.get("last_scanned_ts", 0.0)),
            "last_spied_ts": safe_api_float(cand.get("last_spied_ts", 0.0)),
            "blocked_until_ts": cand_blk,
            "block_reason": cand_rsn,
            "has_spy_intel": bool(cand.get("probed", False)),
        }
        by_c[nc] = free_entry
        ordered_rt.append(free_entry)
        added_any = True
    out_rt2 = tuple(ordered_rt) if added_any else None
    if raid_tok is not None:
        _COLONY_CAND_CACHE[ctx] = (ckey, copy.deepcopy(raw_rt), out_rt2)
    return state if out_rt2 is None else replace(state, raid_targets=tuple(dict(item) for item in out_rt2))


def _attach_starbase_value_weights(
    ctx: BridgeContext,
    state: GameState,
    existing_rs: object,
    base_rs: dict[str, object],
) -> None:
    """Attach program-phase latch, fast hub-truth weights, and fallback Starbase valuation weights."""
    pre_enriched = replace(state, raid_stats=base_rs) if base_rs != existing_rs else state
    if sync_program_phase_latch(ctx, pre_enriched, ctx.strategy_config):
        base_rs[PROGRAM_PHASE_LATCH_META_KEY] = True
    else:
        base_rs.pop(PROGRAM_PHASE_LATCH_META_KEY, None)
    latch_state = replace(state, raid_stats=base_rs) if base_rs != existing_rs else state
    sb_weights: dict[str, float] | None = None
    hub_truth = refresh_hub_truth_for_ctx(ctx, latch_state)
    if hub_truth is not None:
        base_rs[HUB_TRUTH_META_KEY] = hub_truth
        raw_ht_w = hub_truth.get("weights")
        sb_weights = coerce_resource_weights(raw_ht_w if isinstance(raw_ht_w, Mapping) else None)
    else:
        base_rs.pop(HUB_TRUTH_META_KEY, None)
    value_plan = get_value_plan_dashboard_payload(ctx, latch_state)
    if value_plan is not None:
        base_rs[VALUE_PLAN_META_KEY] = value_plan
    else:
        base_rs.pop(VALUE_PLAN_META_KEY, None)
    if sb_weights is None and str(ctx.strategy_config.planner_valuation or "starbase").strip().lower() == "starbase":
        ai_rec = get_active_ai_planner(ctx)
        if isinstance(ai_rec, Mapping):
            ai_sum = ai_rec.get("summary")
            if not isinstance(ai_sum, Mapping) and isinstance(ai_res := ai_rec.get("result"), Mapping):
                ai_sum = ai_res.get("summary")
            if isinstance(ai_sum, Mapping):
                sb_weights = coerce_resource_weights(ai_sum.get("prices"))
    if sb_weights:
        base_rs[STARBASE_VALUE_WEIGHTS_META_KEY] = sb_weights
    else:
        base_rs.pop(STARBASE_VALUE_WEIGHTS_META_KEY, None)


def _set_or_pop_meta(base_rs: dict[str, object], key: str, val: object) -> None:
    if val:
        base_rs[key] = val
    else:
        base_rs.pop(key, None)


def attach_raid_stats(
    ctx: BridgeContext,
    state: GameState,
    *,
    on_persist_runtime_state: Callable[[], None] | None = None,
) -> GameState:
    """Attach cached raid stats, transmitter status, colony candidates, and enriched active queues onto `state`."""
    existing_rs = state.raid_stats
    base_rs: dict[str, object] = dict(existing_rs) if isinstance(existing_rs, Mapping) else {}
    _set_or_pop_meta(base_rs, FLEET_SLOT_LIMITS_KEY, observed_fleet_slot_limits(ctx, state))
    _set_or_pop_meta(base_rs, FLEET_SLOTS_FILLED_KEY, observed_fleet_slots_filled_map(ctx, state))
    if ctx.db is not None:
        base_rs.update(get_raid_stats_cached(ctx, include_telemetry_summary=True))
        base_rs["transmitter_status"] = get_transmitter_status(ctx)
        base_rs["building_upgrades"] = get_building_upgrade_status(ctx)
        base_rs["synth_status"] = get_synth_status(ctx)
    else:
        if ctx.strategy_config.allow_transmitter:
            base_rs["transmitter_status"] = get_transmitter_status(ctx)
        if ctx.strategy_config.allow_free_building_upgrades:
            base_rs["building_upgrades"] = get_building_upgrade_status(ctx)
        if ctx.strategy_config.allow_synth_nodes:
            base_rs["synth_status"] = get_synth_status(ctx)
    tm_lock = load_transmitter_multi_lock(ctx)
    if bool(tm_lock.get("locked")):
        base_rs["transmitter_multi_lock"] = tm_lock
    base_rs["universe_status"] = get_universe_status(ctx)
    attach_event_rubble_stats(ctx, base_rs, space_pass_status=get_space_pass_status(ctx))
    base_rs["refusal_cap"] = get_colony_refusal_state(ctx)
    sb_cds: dict[int, float] = {}
    raw_sb_cds = base_rs.get("starbase_station_cooldowns")
    if isinstance(raw_sb_cds, Mapping):
        for k, v in raw_sb_cds.items():
            pid_i = safe_api_int(k, 0)
            ts_f = safe_api_float(v, 0.0)
            if pid_i > 0 and ts_f > 0.0:
                sb_cds[pid_i] = ts_f
    for pid_i, ts_f in get_starbase_station_cooldowns(ctx).items():
        if ts_f > sb_cds.get(pid_i, 0.0):
            sb_cds[pid_i] = ts_f
    if sb_cds:
        base_rs["starbase_station_cooldowns"] = sb_cds
    merged_so = merge_shipyard_orders_maps(base_rs.get("shipyard_orders"), get_shipyard_orders_mem(ctx))
    if merged_so:
        base_rs["shipyard_orders"] = merged_so
    merged_resv = merge_colony_escape_reserve_ledgers(
        base_rs.get(COLONY_RESERVE_LEDGER_META_KEY), get_colony_reserve_orders_mem(ctx)
    )
    if merged_resv:
        base_rs[COLONY_RESERVE_LEDGER_META_KEY] = merged_resv
    _set_or_pop_meta(
        base_rs, HOSTILE_WATCH_META_KEY, dict(ctx.hostile_watch_first_rem) if ctx.hostile_watch_first_rem else None
    )
    _set_or_pop_meta(base_rs, HOSTILE_IMPACT_COOLDOWN_META_KEY, get_hostile_impact_cooldowns(ctx, state))
    spy_until = get_enemy_spy_watch_until_ts(ctx, state)
    _set_or_pop_meta(base_rs, ENEMY_SPY_WATCH_UNTIL_META_KEY, spy_until if spy_until > 0.0 else None)
    _set_or_pop_meta(base_rs, PENDING_ESCAPE_RECALLS_META_KEY, get_ready_escape_recalls(ctx, state))
    _set_or_pop_meta(
        base_rs, ESCAPE_RECALL_CONFIRM_PENDING_META_KEY, has_pending_escape_recall_confirmation(ctx, state)
    )
    _attach_starbase_value_weights(ctx, state, existing_rs, base_rs)
    attach_escape_fuel_raid_stats(ctx, base_rs, now_ts=resolve_bridge_now_wall(ctx, state))
    merge_spy_hygiene_raid_stats(ctx, base_rs)
    enriched = replace(state, raid_stats=base_rs) if base_rs != existing_rs else state
    enriched = merge_colony_candidates_if_needed(ctx, enriched, ctx.strategy_config)
    return enrich_active_queues(ctx, enriched, on_persist_runtime_state=on_persist_runtime_state)
