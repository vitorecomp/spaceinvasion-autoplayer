"""Bridge post-gate quiet probation helpers, `/bot_status` metrics, and hostile-alert carry merge."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
import time

from backend.core.coercion import coerce_finite_float
from backend.core.config import StrategyConfig
from backend.core.gate_probation import (
    DEFAULT_BOOT_PROBATION_MINUTES,
    GateProbationStatus,
    compute_gate_probation_status,
    filter_actions_for_gate_probation,
    resolve_seconds_since_api_boot,
    resolve_seconds_since_gate_cleared,
)
from backend.core.hostile_alerts import merge_hostile_attack_alerts
from backend.core.model import GameState, PlannedAction
from backend.core.night_save_flush import (
    NIGHT_FLUSH_MAX_WAIT_ROUNDS_AFTER_SEEN,
    reconcile_night_standing_save_flush_holds,
)
from backend.core.standing_save_priority import (
    collect_due_standing_save_pids,
    collect_immediate_flush_pids,
    standing_save_pair_rank,
)
from backend.runtime.bridge._boot_probation import get_api_boot_ts
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, safe_api_int
from backend.runtime.bridge._hostile_lifecycle import peek_carried_hostile_alerts, resolve_bridge_now_wall
from backend.runtime.bridge._ledgers_plan_eval import EVENT_GATE_CLEARED
from backend.runtime.bridge._lifecycle_gates import get_last_gate_cleared_ts, set_last_gate_cleared_ts


def resolve_ctx_last_gate_cleared_ts(ctx: BridgeContext, *, mem_only: bool = False) -> float:
    """Return last gate-clear UNIX timestamp from runtime state or persisted `gate_cleared` ledger."""
    cleared = get_last_gate_cleared_ts(ctx)
    if cleared > 0.0 or mem_only:
        return cleared
    if ctx.db is not None:
        try:
            prev_ev = ctx.db.get_latest_runtime_event(kinds=(EVENT_GATE_CLEARED,))
            if isinstance(prev_ev, Mapping):
                ev_ts = safe_api_float(prev_ev.get("ts"), 0.0)
                if ev_ts > 0.0:
                    set_last_gate_cleared_ts(ctx, ev_ts)
                    return ev_ts
        except BRIDGE_RUNTIME_ERRORS:
            return 0.0
    return 0.0


def _resolve_alert_epoch_now(
    ctx: BridgeContext,
    base_state: GameState,
    now_ts: float | None = None,
) -> float:
    st_val = coerce_finite_float(base_state.timestamp, 0.0)
    raw_now = coerce_finite_float(now_ts, 0.0)
    if raw_now <= 0.0 or (st_val > 0.0 and abs(st_val - raw_now) > 86400.0):
        return resolve_bridge_now_wall(ctx, base_state, None)
    return raw_now


def merge_ctx_hostile_state(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    now_ts: float | None = None,
) -> GameState | None:
    """Merge carried hostile attack alerts into `state` so open alerts still override probation on partial polls."""
    base_state = state if state is not None else ctx.last_state
    if not isinstance(base_state, GameState):
        return None
    eff_now = _resolve_alert_epoch_now(ctx, base_state, now_ts)
    carried = peek_carried_hostile_alerts(ctx, base_state, now_ts=eff_now)
    if not carried:
        return base_state
    merged_alerts = merge_hostile_attack_alerts(
        base_state.fleet_alerts or (),
        carried,
        fetched_home=False,
        now_ts=eff_now,
    )
    return replace(base_state, fleet_alerts=merged_alerts)


def get_ctx_gate_probation_status(
    ctx: BridgeContext,
    *,
    state: GameState | None = None,
    cfg: StrategyConfig | None = None,
    now_ts: float | None = None,
    actions: Sequence[PlannedAction] = (),
    mem_only: bool = False,
    cleared_ts: float | None = None,
) -> GateProbationStatus:
    """Evaluate active post-gate probation window and hostile-alert overrides for `ctx`."""
    eff_cfg = cfg or ctx.strategy_config
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    eff_cleared = resolve_ctx_last_gate_cleared_ts(ctx, mem_only=mem_only) if cleared_ts is None else float(cleared_ts)
    boot_ts = get_api_boot_ts(ctx)
    eff_state = merge_ctx_hostile_state(ctx, state, now_ts=now_ts)
    return compute_gate_probation_status(
        eff_cleared,
        eff_cfg.gate_probation_minutes,
        now_ts=eff_now,
        state=eff_state,
        actions=actions,
        captcha_blocked=bool(ctx.bot_control.get("captcha_blocked")),
        login_blocked=bool(ctx.bot_control.get("login_blocked")),
        api_boot_ts=boot_ts,
        boot_probation_minutes=DEFAULT_BOOT_PROBATION_MINUTES,
        full_boost=bool(eff_cfg.full_boost_enabled),
    )


def is_ctx_gate_probation_active(
    ctx: BridgeContext,
    *,
    state: GameState | None = None,
    cfg: StrategyConfig | None = None,
    now_ts: float | None = None,
) -> bool:
    """Return True iff `ctx` is currently inside an unexpired post-gate probation window."""
    return get_ctx_gate_probation_status(ctx, state=state, cfg=cfg, now_ts=now_ts).active


def build_bot_control_probation_fields(
    ctx: BridgeContext,
    *,
    now_ts: float | None = None,
    mem_only: bool = False,
) -> dict[str, object]:
    """Build `/bot_status` and `bot_control` probation fields including post-gate & post-boot timing."""
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    cleared_ts = resolve_ctx_last_gate_cleared_ts(ctx, mem_only=mem_only)
    boot_ts = get_api_boot_ts(ctx)
    status = get_ctx_gate_probation_status(ctx, now_ts=eff_now, mem_only=mem_only, cleared_ts=cleared_ts)
    from backend.runtime.bridge._resume_safe import build_bot_control_resume_safe_fields

    return {
        "last_gate_cleared_ts": round(cleared_ts, 3) if cleared_ts > 0.0 else None,
        "seconds_since_gate_cleared": resolve_seconds_since_gate_cleared(cleared_ts, now_ts=eff_now),
        "api_boot_ts": round(boot_ts, 3) if boot_ts > 0.0 else None,
        "seconds_since_api_boot": resolve_seconds_since_api_boot(boot_ts, now_ts=eff_now),
        "gate_probation": status.to_payload(),
        **build_bot_control_resume_safe_fields(ctx, mem_only=mem_only),
    }


def apply_ctx_gate_probation_to_plan(
    ctx: BridgeContext,
    state: GameState | None,
    actions: Sequence[PlannedAction],
    *,
    cfg: StrategyConfig | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Filter optional actions from `actions` when `ctx` is inside post-gate probation."""
    status = get_ctx_gate_probation_status(ctx, state=state, cfg=cfg, now_ts=now_ts, actions=actions)
    return filter_actions_for_gate_probation(actions, status)


def is_ctx_flush_page_budget_blocked(ctx: BridgeContext) -> bool:
    """Return True when rate cooldown, 60s normal page budget, or hourly action cap blocks `BUILD_SHIP`."""
    if ctx.rate_limit_remaining() > 0.0:
        return True
    if ctx.page_limiter.available_budget("normal") <= 0:
        return True
    try:
        live_ex = ctx.live_executor
        if live_ex.enforce_hourly_cap and safe_api_int(live_ex.remaining_hourly_budget(), 1) <= 0:
            return True
    except AttributeError:
        pass
    return False


def apply_ctx_probation_and_night_flush_holds(
    ctx: BridgeContext,
    state: GameState | None,
    actions: Sequence[PlannedAction],
    *,
    cfg: StrategyConfig | None = None,
    now_ts: float | None = None,
    advance_flush_wait: bool = False,
) -> list[PlannedAction]:
    """Apply post-gate/boot probation filtering, stale-resume hold, and night-flush reconciliation."""
    from backend.runtime.bridge._resume_safe import (
        apply_ctx_stale_resume_filter,
        is_home_observation_older_than_cooldown,
        is_stale_resume_observe_only,
    )

    eff_cfg = cfg or ctx.strategy_config
    status = get_ctx_gate_probation_status(ctx, state=state, cfg=eff_cfg, now_ts=now_ts, actions=actions)
    prob_filtered = filter_actions_for_gate_probation(actions, status)
    stale_filtered = apply_ctx_stale_resume_filter(ctx, prob_filtered, cfg=eff_cfg, now_ts=now_ts)
    if not isinstance(state, GameState):
        return stale_filtered
    paused = bool(
        ctx.bot_control.get("paused") or ctx.bot_control.get("captcha_blocked") or ctx.bot_control.get("login_blocked")
    )
    budget_blocked = is_ctx_flush_page_budget_blocked(ctx)
    home_stale = is_stale_resume_observe_only(ctx) or is_home_observation_older_than_cooldown(
        ctx, state=state, now_ts=now_ts, allow_missing=False
    )
    wait_rounds = ctx.plan_eval.night_flush_wait_rounds_by_pid
    attempted_pids = ctx.plan_eval.night_flush_attempted_pids
    excl_pids = {
        int(p) for p, rnd in wait_rounds.items() if int(p) > 0 and int(rnd) > NIGHT_FLUSH_MAX_WAIT_ROUNDS_AFTER_SEEN
    }
    reconciled = reconcile_night_standing_save_flush_holds(
        state,
        stale_filtered,
        eff_cfg,
        now_ts=now_ts,
        paused=paused,
        page_budget_blocked=budget_blocked,
        home_observation_stale=home_stale,
        probation_status=status,
        wait_rounds_by_pid=wait_rounds,
        attempted_pids=attempted_pids,
        advance_wait_round=advance_flush_wait,
    )
    excl_pids |= {int(p) for p in attempted_pids if int(p) > 0}
    due_save_pids = collect_due_standing_save_pids(reconciled)
    if not due_save_pids:
        return reconciled
    flush_pids = collect_immediate_flush_pids(reconciled, due_save_pids=due_save_pids, excluded_pids=excl_pids)
    return [
        act
        for _, act in sorted(
            enumerate(reconciled),
            key=lambda pair: (
                standing_save_pair_rank(pair[1], due_save_pids=due_save_pids, flush_pids=flush_pids),
                pair[0],
            ),
        )
    ]


__all__ = [
    "apply_ctx_gate_probation_to_plan",
    "apply_ctx_probation_and_night_flush_holds",
    "build_bot_control_probation_fields",
    "get_ctx_gate_probation_status",
    "is_ctx_flush_page_budget_blocked",
    "is_ctx_gate_probation_active",
    "merge_ctx_hostile_state",
    "resolve_ctx_last_gate_cleared_ts",
]
