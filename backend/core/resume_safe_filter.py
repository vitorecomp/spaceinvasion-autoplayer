"""Pure post-resume observe-only and awaiting-fresh-plan action filtering (stdlib + core models)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from backend.core.model import PlannedAction

STALE_RESUME_OBSERVE_HOLD_MARKER: str = "[Hold: observing state after long stop]"
STALE_RESUME_PLAN_HOLD_MARKER: str = "[Hold: awaiting fresh post-resume AI plan]"
ALLOWED_STALE_RESUME_KINDS: frozenset[str] = frozenset({"ALERT_HOSTILE", "ESCAPE_FLIGHT", "RECALL_FLEET"})
_PASSIVE_ADVISORY_KINDS: frozenset[str] = frozenset({"WAIT_RESOURCES", "SHIP"})


def is_action_allowed_during_stale_resume(act: PlannedAction) -> bool:
    """Return True iff `act` may execute during Tick 1 observe-only or while awaiting a fresh AI plan."""
    prio = str(act.priority or "").strip().upper()
    kind = str(act.kind or "").strip().upper()
    return prio == "P0" or kind in ALLOWED_STALE_RESUME_KINDS


def has_stale_resume_hold_marker(reason: object) -> bool:
    """Return True when `reason` already carries a stale-resume hold tag."""
    txt = str(reason or "")
    return STALE_RESUME_OBSERVE_HOLD_MARKER in txt or STALE_RESUME_PLAN_HOLD_MARKER in txt


def _hold_action_for_stale_resume(act: PlannedAction, marker: str) -> PlannedAction:
    base = str(act.reason or "").strip()
    new_reason = base if has_stale_resume_hold_marker(base) else (f"{base} {marker}".strip() if base else marker)
    return replace(act, executable_now=False, wait_seconds=None, reason=new_reason)


def filter_actions_for_stale_resume(
    actions: Sequence[PlannedAction],
    *,
    observe_only: bool = False,
    awaiting_fresh_plan: bool = False,
) -> list[PlannedAction]:
    """Defer all non-P0/escape/recall/standing-save orders while observing Tick 1 or regenerating AI plans."""
    if not (observe_only or awaiting_fresh_plan) or not actions:
        return list(actions)
    marker = STALE_RESUME_OBSERVE_HOLD_MARKER if observe_only else STALE_RESUME_PLAN_HOLD_MARKER
    kept: list[PlannedAction] = []
    held: list[PlannedAction] = []
    for act in actions:
        kind = str(act.kind or "").strip().upper()
        if is_action_allowed_during_stale_resume(act):
            kept.append(act)
            continue
        if not bool(act.executable_now) and kind in _PASSIVE_ADVISORY_KINDS:
            kept.append(act)
            continue
        if not bool(act.executable_now) and not has_stale_resume_hold_marker(act.reason):
            kept.append(act)
            continue
        held.append(_hold_action_for_stale_resume(act, marker))
    return [*kept, *held]


__all__ = [
    "ALLOWED_STALE_RESUME_KINDS",
    "STALE_RESUME_OBSERVE_HOLD_MARKER",
    "STALE_RESUME_PLAN_HOLD_MARKER",
    "filter_actions_for_stale_resume",
    "has_stale_resume_hold_marker",
    "is_action_allowed_during_stale_resume",
]
