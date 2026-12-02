"""Lock-free status, blockers summary, and page-ledger helpers for browser restarts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import threading
import time
from weakref import WeakKeyDictionary

from backend.core.browser_restart import evaluate_browser_restart_readiness
from backend.core.config import StrategyConfig
from backend.core.gate_probation import DEFAULT_BOOT_PROBATION_MINUTES, compute_gate_probation_status
from backend.core.model import GameState, PlannedAction
from backend.core.page_purpose import PAGE_LEDGER
from backend.core.standing_save import is_standing_save_action
from backend.planner._standing_save import plan_standing_starbase_save_actions
from backend.planner.heuristics import merge_manual_queue_actions
from backend.runtime.bridge._boot_probation import get_api_boot_ts
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gate_probation import resolve_ctx_last_gate_cleared_ts
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_int, sanitize_json_dict
from backend.runtime.bridge._lifecycle_gates import get_last_gate_cleared_ts
from backend.runtime.bridge._restart_hold import sync_restart_priority_hold
from backend.runtime.bridge.merchant_status import get_merchant_mem_status, get_merchant_status
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked


def ledger_restart_pages() -> int:
    """Return cumulative browser-restart game page count tracked in `PAGE_LEDGER`."""
    by_p = PAGE_LEDGER.snapshot().get("by_purpose")
    return max(0, safe_api_int(by_p.get("browser_restart"), 0)) if isinstance(by_p, Mapping) else 0


def ledger_total_pages() -> int:
    """Return cumulative game page views tracked across all purposes in `PAGE_LEDGER`."""
    return max(0, safe_api_int(PAGE_LEDGER.snapshot().get("total"), 0))


def blockers_summary(status: Mapping[str, object]) -> str:
    """Join human-readable restart blockers into a concise status string."""
    raw = status.get("blockers")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ""
    return "; ".join(str(b) for b in raw if b)


@dataclass
class _BrowserRestartInputCache:
    """Published status-only inputs (NEVER read by restart execution decisions)."""

    pending_manual_queue_count: int = 0
    standing_key: tuple[object, ...] | None = None
    standing_actions: tuple[PlannedAction, ...] = ()


_BR_CACHE_LOCK = threading.Lock()
_BR_INPUT_CACHE: WeakKeyDictionary[BridgeContext, _BrowserRestartInputCache] = WeakKeyDictionary()


_STANDING_CACHE_BUCKET_SECONDS: float = 30.0


def _standing_cache_key(state: GameState | None, cfg: StrategyConfig, *, now_ts: float) -> tuple[object, ...]:
    return (
        id(state),
        float(state.timestamp) if state is not None else 0.0,
        cfg,
        int(now_ts // _STANDING_CACHE_BUCKET_SECONDS),
    )


def _collect_restart_relevant_actions(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    now_ts: float,
    use_cached_inputs: bool = False,
) -> list[object]:
    actions: list[object] = []
    cached = ctx.dash_plan_cache_val
    if cached is not None and isinstance(cached[0], list):
        for act in cached[0]:
            if isinstance(act, PlannedAction) and (
                str(act.priority or "").strip().upper() == "P0" or is_standing_save_action(act)
            ):
                actions.append(act)
    if state is not None:
        s_key = _standing_cache_key(state, ctx.strategy_config, now_ts=now_ts)
        standing: Sequence[PlannedAction]
        if use_cached_inputs:
            with _BR_CACHE_LOCK:
                entry = _BR_INPUT_CACHE.get(ctx)
                hit = entry is not None and entry.standing_key == s_key
                cached_standing = entry.standing_actions if entry is not None else ()
            if hit:
                standing = cached_standing
            elif not ctx.lock.locked():
                standing = tuple(plan_standing_starbase_save_actions(state, ctx.strategy_config, now_ts=now_ts))
                with _BR_CACHE_LOCK:
                    cur = _BR_INPUT_CACHE.get(ctx)
                    if cur is None:
                        cur = _BrowserRestartInputCache()
                        _BR_INPUT_CACHE[ctx] = cur
                    cur.standing_key = s_key
                    cur.standing_actions = standing
            else:
                standing = cached_standing
        else:
            standing = tuple(plan_standing_starbase_save_actions(state, ctx.strategy_config, now_ts=now_ts))
            with _BR_CACHE_LOCK:
                cur = _BR_INPUT_CACHE.get(ctx)
                if cur is None:
                    cur = _BrowserRestartInputCache()
                    _BR_INPUT_CACHE[ctx] = cur
                cur.standing_key = s_key
                cur.standing_actions = standing
        seen_pids = {
            (act.kind, act.planet_id)
            for act in actions
            if isinstance(act, PlannedAction) and is_standing_save_action(act)
        }
        for s_act in standing:
            if (s_act.kind, s_act.planet_id) not in seen_pids:
                actions.append(s_act)
    return actions


def _rows_with_status(raw: object, expected: str) -> list[dict[str, object]]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    out: list[dict[str, object]] = []
    for row in raw:
        if not isinstance(row, Mapping):
            continue
        raw_st = str(row.get("status") or "pending").strip().lower() or "pending"
        if raw_st == expected:
            out.append(dict(row))
    return out


def _count_executable_or_running_manual_queue(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    mem_only: bool,
) -> int:
    if mem_only or ctx.db is None:
        return 0
    try:
        running_rows = _rows_with_status(ctx.db.get_manual_queue(status="running", limit=50), "running")
        ready_rows = _rows_with_status(ctx.db.get_manual_queue(status="ready", limit=50), "ready")
        pending_rows = _rows_with_status(ctx.db.get_manual_queue(status="pending", limit=200), "pending")
    except BRIDGE_RUNTIME_ERRORS:
        return 0

    running_ids = {safe_api_int(r.get("id"), 0) for r in running_rows if safe_api_int(r.get("id"), 0) > 0}
    running_cnt = len(running_rows) if not running_ids else len(running_ids)

    candidate_rows: list[dict[str, object]] = []
    seen_ids: set[int] = set(running_ids)
    for row in pending_rows + [{**r, "status": "pending"} for r in ready_rows]:
        rid = safe_api_int(row.get("id"), 0)
        if rid > 0 and rid in seen_ids:
            continue
        if rid > 0:
            seen_ids.add(rid)
        candidate_rows.append(row)

    if not candidate_rows:
        return running_cnt
    if state is None or not state.planets:
        ready_unseen = sum(1 for r in ready_rows if safe_api_int(r.get("id"), 0) not in running_ids)
        return running_cnt + ready_unseen

    merged, _auto_done = merge_manual_queue_actions(
        state,
        (),
        candidate_rows,
        config=ctx.strategy_config,
        reconcile_metal_production=False,
    )
    exec_cnt = sum(1 for act in merged if act.manual_queue_id is not None and bool(act.executable_now))
    return running_cnt + exec_cnt


def _resolve_pending_mq_count(
    ctx: BridgeContext, state: GameState | None, *, mem_only: bool, use_cached_inputs: bool
) -> int:
    if use_cached_inputs:
        with _BR_CACHE_LOCK:
            cached_entry = _BR_INPUT_CACHE.get(ctx)
            return cached_entry.pending_manual_queue_count if cached_entry is not None else 0
    pending_mq = _count_executable_or_running_manual_queue(ctx, state, mem_only=mem_only)
    if not mem_only:
        with _BR_CACHE_LOCK:
            cur_entry = _BR_INPUT_CACHE.get(ctx)
            if cur_entry is None:
                cur_entry = _BrowserRestartInputCache()
                _BR_INPUT_CACHE[ctx] = cur_entry
            cur_entry.pending_manual_queue_count = pending_mq
    return pending_mq


def build_browser_restart_status(
    ctx: BridgeContext,
    *,
    reason: str = "scheduled",
    ignore_boot_cooldown: bool = False,
    mem_only: bool = False,
    use_cached_inputs: bool = False,
    now_ts: float | None = None,
    for_command: bool = False,
    latch_if_blocked: bool = True,
) -> dict[str, object]:
    """Build lock-free status, 4 condition booleans, standing-save window, and timestamps."""
    now = time.time() if now_ts is None else float(now_ts)
    br = ctx.browser_restart
    bc = ctx.bot_control
    cfg = ctx.strategy_config
    state = ctx.last_state

    pending_mq = _resolve_pending_mq_count(ctx, state, mem_only=mem_only, use_cached_inputs=use_cached_inputs)
    merch = get_merchant_mem_status(ctx, now_ts=now) if mem_only else get_merchant_status(ctx, now_ts=now)
    direct_lock_other = 1 if (ctx.lock.locked() and ctx.inflight_browser_waiters == 0 and not br.in_progress) else 0
    other_waiters = max(0, int(ctx.inflight_browser_waiters)) + direct_lock_other
    relevant_actions = _collect_restart_relevant_actions(ctx, state, now_ts=now, use_cached_inputs=use_cached_inputs)
    cleared_ts = get_last_gate_cleared_ts(ctx) if mem_only else resolve_ctx_last_gate_cleared_ts(ctx)
    api_boot_ts = get_api_boot_ts(ctx)
    prob = compute_gate_probation_status(
        cleared_ts,
        cfg.gate_probation_minutes,
        now_ts=now,
        captcha_blocked=bool(bc.get("captcha_blocked")),
        login_blocked=bool(bc.get("login_blocked")),
        api_boot_ts=api_boot_ts,
        full_boost=bool(cfg.full_boost_enabled),
    )
    gate_prob_rem = (
        max(0.0, round((cleared_ts + float(cfg.gate_probation_minutes) * 60.0) - now, 1))
        if prob.gate_active and cleared_ts > 0.0
        else 0.0
    )
    boot_prob_rem = (
        max(0.0, round((api_boot_ts + float(DEFAULT_BOOT_PROBATION_MINUTES) * 60.0) - now, 1))
        if prob.boot_active and api_boot_ts > 0.0
        else 0.0
    )

    ready = evaluate_browser_restart_readiness(
        now_ts=now,
        boot_ts=br.boot_ts,
        timer_anchor_ts=br.timer_anchor_ts,
        last_restart_ts=br.last_restart_ts,
        last_attempt_ts=br.last_attempt_ts,
        last_result=br.last_result,
        interval_hours=cfg.browser_restart_interval_hours,
        quiet_hours_utc=cfg.operator_quiet_hours_utc,
        captcha_blocked=bool(bc.get("captcha_blocked")),
        login_blocked=bool(bc.get("login_blocked")),
        universe_mismatch_blocked=is_universe_mismatch_blocked(ctx),
        paused=bool(bc.get("paused")),
        in_progress=bool(br.in_progress),
        inflight_browser_other_waiters=other_waiters,
        galaxy_sweep_running=bool(ctx.sweep_in_progress),
        pending_manual_queue_count=pending_mq,
        merchant_status=merch,
        state=state,
        actions=relevant_actions,
        allow_fleetsave=bool(cfg.allow_fleetsave),
        starbase_standing_save_enabled=bool(cfg.starbase_standing_save_enabled),
        starbase_save_min_docked=int(cfg.starbase_save_min_docked),
        last_standing_save_launch_ts=br.last_standing_save_launch_ts,
        ignore_boot_cooldown=ignore_boot_cooldown,
        gate_probation_active=bool(prob.gate_active),
        gate_probation_remaining_seconds=gate_prob_rem,
        boot_probation_active=bool(prob.boot_active),
        boot_probation_remaining_seconds=boot_prob_rem,
        restart_in_quiet_hours=bool(cfg.browser_restart_in_quiet_hours),
        fresh_login_on_restart=bool(cfg.browser_fresh_login_on_restart),
        last_login_ts=br.last_login_ts,
        reason=(str(reason or "") if for_command else ""),
        for_command=for_command,
    )
    hold_active, hold_reason = sync_restart_priority_hold(ctx, ready, now_ts=now, latch_if_blocked=latch_if_blocked)
    return {
        **ready,
        "priority_hold_active": bool(hold_active),
        "priority_hold_reason": hold_reason,
        "reason": str(reason or "scheduled"),
        "last_restart_ts": round(br.last_restart_ts, 3) if br.last_restart_ts > 0.0 else None,
        "last_attempt_ts": round(br.last_attempt_ts, 3) if br.last_attempt_ts > 0.0 else None,
        "last_result": br.last_result or None,
        "last_reason": br.last_reason or None,
        "last_elapsed_seconds": br.last_elapsed_seconds,
        "last_pages_loaded": br.last_pages_loaded,
        "last_error": br.last_error or None,
    }


def build_restart_blocked_response(
    status: Mapping[str, object], *, dry_run: bool, eligible: bool = False, message: str
) -> dict[str, object]:
    """Build uniform dry-run/blocked response payload for `restart_browser`."""
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "restart_browser",
            "dry_run": dry_run,
            "executed": False,
            "started": False,
            "eligible": bool(eligible) if dry_run else False,
            "message": message,
            "browser_restart": dict(status),
            **dict(status),
        }
    )


def build_busy_restart_blocked_response(
    ctx: BridgeContext,
    *,
    reason: str,
    ignore_boot_cooldown: bool,
    now_ts: float | None,
    message: str,
) -> dict[str, object]:
    """Snapshot live-memory restart readiness and wrap a blocked `restart_browser` response."""
    snap_st = build_browser_restart_status(
        ctx,
        reason=reason,
        ignore_boot_cooldown=ignore_boot_cooldown,
        mem_only=True,
        now_ts=now_ts,
        for_command=True,
    )
    return build_restart_blocked_response(snap_st, dry_run=False, message=message)


__all__ = [
    "blockers_summary",
    "build_browser_restart_status",
    "build_busy_restart_blocked_response",
    "build_restart_blocked_response",
    "ledger_restart_pages",
    "ledger_total_pages",
]
