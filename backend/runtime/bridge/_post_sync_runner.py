"""Split-lock `GET /state` Phase-1 snapshot + preemptible Phase-2 post-sync runner."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import time

from backend.core.model import GameState
from backend.core.page_purpose import command_context
from backend.runtime.bridge import _gate_hygiene as _gh
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import GalaxyScanInProgressError
from backend.runtime.bridge._ledgers_plan_eval import bind_bridge_bounded_wait_sink
from backend.runtime.bridge._lock_hold_meter import browser_lock_context
from backend.runtime.bridge._lock_timing import note_state_read_plan, timed_state_phase
from backend.runtime.bridge._post_sync_preempt import (
    consume_satisfied_phase1_permit,
    defer_post_snapshot_syncs_scope,
    is_post_snapshot_syncs_deferred,
    record_phase1_snapshot,
    resolve_post_sync_preempt_reason,
    run_live_state_fetch_locked,
)
from backend.runtime.bridge._restart_priority import raise_if_restart_priority_hold
from backend.runtime.bridge._runtime_persist_scope import is_sync_state_snapshot_forced, live_state_persist_scope
from backend.runtime.bridge._runtime_stats_flush import record_first_browser_call_for_ctx
from backend.runtime.bridge._session_loss_breadcrumb import auth_url_capture_scope
from backend.runtime.bridge._shutdown import browser_command_marker_scope
from backend.runtime.bridge._standing_save_hub_read import try_standing_save_hub_overview_fetch_locked
from backend.runtime.bridge._state_fast_cache import get_state_lock_scopes
from backend.runtime.bridge._state_freshness import should_fetch_expired_research
from backend.runtime.bridge._state_helpers import resolve_get_state_cache_hit, resolve_state_read_plan
from backend.runtime.bridge._tick_sync_budget import (
    STATE_FETCH_ERRORS,
    create_post_snapshot_tick_budget,
    handle_live_state_fetch_error,
    resolve_post_sync_budget_seconds,
    run_post_state_record_syncs,
    tick_sync_budget_scope,
)
from backend.runtime.bridge.universe_guard import raise_if_automation_blocked
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient


@dataclass(frozen=True)
class _SplitStateHooks:
    is_home_fresh_fn: Callable[[float], bool]
    refresh_cached_economy_fn: Callable[[GameState], GameState]
    serialize_enriched_state_fn: Callable[..., dict[str, object]]
    read_snapshot_fn: Callable[..., GameState]
    sync_spio_fn: Callable[[GameBrowserClient, GameState, str], int] | None
    record_state_fn: Callable[..., GameState]
    persist_runtime_fn: Callable[[], None] | None
    on_antibot_pause: Callable[[AntiBotChallengeError], None]
    on_publish_snapshot: Callable[[], None] | None
    on_is_galaxy_scan_blocking: Callable[[], bool] | None
    on_galaxy_scan_busy_msg: Callable[[], str] | None
    monotonic_fn: Callable[[], float]
    resolve_cache_hit_fn: Callable[..., tuple[bool, int | None]]


@dataclass(frozen=True)
class _Phase1Result:
    early_resp: dict[str, object] | None = None
    early_merged: GameState | None = None
    has_early: bool = False
    merged: GameState | None = None
    fast_resume: bool = False
    include_buildings: bool = True
    need_research: bool = False
    need_shipyard: bool = False
    permit: _gh.PostGateSyncPermit | None = None


def _check_phase1_preflight_locked(
    ctx: BridgeContext,
    hooks: _SplitStateHooks,
    *,
    include_buildings: bool,
) -> tuple[_Phase1Result | None, int | None, float]:
    raise_if_automation_blocked(ctx)
    if ctx.bot_control.get("login_blocked"):
        fallback = "Log in / join universe in the browser, then Resume."
        raise SpaceInvasionAuthError(str(ctx.bot_control.get("login_message") or fallback))
    ctx.raise_if_rate_limited()
    if hooks.on_is_galaxy_scan_blocking is not None and hooks.on_is_galaxy_scan_blocking():
        if ctx.last_state is not None:
            resp = hooks.serialize_enriched_state_fn(
                hooks.refresh_cached_economy_fn(ctx.last_state), sweep_in_progress=True
            )
            return _Phase1Result(early_resp=resp, has_early=True), None, 0.0
        msg = (
            hooks.on_galaxy_scan_busy_msg() if hooks.on_galaxy_scan_busy_msg is not None else "Galaxy scan in progress."
        )
        raise GalaxyScanInProgressError(msg)
    if ctx.last_state is None:
        ctx.active_planet_confirmed, ctx.last_home_fetched, ctx.last_home_at = False, False, None
    now_mono = hooks.monotonic_fn()
    can_hit, safety_lab_pid = hooks.resolve_cache_hit_fn(
        ctx, include_buildings=include_buildings, now=now_mono, home_fresh=hooks.is_home_fresh_fn(now_mono)
    )
    if can_hit and ctx.last_state is not None:
        resp = hooks.serialize_enriched_state_fn(hooks.refresh_cached_economy_fn(ctx.last_state))
        return _Phase1Result(early_resp=resp, has_early=True), None, now_mono
    raise_if_restart_priority_hold(ctx, cmd_name="get_state", latch_if_blocked=False)
    return None, safety_lab_pid, now_mono


def _run_phase1_snapshot_locked(
    ctx: BridgeContext, hooks: _SplitStateHooks, *, include_buildings: bool, defer_live_persist: bool
) -> _Phase1Result:
    with live_state_persist_scope(ctx, flush_fn=hooks.persist_runtime_fn, enabled=defer_live_persist):
        with browser_lock_context("get_state"), ctx.tracked_browser_lock:
            early, safety_lab_pid, now_mono = _check_phase1_preflight_locked(
                ctx, hooks, include_buildings=include_buildings
            )
            if early is not None:
                return early
            eff_b, eff_home, need_r, need_s, fast_resume, permit = resolve_state_read_plan(
                ctx, include_buildings=include_buildings, now=now_mono
            )
            note_state_read_plan(
                cache_hit=False,
                include_buildings=eff_b,
                need_research=need_r,
                need_shipyard=need_s,
                include_home=eff_home,
            )
            expired_lab_pid = should_fetch_expired_research(ctx, now_mono=now_mono) if need_r else None
            eff_r_pid = safety_lab_pid if safety_lab_pid is not None else expired_lab_pid
            record_first_browser_call_for_ctx(ctx, command_fallback="get_state")
            with (
                command_context("get_state", overwrite=False),
                browser_command_marker_scope(ctx, command="get_state"),
                bind_bridge_bounded_wait_sink(ctx, command="get_state"),
                _gh.post_gate_sync_scope(permit),
                defer_post_snapshot_syncs_scope(True),
            ):
                try:
                    with (
                        ctx.client_factory(ctx.debug_port) as client,
                        auth_url_capture_scope(ctx, client, clear_on_success=True),
                    ):
                        hub_st = try_standing_save_hub_overview_fetch_locked(
                            ctx,
                            client,
                            include_home=eff_home,
                            include_buildings=eff_b,
                            need_research=need_r,
                            need_shipyard=need_s,
                            record_state_fn=hooks.record_state_fn,
                        )
                        if hub_st is not None:
                            return _Phase1Result(
                                early_resp=hooks.serialize_enriched_state_fn(hub_st),
                                early_merged=hub_st,
                                has_early=True,
                            )
                        raw_snap = hooks.read_snapshot_fn(
                            client,
                            include_buildings=eff_b,
                            include_research=need_r,
                            include_shipyard=need_s,
                            include_home=eff_home,
                            return_home=False,
                            priority="normal",
                            research_planet_id=eff_r_pid if need_r else None,
                        )
                        merged, act_b, act_r, act_s = record_phase1_snapshot(
                            ctx,
                            client,
                            raw_snap,
                            requested_buildings=eff_b,
                            requested_research=need_r,
                            requested_shipyard=need_s,
                            include_home=eff_home,
                            fast_resume=fast_resume,
                            record_state_fn=hooks.record_state_fn,
                            persist_runtime_fn=hooks.persist_runtime_fn,
                        )
                        return _Phase1Result(
                            merged=merged,
                            fast_resume=fast_resume,
                            include_buildings=act_b,
                            need_research=act_r,
                            need_shipyard=act_s,
                            permit=permit,
                        )
                except STATE_FETCH_ERRORS as exc:
                    handle_live_state_fetch_error(
                        ctx,
                        exc,
                        on_antibot_pause=hooks.on_antibot_pause,
                        on_publish_snapshot=hooks.on_publish_snapshot,
                    )
                    raise


def _run_phase2_post_syncs_locked(
    ctx: BridgeContext, hooks: _SplitStateHooks, phase1: _Phase1Result, *, defer_live_persist: bool
) -> GameState:
    base_state = phase1.merged
    assert base_state is not None
    with live_state_persist_scope(ctx, flush_fn=hooks.persist_runtime_fn, enabled=defer_live_persist):
        with browser_lock_context("get_state"), ctx.tracked_browser_lock:
            cur_state = ctx.last_state if ctx.last_state is not None else base_state
            if resolve_post_sync_preempt_reason(
                ctx, cur_state, holding_lock=True, on_is_galaxy_scan_blocking=hooks.on_is_galaxy_scan_blocking
            ):
                consume_satisfied_phase1_permit(ctx, cur_state, phase1.permit, hooks.persist_runtime_fn)
                return cur_state
            budget = create_post_snapshot_tick_budget(ctx, cur_state)
            if budget.max_seconds <= 0.0:
                consume_satisfied_phase1_permit(ctx, cur_state, phase1.permit, hooks.persist_runtime_fn)
                return cur_state
            permit = phase1.permit or _gh.PostGateSyncPermit()
            with (
                command_context("get_state", overwrite=False),
                browser_command_marker_scope(ctx, command="get_state"),
                bind_bridge_bounded_wait_sink(ctx, command="get_state"),
                _gh.post_gate_sync_scope(permit),
                tick_sync_budget_scope(budget),
            ):
                try:
                    with (
                        ctx.client_factory(ctx.debug_port) as client,
                        auth_url_capture_scope(ctx, client, clear_on_success=True),
                    ):
                        with timed_state_phase("post_syncs_s"):
                            return run_post_state_record_syncs(
                                ctx,
                                client,
                                cur_state,
                                fast_resume=False,
                                include_buildings=phase1.include_buildings,
                                need_research=phase1.need_research,
                                need_shipyard=phase1.need_shipyard,
                                fetched_home=False,
                                consume_fast_resume_flag=False,
                                include_panel_syncs=True,
                                sync_spio_fn=hooks.sync_spio_fn,
                                record_state_fn=hooks.record_state_fn,
                                post_gate_permit=permit,
                                persist_runtime_fn=hooks.persist_runtime_fn,
                            )
                except STATE_FETCH_ERRORS as exc:
                    handle_live_state_fetch_error(
                        ctx,
                        exc,
                        on_antibot_pause=hooks.on_antibot_pause,
                        on_publish_snapshot=hooks.on_publish_snapshot,
                    )
                    raise


def run_split_get_state_cycle(
    ctx: BridgeContext,
    *,
    include_buildings: bool,
    is_home_fresh_fn: Callable[[float], bool],
    refresh_cached_economy_fn: Callable[[GameState], GameState],
    serialize_enriched_state_fn: Callable[..., dict[str, object]],
    read_snapshot_fn: Callable[..., GameState],
    sync_spio_fn: Callable[[GameBrowserClient, GameState, str], int] | None,
    record_state_fn: Callable[..., GameState],
    persist_runtime_fn: Callable[[], None] | None,
    on_antibot_pause: Callable[[AntiBotChallengeError], None],
    on_publish_snapshot: Callable[[], None] | None,
    on_is_galaxy_scan_blocking: Callable[[], bool] | None,
    on_galaxy_scan_busy_msg: Callable[[], str] | None,
    monotonic_fn: Callable[[], float] | None = None,
    resolve_cache_hit_fn: Callable[..., tuple[bool, int | None]] | None = None,
) -> tuple[dict[str, object], GameState | None]:
    """Run Phase-1 snapshot under `ctx.lock`, release for preemptors, then Phase-2 post-syncs."""
    hooks = _SplitStateHooks(
        is_home_fresh_fn=is_home_fresh_fn,
        refresh_cached_economy_fn=refresh_cached_economy_fn,
        serialize_enriched_state_fn=serialize_enriched_state_fn,
        read_snapshot_fn=read_snapshot_fn,
        sync_spio_fn=sync_spio_fn,
        record_state_fn=record_state_fn,
        persist_runtime_fn=persist_runtime_fn,
        on_antibot_pause=on_antibot_pause,
        on_publish_snapshot=on_publish_snapshot,
        on_is_galaxy_scan_blocking=on_is_galaxy_scan_blocking,
        on_galaxy_scan_busy_msg=on_galaxy_scan_busy_msg,
        monotonic_fn=monotonic_fn or time.monotonic,
        resolve_cache_hit_fn=resolve_cache_hit_fn or resolve_get_state_cache_hit,
    )
    defer_live_persist = (not is_sync_state_snapshot_forced()) and bool(ctx.rank_samples)
    with get_state_lock_scopes(ctx):
        phase1 = _run_phase1_snapshot_locked(
            ctx, hooks, include_buildings=include_buildings, defer_live_persist=defer_live_persist
        )
        if phase1.has_early and phase1.early_resp is not None:
            return phase1.early_resp, phase1.early_merged
        merged = phase1.merged
        assert merged is not None
        skip_phase2 = (
            phase1.fast_resume
            or resolve_post_sync_preempt_reason(
                ctx, merged, holding_lock=False, on_is_galaxy_scan_blocking=on_is_galaxy_scan_blocking
            )
            is not None
            or resolve_post_sync_budget_seconds(ctx, merged) <= 0.0
        )
        if skip_phase2:
            consume_satisfied_phase1_permit(ctx, merged, phase1.permit, persist_runtime_fn)
            return serialize_enriched_state_fn(merged), merged
        updated = _run_phase2_post_syncs_locked(ctx, hooks, phase1, defer_live_persist=defer_live_persist)
        return serialize_enriched_state_fn(updated), updated


__all__ = [
    "defer_post_snapshot_syncs_scope",
    "is_post_snapshot_syncs_deferred",
    "resolve_post_sync_preempt_reason",
    "run_live_state_fetch_locked",
    "run_split_get_state_cycle",
]
