"""Galaxy sweep finalization, action-log persistence, and end-to-end sweep workflow helper."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import nullcontext
import random
import time

from backend.core.model import count_allocated_normal_planets
from backend.core.page_purpose import RANK_ACTION, page_purpose
from backend.runtime.bridge._commander_flow import note_auto_sweep_completed_for_ctx
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_int, sanitize_json_dict
from backend.runtime.bridge._intel_sectors import max_galaxies_for_ctx
from backend.runtime.bridge._lock_hold_meter import browser_lock_context
from backend.runtime.bridge._runtime_stats_flush import flush_runtime_stats, page_timing_scope
from backend.runtime.bridge._sweep_completion import (
    apply_mode_sweep_completion_updates,
    record_sweep_action_log,
)
from backend.runtime.bridge._sweep_format import sweep_skip_payload
from backend.runtime.bridge._sweep_modes import normalize_sweep_mode
from backend.runtime.bridge._sweep_need import check_sweep_start_preconditions
from backend.runtime.bridge._sweep_plan import (
    SweepBatchPlan,
    SweepRunCounters,
    build_dry_run_sweep_payload,
    prepare_sweep_batch_locked,
)
from backend.runtime.bridge._sweep_smart import (
    SMART_SWEEP_STATE_KEYS,
    merge_smart_sweep_summary_for_ctx,
    refresh_smart_sweep_summary_for_ctx,
)
from backend.runtime.bridge._sweep_stage0 import resolve_ctx_home_galaxy
from backend.runtime.bridge._sweep_step import compute_next_sweep_cursor, run_sweep_pages_loop
from backend.runtime.bridge.intel_sync import IntelSyncService
from backend.runtime.bridge.lifecycle import BridgeLifecycleService
from backend.runtime.bridge.state_cache import StateCacheService


def _build_sweep_state_updates(
    ctx: BridgeContext,
    batch: SweepBatchPlan,
    counters: SweepRunCounters,
    cur_prev: Mapping[str, object],
    *,
    cur_gal: int,
    cur_sys: int,
    sweep_started_ts: float,
    now_done: float,
    aborted_reason: str | None,
) -> dict[str, object]:
    cfg = ctx.strategy_config
    cfg_iv = max(30.0, min(300.0, float(cfg.galaxy_sweep_interval_seconds or 270)))
    rand_cycle_s = random.uniform(max(60.0, cfg_iv * 0.78), min(296.0, cfg_iv))
    next_due = min(
        sweep_started_ts + min(296.0, cfg_iv),
        max(now_done + random.uniform(8.0, 25.0), sweep_started_ts + rand_cycle_s),
    )
    max_g = max_galaxies_for_ctx(ctx)
    updates: dict[str, object] = {
        "cursor_galaxy": cur_gal,
        "cursor_system": cur_sys,
        "active_sweep_mode": "",
        "last_sweep_mode": batch.sweep_mode or batch.selection_mode,
        "home_galaxy": resolve_ctx_home_galaxy(ctx),
        "universe_total_pages": max_g * 400,
        "last_sweep_started_ts": sweep_started_ts,
        "last_sweep_completed_ts": now_done,
        "next_sweep_due_ts": round(next_due, 3),
        "last_pages_scanned": counters.pages_scanned,
        "last_arrow_steps": counters.arrow_steps_used,
        "last_players_found": counters.players_found,
        "last_colonies_found": counters.colonies_found,
        "last_debris_found": counters.debris_found,
        "total_sweeps": safe_api_int(cur_prev.get("total_sweeps"), 0) + (1 if counters.pages_scanned > 0 else 0),
        "total_pages_scanned": safe_api_int(cur_prev.get("total_pages_scanned"), 0) + counters.pages_scanned,
    }
    apply_mode_sweep_completion_updates(
        ctx,
        updates,
        cur_prev,
        sweep_mode=batch.sweep_mode,
        start_sys=batch.cur_sys,
        planned_count=len(batch.sweep_targets),
        pages_scanned=counters.pages_scanned,
        is_chunked_cycle=batch.is_chunked_cycle,
        is_manual_run=batch.is_manual_run,
        universe_next_coords=counters.universe_next_coords,
        universe_pages_done=counters.universe_pages_done,
        sweep_started_ts=sweep_started_ts,
        now_done=now_done,
        aborted_reason=aborted_reason,
        next_cursor_sys=cur_sys,
    )
    return updates


def finalize_live_sweep(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    batch: SweepBatchPlan,
    counters: SweepRunCounters,
    *,
    sweep_started_ts: float,
    aborted_reason: str | None,
    get_state_fn: Callable[..., dict[str, object]],
    save_state_fn: Callable[..., dict[str, object]],
    on_publish_snapshot: Callable[[], None] | None,
) -> dict[str, object]:
    """Persist cursor/counters after a live galaxy sweep and build the canonical summary response."""
    cur_gal, cur_sys = compute_next_sweep_cursor(ctx, batch, counters)
    now_done = round(time.time(), 3)
    with browser_lock_context("galaxy_sweep_state"), ctx.lock:
        ctx.sweep_in_progress = False
        cur_prev = get_state_fn(now_ts=now_done, include_smart=False)
        updates = _build_sweep_state_updates(
            ctx,
            batch,
            counters,
            cur_prev,
            cur_gal=cur_gal,
            cur_sys=cur_sys,
            sweep_started_ts=sweep_started_ts,
            now_done=now_done,
            aborted_reason=aborted_reason,
        )
        updated_sw = save_state_fn(updates, ts=now_done)
        if not batch.is_manual_run and counters.pages_scanned > 0:
            note_auto_sweep_completed_for_ctx(ctx, now_ts=now_done)
        if counters.pages_scanned > 0:
            state_cache.refresh_raid_targets_locked(limit=250)
            refresh_smart_sweep_summary_for_ctx(ctx, updated_sw, now_ts=now_done, force=True)
            updated_sw = merge_smart_sweep_summary_for_ctx(
                ctx, {k: v for k, v in updated_sw.items() if k not in SMART_SWEEP_STATE_KEYS}
            )
        ctx.invalidate_dashboard_cache()
        cov_txt = f"{updated_sw.get('coverage_pct', 0.0)}%"
        if not batch.sweep_targets and batch.sweep_mode == "strategic":
            msg_summary = "No out-of-galaxy Spacia sectors are due for refresh right now."
        else:
            msg_summary = (
                f"Swept {counters.pages_scanned}/{len(batch.sweep_targets)} galaxy pages "
                f"[{batch.selection_mode} {batch.scan_phase}, coverage {cov_txt}] "
                f"(players={counters.players_found}, "
                f"colonies={counters.colonies_found if batch.collect_colonies else 'SKIP:full'}, "
                f"debris={counters.debris_found}); next cursor [{cur_gal:02d}:{cur_sys:03d}]."
            )
        if aborted_reason:
            msg_summary += f" ({aborted_reason})"
        record_sweep_action_log(
            ctx, batch, counters, cur_gal=cur_gal, cur_sys=cur_sys, cov_txt=cov_txt, msg_summary=msg_summary
        )
    if on_publish_snapshot is not None:
        on_publish_snapshot()
    payload: dict[str, object] = {
        "ok": True,
        "command": "galaxy_sweep",
        "executed": counters.pages_scanned > 0,
        "dry_run": False,
        "pages_planned": len(batch.sweep_targets),
        "pages_scanned": counters.pages_scanned,
        "arrow_steps": counters.arrow_steps_used,
        "players_found": counters.players_found,
        "colonies_found": counters.colonies_found,
        "debris_found": counters.debris_found,
        "collect_colonies": batch.collect_colonies,
        "selection_mode": batch.selection_mode,
        "scan_phase": batch.scan_phase,
        "explored_systems": updated_sw.get("explored_systems", 0),
        "total_systems": updated_sw.get("total_systems", 0),
        "coverage_pct": updated_sw.get("coverage_pct", 0.0),
        "sample_targets": batch.smart_summary.get("sample_targets", []),
        "visited_targets": [f"{g:02d}:{s:03d}" for g, s in batch.sweep_targets[: counters.pages_scanned]],
        "click_delay_seconds": batch.cfg_delay_s,
        "click_jitter_seconds": batch.cfg_jitter_s,
        "aborted_reason": aborted_reason,
        "message": msg_summary,
        "galaxy_sweep": updated_sw,
    }
    if batch.sweep_mode:
        payload["mode"] = batch.sweep_mode
    return sanitize_json_dict(payload)


def _init_sweep_batch_locked(
    ctx: BridgeContext,
    *,
    mode: str | None,
    reset_cursor: bool,
    pages: int | None,
    galaxy: int | None,
    start_system: int | None,
    dry_run: bool,
    is_manual: bool,
    sweep_started_ts: float,
    get_state_fn: Callable[..., dict[str, object]],
    save_state_fn: Callable[[Mapping[str, object], float | None], dict[str, object]],
    has_p0_p1_ready_fn: Callable[[], tuple[bool, str]] | None = None,
) -> SweepBatchPlan:
    with browser_lock_context("galaxy_sweep_state"), ctx.lock:
        ctx.sweep_preempt_event.clear()
        ctx.sweep_wake_event.clear()
        ctx.sweep_preempt_reason = None
        if not dry_run:
            ctx.sweep_in_progress = True
            ctx.sweep_is_manual = is_manual
            ctx.sweep_done_event.clear()
        sw_state = get_state_fn(now_ts=sweep_started_ts, include_smart=False)
        overdue_only = (
            (not is_manual) and (not dry_run) and has_p0_p1_ready_fn is not None and bool(has_p0_p1_ready_fn()[0])
        )
        batch = prepare_sweep_batch_locked(
            ctx,
            sw_state,
            mode=mode,
            reset_cursor=reset_cursor,
            is_manual=is_manual,
            overdue_only=overdue_only,
            pages=pages,
            galaxy=galaxy,
            start_system=start_system,
            sweep_started_ts=sweep_started_ts,
            allocated_normal=count_allocated_normal_planets(ctx.last_state),
        )
        start_upd: dict[str, object] = {
            "last_sweep_started_ts": sweep_started_ts,
            "click_delay_seconds": batch.cfg_delay_s,
            "click_jitter_seconds": batch.cfg_jitter_s,
        }
        if not dry_run:
            start_upd["active_sweep_mode"] = batch.sweep_mode or batch.selection_mode
            if batch.sweep_mode == "home":
                if reset_cursor:
                    start_upd["home_cursor_system"], start_upd["home_pages_done"] = 1, 0
                    start_upd["home_cycle_started_ts"] = sweep_started_ts
                if batch.is_chunked_cycle and is_manual:
                    start_upd["home_manual_active"] = True
            elif batch.sweep_mode == "universe":
                if reset_cursor:
                    start_upd["universe_cursor_galaxy"], start_upd["universe_cursor_system"] = 1, 1
                    start_upd["universe_pages_done"] = 0
                if batch.is_chunked_cycle and is_manual:
                    start_upd["universe_manual_active"] = True
        save_state_fn(start_upd, sweep_started_ts)
    return batch


def _execute_sweep_pages(
    ctx: BridgeContext,
    intel_sync: IntelSyncService,
    lifecycle: BridgeLifecycleService,
    state_cache: StateCacheService,
    batch: SweepBatchPlan,
    counters: SweepRunCounters,
    *,
    delay_range: tuple[float, float] | None,
    priority: str,
    is_manual: bool,
    enforce_scan_toggle: bool,
    sweep_views_fn: Callable[[], int],
    has_p0_escape_fn: Callable[[], tuple[bool, str]],
    has_p0_p1_ready_fn: Callable[[], tuple[bool, str]] | None,
    on_publish_snapshot: Callable[[], None] | None,
) -> str | None:
    if not batch.sweep_targets:
        return None
    purpose_ctx = (
        page_purpose("inactive_galaxy_refresh", rank=RANK_ACTION)
        if batch.sweep_mode == "inactive_stage0"
        else nullcontext()
    )
    try:
        with purpose_ctx, page_timing_scope(ctx):
            return run_sweep_pages_loop(
                ctx,
                intel_sync,
                lifecycle,
                batch,
                counters,
                delay_range=delay_range,
                priority=priority,
                is_manual=is_manual,
                enforce_scan_toggle=enforce_scan_toggle,
                sweep_views_fn=sweep_views_fn,
                has_p0_escape_fn=has_p0_escape_fn,
                has_p0_p1_ready_fn=has_p0_p1_ready_fn,
                on_publish_snapshot=on_publish_snapshot,
                record_state_fn=state_cache.record_state,
            )
    finally:
        flush_runtime_stats(ctx)


def run_galaxy_sweep_workflow(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    intel_sync: IntelSyncService,
    lifecycle: BridgeLifecycleService,
    *,
    mode: str | None = None,
    reset_cursor: bool = False,
    pages: int | None,
    galaxy: int | None,
    start_system: int | None,
    delay_range: tuple[float, float] | None,
    dry_run: bool,
    priority: str,
    automatic: bool,
    manual: bool | None,
    get_state_fn: Callable[..., dict[str, object]],
    save_state_fn: Callable[[Mapping[str, object], float | None], dict[str, object]],
    sweep_views_fn: Callable[[], int],
    has_p0_escape_fn: Callable[[], tuple[bool, str]],
    has_p0_p1_ready_fn: Callable[[], tuple[bool, str]] | None = None,
    on_publish_snapshot: Callable[[], None] | None,
) -> dict[str, object]:
    """Execute one complete dry-run or live galaxy sweep batch safely."""
    from backend.runtime.bridge._boot_warmup import ensure_boot_decision_caches_ready

    ensure_boot_decision_caches_ready(ctx)
    enforce_scan_toggle = (automatic or bool(ctx.strategy_config.allow_galaxy_scan)) and priority != "interactive"
    is_manual = bool(manual) if manual is not None else (not bool(automatic))
    eff_mode = normalize_sweep_mode(mode) or (
        "home" if (pages is None and galaxy is None and start_system is None) else None
    )
    early = check_sweep_start_preconditions(
        ctx,
        dry_run=dry_run,
        is_manual=is_manual,
        sweep_mode=eff_mode,
        get_state_fn=get_state_fn,
        has_p0_escape_fn=has_p0_escape_fn,
        has_p0_p1_ready_fn=has_p0_p1_ready_fn,
    )
    if early is not None:
        return early
    if not ctx.sweep_run_lock.acquire(blocking=False):
        with browser_lock_context("galaxy_sweep_state"), ctx.lock:
            cur_st = get_state_fn()
        return sweep_skip_payload(dry_run, "Galaxy sweep is already in progress.", cur_st, in_progress=True)
    sweep_started_ts = round(time.time(), 3)
    try:
        batch = _init_sweep_batch_locked(
            ctx,
            mode=mode,
            reset_cursor=reset_cursor,
            pages=pages,
            galaxy=galaxy,
            start_system=start_system,
            dry_run=dry_run,
            is_manual=is_manual,
            sweep_started_ts=sweep_started_ts,
            get_state_fn=get_state_fn,
            save_state_fn=save_state_fn,
            has_p0_p1_ready_fn=has_p0_p1_ready_fn,
        )
        if dry_run:
            with browser_lock_context("galaxy_sweep_state"), ctx.lock:
                return build_dry_run_sweep_payload(batch, get_state_fn(now_ts=sweep_started_ts, include_smart=False))
        counters = SweepRunCounters(prev_browser_coords=ctx.last_galaxy_browser_coords)
        aborted_reason = _execute_sweep_pages(
            ctx,
            intel_sync,
            lifecycle,
            state_cache,
            batch,
            counters,
            delay_range=delay_range,
            priority=priority,
            is_manual=is_manual,
            enforce_scan_toggle=enforce_scan_toggle,
            sweep_views_fn=sweep_views_fn,
            has_p0_escape_fn=has_p0_escape_fn,
            has_p0_p1_ready_fn=has_p0_p1_ready_fn,
            on_publish_snapshot=on_publish_snapshot,
        )
        return finalize_live_sweep(
            ctx,
            state_cache,
            batch,
            counters,
            sweep_started_ts=sweep_started_ts,
            aborted_reason=aborted_reason,
            get_state_fn=get_state_fn,
            save_state_fn=lambda upd, ts=None: save_state_fn(upd, ts),
            on_publish_snapshot=on_publish_snapshot,
        )
    finally:
        with browser_lock_context("galaxy_sweep_state"), ctx.lock:
            ctx.sweep_in_progress = False
            ctx.sweep_is_manual = False
            ctx.sweep_done_event.set()
        ctx.sweep_run_lock.release()
