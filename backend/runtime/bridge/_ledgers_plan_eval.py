"""Plan evaluation telemetry: live plan history, provenance of executed actions, periodic samples, events.

Everything here is best effort. It runs inside the planning and execution paths, so a fault is logged
and swallowed: telemetry must never stop the bot.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
import functools
import hashlib
import logging
from pathlib import Path
import time

from backend.core.bounded_poll import EVENT_BOUNDED_WAIT_TIMEOUT, bind_bounded_wait_sink
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlannedAction
from backend.core.page_purpose import PAGE_LEDGER, fleet_views_snapshot, galaxy_views_snapshot
from backend.core.target_blocks import (
    DISCOVERY_CONSECUTIVE_REFUSAL_LIMIT,
    DISCOVERY_PAUSED_REFUSALS_EVENT,
    is_cant_be_attacked_reason,
    is_discovery_spy_attempt,
)
from backend.db.repos import PLAN_EVAL_SAMPLE_SECONDS
from backend.planner import ai as ai_mod
from backend.planner.plan_eval import build_plan_eval_sample
from backend.planner.provenance import classify_plan_reason, find_planned_action
from backend.runtime.bridge._alien_status import get_alien_status
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import (
    BRIDGE_RUNTIME_ERRORS,
    REPO_ROOT_DIR,
    SERVER_BOOT_ID,
    bounded_api_str,
    safe_api_float,
    safe_api_int,
)
from backend.runtime.bridge._ledgers_fleet import max_fleet_slots_for_planet
from backend.runtime.bridge._ledgers_game_stats import get_game_stats_for_plan_eval
from backend.runtime.bridge._ledgers_production import count_active_builders
from backend.runtime.bridge._space_pass import build_space_pass_eval_tasks
from backend.runtime.bridge.battle_loot_watchdog import check_battle_loot_watchdog
from backend.runtime.bridge.furnace_duty_watchdog import check_furnace_duty_watchdog
from backend.runtime.bridge.merchant_status import build_merchant_eval_summary
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked

_LOGGER = logging.getLogger(__name__)

EVENT_API_BOOT: str = "api_boot"
EVENT_AUTO_HANDOFF: str = "auto_handoff"
EVENT_BOT_PAUSED: str = "bot_paused"
EVENT_BOT_RESUMED: str = "bot_resumed"
EVENT_BROWSER_RESTART: str = "browser_restart"
EVENT_GATE_DETECTED: str = "gate_detected"
EVENT_GATE_CLEARED: str = "gate_cleared"
EVENT_DISCOVERY_PAUSED_REFUSALS: str = DISCOVERY_PAUSED_REFUSALS_EVENT
_MAX_PLAN_REASON_LEN: int = 300


def _now(now_ts: float | None) -> float:
    eff = safe_api_float(now_ts, 0.0) if now_ts is not None else 0.0
    return eff if eff > 0.0 else time.time()


def _active_plan_record(ctx: BridgeContext) -> Mapping[str, object] | None:
    """Return the active AI plan record already held in memory (no database read)."""
    cached = ctx.active_ai_cache if ctx.db is not None else ctx.active_ai_plan_mem
    return cached if isinstance(cached, Mapping) else None


def _plan_run_id(rec: Mapping[str, object] | None) -> int | None:
    run_id = safe_api_int(rec.get("run_id"), 0) if isinstance(rec, Mapping) else 0
    return run_id if run_id > 0 else None


def note_live_plan(ctx: BridgeContext, actions: Sequence[PlannedAction], *, now_ts: float | None = None) -> None:
    """Remember the plan the commander is about to act on, so executed commands can be traced to it."""
    ctx.plan_eval.plan_history.append((_now(now_ts), tuple(actions)))


def build_action_details(
    ctx: BridgeContext, executed: PlannedAction, *, now_ts: float | None = None
) -> dict[str, object]:
    """Describe an executed action for `action_history.details_json`: its cost and the plan rule behind it."""
    now = _now(now_ts)
    details: dict[str, object] = {"adaptive": bool(ctx.strategy_config.ai_adaptive_execution)}
    run_id = _plan_run_id(_active_plan_record(ctx))
    if run_id is not None:
        details["plan_run_id"] = run_id
    if not executed.cost.is_zero():
        details["cost"] = executed.cost.to_dict()
    for plan_ts, plan in reversed(ctx.plan_eval.plan_history):
        match = find_planned_action(plan, executed)
        if match is None:
            continue
        tag, seq = classify_plan_reason(match.kind, match.reason, manual_queue_id=match.manual_queue_id)
        plan_info: dict[str, object] = {
            "tag": tag,
            "seq": seq,
            "kind": match.kind,
            "priority": match.priority,
            "ready": bool(match.executable_now),
            "reason": bounded_api_str(match.reason, default="")[:_MAX_PLAN_REASON_LEN],
            "age_s": round(max(0.0, now - plan_ts), 1),
        }
        if not match.cost.is_zero():
            plan_info["cost"] = match.cost.to_dict()
        details["plan"] = plan_info
        break
    return details


def safe_action_details(
    ctx: BridgeContext,
    executed: PlannedAction,
    *,
    extra_details: Mapping[str, object] | None = None,
    redacted_inspection: object | None = None,
) -> dict[str, object] | None:
    """`build_action_details` with optional fleet telemetry and inspection payload merged in."""
    try:
        details: dict[str, object] | None = build_action_details(ctx, executed)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Plan provenance failed for an executed %s", executed.kind, exc_info=True)
        details = None
    if extra_details or redacted_inspection is not None:
        merged: dict[str, object] = dict(details) if isinstance(details, Mapping) else {}
        if extra_details:
            merged.update(extra_details)
        if redacted_inspection is not None:
            merged["inspection"] = redacted_inspection
        return merged
    return details


def _runtime_block(ctx: BridgeContext, active_rec: Mapping[str, object] | None, now: float) -> dict[str, object]:
    block: dict[str, object] = {
        "boot_id": SERVER_BOOT_ID,
        "paused": bool(ctx.bot_control.get("paused")),
        "captcha_blocked": bool(ctx.bot_control.get("captcha_blocked")),
        "transport_utilization": round(safe_api_float(ctx.transport_realized_utilization, 0.0), 4),
    }
    if isinstance(active_rec, Mapping):
        updated = safe_api_float(active_rec.get("updated_ts"), 0.0)
        result = active_rec.get("result")
        steps = result.get("steps") if isinstance(result, Mapping) else None
        block["plan"] = {
            "run_id": _plan_run_id(active_rec),
            "age_s": round(max(0.0, now - updated), 1) if updated > 0.0 else None,
            "steps": len(steps) if isinstance(steps, Sequence) and not isinstance(steps, (str, bytes)) else 0,
        }
    return block


def record_plan_eval_sample(
    ctx: BridgeContext,
    state: GameState | None,
    actions: Sequence[PlannedAction],
    *,
    active_plan_result: Mapping[str, object] | None,
    active_rec: Mapping[str, object] | None,
    cfg: StrategyConfig,
    planner_mode: str,
    now_ts: float | None = None,
) -> bool:
    """Store at most one plan evaluation sample per 5-minute bucket; returns whether one was stored."""
    if ctx.db is None or state is None or not state.planets or is_universe_mismatch_blocked(ctx):
        return False
    now = _now(now_ts)
    bucket = int(now // PLAN_EVAL_SAMPLE_SECONDS)
    if bucket == ctx.plan_eval.last_bucket:
        return False
    ctx.plan_eval.last_bucket = bucket
    try:
        inbound = ctx.plan_eval.inbound_cargo
        if inbound is None:
            inbound = dict(ai_mod.compute_inbound_friendly_cargo_by_planet(state))
        diagnosis: Mapping[str, object] | None = None
        if isinstance(active_plan_result, Mapping):
            diagnosis = ai_mod.diagnose_ai_colony_idle_states(
                state,
                active_plan_result,
                ai_actions=actions,
                config=cfg,
                field_conflicts=ctx.plan_eval.field_conflicts,
                inbound_cargo_by_planet=inbound,
            )
        sample = build_plan_eval_sample(
            state,
            actions,
            diagnosis=diagnosis,
            inbound_cargo_by_planet=inbound,
            active_builders=count_active_builders(state, now_ts=now),
            fleet_slot_limits={int(p.planet_id): max_fleet_slots_for_planet(ctx, p) for p in state.planets},
            config=cfg,
            now_ts=now,
            alien_status=get_alien_status(ctx, now_ts=now),
            plan_result=active_plan_result,
            debris_query_stats=ctx.plan_eval.debris_query_stats,
        )
        empire = sample.get("empire")
        if isinstance(empire, dict):
            empire["runtime"] = _runtime_block(ctx, active_rec, now)
            # Pages loaded since this process started, by purpose; `runtime.boot_id` says which process.
            empire["pages"] = {
                **PAGE_LEDGER.snapshot(),
                "galaxy_stepper_counted": True,
                "galaxy_views": galaxy_views_snapshot(),
                "fleet_views": fleet_views_snapshot(),
            }
            game_stats = get_game_stats_for_plan_eval(ctx)
            if game_stats is not None:
                empire["game_stats"] = game_stats
            empire["space_pass"] = build_space_pass_eval_tasks(ctx)
            empire["merchant"] = build_merchant_eval_summary(ctx, now_ts=now)
        saved = bool(
            ctx.db.record_plan_eval_sample(
                sample,
                planner_mode=planner_mode,
                adaptive_execution=bool(cfg.ai_adaptive_execution),
                plan_run_id=_plan_run_id(active_rec),
                ts=now,
            )
        )
        check_furnace_duty_watchdog(ctx, state, active_plan_result=active_plan_result, now_ts=now)
        check_battle_loot_watchdog(ctx, now_ts=now)
        return saved
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Plan evaluation sample failed", exc_info=True)
        return False


def record_runtime_event(
    ctx: BridgeContext,
    kind: str,
    *,
    source: str = "bridge",
    message: str = "",
    details: Mapping[str, object] | None = None,
    ts: float | None = None,
) -> bool:
    """Append one lifecycle event to the database; returns whether it was stored."""
    if ctx.db is None or is_universe_mismatch_blocked(ctx):
        return False
    try:
        return bool(
            ctx.db.record_runtime_event(
                kind,
                source=source,
                message=bounded_api_str(message, default=""),
                details=details,
                plan_run_id=_plan_run_id(_active_plan_record(ctx)),
                ts=ts,
            )
        )
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Runtime event %s failed", kind, exc_info=True)
        return False


@functools.lru_cache(maxsize=1)
def compute_code_digest(root: Path = REPO_ROOT_DIR) -> str:
    """Return a 12-hex digest of every `backend/**/*.py` file, identifying the code this process runs."""
    digest = hashlib.sha256()
    try:
        files = sorted(p for p in (root / "backend").rglob("*.py") if "__pycache__" not in p.parts)
        for path in files:
            digest.update(path.relative_to(root).as_posix().encode("utf-8"))
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    except OSError:
        return ""
    return digest.hexdigest()[:12]


def record_boot_event(ctx: BridgeContext) -> bool:
    """Record that the API process started and which code it runs.

    How long the bot was silent before a boot is the gap to the last `hourly_production_history` row;
    it is left to the reader so that the boot path makes no extra database read.
    """
    if ctx.db is None:
        return False
    details: dict[str, object] = {
        "boot_id": SERVER_BOOT_ID,
        "code_digest": compute_code_digest(),
        "adaptive": bool(ctx.strategy_config.ai_adaptive_execution),
        "planner_mode": bounded_api_str(ctx.strategy_config.planner_mode, default=""),
        "paused": bool(ctx.bot_control.get("paused")),
        "captcha_blocked": bool(ctx.bot_control.get("captcha_blocked")),
    }
    return record_runtime_event(ctx, EVENT_API_BOOT, source="bridge", message="API process started", details=details)


def maybe_record_discovery_refusal_pause_event(
    ctx: BridgeContext,
    *,
    action: PlannedAction,
    executed: bool,
    message: str,
    dry_run: bool,
    ts: float | None = None,
) -> bool:
    """Emit at most one `discovery_paused_refusals` event per UTC hour once 3 discovery refusals occur in a row."""
    if dry_run or ctx.db is None:
        return False
    is_disc = is_discovery_spy_attempt(
        kind=action.kind, dry_run=dry_run, reason=message, plan_reason=str(action.reason or "")
    )
    if not is_disc or executed or not is_cant_be_attacked_reason(message):
        return False
    eff_now = _now(ts)
    try:
        ref_state = ctx.db.get_discovery_refusal_state(now_ts=eff_now)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to inspect discovery refusal state", exc_info=True)
        return False
    if not isinstance(ref_state, Mapping) or not ref_state.get("paused") or ref_state.get("event_recorded"):
        return False
    streak = max(DISCOVERY_CONSECUTIVE_REFUSAL_LIMIT, safe_api_int(ref_state.get("consecutive_refusals"), 0))
    details = {
        "consecutive_refusals": streak,
        "utc_hour_start": safe_api_float(ref_state.get("utc_hour_start"), 0.0),
        "utc_hour_end": safe_api_float(ref_state.get("utc_hour_end"), 0.0),
        "target_name": bounded_api_str(action.target_name or "", default=""),
    }
    msg = f"Paused never-spied discovery for the rest of this UTC hour after {streak} consecutive 'can't be attacked' refusals."
    return record_runtime_event(
        ctx, EVENT_DISCOVERY_PAUSED_REFUSALS, source="discovery", message=msg, details=details, ts=eff_now
    )


def note_live_plan_with_gate(
    ctx: BridgeContext,
    state: GameState,
    actions: Sequence[PlannedAction],
    *,
    gate: Mapping[str, object],
    cfg: StrategyConfig,
) -> None:
    """Remember live plan for provenance and emit a periodic plan_eval sample."""
    mode = str(gate.get("effective_planner_mode") or "")
    ar, rec = gate.get("active_result"), gate.get("active_rec")
    note_live_plan(ctx, actions)
    record_plan_eval_sample(
        ctx,
        state,
        actions,
        active_plan_result=ar if (mode == "ai_planner" and isinstance(ar, Mapping)) else None,
        active_rec=rec if isinstance(rec, Mapping) else None,
        cfg=cfg,
        planner_mode=mode,
    )


@contextmanager
def bind_bridge_bounded_wait_sink(ctx: BridgeContext, *, command: str) -> Iterator[None]:
    """Bind `ctx` `runtime_events` recorder as the active `bounded_wait_timeout` sink."""
    cmd_name = bounded_api_str(command, default="unknown")

    def _sink(wait_label: str, seconds_held: float, reason: str) -> None:
        secs = round(max(0.0, float(seconds_held)), 3)
        details = {
            "command": cmd_name,
            "wait_for": bounded_api_str(wait_label, default=""),
            "seconds_held": secs,
            "reason": bounded_api_str(reason, default="deadline"),
        }
        msg = f"Bounded wait timed out in {cmd_name}: {wait_label} ({secs:.2f}s, {reason})"
        record_runtime_event(ctx, EVENT_BOUNDED_WAIT_TIMEOUT, source="bridge", message=msg, details=details)

    with bind_bounded_wait_sink(_sink):
        yield


__all__ = [
    "EVENT_API_BOOT",
    "EVENT_AUTO_HANDOFF",
    "EVENT_BOT_PAUSED",
    "EVENT_BOT_RESUMED",
    "EVENT_BOUNDED_WAIT_TIMEOUT",
    "EVENT_BROWSER_RESTART",
    "EVENT_DISCOVERY_PAUSED_REFUSALS",
    "EVENT_GATE_CLEARED",
    "EVENT_GATE_DETECTED",
    "PLAN_EVAL_SAMPLE_SECONDS",
    "bind_bridge_bounded_wait_sink",
    "build_action_details",
    "compute_code_digest",
    "maybe_record_discovery_refusal_pause_event",
    "note_live_plan",
    "note_live_plan_with_gate",
    "record_boot_event",
    "record_plan_eval_sample",
    "record_runtime_event",
    "safe_action_details",
]
