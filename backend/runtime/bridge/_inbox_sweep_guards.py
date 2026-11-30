"""Safety guards, personal/admin bell emission, and telemetry events for `inbox_sweep`."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
import logging
import time

from backend.core.hostile_fast import has_active_hostile_attack, has_docked_hostile_escape_target
from backend.core.inbox_sweep import (
    INBOX_SWEEP_EVENT_KIND,
    INBOX_SWEEP_PERSONAL_FOLDERS,
    INBOX_SWEEP_PRE_WAVE_BLOCK_SECONDS,
    INBOX_SWEEP_WATCH_HOME_OBS_CEILING_SECONDS,
    INBOX_SWEEP_WATCH_HOME_OBS_START_MAX_SECONDS,
    InboxSweepRunState,
    build_personal_inbox_notification_spec,
    compute_remaining_sweep_messages,
    is_in_pre_wave_window,
    resolve_inbox_sweep_slice_budget_seconds,
)
from backend.core.model import GameState
from backend.core.standing_save import is_standing_save_action
from backend.core.wave_predict import RECENT_HOSTILE_ALERT_EVENTS_META_KEY
from backend.parsing import InboxMessage
from backend.planner.heuristics.assembly import plan_actions
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._escape_fuel_runtime import collect_recent_hostile_alert_events
from backend.runtime.bridge._gate_probation import get_ctx_gate_probation_status
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, sanitize_json_dict
from backend.runtime.bridge._hostile_lifecycle import (
    is_enemy_spy_watch_active,
    resolve_bridge_now_wall,
    resolve_seconds_since_last_valid_home_observation,
)
from backend.runtime.bridge._inbox_sweep_ops import save_inbox_sweep_state
from backend.runtime.bridge._ledgers_plan_eval import record_runtime_event
from backend.runtime.bridge._state_freshness import has_matured_research_queue, should_fetch_safety_research
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked

_LOGGER = logging.getLogger(__name__)


def _state_with_wave_history(ctx: BridgeContext, state: GameState | None, *, now_ts: float) -> GameState | None:
    if state is None:
        return None
    rs = state.raid_stats if isinstance(state.raid_stats, Mapping) else {}
    if RECENT_HOSTILE_ALERT_EVENTS_META_KEY in rs:
        return state
    events = collect_recent_hostile_alert_events(ctx, now_ts=now_ts)
    if not events:
        return state
    merged_rs = dict(rs)
    merged_rs[RECENT_HOSTILE_ALERT_EVENTS_META_KEY] = events
    return replace(state, raid_stats=merged_rs)


def _priority_work_guard_reason(
    ctx: BridgeContext, state: GameState | None, *, now_ts: float, now_mono: float
) -> str | None:
    if state is None:
        return None
    if has_matured_research_queue(state, now_wall=now_ts):
        return "due_research"
    if should_fetch_safety_research(ctx, now_mono=now_mono) is not None:
        return "due_research"
    try:
        actions = plan_actions(state, config=ctx.strategy_config, now_ts=now_ts)
    except BRIDGE_RUNTIME_ERRORS:
        return None
    for act in actions:
        if not bool(act.executable_now):
            continue
        if act.priority == "P0":
            return "p0_priority_due"
        if is_standing_save_action(act):
            return "standing_save_due"
        if act.kind == "START_RESEARCH":
            return "due_research"
    return None


def is_inbox_watch_active(ctx: BridgeContext, state: GameState | None = None, *, now_ts: float | None = None) -> bool:
    """Return True while enemy SPY 2h heightened watch is active on `state` or `ctx.last_state`."""
    eff_state = state if state is not None else ctx.last_state
    eff_now = resolve_bridge_now_wall(ctx, eff_state, now_ts)
    return is_enemy_spy_watch_active(ctx, eff_state, now_ts=eff_now) or (
        ctx.last_state is not None and is_enemy_spy_watch_active(ctx, ctx.last_state, now_ts=eff_now)
    )


def resolve_slice_budget_for_ctx(
    ctx: BridgeContext, state: GameState | None = None, *, now_ts: float | None = None
) -> tuple[bool, float]:
    """Return `(watch_active, slice_budget_seconds)` accounting for live watch home-obs freshness."""
    eff_state = state if state is not None else ctx.last_state
    eff_now = resolve_bridge_now_wall(ctx, eff_state, now_ts)
    watch_active = is_inbox_watch_active(ctx, eff_state, now_ts=eff_now)
    obs_age = resolve_seconds_since_last_valid_home_observation(ctx, now_ts=eff_now) if watch_active else None
    return watch_active, resolve_inbox_sweep_slice_budget_seconds(
        watch_active=watch_active,
        obs_age_seconds=obs_age,
    )


def make_sweep_mid_check_fn(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    scheduled: bool,
    dry_run: bool,
    wall_fn: Callable[[], float],
    mono_fn: Callable[[], float],
) -> Callable[[], str | None]:
    """Return a zero-arg mid-slice guard using the 50s watch home-observation ceiling."""

    def _check() -> str | None:
        ok, reason = check_inbox_sweep_preconditions(
            ctx,
            state,
            scheduled=scheduled,
            dry_run=dry_run,
            now_ts=float(wall_fn()),
            now_mono=float(mono_fn()),
            watch_max_obs_age_seconds=INBOX_SWEEP_WATCH_HOME_OBS_CEILING_SECONDS,
        )
        return None if ok else reason

    return _check


def has_open_hostile_alert_or_escape_target(
    ctx: BridgeContext, state: GameState | None = None, *, now_ts: float | None = None
) -> str | None:
    """Return `"hostile_alert"` or `"hostile_watch"` when an open attack or docked escape target exists."""
    eff_state = state if state is not None else ctx.last_state
    eff_now = resolve_bridge_now_wall(ctx, eff_state, now_ts)
    if (
        bool(ctx.bot_control.get("hostile_alert_active"))
        or has_active_hostile_attack(eff_state, now_ts=eff_now)
        or (ctx.last_state is not None and has_active_hostile_attack(ctx.last_state, now_ts=eff_now))
    ):
        return "hostile_alert"
    if has_docked_hostile_escape_target(eff_state) or (
        ctx.last_state is not None and has_docked_hostile_escape_target(ctx.last_state)
    ):
        return "hostile_watch"
    return None


def check_inbox_sweep_preconditions(
    ctx: BridgeContext,
    state: GameState | None = None,
    *,
    scheduled: bool = False,
    dry_run: bool = False,
    now_ts: float | None = None,
    now_mono: float | None = None,
    watch_max_obs_age_seconds: float = INBOX_SWEEP_WATCH_HOME_OBS_START_MAX_SECONDS,
) -> tuple[bool, str]:
    """Verify anti-bot, probation, open-alert, watch home-obs freshness, wave-12m, and priority gates."""
    eff_state = state if state is not None else ctx.last_state
    eff_now = resolve_bridge_now_wall(ctx, eff_state, now_ts)
    eff_mono = float(now_mono) if (now_mono is not None and now_mono > 0.0) else time.monotonic()

    if is_universe_mismatch_blocked(ctx):
        return False, "universe_mismatch"
    if bool(ctx.bot_control.get("captcha_blocked")):
        return False, "antibot_gate"
    if bool(ctx.bot_control.get("login_blocked")):
        return False, "login_blocked"
    if ctx.browser_restart.in_progress:
        return False, "browser_restart"
    if scheduled and bool(ctx.bot_control.get("paused")):
        return False, "paused"
    if ctx.rate_limit_remaining() > 0.0:
        return False, "rate_limit"
    if (hostile_reason := has_open_hostile_alert_or_escape_target(ctx, eff_state, now_ts=eff_now)) is not None:
        return False, hostile_reason
    if is_inbox_watch_active(ctx, eff_state, now_ts=eff_now):
        obs_age = resolve_seconds_since_last_valid_home_observation(ctx, now_ts=eff_now)
        if obs_age is None or obs_age >= float(watch_max_obs_age_seconds):
            return False, "watch_home_stale"
    if dry_run:
        return True, "ok"

    prob = get_ctx_gate_probation_status(ctx, state=eff_state, now_ts=eff_now)
    if prob.active:
        return False, f"probation:{prob.reason or 'active'}"

    wave_blocked, _delta = is_in_pre_wave_window(
        _state_with_wave_history(ctx, eff_state, now_ts=eff_now),
        now_ts=eff_now,
        block_seconds=INBOX_SWEEP_PRE_WAVE_BLOCK_SECONDS,
    )
    if wave_blocked:
        return False, "pre_wave_12m"

    prio_reason = _priority_work_guard_reason(ctx, eff_state, now_ts=eff_now, now_mono=eff_mono)
    if prio_reason is not None:
        return False, prio_reason
    return True, "ok"


def emit_personal_inbox_notifications(
    ctx: BridgeContext,
    folder_type: str,
    newly_inserted: Sequence[InboxMessage],
) -> int:
    """Emit one `ui_notifications` bell row per newly stored `normal`, `alliance`, or `admin` message."""
    norm_f = str(folder_type or "").strip().lower()
    if ctx.db is None or norm_f not in INBOX_SWEEP_PERSONAL_FOLDERS or not newly_inserted:
        return 0
    emitted = 0
    for msg in newly_inserted:
        spec = build_personal_inbox_notification_spec(
            folder_type=norm_f,
            msg_uid=msg.msg_uid,
            server_msg_id=msg.server_msg_id,
            sender=msg.sender,
            subject=msg.subject,
            body_text=msg.body_text,
        )
        try:
            ctx.db.create_or_bump_notification(
                title=str(spec["title"]),
                message=str(spec["message"]),
                help_prompt=str(spec["help_prompt"]),
                severity=str(spec["severity"]),
                category=str(spec["category"]),
                target_name=str(spec["target_name"]),
                dedupe_key=str(spec["dedupe_key"]),
                requires_action=bool(spec["requires_action"]),
                details=spec["details"] if isinstance(spec["details"], Mapping) else None,
            )
            emitted += 1
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to record inbox bell notification for %s", norm_f, exc_info=True)
    return emitted


def record_inbox_sweep_done_event(
    ctx: BridgeContext,
    sweep_state: InboxSweepRunState,
    *,
    reason: str,
    delete_personal: bool,
    ts: float | None = None,
) -> bool:
    """Emit ONE `inbox_sweep_done` runtime event per completed (or daily-capped) sweep run."""
    if ctx.db is None or sweep_state.event_emitted:
        return False
    left = compute_remaining_sweep_messages(sweep_state, delete_personal=delete_personal)
    details: dict[str, object] = {
        "day_utc": sweep_state.day_utc,
        "run_id": int(sweep_state.run_id),
        "folders": list(sweep_state.folders_touched),
        "pages": int(sweep_state.pages),
        "stored": int(sweep_state.stored),
        "deleted": int(sweep_state.deleted),
        "left": int(left),
        "seconds": round(max(0.0, float(sweep_state.seconds)), 2),
        "reason": bounded_api_str(reason, default="completed"),
    }
    msg = (
        f"Inbox sweep ({details['reason']}): {sweep_state.pages} pages, "
        f"+{sweep_state.stored} stored, {sweep_state.deleted} deleted, {left} left "
        f"in {details['seconds']}s"
    )
    ok = record_runtime_event(ctx, INBOX_SWEEP_EVENT_KIND, source="inbox_sweep", message=msg, details=details, ts=ts)
    if ok:
        sweep_state.event_emitted = True
    return ok


def record_inbox_sweep_failure_bell(
    ctx: BridgeContext,
    *,
    reason: str,
    detail: str,
    ts: float | None = None,
) -> None:
    """Emit a UI bell row ONLY when `inbox_sweep` fails with an anti-bot or runtime error."""
    if ctx.db is None:
        return
    clean_detail = bounded_api_str(detail, default=reason)
    try:
        ctx.db.create_or_bump_notification(
            title=f"Inbox sweep failed ({reason})",
            message=f"Inbox sweep stopped on {reason}: {clean_detail}"[:360],
            help_prompt="Inspect browser / Messages status if this repeats.",
            severity="error",
            category="inbox_sweep",
            dedupe_key=f"inbox_sweep:failure:{reason}",
            requires_action=False,
            details={"reason": reason, "detail": clean_detail},
            ts=ts,
        )
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record inbox sweep failure notification", exc_info=True)


def handle_sweep_failure(
    ctx: BridgeContext,
    run_state: InboxSweepRunState,
    *,
    reason: str,
    exc: BaseException,
    elapsed_s: float,
    wall_ts: float,
    emit_bell: bool = True,
) -> dict[str, object]:
    """Persist error metadata and optionally raise an operator bell for a failed `inbox_sweep` slice."""
    run_state.seconds += max(0.0, elapsed_s)
    run_state.last_error = f"{type(exc).__name__}: {exc}"[:240]
    run_state.last_error_ts = wall_ts
    save_inbox_sweep_state(ctx, run_state, ts=wall_ts)
    if emit_bell:
        record_inbox_sweep_failure_bell(ctx, reason=reason, detail=str(exc), ts=wall_ts)
    return sanitize_json_dict(
        {
            "ok": False,
            "command": "inbox_sweep",
            "dry_run": False,
            "error": run_state.last_error,
            "pages": run_state.pages,
            "stored": run_state.stored,
            "deleted": run_state.deleted,
        }
    )


def finalize_sweep_slice(
    ctx: BridgeContext,
    run_state: InboxSweepRunState,
    *,
    stop_reason: str,
    today_utc: str,
    elapsed_s: float,
    wall_ts: float,
    delete_personal: bool,
    on_publish_snapshot: Callable[[], None] | None,
) -> dict[str, object]:
    """Commit slice completion/resumption metadata, publish snapshot, and format summary JSON."""
    run_state.seconds += max(0.0, elapsed_s)
    finished_or_capped = stop_reason == "completed" or stop_reason.startswith("run_max_")
    if finished_or_capped:
        run_state.active = False
        run_state.done_day_utc = today_utc
        if stop_reason == "completed":
            run_state.folder_index = 0
            run_state.current_start = 0
        record_inbox_sweep_done_event(ctx, run_state, reason=stop_reason, delete_personal=delete_personal, ts=wall_ts)
    else:
        run_state.active = True
    save_inbox_sweep_state(ctx, run_state, ts=wall_ts)
    if on_publish_snapshot is not None:
        on_publish_snapshot()
    left = compute_remaining_sweep_messages(run_state, delete_personal=delete_personal)
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "inbox_sweep",
            "dry_run": False,
            "completed": finished_or_capped,
            "resumable": not finished_or_capped,
            "reason": stop_reason,
            "folders": list(run_state.folders_touched),
            "pages": int(run_state.pages),
            "stored": int(run_state.stored),
            "deleted": int(run_state.deleted),
            "left": int(left),
            "seconds": round(float(run_state.seconds), 2),
        }
    )


__all__ = [
    "check_inbox_sweep_preconditions",
    "emit_personal_inbox_notifications",
    "finalize_sweep_slice",
    "handle_sweep_failure",
    "has_open_hostile_alert_or_escape_target",
    "is_inbox_watch_active",
    "make_sweep_mid_check_fn",
    "record_inbox_sweep_done_event",
    "record_inbox_sweep_failure_bell",
    "resolve_slice_budget_for_ctx",
]
