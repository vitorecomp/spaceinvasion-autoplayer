"""Hard per-tick wall-clock and action budgets for `internalMessages` background auto-sync."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
import threading
import time
from weakref import WeakKeyDictionary

from backend.core.bounded_poll import bind_poll_deadline
from backend.core.model import GameState, classify_queue_mission, is_in_flight_fleet_job
from backend.runtime.bridge._context import BridgeContext

MESSAGE_SYNC_MAX_NON_URGENT_FOLDERS: int = 1
MESSAGE_EXPAND_MAX_FETCHES: int = 4
BATTLE_EXPAND_MAX_FETCHES: int = 8
MESSAGE_DELETE_MAX_CLICKS: int = 20
MESSAGE_SYNC_MAX_SECONDS: float = 18.0
OVERDUE_FLEET_CATCHUP_MAX_SECONDS: float = 12.0
RECENT_RECYCLE_GRACE_SECONDS: float = 3600.0
SYNC_MESSAGES_DEFAULT_MAX_SECONDS: float = 45.0
SYNC_MESSAGES_MAX_SECONDS_CAP: float = 120.0
SYNC_MESSAGES_DEFAULT_MAX_PAGES: int = 2
SYNC_MESSAGES_MAX_PAGES_CAP: int = 20
SYNC_MESSAGES_HOME_OBS_YIELD_SECONDS: float = 150.0

_OVERDUE_FLEET_CATCHUP: ContextVar[bool] = ContextVar("overdue_fleet_catchup", default=False)
_RECENT_RECYCLE_LOCK = threading.Lock()
_RECENT_RECYCLE_AT_BY_CTX: WeakKeyDictionary[BridgeContext, float] = WeakKeyDictionary()


def has_active_recycle_fleet(state: GameState | None) -> bool:
    """Return True when any in-flight `RECYCLE` fleet exists in `state.active_queues`."""
    if state is None:
        return False
    return any(
        is_in_flight_fleet_job(q) and classify_queue_mission(q) == "RECYCLE" for q in (state.active_queues or ())
    )


def update_and_check_recent_recycle_fleet(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    now_mono: float | None = None,
) -> bool:
    """Record active `RECYCLE` fleets and keep the returning grace window open for 1h after arrival."""
    now = time.monotonic() if now_mono is None else float(now_mono)
    active = has_active_recycle_fleet(state)
    with _RECENT_RECYCLE_LOCK:
        if active:
            _RECENT_RECYCLE_AT_BY_CTX[ctx] = now
            return True
        last_ts = float(_RECENT_RECYCLE_AT_BY_CTX.get(ctx, 0.0))
    return last_ts > 0.0 and 0.0 <= (now - last_ts) <= RECENT_RECYCLE_GRACE_SECONDS


def order_due_message_folders(
    chosen: Sequence[str],
    *,
    all_folders: Sequence[str],
    spio_urgent: bool,
    battle_urgent: bool,
    battle_priority: bool = False,
    last_read_at_fn: Callable[[str], float],
) -> list[str]:
    """Order `spio` (urgent/unread) > `battle` (urgent/priority) ahead of stalest-read rotation."""
    out = list(chosen)
    if len(out) <= 1:
        return out
    order_idx = {str(ft): idx for idx, ft in enumerate(all_folders)}

    def _tier(ft: str) -> int:
        if ft == "spio" and spio_urgent:
            return 0
        if ft == "battle" and battle_urgent:
            return 1
        if ft == "battle" and battle_priority:
            return 2
        return 3

    out.sort(key=lambda ft: (_tier(ft), float(last_read_at_fn(ft)), order_idx.get(ft, len(order_idx))))
    return out


def is_overdue_fleet_catchup_active() -> bool:
    """Return True inside a bounded overdue-fleet floor catchup pass."""
    return bool(_OVERDUE_FLEET_CATCHUP.get())


@contextmanager
def overdue_fleet_catchup_scope() -> Iterator[None]:
    """Scope one bounded overdue-fleet floor pass after snapshot sync budget elapsed."""
    tok = _OVERDUE_FLEET_CATCHUP.set(True)
    try:
        with bind_poll_deadline(time.monotonic() + OVERDUE_FLEET_CATCHUP_MAX_SECONDS, label="overdue_fleet_catchup"):
            yield
    finally:
        _OVERDUE_FLEET_CATCHUP.reset(tok)


def normalize_folder_key_simple(folder: str) -> str:
    """Normalize a SpaceInvasion folder name without importing `_message_hygiene`."""
    cleaned = str(folder or "").strip().lower()
    return "inbox" if (not cleaned or cleaned == "all") else cleaned


@dataclass
class MessageSyncBudget:
    """Mutable per-tick cap state enforced under `ctx.lock` (remaining work waits for later ticks)."""

    spio_urgent: bool = False
    battle_urgent: bool = False
    max_non_urgent_folders: int = MESSAGE_SYNC_MAX_NON_URGENT_FOLDERS
    remaining_expands: int = MESSAGE_EXPAND_MAX_FETCHES
    remaining_battle_expands: int = BATTLE_EXPAND_MAX_FETCHES
    remaining_checkbox_clicks: int = MESSAGE_DELETE_MAX_CLICKS
    deadline_mono: float | None = None
    clock_fn: Callable[[], float] | None = None
    non_urgent_opened: int = 0
    max_total_folders: int | None = None
    total_folders_opened: int = 0
    min_remaining_seconds: float = 0.0
    on_folder_opened: Callable[[str], None] | None = None

    def remaining_expands_for(self, folder: str) -> int:
        """Return remaining expand allowance for `folder` (`battle` has dedicated reserve)."""
        if normalize_folder_key_simple(folder) == "battle":
            return max(0, int(self.remaining_battle_expands))
        return max(0, int(self.remaining_expands))

    def consume_expands_for(self, folder: str, used: int) -> None:
        """Deduct used expand operations from `folder`'s expand budget pool."""
        cnt = max(0, int(used))
        if normalize_folder_key_simple(folder) == "battle":
            self.remaining_battle_expands = max(0, self.remaining_battle_expands - cnt)
        else:
            self.remaining_expands = max(0, self.remaining_expands - cnt)

    def remaining_seconds(self) -> float | None:
        """Return remaining wall/monotonic seconds until `deadline_mono`, or None if unbounded."""
        if self.deadline_mono is None:
            return None
        now_fn = time.monotonic if self.clock_fn is None else self.clock_fn
        return max(0.0, self.deadline_mono - float(now_fn()))

    def time_expired(self) -> bool:
        """Return True once the per-tick elapsed wall/monotonic budget has been reached."""
        if self.deadline_mono is None:
            return False
        now_fn = time.monotonic if self.clock_fn is None else self.clock_fn
        return float(now_fn()) >= self.deadline_mono

    def try_open_folder(self, folder: str) -> bool:
        """Consume a folder slot when due, rejecting folders past cap, min-remaining guard, or deadline."""
        if self.time_expired():
            return False
        rem = self.remaining_seconds()
        if self.min_remaining_seconds > 0.0 and rem is not None and rem < self.min_remaining_seconds:
            return False
        if self.max_total_folders is not None and self.total_folders_opened >= self.max_total_folders:
            return False
        key = normalize_folder_key_simple(folder)
        urgent = (key == "spio" and self.spio_urgent) or (key == "battle" and self.battle_urgent)
        if not urgent:
            if self.non_urgent_opened >= self.max_non_urgent_folders:
                return False
            self.non_urgent_opened += 1
        self.total_folders_opened += 1
        if self.on_folder_opened is not None:
            self.on_folder_opened(key)
        return True


def create_message_sync_budget(
    *,
    force: bool = False,
    spio_urgent: bool = False,
    battle_urgent: bool = False,
    max_seconds: float | None = None,
    clock_fn: Callable[[], float] | None = None,
    max_total_folders: int | None = None,
    min_remaining_seconds: float = 0.0,
    on_folder_opened: Callable[[str], None] | None = None,
) -> MessageSyncBudget | None:
    """Build the default 1-non-urgent / 4-expand / 20-click / 18s tick budget (or None when forced)."""
    if force:
        return None
    now_fn = time.monotonic if clock_fn is None else clock_fn
    cap_seconds = MESSAGE_SYNC_MAX_SECONDS if max_seconds is None else max(0.0, float(max_seconds))
    return MessageSyncBudget(
        spio_urgent=spio_urgent,
        battle_urgent=battle_urgent,
        deadline_mono=float(now_fn()) + cap_seconds,
        clock_fn=now_fn,
        max_total_folders=max_total_folders,
        min_remaining_seconds=max(0.0, float(min_remaining_seconds)),
        on_folder_opened=on_folder_opened,
    )


def create_interactive_message_sync_budget(
    *,
    deadline_mono: float,
    clock_fn: Callable[[], float] | None = None,
) -> MessageSyncBudget:
    """Build a per-pass budget for interactive `sync_messages` sharing a bounded deadline."""
    now_fn = time.monotonic if clock_fn is None else clock_fn
    return MessageSyncBudget(
        spio_urgent=True,
        battle_urgent=True,
        max_non_urgent_folders=100,
        remaining_expands=MESSAGE_EXPAND_MAX_FETCHES,
        remaining_checkbox_clicks=MESSAGE_DELETE_MAX_CLICKS,
        deadline_mono=float(deadline_mono),
        clock_fn=now_fn,
    )


def build_message_sync_budget_for_tick(
    *,
    tick_budget: object | None,
    force: bool,
    spio_urgent: bool,
    battle_urgent: bool,
    catchup_fleet: bool,
    rem_tick: float | None,
    clock_fn: Callable[[], float],
) -> MessageSyncBudget | None:
    """Resolve `MessageSyncBudget` capped to any active `TickSyncBudget` or standalone 18s ceiling."""
    if force:
        return None
    if catchup_fleet:
        return create_message_sync_budget(
            spio_urgent=spio_urgent,
            battle_urgent=battle_urgent,
            max_seconds=OVERDUE_FLEET_CATCHUP_MAX_SECONDS,
            clock_fn=clock_fn,
        )
    if tick_budget is not None:
        tb_rem = tick_budget.remaining_seconds()  # type: ignore[attr-defined]
        eff_rem = tb_rem if rem_tick is None else min(float(rem_tick), float(tb_rem))
        return create_message_sync_budget(
            spio_urgent=spio_urgent,
            battle_urgent=battle_urgent,
            max_seconds=max(0.0, float(eff_rem)),
            clock_fn=clock_fn,
            max_total_folders=tick_budget.max_message_folders,  # type: ignore[attr-defined]
            min_remaining_seconds=tick_budget.resolved_min_folder_remaining_seconds(),  # type: ignore[attr-defined]
            on_folder_opened=lambda _ft: tick_budget.note_folder_opened(),  # type: ignore[attr-defined]
        )
    cap_s = min(MESSAGE_SYNC_MAX_SECONDS, max(0.0, float(rem_tick))) if rem_tick is not None else None
    return create_message_sync_budget(
        spio_urgent=spio_urgent, battle_urgent=battle_urgent, max_seconds=cap_s, clock_fn=clock_fn
    )


def grant_delete_grace_budget(budget: MessageSyncBudget, *, min_grace_seconds: float = 5.0) -> MessageSyncBudget:
    """Extend `budget`'s deadline by `min_grace_seconds` when exhausted so open-page deletes still execute."""
    if budget.deadline_mono is None:
        return budget
    now_fn = time.monotonic if budget.clock_fn is None else budget.clock_fn
    min_deadline = float(now_fn()) + max(0.5, float(min_grace_seconds))
    if float(budget.deadline_mono) >= min_deadline:
        return budget
    return replace(budget, deadline_mono=min_deadline, clock_fn=now_fn)


__all__ = [
    "BATTLE_EXPAND_MAX_FETCHES",
    "MESSAGE_DELETE_MAX_CLICKS",
    "MESSAGE_EXPAND_MAX_FETCHES",
    "MESSAGE_SYNC_MAX_NON_URGENT_FOLDERS",
    "MESSAGE_SYNC_MAX_SECONDS",
    "MessageSyncBudget",
    "OVERDUE_FLEET_CATCHUP_MAX_SECONDS",
    "RECENT_RECYCLE_GRACE_SECONDS",
    "SYNC_MESSAGES_DEFAULT_MAX_PAGES",
    "SYNC_MESSAGES_DEFAULT_MAX_SECONDS",
    "SYNC_MESSAGES_HOME_OBS_YIELD_SECONDS",
    "SYNC_MESSAGES_MAX_PAGES_CAP",
    "SYNC_MESSAGES_MAX_SECONDS_CAP",
    "build_message_sync_budget_for_tick",
    "create_interactive_message_sync_budget",
    "create_message_sync_budget",
    "grant_delete_grace_budget",
    "has_active_recycle_fleet",
    "is_overdue_fleet_catchup_active",
    "normalize_folder_key_simple",
    "order_due_message_folders",
    "overdue_fleet_catchup_scope",
    "update_and_check_recent_recycle_fleet",
]
