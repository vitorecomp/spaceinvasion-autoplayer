"""Hard per-tick wall-clock and action budgets for `internalMessages` background auto-sync."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import time

from backend.runtime.bridge._message_hygiene import normalize_message_folder

MESSAGE_SYNC_MAX_NON_URGENT_FOLDERS: int = 1
MESSAGE_EXPAND_MAX_FETCHES: int = 4
MESSAGE_DELETE_MAX_CLICKS: int = 20
MESSAGE_SYNC_MAX_SECONDS: float = 18.0


@dataclass
class MessageSyncBudget:
    """Mutable per-tick cap state enforced under `ctx.lock` (remaining work waits for later ticks)."""

    spio_urgent: bool = False
    battle_urgent: bool = False
    max_non_urgent_folders: int = MESSAGE_SYNC_MAX_NON_URGENT_FOLDERS
    remaining_expands: int = MESSAGE_EXPAND_MAX_FETCHES
    remaining_checkbox_clicks: int = MESSAGE_DELETE_MAX_CLICKS
    deadline_mono: float | None = None
    clock_fn: Callable[[], float] | None = None
    non_urgent_opened: int = 0

    def time_expired(self) -> bool:
        """Return True once the per-tick elapsed wall/monotonic budget has been reached."""
        if self.deadline_mono is None:
            return False
        now_fn = time.monotonic if self.clock_fn is None else self.clock_fn
        return float(now_fn()) >= self.deadline_mono

    def try_open_folder(self, folder: str) -> bool:
        """Consume a non-urgent folder slot when due, rejecting folders past budget or deadline."""
        if self.time_expired():
            return False
        key = normalize_message_folder(folder)
        urgent = (key == "spio" and self.spio_urgent) or (key == "battle" and self.battle_urgent)
        if not urgent:
            if self.non_urgent_opened >= self.max_non_urgent_folders:
                return False
            self.non_urgent_opened += 1
        return True


def create_message_sync_budget(
    *,
    force: bool = False,
    spio_urgent: bool = False,
    battle_urgent: bool = False,
    clock_fn: Callable[[], float] | None = None,
) -> MessageSyncBudget | None:
    """Build the default 1-non-urgent / 4-expand / 20-click / 18s tick budget (or None when forced)."""
    if force:
        return None
    now_fn = time.monotonic if clock_fn is None else clock_fn
    return MessageSyncBudget(
        spio_urgent=spio_urgent,
        battle_urgent=battle_urgent,
        deadline_mono=float(now_fn()) + MESSAGE_SYNC_MAX_SECONDS,
        clock_fn=now_fn,
    )


__all__ = [
    "MESSAGE_DELETE_MAX_CLICKS",
    "MESSAGE_EXPAND_MAX_FETCHES",
    "MESSAGE_SYNC_MAX_NON_URGENT_FOLDERS",
    "MESSAGE_SYNC_MAX_SECONDS",
    "MessageSyncBudget",
    "create_message_sync_budget",
]
