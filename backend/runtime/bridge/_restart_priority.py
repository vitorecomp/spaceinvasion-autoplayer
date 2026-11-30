"""Admission priority-hold evaluation for non-exempt browser work ahead of due scheduled restarts."""

from __future__ import annotations

from collections.abc import Callable
import time

from backend.core.restart_priority import is_restart_hold_exempt_command
from backend.runtime.bridge._browser_restart_status import build_browser_restart_status
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._restart_hold import (
    BrowserRestartHoldError,
    clear_restart_priority_hold,
    format_restart_hold_reason,
    is_restart_hold_error_message,
)


def should_defer_browser_admission(
    ctx: BridgeContext,
    *,
    cmd_name: str = "",
    parsed_params: object = None,
    now_ts: float | None = None,
    latch_if_blocked: bool = True,
) -> tuple[bool, str, dict[str, object]]:
    """Return `(held, reason, status)` if non-exempt browser admission should yield to a due scheduled restart."""
    cmd = str(cmd_name or "").strip().lower()
    if cmd == "restart_browser":
        return False, "", {}
    if int(ctx.strategy_config.browser_restart_interval_hours) <= 0:
        clear_restart_priority_hold(ctx, reset_cooldown=False)
        return False, "", {}
    if cmd and is_restart_hold_exempt_command(
        cmd,
        parsed_params,
        ctx.last_state,
        starbase_save_min_docked=int(ctx.strategy_config.starbase_save_min_docked),
    ):
        return False, "", {}
    status = build_browser_restart_status(
        ctx,
        reason="scheduled",
        mem_only=True,
        use_cached_inputs=True,
        now_ts=now_ts,
        latch_if_blocked=latch_if_blocked,
    )
    if not bool(status.get("priority_hold_active")):
        return False, "", {}
    eff_now = time.time() if now_ts is None else float(now_ts)
    _ = eff_now
    reason = str(status.get("priority_hold_reason") or "").strip() or format_restart_hold_reason(status, ctx=ctx)
    return True, reason, status


def should_defer_auto_sweep_worker(ctx: BridgeContext, *, now_ts: float | None = None) -> bool:
    """Return True when the background auto-sweep worker should stay idle ahead of a due scheduled restart."""
    if int(ctx.strategy_config.browser_restart_interval_hours) <= 0:
        clear_restart_priority_hold(ctx, reset_cooldown=False)
        return False
    status = build_browser_restart_status(
        ctx,
        reason="scheduled",
        mem_only=True,
        use_cached_inputs=True,
        now_ts=now_ts,
        latch_if_blocked=False,
    )
    return bool(status.get("priority_hold_active")) or bool(status.get("scheduled_ready"))


def raise_if_restart_priority_hold(
    ctx: BridgeContext,
    *,
    cmd_name: str = "",
    parsed_params: object = None,
    now_ts: float | None = None,
    latch_if_blocked: bool = True,
) -> None:
    """Raise `BrowserRestartHoldError` when a due scheduled restart holds new non-P0 browser admission."""
    held, reason, status = should_defer_browser_admission(
        ctx,
        cmd_name=cmd_name,
        parsed_params=parsed_params,
        now_ts=now_ts,
        latch_if_blocked=latch_if_blocked,
    )
    if held:
        raise BrowserRestartHoldError(reason, command=cmd_name, status=status)


def raise_if_bridge_restart_priority_hold(
    ctx: object,
    *,
    cmd_name: str = "",
    parsed_params: object = None,
    now_ts: float | None = None,
    latch_if_blocked: bool = True,
) -> None:
    """Typed boundary helper guarding generic bridge contexts against non-exempt admission."""
    if isinstance(ctx, BridgeContext):
        raise_if_restart_priority_hold(
            ctx,
            cmd_name=cmd_name,
            parsed_params=parsed_params,
            now_ts=now_ts,
            latch_if_blocked=latch_if_blocked,
        )


def raise_if_get_state_uncached_hold(
    ctx: BridgeContext,
    include_buildings: bool,
    is_sweep_blocking: Callable[[], bool] | None,
    is_home_fresh: Callable[[float], bool],
    resolve_cache_hit: Callable[..., tuple[bool, object]],
) -> None:
    """Raise `BrowserRestartHoldError` before live `get_state` if no cached/sweep-cached response is available."""
    now_pre = time.monotonic()
    sweep_cached = is_sweep_blocking is not None and is_sweep_blocking() and ctx.last_state is not None
    can_hit_pre = sweep_cached or (
        ctx.last_state is not None
        and bool(
            resolve_cache_hit(ctx, include_buildings=include_buildings, now=now_pre, home_fresh=is_home_fresh(now_pre))[
                0
            ]
        )
    )
    if not can_hit_pre:
        raise_if_restart_priority_hold(ctx, cmd_name="get_state")


def defer_dashboard_refresh_for_restart_hold(
    ctx: BridgeContext,
    fallback_fn: Callable[[], dict[str, object]],
) -> dict[str, object] | None:
    """Return a busy dashboard payload when `dashboard_refresh` yields to a scheduled restart priority hold."""
    held, hold_msg, _ = should_defer_browser_admission(ctx, cmd_name="dashboard_refresh")
    if not held:
        return None
    return {
        **fallback_fn(),
        "restart_hold_deferred_refresh": True,
        "restart_hold_message": hold_msg,
    }


__all__ = [
    "BrowserRestartHoldError",
    "clear_restart_priority_hold",
    "defer_dashboard_refresh_for_restart_hold",
    "is_restart_hold_error_message",
    "raise_if_bridge_restart_priority_hold",
    "raise_if_get_state_uncached_hold",
    "raise_if_restart_priority_hold",
    "should_defer_auto_sweep_worker",
    "should_defer_browser_admission",
]
