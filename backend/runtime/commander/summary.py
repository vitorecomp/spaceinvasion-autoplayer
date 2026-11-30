"""Structured tick summary formatting and post-tick logging for ``runtime.commander``."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
import logging
from pathlib import Path
import random

from backend.core.coercion import fmt_compact_int
from backend.core.model import PlannedAction, normalize_planet_type
from backend.core.redaction import redact_sensitive
from backend.runtime.commander._executor_plan import (
    action_dedup_key,
    decode_matching_state,
    idle_shipyard_planet_ids,
    pick_next_ready_action,
    should_refresh_buildings_for_wait,
)
from backend.runtime.commander._types import (
    PARALLEL_BUILD_KINDS,
    CommanderApiLike,
    GameStateCmdLike,
    PlanetCmdLike,
    PlannedActionCmdLike,
)
from backend.runtime.commander.errors import classify_control_stop, safe_cmd_int, safe_cmd_str
from backend.runtime.commander.wakeup import compute_next_wakeup_seconds
from backend.runtime.logs import append_tick_logs, format_action_summary, pick_next_action

LOGGER = logging.getLogger("backend.runtime.commander")
_PARALLEL_BUILD_COMMANDS: frozenset[str] = frozenset({"build", "demolish_building"})


def _is_parallel_build_outcome(item: Mapping[str, object]) -> bool:
    act = item.get("action")
    if isinstance(act, Mapping):
        kind = safe_cmd_str(act.get("kind")).upper()
        if kind:
            return kind in PARALLEL_BUILD_KINDS
    return safe_cmd_str(item.get("command")).lower() in _PARALLEL_BUILD_COMMANDS


def should_refresh_buildings_after_tick(
    need_buildings: bool,
    effective_live: bool,
    outcomes: Sequence[Mapping[str, object]],
    *,
    buildings_fetched: bool | None = None,
) -> bool:
    """Return True when building state was refreshed during this tick."""
    if need_buildings and buildings_fetched is not False:
        return True
    if not effective_live:
        return False
    for item in outcomes:
        if not isinstance(item, Mapping) or not bool(item.get("executed")):
            continue
        act = item.get("action")
        if isinstance(act, Mapping) and safe_cmd_str(act.get("kind")).upper() in ("BUILD", "CLAIM_TUTORIAL"):
            return True
        if safe_cmd_str(item.get("command")).lower() in ("build", "claim_tutorial"):
            return True
    return False


def research_invalidated_buildings_after_tick(
    state: GameStateCmdLike,
    effective_live: bool,
    outcomes: Sequence[Mapping[str, object]],
) -> bool:
    """Return True when a live RESEARCH cleared active-planet building offers so the next tick must refresh them."""
    if not effective_live:
        return False
    active_p = state.active_planet()
    if active_p is None or active_p.building_offers:
        return False
    for item in outcomes:
        if not isinstance(item, Mapping) or not bool(item.get("executed")):
            continue
        act = item.get("action")
        if isinstance(act, Mapping) and safe_cmd_str(act.get("kind")).upper() == "RESEARCH":
            return True
        if safe_cmd_str(item.get("command")).lower() == "research":
            return True
    return False


def next_full_buildings_at_after_tick(
    current_ts: float,
    state: GameStateCmdLike,
    need_buildings: bool,
    effective_live: bool,
    outcomes: Sequence[Mapping[str, object]],
    now_mono: float,
    *,
    buildings_fetched: bool | None = None,
    api: object | None = None,
) -> float:
    """Return updated `last_full_buildings_at` (0.0 if live RESEARCH cleared active building offers)."""
    if buildings_fetched is None and api is not None:
        try:
            raw_bf: object = api.last_get_state_buildings_fetched  # type: ignore[attr-defined]
        except AttributeError:
            raw_bf = None
        buildings_fetched = raw_bf if isinstance(raw_bf, bool) else None
    if research_invalidated_buildings_after_tick(state, effective_live, outcomes):
        return 0.0
    if should_refresh_buildings_after_tick(
        need_buildings, effective_live, outcomes, buildings_fetched=buildings_fetched
    ):
        return now_mono
    return current_ts


def format_metal_production_tag(planet: PlanetCmdLike | None) -> str:
    """Format the ``| MetalProd=ON/OFF(X%)`` tag for normal planets with a Blast Furnace."""
    if (
        planet is None
        or normalize_planet_type(planet.planet_type) in ("asteroid", "raid")
        or planet.building_level(2) < 1
    ):
        return ""
    raw_r2: object = (planet.economy_rates or {}).get("resource2", 100)
    if isinstance(raw_r2, str) and raw_r2.strip().endswith("%"):
        raw_r2 = raw_r2.strip()[:-1].strip()
    b2_pct = max(0, min(100, safe_cmd_int(raw_r2, 100)))
    return f" | MetalProd={'ON' if b2_pct > 0 else 'OFF'}({b2_pct}%)"


def format_tick_summary_lines(
    *,
    tick: int,
    mode_label: str,
    state: GameStateCmdLike,
    actual_action: PlannedActionCmdLike | None,
    actual_result: Mapping[str, object] | None,
    next_action: PlannedActionCmdLike | None,
    outcomes: Sequence[Mapping[str, object]],
) -> tuple[str, str, str]:
    """Build the three redacted human-readable summary lines for a completed tick."""
    planet = state.active_planet()
    res_str = planet.resources.format_short() if planet is not None else "?"
    raw_msg = actual_result.get("message", "no action") if isinstance(actual_result, Mapping) else "no action"
    msg = str(redact_sensitive(safe_cmd_str(raw_msg, "no action")))
    coords_txt = str(redact_sensitive(safe_cmd_str(planet.coords, "?"))) if planet is not None else "?"
    metal_tag = format_metal_production_tag(planet)
    executed_items = [o for o in outcomes if isinstance(o, Mapping) and bool(o.get("executed"))]
    executed_count = len(executed_items)
    if executed_count > 1:
        builds_count = sum(1 for o in executed_items if _is_parallel_build_outcome(o))
        other_count = executed_count - builds_count
        batch_tag = f" | BatchExec={executed_count} (builds {builds_count}, other {other_count})"
    else:
        batch_tag = ""
    headline = f"[CMD tick {fmt_compact_int(tick)} | {mode_label}] {coords_txt} | {res_str}{metal_tag}{batch_tag}"
    actual_line = f"  Actual: {format_action_summary(actual_action)} => {msg}"
    next_line = f"  Next:   {format_action_summary(next_action)}"
    return headline, actual_line, next_line


def summarize_and_log_tick(
    *,
    tick: int,
    mode_label: str,
    state: GameStateCmdLike,
    actual_action: PlannedActionCmdLike | None,
    actual_result: Mapping[str, object] | None,
    next_action: PlannedActionCmdLike | None,
    outcomes: Sequence[Mapping[str, object]],
    run_loop: bool,
    eff_min_interval_s: float,
    eff_max_idle_s: float,
    fleet_slot_cooldowns: Mapping[int, float] | None,
    log_dir: Path | None,
    logger: logging.Logger = LOGGER,
    jitter_fn: Callable[[float, float], float] = random.uniform,
    quiet_hours_active: bool = False,
    enemy_spy_watch_active: bool = False,
    gate_probation_active: bool = False,
    on_wake_computed: Callable[[float, str], None] | None = None,
) -> float | None:
    """Emit structured summary log lines, compute next wakeup sleep, and append tick logs."""
    headline, actual_line, next_line = format_tick_summary_lines(
        tick=tick,
        mode_label=mode_label,
        state=state,
        actual_action=actual_action,
        actual_result=actual_result,
        next_action=next_action,
        outcomes=outcomes,
    )
    logger.info("%s", headline)
    logger.info("%s", actual_line)
    logger.info("%s", next_line)

    loop_sleep: float | None = None
    if run_loop:
        wake_s, wake_reason = compute_next_wakeup_seconds(
            state,
            next_action,
            outcomes,
            min_interval_s=eff_min_interval_s,
            max_idle_s=eff_max_idle_s,
            fleet_slot_cooldowns=fleet_slot_cooldowns,
            quiet_hours_active=quiet_hours_active,
            enemy_spy_watch_active=enemy_spy_watch_active,
            gate_probation_active=gate_probation_active,
        )
        jitter_s = jitter_fn(0.5, 2.5) if wake_s >= 5.0 else 0.0
        loop_sleep = wake_s + jitter_s
        if loop_sleep >= 5.0:
            logger.info("  Wake:   in %.0fs (%s)", loop_sleep, redact_sensitive(wake_reason))
        if on_wake_computed is not None:
            on_wake_computed(loop_sleep, str(redact_sensitive(wake_reason)))

    if log_dir is not None:
        append_tick_logs(
            log_dir,
            source="commander",
            tick=tick,
            mode=mode_label,
            state=state,
            actual_action=actual_action,
            actual_result=actual_result,
            next_action=next_action,
            outcomes=outcomes,
        )
    return loop_sleep


def build_waiting_result(action: PlannedAction | None, *, live: bool, paused_stop: bool = False) -> dict[str, object]:
    """Build a canonical wait or mid-tick pause outcome dictionary."""
    if paused_stop:
        msg = "Paused via control UI; stopped before dispatching queued action."
        res: dict[str, object] = {"ok": True, "executed": False, "paused": True, "dry_run": not live, "message": msg}
    else:
        assert action is not None
        res = {
            "ok": True,
            "executed": False,
            "dry_run": not live,
            "message": redact_sensitive(f"Waiting: {safe_cmd_str(action.target_name)} ({safe_cmd_str(action.reason)})"),
        }
    if action is not None:
        res["action"] = redact_sensitive(asdict(action))
    return res


def apply_live_result_without_rpc(
    ready: PlannedAction,
    res_dict: Mapping[str, object],
    state: GameStateCmdLike,
    built_planets: set[int],
    ordered_shipyards: set[int],
) -> tuple[GameStateCmdLike, bool]:
    """Update local batch state from `res_dict` without issuing extra HTTP/browser calls."""
    is_probe_done = ready.kind == "ALIEN_PROBE" and bool(res_dict.get("validated"))
    executed = bool(res_dict.get("executed"))
    if executed:
        if ready.kind in PARALLEL_BUILD_KINDS and (pid_built := safe_cmd_int(ready.planet_id, 0)) > 0:
            built_planets.add(pid_built)
        elif ready.kind == "BUILD_SHIP" and (pid_ship := safe_cmd_int(ready.planet_id, 0)) > 0:
            ordered_shipyards.add(pid_ship)
    raw_st = res_dict.get("state")
    next_state = decode_matching_state(raw_st, state) if isinstance(raw_st, Mapping) else state
    return next_state, bool(executed or is_probe_done)


def should_stop_batch_for_control(
    api: object,
    *,
    live: bool,
    stop_early: bool,
    res_dict: Mapping[str, object] | None = None,
    on_control_stop: Callable[[str], None] | None = None,
    logger: logging.Logger | None = None,
    action: object | None = None,
) -> bool:
    """Check response stop flags and `/bot_status` pause/gates before continuing a live batch."""
    if stop_early:
        if on_control_stop is not None:
            if res_dict is not None and bool(res_dict.get("restart_hold")):
                on_control_stop("restart_hold")
            elif res_dict is None or bool(res_dict.get("paused")) or bool(res_dict.get("captcha_gate")):
                on_control_stop("paused")
        return True
    if live and (stop_kind := classify_control_stop(api, logger=logger, action=action)) is not None:
        if on_control_stop is not None:
            on_control_stop(stop_kind)
        return True
    return False


def stop_batch_if_controlled(
    api: object,
    ready: PlannedAction,
    res_dict: Mapping[str, object],
    state: GameStateCmdLike,
    built_planets: set[int],
    ordered_shipyards: set[int],
    *,
    live: bool,
    stop_early: bool,
    on_control_stop: Callable[[str], None] | None,
    logger: logging.Logger,
) -> tuple[bool, GameStateCmdLike, bool]:
    """Return ``(stopped, next_state, after_live)`` after evaluating post-action control gates."""
    if not should_stop_batch_for_control(
        api, live=live, stop_early=stop_early, res_dict=res_dict, on_control_stop=on_control_stop, logger=logger
    ):
        return False, state, False
    next_state, stopped_after = apply_live_result_without_rpc(ready, res_dict, state, built_planets, ordered_shipyards)
    return True, next_state, stopped_after


def refresh_wait_buildings_if_needed(
    api: CommanderApiLike,
    state: GameStateCmdLike,
    actions: list[PlannedAction],
    recompute: Callable[[GameStateCmdLike, Sequence[Mapping[str, object]] | None], list[PlannedAction]],
    manual_queue: Sequence[Mapping[str, object]] | None,
    *,
    live: bool,
    include_buildings: bool,
    logger: logging.Logger,
    note_stop: Callable[[str], None],
) -> tuple[GameStateCmdLike, list[PlannedAction]]:
    """Run wait-triggered building refresh unless automation was paused or gated."""
    if (
        include_buildings
        or any(a.executable_now for a in actions)
        or not should_refresh_buildings_for_wait(state, actions)
    ):
        return state, actions
    if live and (stop_kind := classify_control_stop(api, logger=logger)) is not None:
        note_stop(stop_kind)
        return state, actions
    refetched = api.get_state(include_buildings=True)
    if isinstance(refetched, GameStateCmdLike):
        return refetched, recompute(refetched, manual_queue)
    return state, actions


def make_stop_tracker(
    on_control_stop: Callable[[str], None] | None = None,
) -> tuple[list[str], Callable[[str], None]]:
    """Create a per-tick control-stop collector that forwards stop reasons to ``on_control_stop``."""
    stops: list[str] = []

    def _note_stop(reason: str) -> None:
        stops.append(reason)
        if on_control_stop is not None:
            on_control_stop(reason)

    return stops, _note_stop


def finalize_tick_outcome(
    state: GameStateCmdLike,
    actions: Sequence[PlannedAction],
    actual_action: PlannedAction | None,
    actual_result: dict[str, object] | None,
    outcomes: list[dict[str, object]],
    *,
    live: bool,
    after_live: bool,
    is_ai_planner: bool,
    paused_stop: bool,
) -> tuple[PlannedAction | None, dict[str, object] | None, PlannedAction | None]:
    """Attach wait/pause outcome when nothing ran and compute the final ``next_action``."""
    if actual_action is None and (actions or paused_stop):
        if actions:
            actual_action = actions[0]
        actual_result = build_waiting_result(actual_action, live=live, paused_stop=paused_stop)
        outcomes.append(actual_result)
    next_action = finalize_tick_next_action(
        state, actions, actual_action, after_live=after_live, is_ai_planner=is_ai_planner
    )
    return actual_action, actual_result, next_action


def finalize_tick_next_action(
    state: GameStateCmdLike,
    actions: Sequence[PlannedAction],
    actual_action: PlannedAction | None,
    *,
    after_live: bool,
    is_ai_planner: bool,
) -> PlannedAction | None:
    """Compute the final `next_action` summary after tick execution finishes."""
    next_action = pick_next_action(actions, actual_action, after_live_execution=after_live)
    skip_keys = {action_dedup_key(actual_action)} if (not after_live and actual_action is not None) else set()
    idle_pids = idle_shipyard_planet_ids(state) if is_ai_planner else frozenset()
    best_ready = pick_next_ready_action(
        actions, skip_keys, set(), is_ai_planner=is_ai_planner, idle_shipyard_pids=idle_pids, state=state
    )
    return best_ready if best_ready is not None else next_action
