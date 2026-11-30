"""Sweep step client reuse, periodic ``internalHome`` attack polling, and pre-step abort guards."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack, nullcontext
import time

from backend.core.hostile_alerts import empire_has_starbases, is_hostile_attack_alert
from backend.core.model import GameState
from backend.core.page_purpose import command_context
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge._hostile_watch import apply_home_html_refresh
from backend.runtime.bridge._state_freshness import should_fetch_home_page
from backend.runtime.bridge._sweep_need import check_auto_sweep_blocked_locked
from backend.runtime.bridge._targeted_spacia_guard import evaluate_targeted_spacia_blocked_locked
from backend.runtime.bridge.lifecycle import BridgeLifecycleService
from backend.session.auth import AntiBotChallengeError
from backend.session.client import GameBrowserClient, RateLimitError


class SweepClientHolder:
    """Reuses a single attached `GameBrowserClient` across exclusive-mode sweep pages."""

    def __init__(self, ctx: BridgeContext) -> None:
        self._ctx = ctx
        self._stack = ExitStack()
        self.client: GameBrowserClient | None = None

    def acquire_locked(self) -> AbstractContextManager[GameBrowserClient]:
        if not bool(self._ctx.strategy_config.galaxy_scan_block_other_actions):
            self.close()
            return self._ctx.client_factory(self._ctx.debug_port)
        if self.client is None:
            self.client = self._stack.enter_context(self._ctx.client_factory(self._ctx.debug_port))
        return nullcontext(self.client)

    def close(self) -> None:
        self.client = None
        self._stack.close()
        self._stack = ExitStack()


def maybe_poll_home_during_sweep_locked(
    ctx: BridgeContext,
    lifecycle: BridgeLifecycleService,
    *,
    client_holder: SweepClientHolder | None,
    record_state_fn: Callable[..., GameState] | None,
    priority: str,
    on_publish_snapshot: Callable[[], None] | None,
) -> str | None:
    """Refresh ``internalHome`` during multi-page sweeps when due under starbase or alert cadence."""
    if (
        record_state_fn is None
        or ctx.bot_control.get("captcha_blocked")
        or ctx.bot_control.get("login_blocked")
        or (ctx.bot_control.get("paused") and priority != "interactive")
    ):
        return None
    st = ctx.last_state
    if st is None or not ctx.last_home_fetched or ctx.last_home_at is None:
        return None
    has_attack = any(is_hostile_attack_alert(fa) for fa in (st.fleet_alerts or ()))
    if not (empire_has_starbases(st) or has_attack):
        return None
    if not should_fetch_home_page(ctx, now_mono=time.monotonic()):
        return None
    client_cm = client_holder.acquire_locked() if client_holder is not None else ctx.client_factory(ctx.debug_port)
    with command_context("get_state", overwrite=False):
        try:
            with client_cm as client:
                ret_html = call_with_optional_priority(client.navigate_menu, "internalHome", priority="normal")
                try:
                    tut_cap: object = client.last_tutorial_escape_capture
                except AttributeError:
                    tut_cap = None
        except RateLimitError as rl_exc:
            ctx.record_server_rate_limit(rl_exc)
            return f"Rate-limit cooldown triggered ({rl_exc.retry_after:.0f}s)."
        except AntiBotChallengeError as ab_exc:
            lifecycle.record_antibot_pause(ab_exc)
            if on_publish_snapshot is not None:
                on_publish_snapshot()
            return f"Anti-bot challenge detected: {ab_exc}"
    apply_home_html_refresh(ctx, record_state_fn, st, ret_html, tutorial_capture=tut_cap)
    return None


def check_pre_step_abort_locked(
    ctx: BridgeContext,
    lifecycle: BridgeLifecycleService,
    *,
    client_holder: SweepClientHolder | None,
    record_state_fn: Callable[..., GameState] | None,
    priority: str,
    is_manual: bool,
    eff_toggle: bool,
    sweep_mode: str,
    is_targeted_step: bool = False,
    has_p0_escape_fn: Callable[[], tuple[bool, str]],
    has_p0_p1_ready_fn: Callable[[], tuple[bool, str]] | None,
    on_publish_snapshot: Callable[[], None] | None,
) -> str | None:
    """Poll due ``internalHome`` checks and verify preemption, pause, and block guards."""
    if ctx.sweep_preempt_event.is_set():
        return str(ctx.sweep_preempt_reason or "Preempted by P0 emergency Escape Flight.")
    poll_err = maybe_poll_home_during_sweep_locked(
        ctx,
        lifecycle,
        client_holder=client_holder,
        record_state_fn=record_state_fn,
        priority=priority,
        on_publish_snapshot=on_publish_snapshot,
    )
    if poll_err is not None:
        return poll_err
    p0_urg, p0_rsn = has_p0_escape_fn()
    if p0_urg:
        return p0_rsn
    blocked_auto, auto_rsn, _ = check_auto_sweep_blocked_locked(
        ctx, is_manual=is_manual, has_p0_p1_ready_fn=has_p0_p1_ready_fn, sweep_mode=sweep_mode or None
    )
    if blocked_auto:
        return auto_rsn
    if is_targeted_step and not is_manual:
        blocked_tgt, tgt_rsn, _hold_tgt = evaluate_targeted_spacia_blocked_locked(ctx)
        if blocked_tgt:
            return tgt_rsn
    if ctx.bot_control.get("captcha_blocked"):
        return str(ctx.bot_control.get("captcha_message") or "CAPTCHA active")
    if ctx.bot_control.get("paused") and priority != "interactive":
        return "Bot paused via operator UI."
    if eff_toggle and not bool(ctx.strategy_config.allow_galaxy_scan):
        return "Galaxy scans suspended via operator UI."
    return None


def wait_sweep_pacing(
    ctx: BridgeContext,
    duration_s: float,
    *,
    enforce_scan_toggle: bool,
    priority: str,
) -> bool:
    """Sleep for `duration_s` while waking immediately on stop, preemption, pause, or disable."""
    rem = max(0.0, float(duration_s))
    if rem <= 0.0:
        return False
    if (
        ctx.sweep_stop_event.is_set()
        or ctx.sweep_preempt_event.is_set()
        or bool(ctx.bot_control.get("captcha_blocked"))
        or (bool(ctx.bot_control.get("paused")) and priority != "interactive")
        or (enforce_scan_toggle and not bool(ctx.strategy_config.allow_galaxy_scan))
    ):
        return True
    stop_ev = ctx.sweep_stop_event
    if "wait" in vars(stop_ev):
        return bool(stop_ev.wait(rem))
    if ctx.sweep_wake_event.wait(rem):
        return True
    return bool(stop_ev.is_set())
