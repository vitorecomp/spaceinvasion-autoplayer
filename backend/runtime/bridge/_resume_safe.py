"""Long-stop resume safety: fast-resume freshness gates, Tick 1 observe-only, fresh replan, and 10m ramp."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
import threading
import time
from weakref import WeakKeyDictionary

from backend.core.coercion import coerce_finite_float
from backend.core.config import StrategyConfig, normalize_planner_mode
from backend.core.model import GameState, PlannedAction
from backend.core.research_queue_state import is_queue_job_finished
from backend.core.resume_safe_filter import filter_actions_for_stale_resume
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._context_init import BridgeConstants
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, safe_api_int
from backend.runtime.bridge._hostile_lifecycle import resolve_seconds_since_last_valid_home_observation
from backend.runtime.bridge._planner_jobs_state import extract_record_timestamp, get_active_ai_planner
from backend.runtime.bridge._state_freshness import (
    HOME_REFRESH_COOLDOWN_SECONDS,
    has_matured_fleet_queue,
    has_matured_research_queue,
    home_refresh_cooldown_seconds,
)
from backend.session.limiter import (
    RESUME_RAMP_DURATION_SECONDS,
    RESUME_RAMP_MAX_VIEWS_PER_MINUTE,
    RESUME_RAMP_MIN_GAP_SECONDS,
)

_LOGGER = logging.getLogger(__name__)

STALE_RESUME_WINDOW_SECONDS: float = 600.0
_OBSERVE_ONLY_MAX_MONOTONIC_SECONDS: float = 30.0


@dataclass
class _ResumeSafeRuntime:
    stale_resume_until_ts: float = 0.0
    observe_only_pending: bool = False
    observe_only_home_seen: bool = False
    observe_only_home_seen_mono: float = 0.0
    replan_required: bool = False
    replan_prev_run_id: int = 0
    replan_prev_ts: float = 0.0
    replan_job_id: str = ""


_RS_LOCK = threading.Lock()
_RS_BY_CTX: WeakKeyDictionary[BridgeContext, _ResumeSafeRuntime] = WeakKeyDictionary()


def _rs_rt(ctx: BridgeContext) -> _ResumeSafeRuntime:
    with _RS_LOCK:
        rt = _RS_BY_CTX.get(ctx)
        if rt is None:
            rt = _ResumeSafeRuntime()
            _RS_BY_CTX[ctx] = rt
        return rt


def has_matured_building_queue(state: GameState | None, *, now_wall: float) -> bool:
    """Return True when any active `building` queue entry on `state` has reached completion."""
    if state is None or now_wall <= 0.0:
        return False
    return any(
        str(q.category or "").strip().lower() == "building" and is_queue_job_finished(q, now_wall)
        for q in (state.active_queues or ())
    )


def has_matured_any_queue(state: GameState | None, *, now_wall: float) -> bool:
    """Return True when any fleet, research, or building queue job has finished at `now_wall`."""
    return (
        has_matured_fleet_queue(state, now_wall=now_wall)
        or has_matured_research_queue(state, now_wall=now_wall)
        or has_matured_building_queue(state, now_wall=now_wall)
    )


def _resolve_resume_now_wall(ctx: BridgeContext, state: GameState | None = None, now_ts: float | None = None) -> float:
    """Resolve UNIX wall time for stop-age checks without snapping back to stale `state.timestamp`."""
    n_val = coerce_finite_float(now_ts, 0.0)
    if n_val > 0.0:
        return n_val
    from backend.runtime.bridge.operator_alerts import _get_rt

    rt_clock = _get_rt(ctx).clock
    if rt_clock is not None:
        clk_val = coerce_finite_float(rt_clock(), 0.0)
        if clk_val > 0.0:
            return clk_val
    wall = time.time()
    # Keep synthetic +-365d test-clock shifts working while keeping 10m..30d real stops anchored to `time.time()`.
    if state is not None:
        st_val = coerce_finite_float(getattr(state, "timestamp", None), 0.0)
        if st_val > 0.0 and abs(st_val - wall) > 30.0 * 86_400.0:
            return st_val
    return wall


def resolve_stop_home_age_seconds(
    ctx: BridgeContext,
    *,
    state: GameState | None = None,
    now_ts: float | None = None,
) -> float | None:
    """Return elapsed seconds since last valid home obs, falling back to persisted state/gate start."""
    st = state if state is not None else ctx.last_state
    eff_now = _resolve_resume_now_wall(ctx, st, now_ts)
    lhc = ctx.last_home_check_ts
    if isinstance(lhc, (int, float)) and not isinstance(lhc, bool) and lhc > 0.0:
        return round(max(0.0, eff_now - float(lhc)), 3)
    if st is not None:
        st_ts = coerce_finite_float(getattr(st, "timestamp", None), 0.0)
        if st_ts > 0.0:
            return max(0.0, eff_now - st_ts)
    return None


def is_home_observation_older_than_cooldown(
    ctx: BridgeContext,
    *,
    state: GameState | None = None,
    now_ts: float | None = None,
    allow_missing: bool = False,
) -> bool:
    """Return True when home observation age exceeds `home_refresh_cooldown_seconds(state)`."""
    st = state if state is not None else ctx.last_state
    eff_now = _resolve_resume_now_wall(ctx, st, now_ts)
    obs_age = resolve_seconds_since_last_valid_home_observation(ctx, now_ts=eff_now)
    if obs_age is None:
        return allow_missing
    return obs_age >= home_refresh_cooldown_seconds(st)


def is_fast_resume_planets_only_allowed(
    ctx: BridgeContext,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True iff cached `internalHome` is still inside cooldown and no queues matured."""
    st = ctx.last_state
    if st is None:
        return False
    eff_now = _resolve_resume_now_wall(ctx, st, now_ts)
    if is_home_observation_older_than_cooldown(ctx, state=st, now_ts=eff_now, allow_missing=True):
        return False
    return not has_matured_any_queue(st, now_wall=eff_now)


def is_stale_resume_active(ctx: BridgeContext, *, now_ts: float | None = None) -> bool:
    """Return True while inside the 10-minute post-long-stop resume window."""
    eff_now = _resolve_resume_now_wall(ctx, ctx.last_state, now_ts)
    rt = _rs_rt(ctx)
    with _RS_LOCK:
        if rt.observe_only_pending:
            return True
        if rt.stale_resume_until_ts > eff_now:
            return True
        rt.stale_resume_until_ts = 0.0
        return False


def is_stale_resume_observe_only(ctx: BridgeContext, *, now_mono: float | None = None) -> bool:
    """Return True during Tick 1 after a long stop until Tick 1 finishes observing `internalHome`."""
    mono = time.monotonic() if now_mono is None else float(now_mono)
    rt = _rs_rt(ctx)
    with _RS_LOCK:
        if not rt.observe_only_pending:
            return False
        if rt.observe_only_home_seen and rt.observe_only_home_seen_mono > 0.0:
            if (mono - rt.observe_only_home_seen_mono) >= _OBSERVE_ONLY_MAX_MONOTONIC_SECONDS:
                rt.observe_only_pending = False
                return False
        return True


def note_stale_resume_home_observed(ctx: BridgeContext, *, now_mono: float | None = None) -> None:
    """Record that Tick 1 captured a fresh `internalHome` snapshot."""
    mono = time.monotonic() if now_mono is None else float(now_mono)
    rt = _rs_rt(ctx)
    with _RS_LOCK:
        if rt.observe_only_pending and not rt.observe_only_home_seen:
            rt.observe_only_home_seen = True
            rt.observe_only_home_seen_mono = mono


def complete_stale_resume_observe_tick(ctx: BridgeContext) -> bool:
    """Clear Tick 1 observe-only lock once `internalHome` has been observed and Tick 1 completes."""
    rt = _rs_rt(ctx)
    with _RS_LOCK:
        if not (rt.observe_only_pending and rt.observe_only_home_seen):
            return False
        rt.observe_only_pending = False
        return True


def _resolve_stale_ai_plan_status(
    ctx: BridgeContext,
    *,
    cfg: StrategyConfig | None = None,
    gate: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> tuple[bool, int, float]:
    eff_cfg = cfg or ctx.strategy_config
    if normalize_planner_mode(eff_cfg.planner_mode) != "ai_planner":
        return False, 0, 0.0
    if isinstance(gate, Mapping):
        if gate.get("effective_planner_mode") != "ai_planner":
            return False, 0, 0.0
        raw_rec = gate.get("active_rec")
        raw_res = gate.get("active_result")
    else:
        raw_rec = get_active_ai_planner(ctx)
        raw_res = raw_rec.get("result") if isinstance(raw_rec, Mapping) else None
    active_rec = raw_rec if isinstance(raw_rec, Mapping) else None
    active_res = raw_res if isinstance(raw_res, Mapping) else None
    if active_rec is None or active_res is None:
        return False, 0, 0.0
    eff_now = _resolve_resume_now_wall(ctx, ctx.last_state, now_ts)
    plan_ts = extract_record_timestamp(active_rec, active_res)
    run_id = safe_api_int(active_rec.get("run_id"), 0)
    is_old = plan_ts > 0.0 and (eff_now - plan_ts) >= BridgeConstants.AI_DRIFT_REPLAN_MAX_AGE_SECONDS
    return is_old, run_id, plan_ts


def activate_stale_resume_on_event(
    ctx: BridgeContext,
    *,
    trigger: str,
    now_ts: float | None = None,
) -> bool:
    """When `bot_resumed` or unpaused `api_boot` follows a >10m stop, arm observe-only Tick 1 + 10m ramp."""
    if ctx.bot_control.get("paused") or ctx.bot_control.get("captcha_blocked") or ctx.bot_control.get("login_blocked"):
        return False
    eff_now = _resolve_resume_now_wall(ctx, ctx.last_state, now_ts)
    stop_age = resolve_stop_home_age_seconds(ctx, now_ts=eff_now)
    if stop_age is None or stop_age <= HOME_REFRESH_COOLDOWN_SECONDS:
        return False
    rt = _rs_rt(ctx)
    with _RS_LOCK:
        rt.stale_resume_until_ts = max(rt.stale_resume_until_ts, eff_now + STALE_RESUME_WINDOW_SECONDS)
        rt.observe_only_pending = True
        rt.observe_only_home_seen = False
        rt.observe_only_home_seen_mono = 0.0
    ctx.last_buildings_fetched = False
    ctx.page_limiter.activate_resume_ramp(
        duration_seconds=RESUME_RAMP_DURATION_SECONDS,
        max_views_per_minute=RESUME_RAMP_MAX_VIEWS_PER_MINUTE,
        min_gap_seconds=RESUME_RAMP_MIN_GAP_SECONDS,
    )
    _LOGGER.info(
        "[RESUME-SAFE] Armed observe-only Tick 1 & 10m page ramp (%s, stop_age=%.0fs)",
        trigger,
        stop_age,
    )
    return True


def is_awaiting_fresh_post_resume_ai_plan(
    ctx: BridgeContext,
    *,
    cfg: StrategyConfig | None = None,
    gate: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> bool:
    """Return True while a stale-resume AI replan is still pending/not yet replaced by a fresh run."""
    eff_cfg = cfg or ctx.strategy_config
    if normalize_planner_mode(eff_cfg.planner_mode) != "ai_planner":
        return False
    eff_now = _resolve_resume_now_wall(ctx, ctx.last_state, now_ts)
    is_old, cur_run_id, cur_ts = _resolve_stale_ai_plan_status(ctx, cfg=eff_cfg, gate=gate, now_ts=eff_now)
    rt = _rs_rt(ctx)
    with _RS_LOCK:
        pending = bool(rt.replan_required)
        prev_rid = int(rt.replan_prev_run_id)
        prev_ts = float(rt.replan_prev_ts)
        job_id = str(rt.replan_job_id or "")
        stale_window = bool(rt.observe_only_pending or rt.stale_resume_until_ts > eff_now)
    if pending:
        with ctx.planner_jobs_lock:
            job_running = bool(
                job_id and ctx.ai_planner_job.get("job_id") == job_id and ctx.ai_planner_job.get("status") == "running"
            )
        replaced = (prev_rid > 0 and cur_run_id > prev_rid) or (prev_ts > 0.0 and cur_ts > prev_ts)
        if not is_old and replaced and not job_running:
            with _RS_LOCK:
                rt.replan_required = False
            return False
        if not job_running and not is_old and cur_ts > 0.0 and prev_ts <= 0.0:
            with _RS_LOCK:
                rt.replan_required = False
            return False
        return True
    if stale_window and is_old:
        return True
    return False


def maybe_trigger_stale_ai_replan_at_resume(
    ctx: BridgeContext,
    *,
    evaluate_gate_fn: Callable[..., Mapping[str, object]] | None,
    start_ai_fn: Callable[..., dict[str, object]] | None,
    now_ts: float | None = None,
) -> str | None:
    """Start async AI drift replan immediately at `bot_resumed` or `api_boot` if active plan >= 4h old."""
    if evaluate_gate_fn is None or start_ai_fn is None or ctx.planner_closed:
        return None
    if ctx.bot_control.get("paused") or ctx.bot_control.get("captcha_blocked") or ctx.bot_control.get("login_blocked"):
        return None
    cfg = ctx.strategy_config
    if normalize_planner_mode(cfg.planner_mode) != "ai_planner":
        return None
    with ctx.state_lock:
        state = ctx.last_state
        if state is None:
            return None
        gate = evaluate_gate_fn(state, cfg=cfg)
        is_old, cur_run_id, cur_ts = _resolve_stale_ai_plan_status(ctx, cfg=cfg, gate=gate, now_ts=now_ts)
        if not is_old:
            return None
        eff_now = _resolve_resume_now_wall(ctx, state, now_ts)
        rt = _rs_rt(ctx)
        with _RS_LOCK:
            rt.replan_required = True
            rt.replan_prev_run_id = cur_run_id
            rt.replan_prev_ts = cur_ts
        ctx.last_auto_ai_replan_ts = eff_now
        ctx.last_auto_ai_replan_reason = "plan_age_4h"
    with ctx.planner_jobs_lock:
        if ctx.ai_planner_job.get("status") == "running" or ctx.config_opt_job.get("status") == "running":
            with _RS_LOCK:
                rt.replan_job_id = str(ctx.ai_planner_job.get("job_id") or "")
            return "running"
    try:
        job_res = start_ai_fn(
            sync=False,
            refresh=False,
            trigger_source="auto_drift:plan_age_4h",
        )
        job_obj = job_res.get("job") if isinstance(job_res, Mapping) else None
        raw_jid = (
            job_obj.get("job_id")
            if isinstance(job_obj, Mapping)
            else (job_res.get("job_id") if isinstance(job_res, Mapping) else "")
        )
        job_id = str(raw_jid or "")
        if job_id:
            with _RS_LOCK:
                rt.replan_job_id = job_id
        return "plan_age_4h"
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to trigger stale-resume AI replan at resume", exc_info=True)
        return None


def apply_ctx_stale_resume_filter(
    ctx: BridgeContext,
    actions: list[PlannedAction] | tuple[PlannedAction, ...],
    *,
    cfg: StrategyConfig | None = None,
    gate: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Filter actions for Tick 1 observe-only or while awaiting a fresh post-resume AI plan."""
    observe_only = is_stale_resume_observe_only(ctx)
    awaiting_plan = is_awaiting_fresh_post_resume_ai_plan(ctx, cfg=cfg, gate=gate, now_ts=now_ts)
    return filter_actions_for_stale_resume(
        actions,
        observe_only=observe_only,
        awaiting_fresh_plan=awaiting_plan,
    )


def build_bot_control_resume_safe_fields(ctx: BridgeContext) -> dict[str, object]:
    """Return `/bot_status` telemetry flags for Tick 1 observe-only, fresh plan wait, and 10m page ramp."""
    return {
        "stale_resume_observe_only": is_stale_resume_observe_only(ctx),
        "stale_resume_awaiting_fresh_plan": is_awaiting_fresh_post_resume_ai_plan(ctx),
        "resume_ramp_active": ctx.page_limiter.resume_ramp_remaining() > 0.0,
    }


def serialize_resume_safe_payload(ctx: BridgeContext, *, now_wall: float) -> dict[str, object]:
    """Persist active post-resume safety window across process restarts."""
    rt = _rs_rt(ctx)
    with _RS_LOCK:
        until = float(rt.stale_resume_until_ts) if rt.stale_resume_until_ts > now_wall else 0.0
        obs_only = bool(rt.observe_only_pending)
        obs_seen = bool(rt.observe_only_home_seen)
        replan_req = bool(rt.replan_required)
        prev_rid = int(rt.replan_prev_run_id)
        prev_ts = float(rt.replan_prev_ts)
    return {
        "resume_safe": {
            "stale_resume_until_ts": round(until, 3),
            "observe_only_pending": obs_only,
            "observe_only_home_seen": obs_seen,
            "replan_required": replan_req,
            "replan_prev_run_id": prev_rid,
            "replan_prev_ts": round(prev_ts, 3),
        }
    }


def hydrate_resume_safe_payload(ctx: BridgeContext, rt_data: Mapping[str, object], *, now_wall: float) -> None:
    """Restore persisted post-resume safety state from PostgreSQL runtime state."""
    raw = rt_data.get("resume_safe")
    if not isinstance(raw, Mapping):
        return
    rt = _rs_rt(ctx)
    until = safe_api_float(raw.get("stale_resume_until_ts"), 0.0)
    with _RS_LOCK:
        rt.stale_resume_until_ts = round(until, 3) if until > now_wall else 0.0
        rt.observe_only_pending = bool(raw.get("observe_only_pending", False)) and (
            until > now_wall or not bool(raw.get("observe_only_home_seen", False))
        )
        rt.observe_only_home_seen = bool(raw.get("observe_only_home_seen", False)) and rt.observe_only_pending
        rt.observe_only_home_seen_mono = time.monotonic() if rt.observe_only_home_seen else 0.0
        rt.replan_required = bool(raw.get("replan_required", False))
        rt.replan_prev_run_id = max(0, safe_api_int(raw.get("replan_prev_run_id"), 0))
        rt.replan_prev_ts = max(0.0, safe_api_float(raw.get("replan_prev_ts"), 0.0))
