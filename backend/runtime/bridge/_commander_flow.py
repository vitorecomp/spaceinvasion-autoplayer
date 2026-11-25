"""Commander flow telemetry, raid ready-wait tracking, and auto-sweep anti-chaining state."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import logging
import math
import threading
import time
from weakref import WeakKeyDictionary

from backend.core.coords import extract_coords_from_text
from backend.core.model import PlannedAction
from backend.core.quiet_hours import is_quiet_hours_utc, normalize_quiet_hours_utc
from backend.db.queries import EVENT_SWEEP_DEFERRED_TICK
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gate_page_floor import compute_galaxy_views_since_gate
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_float, sanitize_json_dict
from backend.runtime.bridge._ledgers_plan_eval import EVENT_GATE_CLEARED, record_runtime_event
from backend.runtime.bridge._lifecycle_gates import get_last_gate_cleared_ts

_LOGGER = logging.getLogger(__name__)
_CACHE_TTL_SECONDS: float = 15.0
_WINDOW_SECONDS: float = 86_400.0
_LOCK = threading.Lock()


@dataclass
class _CommanderFlowState:
    raid_first_ready_ts: dict[str, float] = field(default_factory=dict)
    current_wake_seconds: float | None = None
    current_wake_reason: str = ""
    current_wake_updated_ts: float = 0.0
    sweep_deferred_ts_mem: deque[float] = field(default_factory=deque)
    last_auto_sweep_done_ts: float = 0.0
    last_auto_sweep_done_mono: float = 0.0
    last_live_cmd_mono_at_auto_sweep: float = 0.0
    cached_metrics_ts: float = 0.0
    cached_metrics_db_token: tuple[int, int, int] | None = None
    cached_metrics: dict[str, object] | None = None


_FLOW_STATE_BY_CTX: WeakKeyDictionary[BridgeContext, _CommanderFlowState] = WeakKeyDictionary()


def _flow_state_locked(ctx: BridgeContext) -> _CommanderFlowState:
    st = _FLOW_STATE_BY_CTX.get(ctx)
    if st is None:
        st = _CommanderFlowState()
        _FLOW_STATE_BY_CTX[ctx] = st
    return st


def observe_planned_raids_for_ctx(
    ctx: BridgeContext,
    actions: Sequence[PlannedAction],
    *,
    now_ts: float | None = None,
) -> None:
    """Record first-seen ready timestamp for each executable `ATTACK` target coordinate."""
    eff_now = float(now_ts) if now_ts is not None else time.time()
    ready_coords: set[str] = set()
    for act in actions:
        if act.kind == "ATTACK" and bool(act.executable_now):
            norm = extract_coords_from_text(str(act.target_name or ""))
            if norm:
                ready_coords.add(norm)
    with _LOCK:
        st = _flow_state_locked(ctx)
        for coord in list(st.raid_first_ready_ts):
            if coord not in ready_coords:
                st.raid_first_ready_ts.pop(coord, None)
        for coord in ready_coords:
            st.raid_first_ready_ts.setdefault(coord, eff_now)


def consume_raid_ready_wait_seconds(
    ctx: BridgeContext,
    action: PlannedAction,
    *,
    now_ts: float | None = None,
) -> float | None:
    """Pop and return seconds the executed `ATTACK` target spent ready before launch."""
    if action.kind != "ATTACK":
        return None
    norm = extract_coords_from_text(str(action.target_name or ""))
    if not norm:
        return None
    eff_now = float(now_ts) if now_ts is not None else time.time()
    with _LOCK:
        st = _flow_state_locked(ctx)
        first_ts = st.raid_first_ready_ts.pop(norm, None)
    if first_ts is None:
        return None
    wait_s = max(0.0, eff_now - first_ts)
    return round(wait_s, 1) if math.isfinite(wait_s) else None


def merge_raid_wait_extra_details(
    ctx: BridgeContext,
    action: PlannedAction,
    *,
    executed: bool,
    dry_run: bool,
    extra_details: Mapping[str, object] | None,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Attach `ready_wait_seconds` into `action_history` details on executed live `ATTACK` actions."""
    base = dict(extra_details) if isinstance(extra_details, Mapping) else {}
    if executed and not dry_run and action.kind == "ATTACK" and "ready_wait_seconds" not in base:
        wait_s = consume_raid_ready_wait_seconds(ctx, action, now_ts=now_ts)
        if wait_s is not None:
            base["ready_wait_seconds"] = wait_s
    return base or None


def note_auto_sweep_completed_for_ctx(
    ctx: BridgeContext,
    *,
    now_ts: float | None = None,
    now_mono: float | None = None,
) -> None:
    """Record completion of an automatic sweep block so two blocks never chain back-to-back."""
    eff_ts = float(now_ts) if now_ts is not None else time.time()
    eff_mono = float(now_mono) if now_mono is not None else time.monotonic()
    with _LOCK:
        st = _flow_state_locked(ctx)
        st.last_auto_sweep_done_ts = eff_ts
        st.last_auto_sweep_done_mono = eff_mono
        st.last_live_cmd_mono_at_auto_sweep = float(ctx.last_live_command_mono)


def is_consecutive_auto_sweep_blocked(
    ctx: BridgeContext,
    *,
    has_ready_work: bool,
    block_interval_s: float,
    now_ts: float | None = None,
    now_mono: float | None = None,
) -> tuple[bool, str]:
    """Enforce at most one auto block per interval and never two blocks in a row while work is ready."""
    eff_ts = float(now_ts) if now_ts is not None else time.time()
    eff_mono = float(now_mono) if now_mono is not None else time.monotonic()
    with _LOCK:
        st = _flow_state_locked(ctx)
        last_done_ts = st.last_auto_sweep_done_ts
        last_done_mono = st.last_auto_sweep_done_mono
        last_cmd_at = st.last_live_cmd_mono_at_auto_sweep
    if last_done_ts <= 0.0 and last_done_mono <= 0.0:
        return False, ""
    min_iv = max(0.0, float(block_interval_s))
    if min_iv > 0.0:
        wall_elapsed = eff_ts - last_done_ts if last_done_ts > 0.0 else -1.0
        elapsed = wall_elapsed if wall_elapsed >= 0.0 else (eff_mono - last_done_mono)
        if 0.0 <= elapsed < min_iv:
            rem = max(1.0, min_iv - elapsed)
            return True, f"Deferred automatic galaxy sweep ({rem:.0f}s remaining in block cooldown)."
    if has_ready_work and float(ctx.last_live_command_mono) <= last_cmd_at:
        return True, "Deferred automatic galaxy sweep (waiting for Commander tick before next sweep block)."
    return False, ""


def record_commander_telemetry_for_ctx(
    ctx: BridgeContext,
    *,
    wake_seconds: float | None = None,
    wake_reason: str = "",
    sweep_deferred: bool = False,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Record Commander wake timer and optional sweep-deferred tick event without browser lock."""
    eff_now = float(now_ts) if now_ts is not None else time.time()
    clean_wake: float | None = None
    if wake_seconds is not None and not isinstance(wake_seconds, bool):
        fv = float(wake_seconds)
        if math.isfinite(fv) and fv >= 0.0:
            clean_wake = round(min(86_400.0, fv), 1)
    clean_reason = bounded_api_str(wake_reason, default="", max_len=160)
    with _LOCK:
        st = _flow_state_locked(ctx)
        if clean_wake is not None:
            st.current_wake_seconds = clean_wake
            st.current_wake_reason = clean_reason
            st.current_wake_updated_ts = eff_now
        if sweep_deferred:
            st.sweep_deferred_ts_mem.append(eff_now)
            cutoff = eff_now - _WINDOW_SECONDS
            while st.sweep_deferred_ts_mem and st.sweep_deferred_ts_mem[0] < cutoff:
                st.sweep_deferred_ts_mem.popleft()
            st.cached_metrics_ts = 0.0
    if sweep_deferred:
        record_runtime_event(
            ctx,
            EVENT_SWEEP_DEFERRED_TICK,
            source="commander",
            message="Commander tick deferred while galaxy sweep block was active.",
            ts=eff_now,
        )
    return get_commander_flow_summary(ctx, now_ts=eff_now)


def get_commander_flow_summary(
    ctx: BridgeContext,
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Build the dashboard `commander_flow` telemetry envelope (cached 15s against DB)."""
    eff_now = float(now_ts) if now_ts is not None else time.time()
    raw_quiet = str(ctx.strategy_config.operator_quiet_hours_utc or "")
    try:
        norm_quiet = normalize_quiet_hours_utc(raw_quiet)
    except ValueError:
        norm_quiet = ""
    quiet_active = is_quiet_hours_utc(norm_quiet, now_ts=eff_now)

    db_tok: tuple[int, int, int] | None = ctx.db.change_token() if ctx.db is not None else None
    with _LOCK:
        st = _flow_state_locked(ctx)
        cached = st.cached_metrics
        cache_fresh = (
            cached is not None
            and (eff_now - st.cached_metrics_ts) < _CACHE_TTL_SECONDS
            and st.cached_metrics_db_token == db_tok
        )
        wake_s = st.current_wake_seconds
        wake_r = st.current_wake_reason
        cutoff = eff_now - _WINDOW_SECONDS
        while st.sweep_deferred_ts_mem and st.sweep_deferred_ts_mem[0] < cutoff:
            st.sweep_deferred_ts_mem.popleft()
        mem_deferred = len(st.sweep_deferred_ts_mem)

    metrics: dict[str, object]
    if cache_fresh and cached is not None:
        metrics = dict(cached)
    elif ctx.db is not None:
        try:
            metrics = dict(ctx.db.get_commander_flow_metrics(now_ts=eff_now, window_seconds=_WINDOW_SECONDS))
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to query 24h commander flow metrics", exc_info=True)
            metrics = {}
        with _LOCK:
            st = _flow_state_locked(ctx)
            st.cached_metrics = dict(metrics)
            st.cached_metrics_ts = eff_now
            st.cached_metrics_db_token = db_tok
    else:
        metrics = {}

    raw_deferred = metrics.get("sweep_deferred_ticks_24h")
    db_deferred = int(raw_deferred) if isinstance(raw_deferred, int) and not isinstance(raw_deferred, bool) else 0
    last_cleared_ts = get_last_gate_cleared_ts(ctx)
    if last_cleared_ts <= 0.0 and ctx.db is not None:
        try:
            prev_ev = ctx.db.get_latest_runtime_event(kinds=(EVENT_GATE_CLEARED,))
            if isinstance(prev_ev, Mapping):
                last_cleared_ts = safe_api_float(prev_ev.get("ts"), 0.0)
        except BRIDGE_RUNTIME_ERRORS:
            last_cleared_ts = 0.0
    gal_views_since = compute_galaxy_views_since_gate(ctx, prev_cleared_ts=last_cleared_ts, allow_unbounded=True)
    return sanitize_json_dict(
        {
            "actions_per_hour": metrics.get("actions_per_hour", 0.0),
            "raids_per_hour": metrics.get("raids_per_hour", 0.0),
            "actions_24h": metrics.get("actions_24h", 0),
            "raids_24h": metrics.get("raids_24h", 0),
            "running_hours_24h": metrics.get("running_hours_24h", 0.0),
            "raid_wait_median_minutes": metrics.get("raid_wait_median_minutes"),
            "raid_wait_p90_minutes": metrics.get("raid_wait_p90_minutes"),
            "raid_wait_samples": metrics.get("raid_wait_samples", 0),
            "sweep_deferred_ticks_24h": max(db_deferred, mem_deferred),
            "galaxy_views_since_gate": int(gal_views_since or 0),
            "current_wake_seconds": wake_s,
            "current_wake_reason": wake_r,
            "quiet_hours_active": quiet_active,
            "quiet_hours_utc": norm_quiet,
        }
    )


__all__ = [
    "consume_raid_ready_wait_seconds",
    "get_commander_flow_summary",
    "is_consecutive_auto_sweep_blocked",
    "merge_raid_wait_extra_details",
    "note_auto_sweep_completed_for_ctx",
    "observe_planned_raids_for_ctx",
    "record_commander_telemetry_for_ctx",
]
