"""Preemption checks, post-snapshot deferral scope, and single-lock compat helper for `get_state`."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.model import GameState
from backend.core.page_purpose import command_context
from backend.runtime.bridge import _gate_hygiene as _gh
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._context_locks import has_pending_p0_browser_waiter
from backend.runtime.bridge._hostile_watch import read_client_snapshot_fetch_flags, read_client_snapshot_flags
from backend.runtime.bridge._lock_timing import timed_state_phase
from backend.runtime.bridge._plan_helpers import has_urgent_p0_escape_flight
from backend.runtime.bridge._planet_switch_hold import is_planet_switch_hold_active
from backend.runtime.bridge._restart_priority import should_defer_browser_admission
from backend.runtime.bridge._resume_safe import apply_post_record_home_resume, should_consume_post_gate_fast_resume
from backend.runtime.bridge._runtime_persist_scope import is_sync_state_snapshot_forced, live_state_persist_scope
from backend.runtime.bridge._session_loss_breadcrumb import auth_url_capture_scope
from backend.runtime.bridge._shutdown import browser_command_marker_scope
from backend.runtime.bridge._shutdown_state import is_shutting_down
from backend.runtime.bridge._standing_save_hub_read import fetch_hub_or_full_snapshot_locked
from backend.runtime.bridge._tick_sync_budget import (
    STATE_FETCH_ERRORS,
    handle_live_state_fetch_error,
    run_post_state_record_syncs,
    tick_sync_budget_scope,
)
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked
from backend.session.auth import AntiBotChallengeError
from backend.session.client import GameBrowserClient

_DEFER_POST_SNAPSHOT_SYNCS: ContextVar[bool] = ContextVar("defer_post_snapshot_syncs", default=False)


def is_post_snapshot_syncs_deferred() -> bool:
    """Return True when `read_snapshot` should defer background panel syncs to the Phase-2 lock."""
    return bool(_DEFER_POST_SNAPSHOT_SYNCS.get())


@contextmanager
def defer_post_snapshot_syncs_scope(enabled: bool = True) -> Iterator[None]:
    """Defer `run_post_snapshot_syncs` out of `read_snapshot` into post-release Phase 2."""
    tok = _DEFER_POST_SNAPSHOT_SYNCS.set(bool(enabled))
    try:
        yield
    finally:
        _DEFER_POST_SNAPSHOT_SYNCS.reset(tok)


def _is_browser_lock_busy_off_lock(ctx: BridgeContext) -> bool:
    try:
        return bool(ctx.lock.locked())
    except AttributeError:
        return False


def resolve_post_sync_preempt_reason(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    holding_lock: bool = False,
    on_is_galaxy_scan_blocking: Callable[[], bool] | None = None,
) -> str | None:
    """Return a non-empty reason string when Phase-2 background syncs must defer."""
    if is_shutting_down(ctx):
        return "shutting_down"
    if ctx.browser_restart.in_progress:
        return "browser_restart"
    if is_universe_mismatch_blocked(ctx):
        return "universe_mismatch"
    if ctx.bot_control.get("paused") or ctx.bot_control.get("captcha_blocked") or ctx.bot_control.get("login_blocked"):
        return "paused_or_gated"
    if ctx.rate_limit_remaining() > 0.0:
        return "rate_limited"
    if is_planet_switch_hold_active(ctx):
        return "planet_switch_hold"
    if on_is_galaxy_scan_blocking is not None and on_is_galaxy_scan_blocking():
        return "galaxy_scan_in_progress"
    if has_active_hostile_attack(state) or has_active_hostile_attack(ctx.last_state):
        return "hostile_attack"
    if has_urgent_p0_escape_flight(ctx)[0]:
        return "p0_escape_flight"
    if has_pending_p0_browser_waiter(ctx):
        return "p0_waiter"
    if not holding_lock and _is_browser_lock_busy_off_lock(ctx):
        return "browser_lock_busy"
    restart_held, _rsn, _st = should_defer_browser_admission(ctx, cmd_name="get_state", latch_if_blocked=False)
    return "restart_priority" if restart_held else None


def consume_satisfied_phase1_permit(
    ctx: BridgeContext,
    state: GameState,
    permit: _gh.PostGateSyncPermit | None,
    persist_runtime_fn: Callable[[], None] | None,
) -> None:
    """Consume post-gate tick permit when Phase 1 already satisfied `research`/`shipyard` or generic sync."""
    if permit is None or not permit.active or has_active_hostile_attack(state):
        return
    if permit.allowed_sync in (None, "research", "shipyard"):
        _gh.consume_post_gate_tick_sync(ctx, permit)
        if persist_runtime_fn is not None:
            persist_runtime_fn()


def record_phase1_snapshot(
    ctx: BridgeContext,
    client: GameBrowserClient,
    raw_snap: GameState,
    *,
    requested_buildings: bool,
    requested_research: bool,
    requested_shipyard: bool,
    include_home: bool,
    fast_resume: bool,
    record_state_fn: Callable[..., GameState],
    persist_runtime_fn: Callable[[], None] | None,
) -> tuple[GameState, bool, bool, bool]:
    """Record a Phase-1 snapshot with actual fetch flags and apply home resume hooks."""
    obs_active, obs_home = read_client_snapshot_flags(client)
    act_b, act_r, act_s = read_client_snapshot_fetch_flags(
        client,
        requested_buildings=requested_buildings,
        requested_research=requested_research,
        requested_shipyard=requested_shipyard,
    )
    fetched_home = bool(include_home and obs_home)
    consume_fast = should_consume_post_gate_fast_resume(ctx, fetched_home=fetched_home, fast_resume=fast_resume)
    with timed_state_phase("record_state_s"):
        merged = record_state_fn(
            raw_snap,
            fetched_buildings=act_b,
            fetched_research=act_r,
            fetched_shipyard=act_s,
            fetched_home=fetched_home,
            observed_active_planet=obs_active,
        )
    apply_post_record_home_resume(
        ctx,
        fetched_home=fetched_home,
        fast_resume=fast_resume,
        consume_fast=consume_fast,
        persist_runtime_fn=persist_runtime_fn,
    )
    return merged, act_b, act_r, act_s


def run_live_state_fetch_locked(
    ctx: BridgeContext,
    *,
    include_buildings: bool,
    include_home: bool,
    need_research: bool,
    need_shipyard: bool,
    fast_resume: bool,
    post_gate_permit: _gh.PostGateSyncPermit | None,
    research_planet_id: int | None,
    read_snapshot_fn: Callable[..., GameState],
    sync_spio_fn: Callable[[GameBrowserClient, GameState, str], int] | None,
    record_state_fn: Callable[..., GameState],
    persist_runtime_fn: Callable[[], None] | None,
    on_antibot_pause: Callable[[AntiBotChallengeError], None],
    on_publish_snapshot: Callable[[], None] | None,
) -> GameState:
    """Compatibility single-lock helper for callers invoking `_fetch_live_state_locked` directly."""
    permit = post_gate_permit or _gh.PostGateSyncPermit()
    defer_live_persist = (not is_sync_state_snapshot_forced()) and bool(ctx.rank_samples)

    def _record_full(
        c: BridgeContext,
        cl: GameBrowserClient,
        snap: GameState,
        *,
        requested_buildings: bool,
        requested_research: bool,
        requested_shipyard: bool,
        include_home: bool,
        fast_resume: bool,
        permit: object,
        sync_spio_fn: Callable[[GameBrowserClient, GameState, str], int] | None,
        record_state_fn: Callable[..., GameState],
        persist_runtime_fn: Callable[[], None] | None,
    ) -> GameState:
        merged, act_b, act_r, act_s = record_phase1_snapshot(
            c,
            cl,
            snap,
            requested_buildings=requested_buildings,
            requested_research=requested_research,
            requested_shipyard=requested_shipyard,
            include_home=include_home,
            fast_resume=fast_resume,
            record_state_fn=record_state_fn,
            persist_runtime_fn=persist_runtime_fn,
        )
        eff_permit = permit if isinstance(permit, _gh.PostGateSyncPermit) else None
        with timed_state_phase("post_syncs_s"):
            return run_post_state_record_syncs(
                c,
                cl,
                merged,
                fast_resume=fast_resume,
                include_buildings=act_b,
                need_research=act_r,
                need_shipyard=act_s,
                fetched_home=False,
                consume_fast_resume_flag=False,
                include_panel_syncs=False,
                sync_spio_fn=sync_spio_fn,
                record_state_fn=record_state_fn,
                post_gate_permit=eff_permit,
                persist_runtime_fn=persist_runtime_fn,
            )

    with (
        command_context("get_state", overwrite=False),
        browser_command_marker_scope(ctx, command="get_state"),
        _gh.post_gate_sync_scope(permit),
        tick_sync_budget_scope(),
        live_state_persist_scope(ctx, flush_fn=persist_runtime_fn, enabled=defer_live_persist),
    ):
        try:
            with (
                ctx.client_factory(ctx.debug_port) as client,
                auth_url_capture_scope(ctx, client, clear_on_success=True),
            ):
                return fetch_hub_or_full_snapshot_locked(
                    ctx,
                    client,
                    include_home=include_home,
                    include_buildings=include_buildings,
                    need_research=need_research,
                    need_shipyard=need_shipyard,
                    fast_resume=fast_resume,
                    research_planet_id=research_planet_id,
                    permit=permit,
                    read_snapshot_fn=read_snapshot_fn,
                    sync_spio_fn=sync_spio_fn,
                    record_state_fn=record_state_fn,
                    persist_runtime_fn=persist_runtime_fn,
                    record_full_fn=_record_full,
                )
        except STATE_FETCH_ERRORS as exc:
            handle_live_state_fetch_error(
                ctx, exc, on_antibot_pause=on_antibot_pause, on_publish_snapshot=on_publish_snapshot
            )
            raise


__all__ = [
    "consume_satisfied_phase1_permit",
    "defer_post_snapshot_syncs_scope",
    "is_post_snapshot_syncs_deferred",
    "record_phase1_snapshot",
    "resolve_post_sync_preempt_reason",
    "run_live_state_fetch_locked",
]
