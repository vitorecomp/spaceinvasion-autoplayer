"""Wait-refresh check helper extracted cleanly from `_executor_plan` for Section 4 LOC hygiene."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
import logging
from typing import Protocol, cast

import requests

from backend.core.coercion import coerce_int
from backend.core.config import StrategyConfig
from backend.core.gate_probation import apply_tick_gate_probation
from backend.core.model import GameState, PlannedAction, game_state_from_dict, is_asteroid_planet
from backend.core.night_save_flush import NIGHT_FLUSH_MAX_WAIT_ROUNDS_AFTER_SEEN, reconcile_tick_night_flush_holds
from backend.core.redaction import format_clean_error
from backend.core.resume_safe_filter import filter_actions_for_stale_resume
from backend.core.standing_save_priority import (
    collect_due_standing_save_pids,
    collect_immediate_flush_pids,
    standing_save_pair_rank,
)
from backend.planner.heuristics import _count_planet_building_queues
from backend.runtime.commander._types import CommanderApiLike, GameStateCmdLike
from backend.runtime.commander.errors import safe_finite_float
from backend.runtime.commander_client import GameApiError

_LOGGER = logging.getLogger("backend.runtime.commander")


class _HomeObsLike(Protocol):
    def update_from_response(self, res: Mapping[str, object], *, assume_zero_if_absent: bool = False) -> None: ...


def apply_home_check_response(state: GameStateCmdLike, home_res: Mapping[str, object]) -> GameStateCmdLike:
    """Merge refreshed `fleet_alerts`, `active_queues`, and active planet onto `state`."""
    from dataclasses import replace

    if not isinstance(state, GameState):
        return state
    has_alerts = "fleet_alerts" in home_res
    has_queues = "active_queues" in home_res
    decoded = game_state_from_dict(
        {
            "fleet_alerts": home_res.get("fleet_alerts") if has_alerts else (),
            "active_queues": home_res.get("active_queues") if has_queues else (),
        }
    )
    next_alerts = decoded.fleet_alerts if has_alerts else state.fleet_alerts
    next_queues = decoded.active_queues if has_queues else state.active_queues
    next_pid = state.active_planet_id
    obs_pid = coerce_int(home_res.get("observed_active_planet_id"), 0)
    if obs_pid > 0 and any(p.planet_id == obs_pid for p in state.planets):
        next_pid = obs_pid
    return replace(state, fleet_alerts=next_alerts, active_queues=next_queues, active_planet_id=next_pid)


def run_home_check_refresh(
    api: CommanderApiLike,
    state: GameStateCmdLike,
    home_obs: _HomeObsLike,
) -> GameStateCmdLike:
    """Invoke `home_check`, update `home_obs`, and merge returned alerts/queues onto `state`."""
    try:
        home_res = api.send_command({"command": "home_check"})
    except (requests.RequestException, GameApiError) as exc:
        _LOGGER.warning("[CMD] Mid-batch home_check failed: %s", format_clean_error(exc))
        raise
    if not isinstance(home_res, Mapping) or not bool(home_res.get("ok")):
        err_msg = (
            str(home_res.get("error") or "home_check returned an error response.")
            if isinstance(home_res, Mapping)
            else "home_check returned an unexpected non-mapping response."
        )
        _LOGGER.warning("[CMD] Mid-batch home_check failed: %s", format_clean_error(err_msg))
        raise GameApiError(err_msg)
    home_obs.update_from_response(home_res, assume_zero_if_absent=True)
    return apply_home_check_response(state, home_res)


def should_refresh_buildings_for_wait(state: GameStateCmdLike, actions: Sequence[PlannedAction]) -> bool:
    """Return True when resources now cover a non-queued wait item on the active planet."""
    active_p = state.active_planet()
    if active_p is None:
        return False
    st_legacy = cast(GameState, state)
    b_queued = _count_planet_building_queues(st_legacy, st_legacy.active_planet(), is_active_planet=True)
    is_astro = is_asteroid_planet(active_p.planet_type)
    has_cmd = coerce_int((state.specs or {}).get("construction_commander", 0), 0) > 0
    queue_cap = 1 if is_astro else (6 if has_cmd else 5)
    if b_queued >= queue_cap:
        return False
    for act in actions:
        if act.kind not in ("WAIT_RESOURCES", "BUILD") or act.target_id is None or act.cost.is_zero():
            continue
        reason_l = (act.reason or "").lower()
        if any(
            marker in reason_l
            for marker in ("build queue full", "waiting/queued", "not currently visible/unlocked", "future/queued")
        ):
            continue
        if act.planet_id != active_p.planet_id:
            continue
        res = active_p.resources
        if not (
            res.pig_iron >= act.cost.pig_iron
            and res.metal >= act.cost.metal
            and res.kryptonite >= act.cost.kryptonite
            and res.spice >= act.cost.spice
        ):
            continue
        offer = next((o for o in active_p.building_offers if o.building_id == act.target_id), None)
        if offer is not None and offer.can_build:
            continue
        return True
    return False


def finalize_tick_actions(
    cur_st: GameStateCmdLike,
    chosen: list[PlannedAction],
    *,
    cfg: StrategyConfig,
    last_gate_cleared_ts: float | None,
    api_boot_ts: float | None,
    eff_now: float,
    eff_obs_only: bool,
    eff_await_plan: bool,
    home_obs_stale: bool,
    night_flush_wait_rounds_by_pid: dict[int, int] | None,
    attempted_keys: Collection[tuple[object, ...]] | None,
    night_flush_attempted_pids: set[int] | None = None,
) -> list[PlannedAction]:
    """Apply post-gate probation, stale-resume hold filter, and night standing-save flush holds."""
    prob_chosen = apply_tick_gate_probation(
        cur_st,
        cfg.gate_probation_minutes,
        chosen,
        last_gate_cleared_ts=last_gate_cleared_ts,
        api_boot_ts=api_boot_ts,
        now_ts=eff_now,
        full_boost=bool(cfg.full_boost_enabled),
    )
    stale_chosen = filter_actions_for_stale_resume(
        prob_chosen, observe_only=eff_obs_only, awaiting_fresh_plan=eff_await_plan
    )
    excl_pids = {
        int(p)
        for p, rnd in (night_flush_wait_rounds_by_pid or {}).items()
        if int(p) > 0 and int(rnd) > NIGHT_FLUSH_MAX_WAIT_ROUNDS_AFTER_SEEN
    }
    reconciled = reconcile_tick_night_flush_holds(
        cast(GameState, cur_st),
        stale_chosen,
        cfg,
        last_gate_cleared_ts=last_gate_cleared_ts,
        api_boot_ts=api_boot_ts,
        now_ts=eff_now,
        home_observation_stale=bool(home_obs_stale or eff_obs_only),
        wait_rounds_by_pid=night_flush_wait_rounds_by_pid,
        attempted_keys=attempted_keys,
        attempted_pids=night_flush_attempted_pids,
    )
    due_save_pids = collect_due_standing_save_pids(reconciled)
    if not due_save_pids:
        return reconciled
    excl_pids |= {int(p) for p in (night_flush_attempted_pids or ()) if int(p) > 0}
    for k in attempted_keys or ():
        if (
            len(k) >= 3
            and str(k[0]) == "BUILD_SHIP"
            and coerce_int(k[2], 0) == 16
            and (kpid := coerce_int(k[1], 0)) > 0
        ):
            excl_pids.add(kpid)
    flush_pids = collect_immediate_flush_pids(reconciled, due_save_pids=due_save_pids, excluded_pids=excl_pids)
    return [
        act
        for _, act in sorted(
            enumerate(reconciled),
            key=lambda pair: (
                standing_save_pair_rank(pair[1], due_save_pids=due_save_pids, flush_pids=flush_pids),
                pair[0],
            ),
        )
    ]


_ = safe_finite_float
__all__ = [
    "apply_home_check_response",
    "finalize_tick_actions",
    "run_home_check_refresh",
    "should_refresh_buildings_for_wait",
]
