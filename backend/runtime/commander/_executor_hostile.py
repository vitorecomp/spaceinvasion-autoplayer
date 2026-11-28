"""Commander tick hostile-lock isolation and economy-sync guard helpers."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
import logging

import requests

from backend.core.coercion import coerce_int
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.hostile_alerts import (
    effective_now_ts,
    empire_has_starbases,
    is_hostile_attack_alert,
    resolve_hostile_locked_planet_ids,
)
from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.model import FleetAlert, GameState, PlannedAction, game_state_from_dict
from backend.core.redaction import format_clean_error
from backend.core.standing_save import is_standing_save_action
from backend.runtime.commander._types import CommanderApiLike, GameStateCmdLike
from backend.runtime.commander.errors import is_automation_paused_or_gated, safe_finite_float
from backend.runtime.commander_client import GameApiError

_LOGGER = logging.getLogger("backend.runtime.commander")

LOCKED_FLEET_KINDS: frozenset[str] = frozenset(
    {"ATTACK", "ALIEN_ATTACK", "RECYCLE", "SPY", "TRANSPORT", "STATION", "COLONIZE", "EXPEDITION", "TRANSFER"}
)
_HOME_ALERT_COOLDOWN_S: float = 30.0
_HOME_SPY_WATCH_COOLDOWN_S: float = 150.0
_HOME_STARBASE_COOLDOWN_S: float = 300.0
_HOME_DEFAULT_COOLDOWN_S: float = 600.0


def resolve_locked_pids_and_coords(state: GameStateCmdLike) -> tuple[frozenset[int], frozenset[str]]:
    """Return planet IDs and normalized coords locked from non-escape fleets."""
    if not isinstance(state, GameState):
        return frozenset(), frozenset()
    locked_pids = resolve_hostile_locked_planet_ids(state)
    locked_coords = frozenset(
        nc for p in state.planets if p.planet_id in locked_pids and (nc := normalize_coords(str(p.coords or "")))
    )
    return locked_pids, locked_coords


def has_hostile_attack_in_state(state: GameStateCmdLike) -> bool:
    """Return True when ``state.fleet_alerts`` currently holds an active hostile attack."""
    return any(
        is_hostile_attack_alert(fa) if isinstance(fa, FleetAlert) else bool(fa.hostile) for fa in state.fleet_alerts
    )


def filter_hostile_locked_candidates(
    candidates: Sequence[PlannedAction],
    cur_actions: Sequence[PlannedAction],
    *,
    locked_pids: frozenset[int],
    locked_coords: frozenset[str],
) -> list[PlannedAction]:
    """Filter out non-escape fleet dispatches touching threatened or 5m-post-impact locked planets.

    Pending unattempted ``ESCAPE_FLIGHT`` actions in ``candidates`` lock their origin planet
    for other fleet missions in the same tick, while already-attempted escape entries in synthetic
    static-recompute plans without a ``FleetAlert`` or ``ALERT_HOSTILE`` do not re-lock the planet.
    """
    eff_pids = set(locked_pids)
    eff_coords = set(locked_coords)
    for act in cur_actions:
        if act.kind == "ALERT_HOSTILE":
            if (pid := coerce_int(act.planet_id, 0)) > 0:
                eff_pids.add(pid)
            if nc := normalize_coords(str(act.planet_coords or "")):
                eff_coords.add(nc)
    for act in candidates:
        if act.kind == "ESCAPE_FLIGHT" and not is_standing_save_action(act):
            if (pid := coerce_int(act.planet_id, 0)) > 0:
                eff_pids.add(pid)
            if nc := normalize_coords(str(act.planet_coords or "")):
                eff_coords.add(nc)
    if not eff_pids and not eff_coords:
        return list(candidates)
    out: list[PlannedAction] = []
    for act in candidates:
        if act.kind in LOCKED_FLEET_KINDS:
            if coerce_int(act.planet_id, 0) in eff_pids or normalize_coords(str(act.planet_coords or "")) in eff_coords:
                continue
            if act.kind in ("TRANSPORT", "STATION") and act.target_id in eff_pids:
                continue
            dest_c = extract_coords_from_text(str(act.target_name or ""))
            if dest_c and dest_c in eff_coords:
                continue
        out.append(act)
    return out


def select_tick_candidate(
    state: GameStateCmdLike,
    actions: Sequence[PlannedAction],
    attempted_keys: set[tuple[str, int, int | None, int | None, str]],
    built_planets: set[int],
    ordered_shipyards: set[int],
    *,
    is_ai_planner: bool,
    only_parallel: bool,
    build_streak: int,
    streak_max: int,
    reserve_raid: bool,
) -> PlannedAction | None:
    """Pick the next ready action honoring hostile locks and AI idle-shipyard reservations."""
    from backend.runtime.commander._executor_plan import idle_shipyard_planet_ids, pick_next_ready_action

    locked_pids, locked_coords = resolve_locked_pids_and_coords(state)
    idle_pids = idle_shipyard_planet_ids(state) - ordered_shipyards if is_ai_planner else frozenset()
    return pick_next_ready_action(
        actions,
        attempted_keys,
        built_planets,
        is_ai_planner=is_ai_planner,
        only_parallel_builds=only_parallel,
        build_streak=build_streak,
        build_streak_max=streak_max,
        idle_shipyard_pids=idle_pids,
        reserve_raid_slot=reserve_raid,
        hostile_locked_pids=locked_pids,
        hostile_locked_coords=locked_coords,
        state=state,
    )


def has_ready_p0_escape_in_actions(
    actions: Sequence[PlannedAction],
    attempted_keys: Collection[tuple[str, int, int | None, int | None, str]] | None = None,
) -> bool:
    """Return True when ``actions`` already holds an unattempted executable P0 ``ESCAPE_FLIGHT``."""
    from backend.runtime.commander._executor_plan import action_dedup_key

    return any(
        act.priority == "P0"
        and act.kind == "ESCAPE_FLIGHT"
        and act.executable_now
        and (attempted_keys is None or action_dedup_key(act) not in attempted_keys)
        for act in actions
    )


def build_urgent_p0_escape_actions(
    state: GameStateCmdLike,
    cfg: StrategyConfig,
    *,
    active_fsc: Mapping[int, float] | None = None,
    manual_queue: Sequence[Mapping[str, object]] | None = None,
    attempted_keys: Collection[tuple[str, int, int | None, int | None, str]] | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Plan urgent P0 hostile escapes locally from cached ship counts before any remote ``plan`` RPC."""
    if not isinstance(state, GameState):
        return []
    eff_now = effective_now_ts(state, now_ts=now_ts)
    if not has_active_hostile_attack(state, now_ts=eff_now):
        return []
    active_p = state.active_planet() or (state.planets[0] if state.planets else None)
    if active_p is None:
        return []
    from backend.planner.heuristics import merge_manual_queue_actions
    from backend.planner.heuristics._assembly_guards import append_hostile_escape_actions
    from backend.runtime.commander.payloads import hold_busy_fleet_slots

    p0_actions: list[PlannedAction] = []
    append_hostile_escape_actions(state, active_p, cfg, p0_actions, now_ts=eff_now)
    if manual_queue:
        p0_mq = [
            item
            for item in manual_queue
            if isinstance(item, Mapping)
            and str(item.get("kind") or "").strip().upper() == "ESCAPE_FLIGHT"
            and str(item.get("priority") or "").strip().upper() == "P0"
        ]
        if p0_mq:
            p0_actions, _ = merge_manual_queue_actions(state, p0_actions, p0_mq, config=cfg)
    held = hold_busy_fleet_slots(p0_actions, dict(active_fsc or {}), re_sort_priority=False)
    return list(held) if has_ready_p0_escape_in_actions(held, attempted_keys) else []


def prepare_urgent_tick_actions(
    state: GameStateCmdLike,
    actions: list[PlannedAction],
    cfg: StrategyConfig,
    active_fsc: Mapping[int, float],
    cur_mq: Sequence[Mapping[str, object]] | None,
    attempted_keys: set[tuple[str, int, int | None, int | None, str]],
    *,
    acted: int,
    max_actions: int,
) -> tuple[list[PlannedAction], bool]:
    """Ensure any newly detected ready P0 escape overrides pending actions and ``only_parallel``."""
    if not has_ready_p0_escape_in_actions(actions, attempted_keys):
        urgent_mid = build_urgent_p0_escape_actions(
            state, cfg, active_fsc=active_fsc, manual_queue=cur_mq, attempted_keys=attempted_keys
        )
        if urgent_mid:
            actions = urgent_mid
    has_urgent = has_ready_p0_escape_in_actions(actions, attempted_keys)
    only_parallel = acted >= max_actions and not (has_urgent and max_actions > 1)
    return actions, only_parallel


def home_observation_cooldown_seconds(state: GameStateCmdLike, *, enemy_spy_watch_active: bool = False) -> float:
    """Return mid-batch ``internalHome`` polling cadence (30s alert, 150s enemy SPY watch, 300s starbases, 600s default)."""
    if has_hostile_attack_in_state(state):
        return _HOME_ALERT_COOLDOWN_S
    if enemy_spy_watch_active:
        return _HOME_SPY_WATCH_COOLDOWN_S
    if isinstance(state, GameState) and empire_has_starbases(state):
        return _HOME_STARBASE_COOLDOWN_S
    return _HOME_DEFAULT_COOLDOWN_S


@dataclass
class ApiHomeObservationState:
    """Latest server-reported valid home observation age and enemy-SPY watch state."""

    known: bool = False
    age_s: float | None = None
    enemy_spy_watch_active: bool = False

    def update_from_response(self, resp: Mapping[str, object] | None, *, assume_zero_if_absent: bool = False) -> None:
        if not isinstance(resp, Mapping):
            return
        if "enemy_spy_watch_active" in resp:
            self.enemy_spy_watch_active = bool(resp.get("enemy_spy_watch_active"))
        if "seconds_since_last_valid_home_observation" not in resp:
            if assume_zero_if_absent:
                self.known = True
                self.age_s = 0.0
            return
        self.known = True
        raw_age = resp.get("seconds_since_last_valid_home_observation")
        if raw_age is None:
            self.age_s = None
            return
        parsed = safe_finite_float(raw_age)
        self.age_s = parsed if parsed is not None and parsed >= 0.0 else None


def seed_home_obs(known: bool, age_s: float | None, enemy_spy_watch_active: bool) -> ApiHomeObservationState:
    """Build initial API home-observation state from a `/bot_status` or explicit test seed."""
    return ApiHomeObservationState(
        known=known or (age_s is not None),
        age_s=age_s,
        enemy_spy_watch_active=enemy_spy_watch_active,
    )


def is_mid_batch_home_check_due(
    state: GameStateCmdLike,
    home_obs: ApiHomeObservationState,
) -> bool:
    """Return True when API-reported home observation age is missing or meets cooldown."""
    if not home_obs.known:
        return False
    cooldown = home_observation_cooldown_seconds(state, enemy_spy_watch_active=home_obs.enemy_spy_watch_active)
    return home_obs.age_s is None or home_obs.age_s < 0.0 or home_obs.age_s >= cooldown


def _apply_home_check_response(state: GameStateCmdLike, home_res: Mapping[str, object]) -> GameStateCmdLike:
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


def should_reserve_raid(
    *, only_parallel: bool, raid_attempted_in_tick: bool, tier1_before_raid: int, max_actions: int, acted: int
) -> bool:
    """Return True when the final slot in a multi-action batch should be held for a P2 raid."""
    return (
        not only_parallel
        and not raid_attempted_in_tick
        and (tier1_before_raid >= 2 or (max_actions > 1 and acted == max_actions - 1))
    )


def select_batch_candidate_with_home_refresh(
    api: CommanderApiLike,
    state: GameStateCmdLike,
    actions: list[PlannedAction],
    cfg: StrategyConfig,
    active_fsc: Mapping[int, float],
    cur_mq: Sequence[Mapping[str, object]] | None,
    attempted_keys: set[tuple[str, int, int | None, int | None, str]],
    built_planets: set[int],
    ordered_shipyards: set[int],
    *,
    live: bool,
    acted: int,
    max_actions: int,
    is_ai_planner: bool,
    only_parallel: bool,
    allow_parallel: bool,
    parallel_cap: int,
    build_streak: int,
    streak_max: int,
    raid_attempted_in_tick: bool,
    tier1_before_raid: int,
    home_obs: ApiHomeObservationState,
    recompute: Callable[[GameStateCmdLike, Sequence[Mapping[str, object]] | None], list[PlannedAction]],
) -> tuple[GameStateCmdLike, list[PlannedAction], PlannedAction | None]:
    """Select the next candidate and refresh `internalHome` mid-batch before 2nd+ actions when due."""
    reserve_raid = should_reserve_raid(
        only_parallel=only_parallel,
        raid_attempted_in_tick=raid_attempted_in_tick,
        tier1_before_raid=tier1_before_raid,
        max_actions=max_actions,
        acted=acted,
    )
    ready = select_tick_candidate(
        state,
        actions,
        attempted_keys,
        built_planets,
        ordered_shipyards,
        is_ai_planner=is_ai_planner,
        only_parallel=only_parallel,
        build_streak=build_streak,
        streak_max=streak_max,
        reserve_raid=reserve_raid,
    )
    if not live or acted <= 0 or ready is None or (ready.priority == "P0" and ready.kind == "ESCAPE_FLIGHT"):
        return state, actions, ready
    if not is_mid_batch_home_check_due(state, home_obs):
        return state, actions, ready
    if is_automation_paused_or_gated(api):
        return state, actions, ready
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
    refreshed = _apply_home_check_response(state, home_res)
    actions = recompute(refreshed, cur_mq)
    actions, next_only_parallel = prepare_urgent_tick_actions(
        refreshed, actions, cfg, active_fsc, cur_mq, attempted_keys, acted=acted, max_actions=max_actions
    )
    if next_only_parallel and (not allow_parallel or acted >= parallel_cap):
        return refreshed, actions, None
    next_reserve = should_reserve_raid(
        only_parallel=next_only_parallel,
        raid_attempted_in_tick=raid_attempted_in_tick,
        tier1_before_raid=tier1_before_raid,
        max_actions=max_actions,
        acted=acted,
    )
    next_ready = select_tick_candidate(
        refreshed,
        actions,
        attempted_keys,
        built_planets,
        ordered_shipyards,
        is_ai_planner=is_ai_planner,
        only_parallel=next_only_parallel,
        build_streak=build_streak,
        streak_max=streak_max,
        reserve_raid=next_reserve,
    )
    return refreshed, actions, next_ready
