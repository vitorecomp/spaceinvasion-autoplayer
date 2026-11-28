"""Structured tick summary formatting and post-tick logging for ``runtime.commander``."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
import logging
from pathlib import Path
import random

from backend.core.action_priority import (
    P1_RECYCLE_STREAK_MAX,
    is_p1_promoted_recycle,
    is_rubble_event_week_active,
)
from backend.core.coercion import fmt_compact_int
from backend.core.model import PlannedAction, normalize_planet_type
from backend.core.redaction import redact_sensitive
from backend.runtime.commander._executor_plan import (
    ActionDedupKey,
    action_dedup_key,
    idle_shipyard_planet_ids,
    pick_next_ready_action,
)
from backend.runtime.commander._types import (
    PARALLEL_BUILD_KINDS,
    GameStateCmdLike,
    PlanetCmdLike,
    PlannedActionCmdLike,
)
from backend.runtime.commander.errors import safe_cmd_int, safe_cmd_str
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
) -> bool:
    """Return True when building state was refreshed during this tick."""
    if need_buildings:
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
) -> float:
    """Return updated `last_full_buildings_at` (0.0 if live RESEARCH cleared active building offers)."""
    if research_invalidated_buildings_after_tick(state, effective_live, outcomes):
        return 0.0
    if should_refresh_buildings_after_tick(need_buildings, effective_live, outcomes):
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


def next_p1_recycle_streak(
    current_streak: int,
    state: GameStateCmdLike,
    ready: PlannedAction,
    res_dict: Mapping[str, object],
    streak_ref: list[int] | None = None,
) -> int:
    """Update consecutive promoted P1 RECYCLE picks (capped at `P1_RECYCLE_STREAK_MAX` to protect P1 transports)."""
    if not bool(res_dict.get("executed")):
        return current_streak
    promoted = current_streak < P1_RECYCLE_STREAK_MAX and is_p1_promoted_recycle(ready, state=state)
    nxt = (current_streak + 1) if promoted else 0
    if streak_ref is not None:
        streak_ref[0] = nxt
    return nxt


def format_tick_summary_lines(
    *,
    tick: int,
    mode_label: str,
    state: GameStateCmdLike,
    actual_action: PlannedActionCmdLike | None,
    actual_result: Mapping[str, object] | None,
    next_action: PlannedActionCmdLike | None,
    outcomes: Sequence[Mapping[str, object]],
    p1_recycle_streak: int = 0,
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
    streak_tag = (
        f" | P1RecStreak={p1_recycle_streak}/{P1_RECYCLE_STREAK_MAX}"
        if (p1_recycle_streak > 0 or is_rubble_event_week_active(state))
        else ""
    )
    headline = (
        f"[CMD tick {fmt_compact_int(tick)} | {mode_label}] {coords_txt} | {res_str}{metal_tag}{batch_tag}{streak_tag}"
    )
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
    p1_recycle_streak: int = 0,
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
        p1_recycle_streak=p1_recycle_streak,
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


def build_waiting_result(action: PlannedAction, *, live: bool) -> dict[str, object]:
    """Build a canonical non-executed wait outcome dictionary for a blocked top action."""
    return {
        "ok": True,
        "executed": False,
        "dry_run": not live,
        "message": redact_sensitive(f"Waiting: {safe_cmd_str(action.target_name)} ({safe_cmd_str(action.reason)})"),
        "action": redact_sensitive(asdict(action)),
    }


def finalize_tick_next_action(
    state: GameStateCmdLike,
    actions: Sequence[PlannedAction],
    actual_action: PlannedAction | None,
    *,
    after_live: bool,
    is_ai_planner: bool,
    allow_p1_recycle: bool = True,
) -> PlannedAction | None:
    """Compute the final `next_action` summary after tick execution finishes."""
    next_action = pick_next_action(actions, actual_action, after_live_execution=after_live)
    skip_keys: set[ActionDedupKey] = (
        {action_dedup_key(actual_action)} if (not after_live and actual_action is not None) else set()
    )
    idle_pids = idle_shipyard_planet_ids(state) if is_ai_planner else frozenset()
    best_ready = pick_next_ready_action(
        actions,
        skip_keys,
        set(),
        is_ai_planner=is_ai_planner,
        idle_shipyard_pids=idle_pids,
        state=state,
        allow_p1_recycle=allow_p1_recycle,
    )
    return best_ready if best_ready is not None else next_action
