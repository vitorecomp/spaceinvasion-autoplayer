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
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import _gate_hygiene as _gh
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, GalaxyScanInProgressError
from backend.runtime.bridge._hostile_lifecycle import (
    is_enemy_spy_watch_active,
    resolve_seconds_since_last_valid_home_observation,
)
from backend.runtime.bridge._message_budget import overdue_fleet_catchup_scope
from backend.runtime.bridge._session_loss_breadcrumb import handle_live_state_auth_loss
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


SYNC_BUDGET_MAX_SECONDS_PER_TICK: float = 35.0
SYNC_FOLDER_MIN_REMAINING_SECONDS: float = 18.0
ENEMY_SPY_WATCH_SYNC_CEILING_SECONDS: float = 50.0
SYNC_DEFER_PANEL_AFTER_SECONDS: float = 8.0
SYNC_MAX_BACKGROUND_PANELS_PER_TICK: int = 1


@dataclass
class TickSyncBudget:
    """Bounds background panel and message sync work within a single locked pass."""

    started_mono: float
    max_seconds: float = SYNC_BUDGET_MAX_SECONDS_PER_TICK
    max_panels: int = SYNC_MAX_BACKGROUND_PANELS_PER_TICK
    max_message_folders: int = 1
    min_folder_remaining_seconds: float | None = None
    enforce_single_panel_per_tick: bool = True
    clock_fn: Callable[[], float] | None = None
    panels_run: int = 0
    folders_opened: int = 0
    message_sync_ran: bool = False
    hostile_abort: bool = False

    def _now(self, now_mono: float | None = None) -> float:
        if now_mono is not None:
            return float(now_mono)
        return float(time.monotonic() if self.clock_fn is None else self.clock_fn())

    def elapsed_seconds(self, now_mono: float | None = None) -> float:
        """Return non-negative elapsed seconds since this tick budget started."""
        return max(0.0, self._now(now_mono) - self.started_mono)

    def remaining_seconds(self, now_mono: float | None = None) -> float:
        """Return remaining seconds inside this tick's background-sync budget."""
        return max(0.0, self.max_seconds - self.elapsed_seconds(now_mono))

    def resolved_min_folder_remaining_seconds(self) -> float:
        """Return minimum remaining seconds required to open a message folder."""
        val = (
            SYNC_FOLDER_MIN_REMAINING_SECONDS
            if self.min_folder_remaining_seconds is None
            else self.min_folder_remaining_seconds
        )
        return max(0.0, float(val))

    def note_folder_opened(self) -> None:
        """Record that a message folder was opened in this pass."""
        self.folders_opened += 1
        self.message_sync_ran = True

    def mark_hostile(self) -> None:
        """Latch hostile abort so no further optional syncs run in this tick."""
        self.hostile_abort = True

    def can_open_message_folder(self, state: GameState | None = None, *, now_mono: float | None = None) -> bool:
        """Return True when unread message folder sync may start under cap and min-remaining guards."""
        if self.hostile_abort or has_active_hostile_attack(state):
            self.hostile_abort = True
            return False
        if self.panels_run > 0 or self.message_sync_ran or self.folders_opened >= self.max_message_folders:
            return False
        rem = self.remaining_seconds(now_mono)
        return rem > 0.0 and rem >= self.resolved_min_folder_remaining_seconds()

    def can_run_panel(
        self,
        state: GameState | None = None,
        *,
        now_mono: float | None = None,
        counts_toward_panel_cap: bool = True,
    ) -> bool:
        """Return True when another optional panel sync may run on this pass."""
        if self.hostile_abort or has_active_hostile_attack(state):
            self.hostile_abort = True
            return False
        if self.message_sync_ran or self.folders_opened > 0:
            return False
        cur = self._now(now_mono)
        if self.remaining_seconds(cur) <= 0.0:
            return False
        if counts_toward_panel_cap or self.enforce_single_panel_per_tick:
            if self.panels_run < self.max_panels:
                return True
            if not self.enforce_single_panel_per_tick and self.elapsed_seconds(cur) < SYNC_DEFER_PANEL_AFTER_SECONDS:
                return True
            return False
        return True

    def can_run_messages(self, state: GameState | None = None, *, now_mono: float | None = None) -> bool:
        """Return True when unread message sync may run on this pass."""
        return self.can_open_message_folder(state, now_mono=now_mono)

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
        res = run_with_poll_deadline(
            self.started_mono + self.max_seconds,
            sync_fn,
            default=False,
            clock_fn=self.clock_fn,
            label="panel_sync",
        )
        ran = (res is True) or (_safe_total_views(ctx) > views_before)
        if ran and (counts_toward_panel_cap or self.enforce_single_panel_per_tick):
            self.panels_run += 1
        return ran

    def run_messages(self, ctx: BridgeContext, state: GameState | None, sync_fn: Callable[[], int]) -> int:
        """Execute `sync_fn` only if budget permits; mark ran when pages were read or rows ingested."""
        if not self.can_run_messages(state) or (self.max_seconds >= 2.0 and self.remaining_seconds() < 0.75):
            return 0
        views_before = _safe_total_views(ctx)
        dl = self.started_mono + self.max_seconds
        ingested = int(
            run_with_poll_deadline(dl, sync_fn, default=0, clock_fn=self.clock_fn, label="tick_messages") or 0
        )
        if ingested > 0 or _safe_total_views(ctx) > views_before:
            self.message_sync_ran = True
            if self.folders_opened == 0:
                self.folders_opened = 1
        return ingested


def resolve_post_sync_budget_seconds(ctx: BridgeContext, state: GameState | None) -> float:
    """Return Phase-2 budget seconds (`35s`, clamped to 50s `enemy_spy_watch_active` ceiling)."""
    cap = max(0.0, float(SYNC_BUDGET_MAX_SECONDS_PER_TICK))
    if is_enemy_spy_watch_active(ctx, state):
        obs_age = resolve_seconds_since_last_valid_home_observation(ctx)
        if obs_age is None:
            return 0.0
        cap = min(cap, max(0.0, float(ENEMY_SPY_WATCH_SYNC_CEILING_SECONDS) - float(obs_age)))
    return cap


def create_post_snapshot_tick_budget(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    clock_fn: Callable[[], float] | None = None,
) -> TickSyncBudget:
    """Create a fresh post-snapshot `TickSyncBudget` sized after `read_full_snapshot`."""
    now_val = float(time.monotonic() if clock_fn is None else clock_fn())
    return TickSyncBudget(
        started_mono=now_val,
        max_seconds=resolve_post_sync_budget_seconds(ctx, state),
        max_panels=SYNC_MAX_BACKGROUND_PANELS_PER_TICK,
        max_message_folders=1,
        min_folder_remaining_seconds=None,
        enforce_single_panel_per_tick=True,
        clock_fn=clock_fn,
    )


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
    include_panel_syncs: bool = False,
    sync_spio_fn: Callable[[GameBrowserClient, GameState, str], int] | None,
    record_state_fn: Callable[..., GameState],
    post_gate_permit: _gh.PostGateSyncPermit | None = None,
    persist_runtime_fn: Callable[[], None] | None = None,
) -> GameState:
    """Run prioritized unread message/panel syncs (`spio > battle > fleet > panels`) under budget."""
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
    from backend.runtime.bridge._state_helpers import run_post_snapshot_syncs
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
            and budget.folders_opened == 0
            and budget.panels_run == 0
            and not budget.hostile_abort
            and not include_buildings
            and not has_active_hostile_attack(merged)
            and not is_enemy_spy_watch_active(ctx, merged)
            and budget.remaining_seconds() >= budget.resolved_min_folder_remaining_seconds()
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
                budget.note_folder_opened()
            if catchup_ingested > 0:
                merged = record_state_fn(merged, **spio_rec_kw)

    if not budget.message_sync_ran and budget.folders_opened == 0 and not budget.hostile_abort:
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
        if include_panel_syncs and budget.can_run_panel(merged):
            run_post_snapshot_syncs(ctx, client, merged, priority="normal")
    if post_gate_permit is not None and post_gate_permit.active and not budget.hostile_abort:
        panel_permitted = not (budget.message_sync_ran or budget.folders_opened > 0)
        if post_gate_permit.allowed_sync in (None, "research", "shipyard") or panel_permitted:
            _gh.consume_post_gate_tick_sync(ctx, post_gate_permit)
            if persist_runtime_fn is not None:
                persist_runtime_fn()
    return merged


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
    eff = budget or TickSyncBudget(
        started_mono=time.monotonic(),
        max_seconds=eff_s,
        max_panels=eff_p,
        min_folder_remaining_seconds=0.0,
        enforce_single_panel_per_tick=False,
    )
    tok = _ACTIVE_TICK_BUDGET.set(eff)
    try:
        yield eff
    finally:
        _ACTIVE_TICK_BUDGET.reset(tok)


__all__ = [
    "ENEMY_SPY_WATCH_SYNC_CEILING_SECONDS",
    "STATE_FETCH_ERRORS",
    "SYNC_BUDGET_MAX_SECONDS_PER_TICK",
    "SYNC_DEFER_PANEL_AFTER_SECONDS",
    "SYNC_FOLDER_MIN_REMAINING_SECONDS",
    "SYNC_MAX_BACKGROUND_PANELS_PER_TICK",
    "TickSyncBudget",
    "active_or_new_tick_sync_budget",
    "create_post_snapshot_tick_budget",
    "current_tick_sync_budget",
    "handle_live_state_fetch_error",
    "resolve_post_sync_budget_seconds",
    "run_post_state_record_syncs",
    "tick_sync_budget_scope",
]
