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
from backend.runtime.commander import _executor_plan as _ep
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


def _has_executed_outcome(
    outcomes: Sequence[Mapping[str, object]], kinds: tuple[str, ...], commands: tuple[str, ...]
) -> bool:
    for item in outcomes:
        if not isinstance(item, Mapping) or not bool(item.get("executed")):
            continue
        act = item.get("action")
        if isinstance(act, Mapping) and safe_cmd_str(act.get("kind")).upper() in kinds:
            return True
        if safe_cmd_str(item.get("command")).lower() in commands:
            return True
    return False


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
    return effective_live and _has_executed_outcome(outcomes, ("BUILD", "CLAIM_TUTORIAL"), ("build", "claim_tutorial"))


def research_invalidated_buildings_after_tick(
    state: GameStateCmdLike,
    effective_live: bool,
    outcomes: Sequence[Mapping[str, object]],
) -> bool:
    """Return True when a live RESEARCH cleared active-planet building offers so the next tick must refresh them."""
    active_p = state.active_planet() if effective_live else None
    if active_p is None or active_p.building_offers:
        return False
    return _has_executed_outcome(outcomes, ("RESEARCH",), ("research",))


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
    return (
        now_mono
        if should_refresh_buildings_after_tick(
            need_buildings, effective_live, outcomes, buildings_fetched=buildings_fetched
        )
        else current_ts
    )


def format_metal_production_tag(planet: PlanetCmdLike | None) -> str:
    """Format the ``| MetalProd=ON/OFF(X%)`` tag for normal planets with a Blast Furnace."""
    if (
        planet is None
        or normalize_planet_type(planet.planet_type) in ("asteroid", "raid")
        or planet.building_level(2) < 1
    ):
        return ""
    raw_r2: object = (planet.economy_rates or {}).get("resource2", 100)
    b2_pct = max(
        0, min(100, safe_cmd_int(raw_r2.strip().rstrip("%").strip() if isinstance(raw_r2, str) else raw_r2, 100))
    )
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
    builds_count = sum(
        1
        for o in executed_items
        if (
            safe_cmd_str(act.get("kind")).upper() in PARALLEL_BUILD_KINDS
            if isinstance(act := o.get("action"), Mapping) and safe_cmd_str(act.get("kind"))
            else safe_cmd_str(o.get("command")).lower() in _PARALLEL_BUILD_COMMANDS
        )
    )
    batch_tag = (
        f" | BatchExec={len(executed_items)} (builds {builds_count}, other {len(executed_items) - builds_count})"
        if len(executed_items) > 1
        else ""
    )
    headline = f"[CMD tick {fmt_compact_int(tick)} | {mode_label}] {coords_txt} | {res_str}{metal_tag}{batch_tag}"
    return (
        headline,
        f"  Actual: {format_action_summary(actual_action)} => {msg}",
        f"  Next:   {format_action_summary(next_action)}",
    )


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
    for line in format_tick_summary_lines(
        tick=tick,
        mode_label=mode_label,
        state=state,
        actual_action=actual_action,
        actual_result=actual_result,
        next_action=next_action,
        outcomes=outcomes,
    ):
        logger.info("%s", line)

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
        loop_sleep = wake_s + (jitter_fn(0.5, 2.5) if wake_s >= 5.0 else 0.0)
        redacted_reason = str(redact_sensitive(wake_reason))
        if loop_sleep >= 5.0:
            logger.info("  Wake:   in %.0fs (%s)", loop_sleep, redacted_reason)
        if on_wake_computed is not None:
            on_wake_computed(loop_sleep, redacted_reason)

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
    if not paused_stop:
        assert action is not None
    msg = (
        "Paused via control UI; stopped before dispatching queued action."
        if paused_stop
        else redact_sensitive(f"Waiting: {safe_cmd_str(action.target_name)} ({safe_cmd_str(action.reason)})")  # type: ignore[union-attr]
    )
    res: dict[str, object] = {"ok": True, "executed": False, "dry_run": not live, "message": msg}
    if paused_stop:
        res["paused"] = True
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
    if executed and (pid := safe_cmd_int(ready.planet_id, 0)) > 0:
        if ready.kind in PARALLEL_BUILD_KINDS:
            built_planets.add(pid)
        elif ready.kind == "BUILD_SHIP":
            ordered_shipyards.add(pid)
    raw_st = res_dict.get("state")
    return (_ep.decode_matching_state(raw_st, state) if isinstance(raw_st, Mapping) else state), bool(
        executed or is_probe_done
    )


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
            is_restart = res_dict is not None and bool(res_dict.get("restart_hold"))
            if is_restart or res_dict is None or bool(res_dict.get("paused")) or bool(res_dict.get("captcha_gate")):
                on_control_stop("restart_hold" if is_restart else "paused")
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
    return True, *apply_live_result_without_rpc(ready, res_dict, state, built_planets, ordered_shipyards)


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
        or not _ep.should_refresh_buildings_for_wait(state, actions)
    ):
        return state, actions
    if live and (stop_kind := classify_control_stop(api, logger=logger)) is not None:
        note_stop(stop_kind)
        return state, actions
    refetched = api.get_state(include_buildings=True)
    return (
        (refetched, recompute(refetched, manual_queue)) if isinstance(refetched, GameStateCmdLike) else (state, actions)
    )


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
    full_events_mode: bool = False,
) -> tuple[PlannedAction | None, dict[str, object] | None, PlannedAction | None]:
    """Attach wait/pause outcome when nothing ran and compute the final ``next_action``."""
    if actual_action is None and (actions or paused_stop):
        actual_action = actions[0] if actions else None
        actual_result = build_waiting_result(actual_action, live=live, paused_stop=paused_stop)
        outcomes.append(actual_result)
    nxt = finalize_tick_next_action(
        state,
        actions,
        actual_action,
        after_live=after_live,
        is_ai_planner=is_ai_planner,
        full_events_mode=full_events_mode,
    )
    return actual_action, actual_result, nxt


def finalize_tick_next_action(
    state: GameStateCmdLike,
    actions: Sequence[PlannedAction],
    actual_action: PlannedAction | None,
    *,
    after_live: bool,
    is_ai_planner: bool,
    full_events_mode: bool = False,
) -> PlannedAction | None:
    """Compute the final `next_action` summary after tick execution finishes."""
    skip_keys = {_ep.action_dedup_key(actual_action)} if (not after_live and actual_action is not None) else set()
    best_ready = _ep.pick_next_ready_action(
        actions,
        skip_keys,
        set(),
        is_ai_planner=is_ai_planner,
        idle_shipyard_pids=_ep.idle_shipyard_planet_ids(state) if is_ai_planner else frozenset(),
        state=state,
        full_events_mode=full_events_mode,
    )
    return (
        best_ready
        if best_ready is not None
        else pick_next_action(actions, actual_action, after_live_execution=after_live)
    )
