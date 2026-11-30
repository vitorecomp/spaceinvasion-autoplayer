"""Batch-stage scheduled `inbox_sweep` execution ahead of P2 work with SPY-watch home refresh."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import logging
import time

import requests

from backend.core.inbox_sweep import INBOX_SWEEP_WATCH_HOME_OBS_START_MAX_SECONDS
from backend.core.model import PlannedAction
from backend.runtime.commander._batch_deduct import ActionDedupKey, home_check_changed
from backend.runtime.commander._executor_hostile import ApiHomeObservationState
from backend.runtime.commander._executor_wait import run_home_check_refresh
from backend.runtime.commander._inbox_sweep import (
    InboxSweepTickState,
    dispatch_inbox_sweep_slice,
    has_higher_priority_work_for_inbox_sweep,
)
from backend.runtime.commander._types import CommanderApiLike, GameStateCmdLike
from backend.runtime.commander.errors import is_automation_paused_or_gated
from backend.runtime.commander_client import GameApiError

_LOGGER = logging.getLogger("backend.runtime.commander")


def _current_home_obs_age(home_obs: ApiHomeObservationState) -> float | None:
    if not home_obs.known or home_obs.age_s is None or home_obs.age_s < 0.0:
        return None
    elapsed = max(0.0, time.monotonic() - home_obs.updated_mono) if home_obs.updated_mono > 0.0 else 0.0
    return float(home_obs.age_s) + elapsed


def _any_higher_priority_pending(
    state: GameStateCmdLike,
    actions: Sequence[PlannedAction],
    attempted_keys: set[ActionDedupKey],
    action_dedup_fn: Callable[[PlannedAction], ActionDedupKey],
    *,
    hostile_alert_active: bool,
    now_ts: float,
    include_attempted: bool = False,
) -> bool:
    if has_higher_priority_work_for_inbox_sweep(state, None, hostile_alert_active=hostile_alert_active, now_ts=now_ts):
        return True
    return any(
        act.executable_now
        and (include_attempted or action_dedup_fn(act) not in attempted_keys)
        and has_higher_priority_work_for_inbox_sweep(
            state, act, hostile_alert_active=hostile_alert_active, now_ts=now_ts
        )
        for act in actions
    )


def _is_urgent_sweep_deferral(resp: Mapping[str, object] | None) -> bool:
    if not isinstance(resp, Mapping):
        return False
    for key in ("reason", "yield_reason"):
        val = str(resp.get(key) or "").strip().lower()
        if val and (val.startswith("hostile") or val in ("p0_priority_due", "standing_save_due", "due_research")):
            return True
    return False


def _refresh_home_obs_and_check_urgent(
    api: CommanderApiLike,
    eff_state: GameStateCmdLike,
    eff_actions: list[PlannedAction],
    cur_mq: Sequence[Mapping[str, object]] | None,
    cfg: object,
    active_fsc: Mapping[int, float],
    attempted_keys: set[ActionDedupKey],
    home_obs: ApiHomeObservationState,
    recompute: Callable[[GameStateCmdLike, Sequence[Mapping[str, object]] | None], list[PlannedAction]],
    action_dedup_fn: Callable[[PlannedAction], ActionDedupKey],
    prepare_urgent_fn: Callable[..., tuple[list[PlannedAction], bool]],
    *,
    acted: int,
    max_actions: int,
    hostile_alert_active: bool,
    now_ts: float,
) -> tuple[GameStateCmdLike, list[PlannedAction], bool, bool]:
    try:
        refreshed = run_home_check_refresh(api, eff_state, home_obs)
    except (requests.RequestException, GameApiError):
        return eff_state, eff_actions, False, False
    if home_check_changed(eff_state, refreshed):
        eff_actions = recompute(refreshed, cur_mq)
    eff_state = refreshed
    eff_actions, _ = prepare_urgent_fn(
        eff_state,
        eff_actions,
        cfg,
        active_fsc,
        cur_mq,
        attempted_keys,
        acted=acted,
        max_actions=max_actions,
    )
    urgent = _any_higher_priority_pending(
        eff_state,
        eff_actions,
        attempted_keys,
        action_dedup_fn,
        hostile_alert_active=hostile_alert_active,
        now_ts=now_ts,
    )
    return eff_state, eff_actions, True, urgent


def _refresh_watch_home_obs_for_sweep(
    api: CommanderApiLike,
    eff_state: GameStateCmdLike,
    eff_actions: list[PlannedAction],
    cur_mq: Sequence[Mapping[str, object]] | None,
    cfg: object,
    active_fsc: Mapping[int, float],
    attempted_keys: set[ActionDedupKey],
    home_obs: ApiHomeObservationState,
    recompute: Callable[[GameStateCmdLike, Sequence[Mapping[str, object]] | None], list[PlannedAction]],
    action_dedup_fn: Callable[[PlannedAction], ActionDedupKey],
    prepare_urgent_fn: Callable[..., tuple[list[PlannedAction], bool]],
    *,
    live: bool,
    acted: int,
    max_actions: int,
    tick_state: InboxSweepTickState,
    now_ts_fn: Callable[[], float],
) -> tuple[GameStateCmdLike, list[PlannedAction], bool, bool]:
    if not (live and home_obs.enemy_spy_watch_active):
        return eff_state, eff_actions, True, False
    obs_age = _current_home_obs_age(home_obs)
    if (not home_obs.known) or obs_age is None or obs_age >= INBOX_SWEEP_WATCH_HOME_OBS_START_MAX_SECONDS:
        if not is_automation_paused_or_gated(api):
            eff_state, eff_actions, refreshed_ok, urgent = _refresh_home_obs_and_check_urgent(
                api,
                eff_state,
                eff_actions,
                cur_mq,
                cfg,
                active_fsc,
                attempted_keys,
                home_obs,
                recompute,
                action_dedup_fn,
                prepare_urgent_fn,
                acted=acted,
                max_actions=max_actions,
                hostile_alert_active=tick_state.hostile_alert_active,
                now_ts=float(now_ts_fn()),
            )
            if not refreshed_ok or urgent:
                tick_state.attempted = True
                return eff_state, eff_actions, False, urgent
        obs_age = _current_home_obs_age(home_obs)
        if (not home_obs.known) or obs_age is None or obs_age >= INBOX_SWEEP_WATCH_HOME_OBS_START_MAX_SECONDS:
            tick_state.attempted = True
            return eff_state, eff_actions, False, False
    return eff_state, eff_actions, True, False


def maybe_run_inbox_sweep_in_batch(
    api: CommanderApiLike,
    state: GameStateCmdLike,
    actions: list[PlannedAction],
    cur_mq: Sequence[Mapping[str, object]] | None,
    cfg: object,
    active_fsc: Mapping[int, float],
    attempted_keys: set[ActionDedupKey],
    home_obs: ApiHomeObservationState,
    recompute: Callable[[GameStateCmdLike, Sequence[Mapping[str, object]] | None], list[PlannedAction]],
    action_dedup_fn: Callable[[PlannedAction], ActionDedupKey],
    prepare_urgent_fn: Callable[..., tuple[list[PlannedAction], bool]],
    *,
    live: bool,
    acted: int,
    max_actions: int,
    ready: PlannedAction | None,
    tick_state: InboxSweepTickState | None,
    now_ts_fn: Callable[[], float] = time.time,
    logger: logging.Logger = _LOGGER,
) -> tuple[GameStateCmdLike, list[PlannedAction], bool]:
    """Run 1 `inbox_sweep` slice ahead of P2 work (refreshing stale watch home obs) when cadence permits."""
    if tick_state is None or not tick_state.can_attempt():
        return state, actions, False
    now_ts = float(now_ts_fn())
    if ready is not None:
        if has_higher_priority_work_for_inbox_sweep(
            state, ready, hostile_alert_active=tick_state.hostile_alert_active, now_ts=now_ts
        ):
            return state, actions, False
    elif _any_higher_priority_pending(
        state,
        actions,
        attempted_keys,
        action_dedup_fn,
        hostile_alert_active=tick_state.hostile_alert_active,
        now_ts=now_ts,
        include_attempted=True,
    ):
        return state, actions, False

    eff_state, eff_actions, can_sweep, urgent_found = _refresh_watch_home_obs_for_sweep(
        api,
        state,
        actions,
        cur_mq,
        cfg,
        active_fsc,
        attempted_keys,
        home_obs,
        recompute,
        action_dedup_fn,
        prepare_urgent_fn,
        live=live,
        acted=acted,
        max_actions=max_actions,
        tick_state=tick_state,
        now_ts_fn=now_ts_fn,
    )
    if not can_sweep:
        return eff_state, eff_actions, urgent_found
    resp = dispatch_inbox_sweep_slice(api, tick_state=tick_state, logger=logger)
    urgent_after = False
    if isinstance(resp, Mapping):
        home_obs.update_from_response(resp)
        if live and _is_urgent_sweep_deferral(resp) and not is_automation_paused_or_gated(api):
            eff_state, eff_actions, _ok, urgent_after = _refresh_home_obs_and_check_urgent(
                api,
                eff_state,
                eff_actions,
                cur_mq,
                cfg,
                active_fsc,
                attempted_keys,
                home_obs,
                recompute,
                action_dedup_fn,
                prepare_urgent_fn,
                acted=acted,
                max_actions=max_actions,
                hostile_alert_active=tick_state.hostile_alert_active,
                now_ts=float(now_ts_fn()),
            )
    should_recheck = (
        ready is not None
        or urgent_after
        or any(act.executable_now and action_dedup_fn(act) not in attempted_keys for act in eff_actions)
    )
    return eff_state, eff_actions, should_recheck


__all__ = ["maybe_run_inbox_sweep_in_batch"]
