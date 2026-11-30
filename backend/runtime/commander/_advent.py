"""Post-tick guarded automation hook for opening free Advent Calendar doors once daily."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import time

import requests

from backend.core.model import GameState, PlannedAction
from backend.runtime.commander._inbox_sweep import (
    has_higher_priority_work_for_inbox_sweep,
)
from backend.runtime.commander._types import BotControlSnapshot, CommanderApiLike
from backend.runtime.commander_client import GameApiError


def maybe_trigger_advent_door(
    api: CommanderApiLike,
    *,
    snapshot: BotControlSnapshot,
    state: GameState | object,
    next_action: PlannedAction | None,
    control_stops: Sequence[str] = (),
    effective_live: bool,
    probation_active: bool,
    logger: logging.Logger,
) -> bool:
    """Open 1 due free Advent door when live, unpaused, un-gated, off probation, and priority-clear."""
    if not effective_live or control_stops or probation_active:
        return False
    if (
        snapshot.paused
        or snapshot.captcha_blocked
        or snapshot.login_blocked
        or snapshot.browser_restart_in_progress
        or snapshot.stale_resume_observe_only
    ):
        return False
    adv = snapshot.advent_calendar
    if (
        not isinstance(adv, Mapping)
        or not bool(adv.get("enabled", True))
        or bool(adv.get("daily_login_bonus_present"))
        or not bool(adv.get("due"))
    ):
        return False
    if has_higher_priority_work_for_inbox_sweep(
        state,  # type: ignore[arg-type]
        next_action,
        hostile_alert_active=snapshot.hostile_alert_active,
        now_ts=time.time(),
    ):
        return False
    try:
        resp = api.send_command({"command": "open_advent_door", "dry_run": False, "auto": True})
    except (requests.RequestException, GameApiError) as exc:
        logger.warning("[CMD] Scheduled Advent door open failed (ignored safely): %s", exc)
        return False
    if isinstance(resp, Mapping) and bool(resp.get("opened")):
        logger.info(
            "[CMD] Advent Calendar door %s opened (%s): %s",
            resp.get("door"),
            resp.get("target_coords") or "home",
            resp.get("reward_text") or "opened",
        )
        return True
    return False


__all__ = ["maybe_trigger_advent_door"]
