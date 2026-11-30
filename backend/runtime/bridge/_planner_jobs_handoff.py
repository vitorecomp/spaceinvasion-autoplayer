"""AI-Planner unlock latch persistence and automatic CO -> AI hand-off evaluation helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import logging
import math
import time

from backend.core.config import StrategyConfig, normalize_planner_mode
from backend.core.model import GameState, count_allocated_normal_planets
from backend.core.planet_limit import count_normal_planets_owned, settled_normal_planet_ids
from backend.runtime._p0_deferred_state import is_p0_defer_db_persist_active, queue_p0_deferred_persist
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_float, safe_api_int
from backend.runtime.bridge._ledgers_plan_eval import EVENT_AUTO_HANDOFF, record_runtime_event
from backend.runtime.bridge._ledgers_universe import effective_max_planets
from backend.runtime.bridge._planner_jobs_state import get_active_ai_planner, get_active_config_optimizer

_LOGGER = logging.getLogger(__name__)
_HANDOFF_START_ERRORS: tuple[type[Exception], ...] = (ApiRequestError, *BRIDGE_RUNTIME_ERRORS)
AUTO_HANDOFF_COOLDOWN_S: float = 600.0
AUTO_HANDOFF_FAIL_BACKOFF_S: float = 3600.0
AUTO_HANDOFF_FAILURE_NOTIFY_THRESHOLD: int = 3
AUTO_HANDOFF_TRIGGER_SOURCES: frozenset[str] = frozenset({"auto_handoff", "auto_planet_set"})


def persist_ai_planner_latch(ctx: BridgeContext, latched: bool) -> None:
    """Persist `ai_planner_latched` inside DB `runtime_state` without clobbering other fields."""
    ctx.ai_planner_latched = bool(latched)
    if is_p0_defer_db_persist_active():
        queue_p0_deferred_persist(ctx, runtime_needed=True)
        return
    db = ctx.db
    if db is None:
        return
    try:
        raw_rt = db.load_runtime_state()
        rt_payload: dict[str, object] = dict(raw_rt) if isinstance(raw_rt, Mapping) else {}
        rt_payload["ai_planner_latched"] = bool(latched)
        db.save_runtime_state(rt_payload, ts=time.time())
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to persist ai_planner_latched", exc_info=True)


def _read_persisted_latch(ctx: BridgeContext) -> bool | None:
    if isinstance(ctx.ai_planner_latched, bool):
        return ctx.ai_planner_latched
    if ctx.db is not None:
        try:
            raw_rt = ctx.db.load_runtime_state()
            if isinstance(raw_rt, Mapping) and isinstance(raw_rt.get("ai_planner_latched"), bool):
                ctx.ai_planner_latched = bool(raw_rt["ai_planner_latched"])
                return ctx.ai_planner_latched
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to read ai_planner_latched from runtime_state", exc_info=True)
    return None


def resolve_ai_planner_latch(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    cfg: StrategyConfig,
    colonies_owned: int,
    effective_limit: int,
    has_plan: bool,
    allow_write: bool = True,
) -> bool:
    """Resolve `ai_planner_latched` with one-time setting-based cold-start init and sticky unlock."""
    latched = _read_persisted_latch(ctx)
    if latched is None:
        if state is not None:
            setting_max = max(1, safe_api_int(cfg.max_planets, 11))
            owned_normal = count_normal_planets_owned(state)
            init_latched = bool(has_plan and owned_normal >= setting_max)
            if allow_write:
                persist_ai_planner_latch(ctx, init_latched)
            latched = init_latched
        else:
            latched = False

    unlocked = bool(latched) or (colonies_owned >= effective_limit)
    if allow_write and not latched and unlocked and has_plan:
        persist_ai_planner_latch(ctx, True)
        latched = True
    return bool(latched)


def co_non_placeholder_planet_ids(co_result: Mapping[str, object] | None) -> set[int]:
    """Return non-placeholder owned `planet_id` set recorded in a Config Optimizer result."""
    if not isinstance(co_result, Mapping):
        return set()
    raw_planets = co_result.get("planets")
    if not isinstance(raw_planets, Sequence) or isinstance(raw_planets, (str, bytes)):
        return set()
    out: set[int] = set()
    for entry in raw_planets:
        if not isinstance(entry, Mapping) or bool(entry.get("is_placeholder", False)):
            continue
        pid = safe_api_int(entry.get("planet_id"), 0)
        if pid > 0:
            out.add(pid)
    return out


def _hydrate_handoff_scalars_from_db(ctx: BridgeContext) -> None:
    if ctx.db is None:
        return
    if ctx.auto_handoff_last_ts > 0.0 or ctx.auto_handoff_consecutive_failures > 0:
        return
    try:
        raw_rt = ctx.db.load_runtime_state()
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to read auto-handoff state from runtime_state", exc_info=True)
        return
    if not isinstance(raw_rt, Mapping):
        return
    raw_ts = safe_api_float(raw_rt.get("auto_handoff_last_ts", 0.0), 0.0)
    if math.isfinite(raw_ts) and raw_ts > 0.0:
        ctx.auto_handoff_last_ts = raw_ts
    ctx.auto_handoff_consecutive_failures = max(0, safe_api_int(raw_rt.get("auto_handoff_consecutive_failures", 0), 0))


def _persist_handoff_scalars(ctx: BridgeContext, *, ts: float | None = None) -> None:
    if is_p0_defer_db_persist_active():
        queue_p0_deferred_persist(ctx, runtime_needed=True)
        return
    db = ctx.db
    if db is None:
        return
    eff_ts = float(ts) if ts is not None else time.time()
    try:
        raw_rt = db.load_runtime_state()
        rt_payload: dict[str, object] = dict(raw_rt) if isinstance(raw_rt, Mapping) else {}
        rt_payload["auto_handoff_last_ts"] = (
            round(float(ctx.auto_handoff_last_ts), 3)
            if math.isfinite(ctx.auto_handoff_last_ts) and ctx.auto_handoff_last_ts > 0.0
            else 0.0
        )
        rt_payload["auto_handoff_consecutive_failures"] = max(0, int(ctx.auto_handoff_consecutive_failures))
        db.save_runtime_state(rt_payload, ts=eff_ts)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to persist auto-handoff runtime scalars", exc_info=True)


def evaluate_auto_handoff(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    cfg: StrategyConfig | None = None,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Evaluate whether automatic full-size Config Optimizer -> AI-Planner handoff should run now."""
    eff_cfg = cfg or ctx.strategy_config
    if normalize_planner_mode(eff_cfg.planner_mode) != "ai_planner" or state is None:
        return {"eligible": False, "suppress_colony_drift": False}

    eff_limit = effective_max_planets(ctx, cfg=eff_cfg, now_ts=now_ts)
    colonies_owned = count_allocated_normal_planets(state)
    active_co = get_active_config_optimizer(ctx)
    raw_co_res = active_co.get("result") if isinstance(active_co, Mapping) else None
    co_res = raw_co_res if isinstance(raw_co_res, Mapping) else None
    active_ai = get_active_ai_planner(ctx)
    raw_ai_res = active_ai.get("result") if isinstance(active_ai, Mapping) else None
    ai_res = raw_ai_res if isinstance(raw_ai_res, Mapping) else None
    has_ai_plan = ai_res is not None

    latched = resolve_ai_planner_latch(
        ctx,
        state,
        cfg=eff_cfg,
        colonies_owned=colonies_owned,
        effective_limit=eff_limit,
        has_plan=has_ai_plan,
        allow_write=False,
    )
    if not (bool(latched) or colonies_owned >= eff_limit):
        return {"eligible": False, "suppress_colony_drift": False}

    settled_pids = settled_normal_planet_ids(state, eff_cfg)
    co_pids = co_non_placeholder_planet_ids(co_res)
    missing_active = (co_res is None) or (ai_res is None)
    planet_set_differs = bool(settled_pids != co_pids)
    suppress_colony_drift = bool(missing_active or planet_set_differs)
    if not suppress_colony_drift:
        return {"eligible": False, "suppress_colony_drift": False}

    trigger_source = "auto_handoff" if missing_active else "auto_planet_set"
    _hydrate_handoff_scalars_from_db(ctx)
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    if eff_now <= 0.0:
        eff_now = time.time()
    cooldown_s = (
        AUTO_HANDOFF_FAIL_BACKOFF_S
        if ctx.auto_handoff_consecutive_failures >= AUTO_HANDOFF_FAILURE_NOTIFY_THRESHOLD
        else AUTO_HANDOFF_COOLDOWN_S
    )
    if ctx.auto_handoff_last_ts > 0.0 and (eff_now - ctx.auto_handoff_last_ts) < cooldown_s:
        return {
            "eligible": False,
            "suppress_colony_drift": True,
            "cooldown_active": True,
            "trigger_source": trigger_source,
        }
    return {
        "eligible": True,
        "suppress_colony_drift": True,
        "trigger_source": trigger_source,
        "effective_limit": eff_limit,
        "settled_planet_ids": sorted(settled_pids),
        "co_planet_ids": sorted(co_pids),
        "now_ts": eff_now,
    }


def record_auto_handoff_start(
    ctx: BridgeContext,
    *,
    trigger_source: str,
    settled_planet_ids: Sequence[int],
    co_planet_ids: Sequence[int],
    effective_limit: int,
    job_id: str = "",
    ts: float | None = None,
) -> None:
    """Persist handoff timestamp and write one `runtime_events` row for the started CO job."""
    eff_now = float(ts) if ts is not None else time.time()
    ctx.auto_handoff_last_ts = eff_now
    _persist_handoff_scalars(ctx, ts=eff_now)
    settled_list = sorted(int(x) for x in settled_planet_ids)
    co_list = sorted(int(x) for x in co_planet_ids)
    record_runtime_event(
        ctx,
        EVENT_AUTO_HANDOFF,
        source="planner_jobs",
        message=f"Started Config Optimizer ({trigger_source}): settled={settled_list}, co={co_list}",
        details={
            "trigger_source": trigger_source,
            "reason": trigger_source,
            "settled_planet_ids": settled_list,
            "co_planet_ids": co_list,
            "effective_max_planets": int(effective_limit),
            "job_id": bounded_api_str(job_id, default=""),
        },
    )


def reset_auto_handoff_failures(ctx: BridgeContext, *, ts: float | None = None) -> None:
    """Clear consecutive auto-handoff failure count after a successful CO->AI handoff."""
    _hydrate_handoff_scalars_from_db(ctx)
    if ctx.auto_handoff_consecutive_failures != 0:
        ctx.auto_handoff_consecutive_failures = 0
        _persist_handoff_scalars(ctx, ts=ts)


def record_auto_handoff_failure(
    ctx: BridgeContext,
    *,
    trigger_source: str,
    error: str = "",
    ts: float | None = None,
) -> int:
    """Increment consecutive auto-handoff failure count and notify operator once at 3 failures."""
    eff_now = float(ts) if ts is not None else time.time()
    _hydrate_handoff_scalars_from_db(ctx)
    ctx.auto_handoff_consecutive_failures = max(0, int(ctx.auto_handoff_consecutive_failures)) + 1
    fails = ctx.auto_handoff_consecutive_failures
    _persist_handoff_scalars(ctx, ts=eff_now)
    if fails == AUTO_HANDOFF_FAILURE_NOTIFY_THRESHOLD and ctx.db is not None:
        try:
            ctx.db.create_or_bump_notification(
                title="Auto CO -> AI-Planner handoff failed 3 times in a row",
                message=(
                    f"Automatic Config Optimizer / AI-Planner handoff ({trigger_source}) failed 3 consecutive "
                    f"times. Retries are now backed off to once per hour. Last error: {bounded_api_str(error, default='unknown')}"
                ),
                help_prompt=(
                    "Inspect Planner jobs status / logs and resolve any Config Optimizer or AI-Planner errors."
                ),
                severity="warning",
                category="planner_handoff",
                action_kind="CONFIG_OPTIMIZER",
                dedupe_key="auto_handoff:3_failures",
                details={
                    "consecutive_failures": fails,
                    "trigger_source": bounded_api_str(trigger_source, default="auto_handoff"),
                    "error": bounded_api_str(error, default=""),
                },
                ts=eff_now,
            )
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to raise 3-failure auto_handoff notification", exc_info=True)
    return fails


def handoff_trigger_base(trigger_source: str) -> str | None:
    """Return `'auto_handoff'` or `'auto_planet_set'` when `trigger_source` belongs to auto-handoff."""
    src = str(trigger_source or "").strip()
    if src in AUTO_HANDOFF_TRIGGER_SOURCES:
        return src
    if src.startswith("auto_replan:"):
        base = src.split(":", 1)[1].strip()
        if base in AUTO_HANDOFF_TRIGGER_SOURCES:
            return base
    return None


def launch_auto_handoff(
    ctx: BridgeContext,
    handoff_ev: Mapping[str, object],
    *,
    start_co_fn: Callable[..., dict[str, object]],
    on_persist_runtime_state: Callable[[], None] | None = None,
) -> str | None:
    """Start full-size Config Optimizer outside `state_lock` and persist cooldown/event/failure state."""
    reason = str(handoff_ev.get("trigger_source") or "auto_handoff")
    eff_limit = max(1, safe_api_int(handoff_ev.get("effective_limit"), 11))
    eff_now = safe_api_float(handoff_ev.get("now_ts"), time.time())
    if eff_now <= 0.0:
        eff_now = time.time()
    raw_settled = handoff_ev.get("settled_planet_ids")
    raw_co = handoff_ev.get("co_planet_ids")
    settled_list = (
        [safe_api_int(x, 0) for x in raw_settled if safe_api_int(x, 0) > 0]
        if isinstance(raw_settled, Sequence) and not isinstance(raw_settled, (str, bytes))
        else []
    )
    co_list = (
        [safe_api_int(x, 0) for x in raw_co if safe_api_int(x, 0) > 0]
        if isinstance(raw_co, Sequence) and not isinstance(raw_co, (str, bytes))
        else []
    )
    prev_ts = ctx.auto_handoff_last_ts
    ctx.auto_handoff_last_ts = eff_now
    try:
        resp = start_co_fn(
            params={"max_planets": eff_limit, "pad_generic_colonies": False},
            auto_replan_ai=True,
            sync=False,
            trigger_source=reason,
        )
    except _HANDOFF_START_ERRORS as exc:
        _LOGGER.warning("Automatic Config Optimizer handoff (%s) failed to start", reason, exc_info=True)
        record_auto_handoff_failure(ctx, trigger_source=reason, error=str(exc), ts=eff_now)
        if on_persist_runtime_state is not None:
            on_persist_runtime_state()
        return None
    if not isinstance(resp, Mapping) or resp.get("already_running") or resp.get("closed"):
        ctx.auto_handoff_last_ts = prev_ts
        return None
    if not bool(resp.get("ok", True)):
        err_msg = bounded_api_str(resp.get("error"), default="Config Optimizer start returned ok=False")
        record_auto_handoff_failure(ctx, trigger_source=reason, error=err_msg, ts=eff_now)
        if on_persist_runtime_state is not None:
            on_persist_runtime_state()
        return None
    raw_job = resp.get("job")
    job_id = str(raw_job.get("job_id") or "") if isinstance(raw_job, Mapping) else ""
    record_auto_handoff_start(
        ctx,
        trigger_source=reason,
        settled_planet_ids=settled_list,
        co_planet_ids=co_list,
        effective_limit=eff_limit,
        job_id=job_id,
        ts=eff_now,
    )
    if on_persist_runtime_state is not None:
        on_persist_runtime_state()
    return reason
