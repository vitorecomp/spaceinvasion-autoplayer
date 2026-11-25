"""Need-based automatic galaxy sweep selection, 10-system/tick cap, and P0/P1 yield guards."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
import time

from backend.combat.scanner import build_home_galaxy_sweep_targets, resolve_home_galaxy
from backend.core.model import GameState, PlannedAction
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gate_hygiene import post_gate_sweep_cooldown_remaining
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, safe_api_int
from backend.runtime.bridge._intel_sectors import (
    get_scanned_systems_for_ctx,
    max_galaxies_for_ctx,
    owned_sweep_galaxies_for_ctx,
)
from backend.runtime.bridge._lifecycle_gates import get_last_gate_cleared_ts
from backend.runtime.bridge._sweep_format import sweep_skip_payload
from backend.runtime.bridge._sweep_smart import has_urgent_p0_escape_flight_for_ctx

_LOGGER = logging.getLogger(__name__)

AUTO_SWEEP_MAX_SYSTEMS_PER_TICK: int = 10
AUTO_SWEEP_OVERDUE_MULTIPLIER: float = 2.0
DEFAULT_GALAXY_BLOCK_MAX_AGE_MINUTES: int = 60


def galaxy_block_max_age_seconds(ctx: BridgeContext) -> float:
    """Return configured minimum staleness age in seconds before auto-sweeping a home system."""
    mins = max(
        5,
        min(1440, safe_api_int(ctx.strategy_config.galaxy_block_max_age_minutes, DEFAULT_GALAXY_BLOCK_MAX_AGE_MINUTES)),
    )
    return float(mins) * 60.0


def _home_galaxy_for_need(ctx: BridgeContext) -> int:
    max_g = max_galaxies_for_ctx(ctx)
    owned = owned_sweep_galaxies_for_ctx(ctx)
    return resolve_home_galaxy(ctx.last_state, max_galaxies=max_g, default_galaxy=owned[0] if owned else 1)


def _is_system_stale(
    scanned: Mapping[str, float],
    galaxy: int,
    system: int,
    *,
    cutoff_ts: float,
    require_previously_scanned: bool = False,
) -> bool:
    skey = f"{galaxy:02d}:{system:03d}"
    ts_v = safe_api_float(scanned.get(skey), 0.0)
    if ts_v <= 0.0:
        alt_key = f"{galaxy}:{system}"
        ts_v = safe_api_float(scanned.get(alt_key), 0.0)
    if ts_v <= 0.0:
        return not require_previously_scanned
    return ts_v <= cutoff_ts


def select_stale_home_systems_locked(
    ctx: BridgeContext,
    *,
    galaxy: int,
    start_system: int,
    max_count: int,
    now_ts: float,
    age_multiplier: float = 1.0,
    require_previously_scanned: bool = False,
    scanned_systems_override: Mapping[str, float] | None = None,
) -> list[tuple[int, int]]:
    """Select up to `max_count` systems in `galaxy` missing or older than `age_multiplier * max_age`."""
    limit = max(0, min(400, int(max_count)))
    if limit <= 0:
        return []
    scanned = scanned_systems_override if scanned_systems_override is not None else get_scanned_systems_for_ctx(ctx)
    cutoff_ts = now_ts - (galaxy_block_max_age_seconds(ctx) * max(1.0, float(age_multiplier)))
    start_s = max(1, min(400, int(start_system)))
    targets: list[tuple[int, int]] = []
    for offset in range(400):
        sys_num = ((start_s - 1 + offset) % 400) + 1
        if _is_system_stale(
            scanned,
            galaxy,
            sys_num,
            cutoff_ts=cutoff_ts,
            require_previously_scanned=require_previously_scanned,
        ):
            targets.append((galaxy, sys_num))
            if len(targets) >= limit:
                break
    return targets


def has_stale_home_systems_locked(
    ctx: BridgeContext,
    *,
    galaxy: int,
    now_ts: float,
    overdue_only: bool = False,
    scanned_systems_override: Mapping[str, float] | None = None,
) -> bool:
    """Return True iff at least one system in `galaxy` is stale (or >=2x overdue when `overdue_only`)."""
    return bool(
        select_stale_home_systems_locked(
            ctx,
            galaxy=galaxy,
            start_system=1,
            max_count=1,
            now_ts=now_ts,
            age_multiplier=AUTO_SWEEP_OVERDUE_MULTIPLIER if overdue_only else 1.0,
            require_previously_scanned=overdue_only,
            scanned_systems_override=scanned_systems_override,
        )
    )


def has_overdue_strategic_sweep_locked(
    ctx: BridgeContext,
    sw_state: Mapping[str, object] | None,
    *,
    now_ts: float,
) -> bool:
    """Return True when Strategic sweep is enabled and its last run is >=2x max age old."""
    cfg = ctx.strategy_config
    if safe_api_int(cfg.strategic_sweep_budget, 50) <= 0:
        return False
    st: Mapping[str, object]
    if sw_state is not None:
        st = sw_state
    elif ctx.db is not None:
        st = ctx.db.get_galaxy_sweep_state(now_ts=now_ts)
    else:
        st = ctx.galaxy_sweep_mem
    last_strat_ts = safe_api_float(st.get("last_strategic_sweep_ts"), 0.0)
    if last_strat_ts <= 0.0:
        return False
    strat_iv_s = max(300.0, float(safe_api_int(cfg.strategic_sweep_min_interval_minutes, 60)) * 60.0)
    overdue_s = max(galaxy_block_max_age_seconds(ctx), strat_iv_s) * AUTO_SWEEP_OVERDUE_MULTIPLIER
    return (now_ts - last_strat_ts) >= overdue_s


def has_overdue_auto_sweep_locked(
    ctx: BridgeContext,
    *,
    now_ts: float,
    sweep_mode: str | None = None,
    sw_state: Mapping[str, object] | None = None,
) -> bool:
    """Return True when a previously scanned block is >=2x `galaxy_block_max_age_minutes` old."""
    eff_mode = (sweep_mode or "").strip().lower()
    home_gal = _home_galaxy_for_need(ctx)
    if eff_mode == "home":
        return has_stale_home_systems_locked(ctx, galaxy=home_gal, now_ts=now_ts, overdue_only=True)
    if eff_mode == "strategic":
        return has_overdue_strategic_sweep_locked(ctx, sw_state, now_ts=now_ts)
    return has_stale_home_systems_locked(
        ctx, galaxy=home_gal, now_ts=now_ts, overdue_only=True
    ) or has_overdue_strategic_sweep_locked(ctx, sw_state, now_ts=now_ts)


def has_ready_p0_or_p1_action_for_ctx(
    ctx: BridgeContext,
    *,
    plan_fn: Callable[[GameState], list[PlannedAction]] | None = None,
) -> tuple[bool, str]:
    """Return `(True, reason)` whenever any executable P0 (checked first) or P1 action is ready."""
    p0_esc, p0_rsn = has_urgent_p0_escape_flight_for_ctx(ctx)
    if p0_esc:
        msg = p0_rsn if "P0" in p0_rsn.upper() else f"P0 emergency escape: {p0_rsn}"
        return True, msg

    cached_plan = ctx.dash_plan_cache_val
    actions: list[PlannedAction] = []
    if cached_plan is not None and isinstance(cached_plan[0], list):
        actions = cached_plan[0]
    elif ctx.last_state is not None and plan_fn is not None:
        try:
            actions = plan_fn(ctx.last_state)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to evaluate ready P0/P1 actions for sweep guard", exc_info=True)
            actions = []

    p1_match: PlannedAction | None = None
    for act in actions:
        prio = str(act.priority or "").strip().upper()
        if not act.executable_now or act.kind == "SCAN_GALAXY":
            continue
        if prio == "P0":
            return True, f"Deferred galaxy sweep for ready P0 action ({act.kind}: {act.target_name})."
        if prio == "P1" and p1_match is None:
            p1_match = act
    if p1_match is not None:
        return True, f"Deferred galaxy sweep for ready P1 action ({p1_match.kind}: {p1_match.target_name})."

    if ctx.db is not None and not actions:
        try:
            pending = ctx.db.get_manual_queue(status="pending", limit=50)
        except BRIDGE_RUNTIME_ERRORS:
            pending = []
        p1_kind = ""
        for item in pending or ():
            if not isinstance(item, Mapping):
                continue
            prio = str(item.get("priority") or "").strip().upper()
            kind = str(item.get("kind") or "").strip().upper()
            if kind == "SCAN_GALAXY":
                continue
            if prio == "P0":
                return True, f"Deferred galaxy sweep for pinned P0 action ({kind})."
            if prio == "P1" and not p1_kind:
                p1_kind = kind
        if p1_kind:
            return True, f"Deferred galaxy sweep for pinned P1 action ({p1_kind})."
    return False, ""


def is_post_gate_sweep_hold_active(ctx: BridgeContext, *, now_ts: float | None = None) -> tuple[bool, float]:
    """Return `(True, remaining_seconds)` while the 10-minute post-gate galaxy sweep hold is active."""
    rem = post_gate_sweep_cooldown_remaining(
        ctx,
        last_gate_cleared_ts=get_last_gate_cleared_ts(ctx),
        now_ts=now_ts,
    )
    return rem > 0.0, rem


def check_auto_sweep_blocked_locked(
    ctx: BridgeContext,
    *,
    is_manual: bool,
    now_ts: float | None = None,
    has_p0_p1_ready_fn: Callable[[], tuple[bool, str]] | None = None,
    sweep_mode: str | None = None,
    sw_state: Mapping[str, object] | None = None,
) -> tuple[bool, str, bool]:
    """Check 10-min post-gate hold and P0/P1 guard (2x overdue overrides P1 only, never P0/hold)."""
    if is_manual:
        return False, "", False
    eff_now = float(now_ts) if now_ts is not None else time.time()
    held, rem = is_post_gate_sweep_hold_active(ctx, now_ts=eff_now)
    if held:
        return (
            True,
            f"Deferred automatic galaxy sweep ({rem:.0f}s remaining in 10-minute post-gate cooldown).",
            True,
        )
    if has_p0_p1_ready_fn is not None:
        ready, reason = has_p0_p1_ready_fn()
        if ready:
            is_p0 = ("P0" in str(reason).upper()) or has_urgent_p0_escape_flight_for_ctx(ctx)[0]
            if is_p0:
                return True, reason, False
            if has_overdue_auto_sweep_locked(ctx, now_ts=eff_now, sweep_mode=sweep_mode, sw_state=sw_state):
                return False, "", False
            return True, reason, False
    return False, "", False


def resolve_home_sweep_targets_locked(
    ctx: BridgeContext,
    *,
    eff_gal: int,
    eff_start: int,
    pages: int | None,
    is_manual: bool,
    now_ts: float,
    overdue_only: bool = False,
) -> list[tuple[int, int]]:
    """Build manual sequential targets or automatic need-based stale targets (<= 10 systems/tick)."""
    block_sz = max(1, min(400, safe_api_int(ctx.strategy_config.home_galaxy_block_size, 50)))
    if not is_manual and pages is None:
        max_take = min(AUTO_SWEEP_MAX_SYSTEMS_PER_TICK, block_sz)
        return select_stale_home_systems_locked(
            ctx,
            galaxy=eff_gal,
            start_system=eff_start,
            max_count=max_take,
            now_ts=now_ts,
            age_multiplier=AUTO_SWEEP_OVERDUE_MULTIPLIER if overdue_only else 1.0,
            require_previously_scanned=overdue_only,
        )
    rem_in_gal = max(1, 400 - eff_start + 1)
    take_home = max(1, min(400, int(pages))) if pages is not None else min(block_sz, rem_in_gal)
    return build_home_galaxy_sweep_targets(eff_gal, start_system=eff_start, max_galaxies=max_galaxies_for_ctx(ctx))[
        :take_home
    ]


def resolve_strategic_sweep_budget(
    ctx: BridgeContext,
    *,
    pages: int | None,
    is_manual: bool,
) -> int | None:
    """Cap automatic Strategic sweeps to at most 10 systems per tick while keeping manual runs intact."""
    if pages is not None or is_manual:
        return pages
    cfg_budget = max(0, min(400, safe_api_int(ctx.strategy_config.strategic_sweep_budget, 50)))
    return min(AUTO_SWEEP_MAX_SYSTEMS_PER_TICK, cfg_budget)


def apply_auto_home_completion_updates(
    ctx: BridgeContext,
    updates: dict[str, object],
    *,
    next_cursor_sys: int,
    pages_scanned: int,
    now_done: float,
    aborted_reason: str | None,
) -> None:
    """Persist cursor and per-tick pacing after an automatic need-based home galaxy sweep."""
    tick_iv = max(60.0, float(safe_api_int(ctx.strategy_config.action_batch_interval_seconds, 60)))
    updates["home_cursor_system"] = 1 if next_cursor_sys > 400 else max(1, int(next_cursor_sys))
    updates["home_pages_done"] = 0
    updates["home_manual_active"] = False
    if pages_scanned > 0:
        updates["last_home_sweep_ts"] = now_done
    updates["next_home_sweep_due_ts"] = round(
        now_done + (max(120.0, tick_iv) if aborted_reason else tick_iv),
        3,
    )


def check_sweep_start_preconditions(
    ctx: BridgeContext,
    *,
    dry_run: bool,
    is_manual: bool,
    sweep_mode: str | None = None,
    get_state_fn: Callable[..., dict[str, object]],
    has_p0_escape_fn: Callable[[], tuple[bool, str]],
    has_p0_p1_ready_fn: Callable[[], tuple[bool, str]] | None,
) -> dict[str, object] | None:
    """Return early skip payload if CAPTCHA, P0 escape, post-gate hold, or P0/P1 work blocks sweep start."""
    with ctx.lock:
        if ctx.bot_control.get("captcha_blocked"):
            return sweep_skip_payload(
                dry_run,
                "Paused for CAPTCHA — confirm solved in UI before sweeping galaxy.",
                get_state_fn(),
                captcha_blocked=True,
            )
        if not dry_run:
            p0_urg, p0_rsn = has_p0_escape_fn()
            if p0_urg:
                return sweep_skip_payload(False, p0_rsn, get_state_fn(), preempted=True)
            blocked, reason, is_hold = check_auto_sweep_blocked_locked(
                ctx,
                is_manual=is_manual,
                has_p0_p1_ready_fn=has_p0_p1_ready_fn,
                sweep_mode=sweep_mode,
            )
            if blocked:
                return sweep_skip_payload(
                    False, reason, get_state_fn(), preempted=not is_hold, post_gate_cooldown=is_hold
                )
    return None


__all__ = [
    "AUTO_SWEEP_MAX_SYSTEMS_PER_TICK",
    "AUTO_SWEEP_OVERDUE_MULTIPLIER",
    "DEFAULT_GALAXY_BLOCK_MAX_AGE_MINUTES",
    "apply_auto_home_completion_updates",
    "check_auto_sweep_blocked_locked",
    "check_sweep_start_preconditions",
    "galaxy_block_max_age_seconds",
    "has_overdue_auto_sweep_locked",
    "has_overdue_strategic_sweep_locked",
    "has_ready_p0_or_p1_action_for_ctx",
    "has_stale_home_systems_locked",
    "is_post_gate_sweep_hold_active",
    "resolve_home_sweep_targets_locked",
    "resolve_strategic_sweep_budget",
    "select_stale_home_systems_locked",
]
