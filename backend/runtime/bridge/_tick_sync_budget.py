"""Shared per-tick lock budget for background panel/message syncs under `ctx.lock` (`escape-fast`)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import time

from backend.core.bounded_poll import SyncBudgetTimeoutError, run_with_poll_deadline
from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.model import GameState
from backend.core.page_purpose import command_context
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import _gate_hygiene as _gh
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, GalaxyScanInProgressError
from backend.runtime.bridge._lock_timing import timed_state_phase
from backend.runtime.bridge._message_budget import overdue_fleet_catchup_scope
from backend.runtime.bridge._runtime_persist_scope import is_sync_state_snapshot_forced, live_state_persist_scope
from backend.runtime.bridge._session_loss_breadcrumb import auth_url_capture_scope, handle_live_state_auth_loss
from backend.runtime.bridge._shutdown import browser_command_marker_scope
from backend.runtime.bridge._standing_save_hub_read import fetch_hub_or_full_snapshot_locked
from backend.runtime.logs import append_crash_debug_log
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError

STATE_FETCH_ERRORS: tuple[type[Exception], ...] = (SpaceInvasionAuthError, *BRIDGE_RUNTIME_ERRORS)


def handle_live_state_fetch_error(
    ctx: BridgeContext,
    exc: BaseException,
    *,
    on_antibot_pause: Callable[[AntiBotChallengeError], None],
    on_publish_snapshot: Callable[[], None] | None,
) -> None:
    """Apply rate-limit, anti-bot pause, and crash-log side effects for live state read errors."""
    log_event: str | None = None
    if isinstance(exc, RateLimitError):
        ctx.record_server_rate_limit(exc)
        log_event = "rate_limit"
    elif isinstance(exc, AntiBotChallengeError):
        on_antibot_pause(exc)
        if on_publish_snapshot is not None:
            on_publish_snapshot()
        log_event = "antibot_challenge"
    elif isinstance(exc, STATE_FETCH_ERRORS):
        if isinstance(exc, SpaceInvasionAuthError):
            handle_live_state_auth_loss(ctx, exc)
        log_event = None if isinstance(exc, (ApiRequestError, GalaxyScanInProgressError)) else "state_error"
    if log_event is not None and ctx.log_dir is not None:
        append_crash_debug_log(component="api_server.get_state", event=log_event, error=exc)


SYNC_BUDGET_MAX_SECONDS_PER_TICK: float = 20.0
SYNC_DEFER_PANEL_AFTER_SECONDS: float = 8.0
SYNC_MAX_BACKGROUND_PANELS_PER_TICK: int = 1


@dataclass
class TickSyncBudget:
    """Bounds background panel and message sync work within a single locked tick."""

    started_mono: float
    max_seconds: float = SYNC_BUDGET_MAX_SECONDS_PER_TICK
    max_panels: int = SYNC_MAX_BACKGROUND_PANELS_PER_TICK
    panels_run: int = 0
    message_sync_ran: bool = False
    hostile_abort: bool = False

    def elapsed_seconds(self, now_mono: float | None = None) -> float:
        """Return non-negative elapsed seconds since this tick budget started."""
        cur = time.monotonic() if now_mono is None else float(now_mono)
        return max(0.0, cur - self.started_mono)

    def remaining_seconds(self, now_mono: float | None = None) -> float:
        """Return remaining seconds inside this tick's background-sync budget."""
        return max(0.0, self.max_seconds - self.elapsed_seconds(now_mono))

    def mark_hostile(self) -> None:
        """Latch hostile abort so no further optional syncs run in this tick."""
        self.hostile_abort = True

    def can_run_panel(
        self,
        state: GameState | None = None,
        *,
        now_mono: float | None = None,
        counts_toward_panel_cap: bool = True,
    ) -> bool:
        """Return True when another optional panel sync may run on this tick."""
        if self.hostile_abort or has_active_hostile_attack(state):
            self.hostile_abort = True
            return False
        cur = time.monotonic() if now_mono is None else float(now_mono)
        if self.remaining_seconds(cur) <= 0.0:
            return False
        if not counts_toward_panel_cap or self.panels_run < self.max_panels:
            return True
        return (not self.message_sync_ran) and self.elapsed_seconds(cur) < SYNC_DEFER_PANEL_AFTER_SECONDS

    def can_run_messages(self, state: GameState | None = None, *, now_mono: float | None = None) -> bool:
        """Return True when unread message sync may run on this tick."""
        if self.hostile_abort or has_active_hostile_attack(state):
            self.hostile_abort = True
            return False
        return (not self.message_sync_ran) and self.remaining_seconds(now_mono) > 0.0

    def run_panel(
        self,
        ctx: BridgeContext,
        state: GameState | None,
        sync_fn: Callable[[], object],
        *,
        counts_toward_panel_cap: bool = True,
    ) -> bool:
        """Execute `sync_fn` only if budget permits; count background panels against `max_panels`."""
        if not self.can_run_panel(state, counts_toward_panel_cap=counts_toward_panel_cap):
            return False
        if self.max_seconds >= 2.0 and self.remaining_seconds() < 0.75:
            return False
        views_before = _safe_total_views(ctx)
        res = run_with_poll_deadline(self.started_mono + self.max_seconds, sync_fn, default=False, label="panel_sync")
        ran = (res is True) or (_safe_total_views(ctx) > views_before)
        if ran and counts_toward_panel_cap:
            self.panels_run += 1
        return ran

    def run_messages(self, ctx: BridgeContext, state: GameState | None, sync_fn: Callable[[], int]) -> int:
        """Execute `sync_fn` only if budget permits; mark ran when pages were read or rows ingested."""
        if not self.can_run_messages(state) or (self.max_seconds >= 2.0 and self.remaining_seconds() < 0.75):
            return 0
        views_before = _safe_total_views(ctx)
        dl = self.started_mono + self.max_seconds
        ingested = int(run_with_poll_deadline(dl, sync_fn, default=0, label="tick_messages") or 0)
        if ingested > 0 or _safe_total_views(ctx) > views_before:
            self.message_sync_ran = True
        return ingested


def _safe_total_views(ctx: BridgeContext) -> int:
    try:
        return int(ctx.page_limiter.total_views())
    except (AttributeError, TypeError, ValueError):
        return 0


def run_post_state_record_syncs(
    ctx: BridgeContext,
    client: GameBrowserClient,
    merged: GameState,
    *,
    fast_resume: bool,
    include_buildings: bool,
    need_research: bool,
    need_shipyard: bool,
    fetched_home: bool = False,
    consume_fast_resume_flag: bool = False,
    sync_spio_fn: Callable[[GameBrowserClient, GameState, str], int] | None,
    record_state_fn: Callable[..., GameState],
    post_gate_permit: _gh.PostGateSyncPermit | None = None,
    persist_runtime_fn: Callable[[], None] | None = None,
) -> GameState:
    """Run unread-spio & space-pass syncs within tick lock budget, skipping completely during hostile attacks."""
    from backend.runtime.bridge._resume_safe import apply_post_record_home_resume

    apply_post_record_home_resume(
        ctx,
        fetched_home=fetched_home,
        fast_resume=fast_resume,
        consume_fast=consume_fast_resume_flag,
        persist_runtime_fn=persist_runtime_fn,
    )
    if fast_resume:
        return merged
    budget = active_or_new_tick_sync_budget()
    if has_active_hostile_attack(merged):
        budget.mark_hostile()
        return merged
    from backend.runtime.bridge._boot_probation import is_boot_probation_active
    from backend.runtime.bridge._intel_spio_sync import is_overdue_fleet_sync_due
    from backend.runtime.bridge._planet_switch_hold import is_planet_switch_hold_active
    from backend.runtime.bridge._space_pass import sync_space_pass_if_due
    from backend.runtime.bridge._stacking_check import sync_stacking_check_if_due
    from backend.runtime.bridge.specialization import sync_specialization_if_due

    if is_planet_switch_hold_active(ctx):
        return merged

    spio_rec_kw: dict[str, object] = {
        "fetched_buildings": include_buildings,
        "fetched_research": need_research,
        "fetched_shipyard": need_shipyard,
        "fetched_home": False,
        "observed_active_planet": False,
        "update_snapshot_ts": False,
    }
    if sync_spio_fn is not None:
        if budget.run_messages(ctx, merged, lambda: sync_spio_fn(client, merged, "normal")) > 0:
            merged = record_state_fn(merged, **spio_rec_kw)
        elif (
            not budget.message_sync_ran
            and not budget.hostile_abort
            and not include_buildings
            and not has_active_hostile_attack(merged)
            and ctx.rate_limit_remaining() <= 0.0
            and is_overdue_fleet_sync_due(ctx, merged)
        ):
            views_before = _safe_total_views(ctx)
            with overdue_fleet_catchup_scope():
                try:
                    catchup_ingested = int(sync_spio_fn(client, merged, "normal") or 0)
                except SyncBudgetTimeoutError:
                    catchup_ingested = 0
            if catchup_ingested > 0 or _safe_total_views(ctx) > views_before:
                budget.message_sync_ran = True
            if catchup_ingested > 0:
                merged = record_state_fn(merged, **spio_rec_kw)

    if _gh.is_post_gate_sync_allowed("space_pass"):
        budget.run_panel(
            ctx,
            merged,
            lambda: sync_space_pass_if_due(ctx, client, priority="normal"),
            counts_toward_panel_cap=is_boot_probation_active(ctx),
        )
    budget.run_panel(ctx, merged, lambda: sync_specialization_if_due(ctx, client, merged, priority="normal"))
    budget.run_panel(
        ctx, merged, lambda: sync_stacking_check_if_due(ctx, client, merged), counts_toward_panel_cap=False
    )
    if post_gate_permit is not None and post_gate_permit.active:
        _gh.consume_post_gate_tick_sync(ctx, post_gate_permit)
        if persist_runtime_fn is not None:
            persist_runtime_fn()
    return merged


def record_live_snapshot_and_post_syncs(
    ctx: BridgeContext,
    client: GameBrowserClient,
    raw_snap: GameState,
    *,
    requested_buildings: bool,
    requested_research: bool,
    requested_shipyard: bool,
    include_home: bool,
    fast_resume: bool,
    permit: _gh.PostGateSyncPermit | None,
    sync_spio_fn: Callable[[GameBrowserClient, GameState, str], int] | None,
    record_state_fn: Callable[..., GameState],
    persist_runtime_fn: Callable[[], None] | None,
) -> GameState:
    """Record live snapshot using actual fetch flags and run budgeted post-record syncs."""
    from backend.runtime.bridge._hostile_watch import read_client_snapshot_fetch_flags, read_client_snapshot_flags
    from backend.runtime.bridge._resume_safe import should_consume_post_gate_fast_resume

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
    with timed_state_phase("post_syncs_s"):
        return run_post_state_record_syncs(
            ctx,
            client,
            merged,
            fast_resume=fast_resume,
            include_buildings=act_b,
            need_research=act_r,
            need_shipyard=act_s,
            fetched_home=fetched_home,
            consume_fast_resume_flag=consume_fast,
            sync_spio_fn=sync_spio_fn,
            record_state_fn=record_state_fn,
            post_gate_permit=permit,
            persist_runtime_fn=persist_runtime_fn,
        )


_ACTIVE_TICK_BUDGET: ContextVar[TickSyncBudget | None] = ContextVar("tick_sync_budget", default=None)


def current_tick_sync_budget() -> TickSyncBudget | None:
    """Return the active shared `TickSyncBudget` for the current locked tick, if any."""
    return _ACTIVE_TICK_BUDGET.get()


def active_or_new_tick_sync_budget(
    *, max_seconds: float | None = None, max_panels: int | None = None
) -> TickSyncBudget:
    """Return the active tick budget or a fresh standalone instance when called outside a scope."""
    eff_s = SYNC_BUDGET_MAX_SECONDS_PER_TICK if max_seconds is None else float(max_seconds)
    eff_p = SYNC_MAX_BACKGROUND_PANELS_PER_TICK if max_panels is None else int(max_panels)
    return _ACTIVE_TICK_BUDGET.get() or TickSyncBudget(
        started_mono=time.monotonic(), max_seconds=eff_s, max_panels=eff_p
    )


@contextmanager
def tick_sync_budget_scope(
    budget: TickSyncBudget | None = None, *, max_seconds: float | None = None, max_panels: int | None = None
) -> Iterator[TickSyncBudget]:
    """Bind or reuse a shared per-tick `TickSyncBudget` for nested sync stages under `ctx.lock`."""
    if budget is None and (existing := _ACTIVE_TICK_BUDGET.get()) is not None:
        yield existing
        return
    eff_s = SYNC_BUDGET_MAX_SECONDS_PER_TICK if max_seconds is None else float(max_seconds)
    eff_p = SYNC_MAX_BACKGROUND_PANELS_PER_TICK if max_panels is None else int(max_panels)
    eff = budget or TickSyncBudget(started_mono=time.monotonic(), max_seconds=eff_s, max_panels=eff_p)
    tok = _ACTIVE_TICK_BUDGET.set(eff)
    try:
        yield eff
    finally:
        _ACTIVE_TICK_BUDGET.reset(tok)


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
    """Execute live browser state read + budgeted post-syncs with standardized error handling."""
    permit = post_gate_permit or _gh.PostGateSyncPermit()
    defer_live_persist = (not is_sync_state_snapshot_forced()) and bool(ctx.rank_samples)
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
                    record_full_fn=record_live_snapshot_and_post_syncs,
                )
        except STATE_FETCH_ERRORS as exc:
            handle_live_state_fetch_error(
                ctx, exc, on_antibot_pause=on_antibot_pause, on_publish_snapshot=on_publish_snapshot
            )
            raise


__all__ = [
    "STATE_FETCH_ERRORS",
    "SYNC_BUDGET_MAX_SECONDS_PER_TICK",
    "SYNC_DEFER_PANEL_AFTER_SECONDS",
    "SYNC_MAX_BACKGROUND_PANELS_PER_TICK",
    "TickSyncBudget",
    "active_or_new_tick_sync_budget",
    "current_tick_sync_budget",
    "handle_live_state_fetch_error",
    "record_live_snapshot_and_post_syncs",
    "run_live_state_fetch_locked",
    "run_post_state_record_syncs",
    "tick_sync_budget_scope",
]
