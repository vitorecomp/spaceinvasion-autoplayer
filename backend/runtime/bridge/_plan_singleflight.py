"""Per-bridge single-flight coalescing and short-TTL state-keyed core plan cache."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import math
import threading
import time
from weakref import WeakKeyDictionary

from backend.core.config import StrategyConfig
from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.model import GameState, PlannedAction
from backend.runtime.bridge import _plan_hybrid as _plan_hybrid_mod
from backend.runtime.bridge._alien_status import get_alien_status
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_token_scope import read_meta_change_token
from backend.runtime.bridge._helpers_sig import freeze_sig_tree, safe_sig_eq
from backend.runtime.bridge._snapshot_rebuilder import current_dirty_seq
from backend.runtime.bridge._space_pass import get_space_pass_status
from backend.runtime.bridge.ledgers import LedgerTelemetryService
from backend.runtime.bridge.merchant_status import get_merchant_public_status, get_merchant_status
from backend.runtime.bridge.specialization import get_specialization_planner_status
from backend.runtime.bridge.urplasma_status import (
    get_active_co_planned_research_rows,
    get_urplasma_lab_ledger_input,
)

_REAL_MONOTONIC = time.monotonic
_CORE_PLAN_TTL_SECONDS: float = 10.0
_INFLIGHT_WAIT_TIMEOUT_SECONDS: float = 30.0
_Tok3 = tuple[int, int, int] | None
_DbToken = tuple[_Tok3, _Tok3] | _Tok3


def _read_plan_db_token(ctx: BridgeContext) -> _DbToken:
    """Read telemetry + meta DB change tokens (immune to hot-snapshot / runtime-stats writes)."""
    if ctx.db is None:
        return None
    tel = ctx.db_telemetry_changes_token()
    meta = read_meta_change_token(ctx.db)
    if tel is not None or meta is not None:
        return (tel, meta)
    return ctx.db_total_changes_token()


@dataclass
class CorePlanCacheEntry:
    """Completed core plan snapshot cached briefly for same-state callers."""

    dirty_seq: int
    key: tuple[object, ...]
    state_ref: GameState
    active_result_ref: Mapping[str, object] | None
    persist_auto: bool
    valid_db_toks: set[_DbToken]
    built_mono: float
    built_wall: float
    earliest_expiry_wall: float
    actions: tuple[PlannedAction, ...]
    early_needs: dict[int, dict[str, object]]


@dataclass
class _InflightCorePlan:
    dirty_seq: int
    key: tuple[object, ...]
    state_ref: GameState
    active_result_ref: Mapping[str, object] | None
    pre_db_tok: _DbToken
    persist_auto: bool
    done: threading.Event = field(default_factory=threading.Event)
    succeeded: bool = False
    actions: tuple[PlannedAction, ...] = ()
    early_needs: dict[int, dict[str, object]] = field(default_factory=dict)


@dataclass
class _BridgePlanCache:
    lock: threading.Lock = field(default_factory=threading.Lock)
    inflight: list[_InflightCorePlan] = field(default_factory=list)
    completed: CorePlanCacheEntry | None = None


_REGISTRY_LOCK = threading.Lock()
_BY_CTX: WeakKeyDictionary[BridgeContext, _BridgePlanCache] = WeakKeyDictionary()


def _get_cache(ctx: BridgeContext) -> _BridgePlanCache:
    with _REGISTRY_LOCK:
        cache = _BY_CTX.get(ctx)
        if cache is None:
            cache = _BridgePlanCache()
            _BY_CTX[ctx] = cache
        return cache


def invalidate_core_plan_cache(ctx: BridgeContext) -> None:
    """Clear the cached completed core plan for `ctx`."""
    cache = _get_cache(ctx)
    with cache.lock:
        cache.completed = None


def _min_future_ts(earliest: float, raw: object, now_wall: float) -> float:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if math.isfinite(val) and now_wall < val < earliest:
            return val
    return earliest


def _compute_earliest_expiry_wall(
    state: GameState, ctx: BridgeContext, merch_pub: Mapping[str, object], now_wall: float
) -> float:
    earliest = math.inf
    for job in state.active_queues:
        earliest = _min_future_ts(earliest, job.finish_ts, now_wall)
    for _coords, (until_ts, _reason) in list(ctx.target_blocks.items()):
        earliest = _min_future_ts(earliest, until_ts, now_wall)
    raw_bt = state.raid_stats.get("blocked_targets") if isinstance(state.raid_stats, Mapping) else None
    if isinstance(raw_bt, Mapping):
        for bv in raw_bt.values():
            if isinstance(bv, Mapping):
                earliest = _min_future_ts(earliest, bv.get("blocked_until_ts"), now_wall)
    for key in ("sweep_from_ts", "cooldown_until_ts", "ends_ts_estimate"):
        earliest = _min_future_ts(earliest, merch_pub.get(key), now_wall)
    return earliest


def _build_core_plan_key(
    ctx: BridgeContext,
    *,
    cfg: StrategyConfig,
    eff_mode: str,
    db_tok: _DbToken,
    now_wall: float,
    fn_refs: tuple[object, ...],
) -> tuple[int, tuple[object, ...], Mapping[str, object]]:
    dirty_seq = current_dirty_seq(ctx)
    with ctx.planner_jobs_lock:
        ai_job_sig = (ctx.ai_planner_job.get("run_id"), ctx.ai_planner_job.get("updated_ts"))
    scanned_vals = list(ctx.scanned_systems.values())
    scanned_sig: object = (
        (len(scanned_vals), max(scanned_vals, default=0.0))
        if db_tok is not None
        else tuple(sorted(list(ctx.scanned_systems.items())))
    )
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
    mem_items = (
        ctx.active_ai_plan_mem,
        ctx.active_config_opt_mem,
        ctx.planet_specializations_mem,
        ctx.transmitter_state_mem,
        ctx.building_upgrade_state_mem,
        ctx.synth_state_mem,
        ctx.universe_status,
        ctx.colony_refusal_state,
    )
    mem_sig: object = None if db_tok is not None else freeze_sig_tree(mem_items)
    th_sig = tuple(sorted((int(p), round(float(t), 1)) for p, t in list(ctx.throttle_timestamps.items())))
    ft_sig = tuple(sorted((int(p), len(h), h[-1] if h else 0.0) for p, h in list(ctx.furnace_toggles_history.items())))
    tb_sig = tuple(
        sorted((str(c), round(float(u), 1), str(r)) for c, (u, r) in list(ctx.target_blocks.items()) if u > now_wall)
    )
    key: tuple[object, ...] = (
        dirty_seq,
        cfg,
        eff_mode,
        int(now_wall // 3600.0),
        scanned_sig,
        th_sig,
        freeze_sig_tree(dict(ctx.throttle_events)),
        ft_sig,
        tuple(sorted(int(pid) for pid in list(ctx.metal_overflow_paused_planets))),
        tb_sig,
        ctx.observed_fleet_slot_base_offset,
        tuple(sorted(list(ctx.observed_fleet_slots_by_pid.items()))),
        tuple(sorted(list(ctx.observed_fleet_slots_filled_by_pid.items()))),
        round(float(ctx.transport_realized_utilization), 4),
        (len(ctx.infra_transport_spend_ledger), len(ctx.spare_ship_spend_ledger), len(ctx.delivered_transport_events)),
        ai_job_sig,
        merch_sig,
        sp_sig,
        mem_sig,
        (
            *fn_refs,
            _plan_hybrid_mod.__dict__.get("plan_fleet_and_attack_actions"),
            _plan_hybrid_mod.__dict__.get("plan_ai_blast_furnace_throttles"),
        ),
    )
    return dirty_seq, key, merch_pub


def _inputs_match(
    lk: tuple[object, ...],
    ls: GameState,
    la: Mapping[str, object] | None,
    rk: tuple[object, ...],
    rs: GameState,
    ra: Mapping[str, object] | None,
) -> bool:
    if not safe_sig_eq(lk, rk) or (ls is not rs and ls != rs):
        return False
    return True if la is ra else (la is not None and ra is not None and bool(la == ra))


def _restore_early_needs(
    ctx: BridgeContext, early_needs: Mapping[int, Mapping[str, object]], sig_target: GameState, *, is_hybrid: bool
) -> None:
    if is_hybrid:
        ctx.last_early_transport_needs = {int(k): dict(v) for k, v in early_needs.items()}
        ctx.last_early_transport_needs_sig = id(sig_target)


def _lookup_or_register_inflight(
    cache: _BridgePlanCache,
    *,
    dirty_seq: int,
    key: tuple[object, ...],
    enriched_state: GameState,
    active_result: Mapping[str, object] | None,
    db_tok: _DbToken,
    persist_auto: bool,
    now_mono: float,
    now_wall: float,
) -> tuple[CorePlanCacheEntry | None, _InflightCorePlan | None, _InflightCorePlan | None]:
    with cache.lock:
        comp = cache.completed
        if (
            comp is not None
            and (comp.persist_auto or not persist_auto)
            and db_tok in comp.valid_db_toks
            and (now_mono - comp.built_mono) <= _CORE_PLAN_TTL_SECONDS
            and 0.0 <= (now_wall - comp.built_wall) <= _CORE_PLAN_TTL_SECONDS
            and now_wall < comp.earliest_expiry_wall
            and _inputs_match(comp.key, comp.state_ref, comp.active_result_ref, key, enriched_state, active_result)
        ):
            return comp, None, None
        for inf in cache.inflight:
            if (
                (inf.persist_auto or not persist_auto)
                and inf.pre_db_tok == db_tok
                and _inputs_match(inf.key, inf.state_ref, inf.active_result_ref, key, enriched_state, active_result)
            ):
                return None, inf, None
        own = _InflightCorePlan(dirty_seq, key, enriched_state, active_result, db_tok, persist_auto)
        cache.inflight.append(own)
        return None, None, own


def run_singleflight_core_plan(
    ctx: BridgeContext,
    *,
    raw_state_in: GameState,
    enriched_state: GameState,
    cfg: StrategyConfig,
    config_override: StrategyConfig | None,
    eff_mode: str,
    active_result: Mapping[str, object] | None,
    persist_auto: bool,
    now_wall: float,
    fn_refs: tuple[object, ...],
    build_fn: Callable[[], list[PlannedAction]],
) -> tuple[list[PlannedAction], CorePlanCacheEntry | None]:
    """Run or reuse a core plan build with single-flight coalescing across concurrent callers."""
    if config_override is not None or not enriched_state.planets or has_active_hostile_attack(enriched_state):
        return build_fn(), None

    is_hybrid = eff_mode == "ai_planner" and active_result is not None
    db_tok = _read_plan_db_token(ctx)
    dirty_seq, key, merch_pub = _build_core_plan_key(
        ctx, cfg=cfg, eff_mode=eff_mode, db_tok=db_tok, now_wall=now_wall, fn_refs=fn_refs
    )
    cache = _get_cache(ctx)
    comp, wait_target, own_inflight = _lookup_or_register_inflight(
        cache,
        dirty_seq=dirty_seq,
        key=key,
        enriched_state=enriched_state,
        active_result=active_result,
        db_tok=db_tok,
        persist_auto=persist_auto,
        now_mono=_REAL_MONOTONIC(),
        now_wall=now_wall,
    )
    if comp is not None:
        _restore_early_needs(ctx, comp.early_needs, raw_state_in, is_hybrid=is_hybrid)
        return list(comp.actions), None
    if wait_target is not None:
        if wait_target.done.wait(timeout=_INFLIGHT_WAIT_TIMEOUT_SECONDS) and wait_target.succeeded:
            _restore_early_needs(ctx, wait_target.early_needs, raw_state_in, is_hybrid=is_hybrid)
            return list(wait_target.actions), None
        return build_fn(), None
    if own_inflight is None:
        return build_fn(), None
    try:
        built_actions = build_fn()
        early_copy = {int(k): dict(v) for k, v in ctx.last_early_transport_needs.items()} if is_hybrid else {}
        post_db_tok = _read_plan_db_token(ctx)
        valid_toks: set[_DbToken] = {db_tok}
        if post_db_tok is not None and current_dirty_seq(ctx) == dirty_seq:
            valid_toks.add(post_db_tok)
        entry = CorePlanCacheEntry(
            dirty_seq=dirty_seq,
            key=key,
            state_ref=enriched_state,
            active_result_ref=active_result,
            persist_auto=persist_auto,
            valid_db_toks=valid_toks,
            built_mono=_REAL_MONOTONIC(),
            built_wall=now_wall,
            earliest_expiry_wall=_compute_earliest_expiry_wall(enriched_state, ctx, merch_pub, now_wall),
            actions=tuple(built_actions),
            early_needs=early_copy,
        )
        with cache.lock:
            own_inflight.actions, own_inflight.early_needs, own_inflight.succeeded = entry.actions, early_copy, True
            if cache.completed is None or dirty_seq >= cache.completed.dirty_seq:
                cache.completed = entry
        return list(built_actions), entry
    finally:
        with cache.lock:
            if own_inflight in cache.inflight:
                cache.inflight.remove(own_inflight)
        own_inflight.done.set()


def note_post_plan_db_token(ctx: BridgeContext, entry: CorePlanCacheEntry | None) -> None:
    """Allow subsequent callers to hit `entry` after `plan_with_summary`'s own telemetry DB writes."""
    if entry is None:
        return
    post_tok = _read_plan_db_token(ctx)
    if post_tok is None:
        return
    cache = _get_cache(ctx)
    with cache.lock:
        if current_dirty_seq(ctx) == entry.dirty_seq:
            entry.valid_db_toks.add(post_tok)


def build_heuristic_core_plan(
    ctx: BridgeContext,
    ledgers: LedgerTelemetryService,
    enriched_state: GameState,
    cfg: StrategyConfig,
    *,
    now_wall: float,
    plan_actions_fn: Callable[..., list[PlannedAction]],
) -> list[PlannedAction]:
    """Assemble the heuristic-mode core action list using `plan_actions_fn`."""
    return plan_actions_fn(
        enriched_state,
        config=cfg,
        scanned_systems=ledgers.get_scanned_systems(),
        throttle_cooldowns=ledgers.get_throttle_cooldowns(),
        throttle_events=ledgers.get_throttle_events(),
        now_ts=now_wall,
        transmitter_status=ledgers.get_transmitter_status_locked(),
        building_upgrades=ledgers.get_building_upgrade_status_locked(),
        synth_status=ledgers.get_synth_status_locked(),
        alien_status=get_alien_status(ctx),
        merchant_status=get_merchant_status(ctx, now_ts=now_wall),
        space_pass_status=get_space_pass_status(ctx, now_ts=now_wall),
        specialization_status=get_specialization_planner_status(ctx, now_ts=now_wall),
        planned_research_rows=get_active_co_planned_research_rows(ctx),
        urplasma_lab_ledger=get_urplasma_lab_ledger_input(ctx, now_ts=now_wall),
    )


__all__ = [
    "CorePlanCacheEntry",
    "build_heuristic_core_plan",
    "invalidate_core_plan_cache",
    "note_post_plan_db_token",
    "run_singleflight_core_plan",
]
