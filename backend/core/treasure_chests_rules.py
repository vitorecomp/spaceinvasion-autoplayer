"""Pure stdlib+core helpers for Treasure Chests event week and Space Pass progress."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core.coercion import coerce_int
from backend.core.event_rules import EVENT_TREASURE_CHESTS, active_event_from_calendar

DEFAULT_TREASURE_CHESTS_GOAL: int = 400
DEFAULT_TREASURE_WEEKLY_MAX: int = 1400

_TREASURE_TASK_TOKENS: tuple[str, ...] = (
    "treasure",
    "gold chest",
    "schatztruhen",
)


def find_treasure_chests_space_pass_task(space_pass_status: object) -> dict[str, object] | None:
    """Return the weekly Space Pass Treasure Chests task mapping if present."""
    if not isinstance(space_pass_status, Mapping):
        return None
    raw_tasks = space_pass_status.get("tasks")
    if not isinstance(raw_tasks, Sequence) or isinstance(raw_tasks, (str, bytes)):
        return None
    for task in raw_tasks:
        if not isinstance(task, Mapping):
            continue
        blob = f"{task.get('name') or ''} {task.get('description') or ''}".lower()
        if any(tok in blob for tok in _TREASURE_TASK_TOKENS):
            return dict(task)
    return None


def resolve_treasure_chests_event_state(
    state_or_stats: object,
    config: object | None = None,
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Compute Treasure Chests week state, Space Pass chest pace, weekly total, and priority."""
    rs_obj = getattr(state_or_stats, "raid_stats", state_or_stats)
    rs = rs_obj if isinstance(rs_obj, Mapping) else {}
    cal_enabled = bool(getattr(config, "event_calendar_enabled", True)) if config is not None else True
    full_events = bool(getattr(config, "full_events_mode", False)) if config is not None else False

    cal_info = active_event_from_calendar(rs.get("event_calendar"), now_ts=now_ts)
    event_active = bool(cal_enabled and cal_info.get("slug") == EVENT_TREASURE_CHESTS)
    full_events_override = bool(full_events and event_active)

    sp_status = rs.get("space_pass_status")
    sp_task = find_treasure_chests_space_pass_task(sp_status)
    sp_done = max(0, coerce_int(sp_task.get("done"), 0)) if sp_task else 0
    raw_goal = (
        coerce_int(sp_task.get("goal"), DEFAULT_TREASURE_CHESTS_GOAL) if sp_task else DEFAULT_TREASURE_CHESTS_GOAL
    )
    goal = raw_goal if raw_goal > 0 else DEFAULT_TREASURE_CHESTS_GOAL
    free_collected = bool(sp_task.get("free_collected", False)) if sp_task else False
    remaining = max(0, goal - sp_done) if not free_collected else 0

    raw_ce = rs.get("christmas_event")
    ce_map = raw_ce if isinstance(raw_ce, Mapping) else {}
    raw_th = ce_map.get("treasure_hunt")
    th_map = raw_th if isinstance(raw_th, Mapping) else {}
    raw_wcount = th_map.get("weekly_count")
    if raw_wcount is None:
        raw_wcount = th_map.get("weekly_collected")
    weekly_count = max(0, coerce_int(raw_wcount, 0))
    raw_wmax = coerce_int(th_map.get("weekly_max"), 0)
    weekly_max = raw_wmax if raw_wmax > 0 else DEFAULT_TREASURE_WEEKLY_MAX

    needs_space_pass_chests = bool(event_active and not free_collected and remaining > 0)
    active = bool(event_active and (full_events or needs_space_pass_chests))
    priority = "P1" if (full_events or needs_space_pass_chests) else "P2"
    return {
        "calendar_enabled": cal_enabled,
        "event_active": event_active,
        "active": active,
        "needs_space_pass_chests": needs_space_pass_chests,
        "priority": priority,
        "full_events_override": full_events_override,
        "space_pass_done": sp_done,
        "goal": goal,
        "remaining": remaining,
        "free_collected": free_collected,
        "weekly_count": weekly_count,
        "weekly_max": weekly_max,
        "weekly_remaining": max(0, weekly_max - weekly_count),
        "event_start": cal_info.get("start_date"),
        "event_end": cal_info.get("end_date"),
    }


__all__ = [
    "DEFAULT_TREASURE_CHESTS_GOAL",
    "DEFAULT_TREASURE_WEEKLY_MAX",
    "find_treasure_chests_space_pass_task",
    "resolve_treasure_chests_event_state",
]
