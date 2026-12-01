"""Post-tick guarded automation hook for the free Christmas Event Gift-O-Mat."""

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


def maybe_trigger_gift_o_mat(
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
    """Collect/start one free Gift-O-Mat cycle when live, due, off probation, and priority-clear."""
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
    if isinstance(adv, Mapping) and bool(adv.get("daily_login_bonus_present")):
        return False
    ch = snapshot.christmas_event
    if not isinstance(ch, Mapping) or not bool(ch.get("enabled", True)) or not bool(ch.get("due")):
        return False
    if has_higher_priority_work_for_inbox_sweep(
        state,  # type: ignore[arg-type]
        next_action,
        hostile_alert_active=snapshot.hostile_alert_active,
        now_ts=time.time(),
    ):
        return False
    try:
        resp = api.send_command({"command": "run_gift_o_mat", "dry_run": False, "auto": True})
    except (requests.RequestException, GameApiError) as exc:
        logger.warning("[CMD] Scheduled Gift-O-Mat run failed (ignored safely): %s", exc)
        return False
    if isinstance(resp, Mapping) and bool(resp.get("executed")):
        logger.info(
            "[CMD] Gift-O-Mat %s (%sh): %s",
            resp.get("outcome") or "executed",
            resp.get("hours") or ch.get("configured_hours") or 2,
            resp.get("reward_text") or "ok",
        )
        return True
    return False


__all__ = ["maybe_trigger_gift_o_mat"]
