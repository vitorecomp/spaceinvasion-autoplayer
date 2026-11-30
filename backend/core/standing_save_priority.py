"""Standing-save `[flush, standing save]` first-two-non-P0 ranking and arrival facade."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from collections.abc import Set as AbstractSet
from typing import Any

from backend.core._standing_save_arrival import (
    STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS,
    STANDING_SAVE_HUB_RECHECK_COOLDOWN_SECONDS,
    collect_standing_save_return_etas,
    extract_standing_save_queue_eta,
    has_matured_non_standing_fleet_queue,
    has_matured_standing_save_return,
    matured_standing_save_keys,
    min_standing_save_eta_seconds,
    preserve_unlanded_standing_save_queues,
    prune_arrived_standing_save_queues,
    standing_save_enabled_in_config,
)
from backend.core.model import PlannedAction
from backend.core.night_save_flush import (
    is_night_flush_starbase_action_runnable,
    strip_night_flush_hold_tag,
)
from backend.core.standing_save import is_standing_save_action

_STARBASE_SHIP_ID: int = 16
_NON_FLUSH_BLOCK_MARKERS: tuple[str, ...] = (
    "[hold:",
    "[waiting",
    "fleet slots",
    "slot held",
    "paused",
    "probation",
    "hostile",
    "not enough",
    "insufficient",
    "shortfall",
    "cooldown",
    "busy",
)


def is_flush_blocked_only_standing_save(act: PlannedAction) -> bool:
    """Return True when non-P0 standing save `act` is executable now (or held solely by `[Hold: Flush ...]`)."""
    if not is_standing_save_action(act) or str(act.priority or "").strip().upper() == "P0":
        return False
    if bool(act.executable_now):
        return True
    cleaned, had_flush = strip_night_flush_hold_tag(act.reason)
    if not had_flush or not act.missing.is_zero():
        return False
    cleaned_l = cleaned.lower()
    return not any(marker in cleaned_l for marker in _NON_FLUSH_BLOCK_MARKERS)


def is_standing_save_waiting_for_flush(act: PlannedAction) -> bool:
    """Return True when non-P0 standing save `act` is executable solely after `[Hold: Flush ...]`."""
    return (
        not bool(act.executable_now)
        and strip_night_flush_hold_tag(act.reason)[1]
        and is_flush_blocked_only_standing_save(act)
    )


def collect_due_standing_save_pids(actions: Sequence[PlannedAction]) -> frozenset[int]:
    """Return planet IDs having a due non-P0 standing save (ready now or held only by flush)."""
    return frozenset(int(act.planet_id) for act in actions if is_flush_blocked_only_standing_save(act))


def collect_immediate_flush_pids(
    actions: Sequence[PlannedAction],
    *,
    due_save_pids: AbstractSet[int] | None = None,
    excluded_pids: AbstractSet[int] = frozenset(),
    eligible_flush_fn: Callable[[PlannedAction], bool] | None = None,
) -> frozenset[int]:
    """Return planet IDs with a flush-held due standing save and runnable `BUILD_SHIP(s16)` flush."""
    flush_held_pids = frozenset(int(act.planet_id) for act in actions if is_standing_save_waiting_for_flush(act))
    if due_save_pids is not None:
        flush_held_pids &= due_save_pids
    if not flush_held_pids:
        return frozenset()
    out: set[int] = set()
    for act in actions:
        pid = int(act.planet_id)
        if (
            pid not in flush_held_pids
            or pid in excluded_pids
            or act.kind != "BUILD_SHIP"
            or act.target_id != _STARBASE_SHIP_ID
        ):
            continue
        if not is_night_flush_starbase_action_runnable(act):
            continue
        if eligible_flush_fn is not None and not eligible_flush_fn(act):
            continue
        out.add(pid)
    return frozenset(out)


def standing_save_pair_rank(
    act: PlannedAction,
    *,
    due_save_pids: AbstractSet[int],
    flush_pids: AbstractSet[int] | None = None,
) -> int:
    """Return `-1` for `P0`, `0` for runnable paired `BUILD_SHIP(s16)` flush, `1` for due standing save, else `2`."""
    if str(act.priority or "").strip().upper() == "P0":
        return -1
    if not due_save_pids:
        return 2
    pid = int(act.planet_id)
    if pid not in due_save_pids:
        return 2
    if (
        act.kind == "BUILD_SHIP"
        and act.target_id == _STARBASE_SHIP_ID
        and (flush_pids is None or pid in flush_pids)
        and is_night_flush_starbase_action_runnable(act)
    ):
        return 0
    if is_flush_blocked_only_standing_save(act):
        return 1
    return 2


def sort_actions_with_standing_save_first(
    actions: Sequence[PlannedAction],
    *,
    key: Callable[[PlannedAction], Any] | None = None,
    eligible_flush_fn: Callable[[PlannedAction], bool] | None = None,
) -> list[PlannedAction]:
    """Return `actions` ordered with `P0` first, then `(runnable flush, due standing save)`, then `key`."""
    act_list = list(actions)
    due_pids = collect_due_standing_save_pids(act_list)
    if not due_pids:
        return act_list if key is None else sorted(act_list, key=key)
    flush_pids = collect_immediate_flush_pids(act_list, due_save_pids=due_pids, eligible_flush_fn=eligible_flush_fn)
    if key is None:
        return sorted(act_list, key=lambda a: standing_save_pair_rank(a, due_save_pids=due_pids, flush_pids=flush_pids))
    return sorted(
        act_list,
        key=lambda a: (standing_save_pair_rank(a, due_save_pids=due_pids, flush_pids=flush_pids), key(a)),
    )


def apply_fleet_slot_or_priority_resort(
    actions: list[PlannedAction],
    *,
    key: Callable[[PlannedAction], Any] | None = None,
) -> None:
    """Sort `actions` in place placing `P0` then `[runnable flush, standing save]` first ahead of `key`."""
    actions[:] = sort_actions_with_standing_save_first(actions, key=key)


__all__ = [
    "STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS",
    "STANDING_SAVE_HUB_RECHECK_COOLDOWN_SECONDS",
    "apply_fleet_slot_or_priority_resort",
    "collect_due_standing_save_pids",
    "collect_immediate_flush_pids",
    "collect_standing_save_return_etas",
    "extract_standing_save_queue_eta",
    "has_matured_non_standing_fleet_queue",
    "has_matured_standing_save_return",
    "is_flush_blocked_only_standing_save",
    "is_standing_save_waiting_for_flush",
    "matured_standing_save_keys",
    "min_standing_save_eta_seconds",
    "preserve_unlanded_standing_save_queues",
    "prune_arrived_standing_save_queues",
    "sort_actions_with_standing_save_first",
    "standing_save_enabled_in_config",
    "standing_save_pair_rank",
]
