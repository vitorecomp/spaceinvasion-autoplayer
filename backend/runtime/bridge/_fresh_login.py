"""Fresh-login flag file management, cookie-jar cleanup, and single-attempt container restart recovery."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
import logging
import time
from typing import Protocol, TypeVar

from backend.core.browser_restart import RESULT_FAILED as RESULT_FAILED
from backend.core.model import GameState
from backend.core.page_purpose import RANK_ACTION, command_context, page_purpose
from backend.core.redaction import redact_text
from backend.runtime.bridge._browser_ensure import capture_browser_login_outcome
from backend.runtime.bridge._browser_restart_state import (
    _RestartLifecycle,
    record_fresh_recovery_failure,
    record_fresh_recovery_outcome,
)
from backend.runtime.bridge._browser_restart_status import ledger_restart_pages
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._driver_pool import invalidate_bridge_client, run_with_pooled_driver_retry
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, expect_login_form_scope
from backend.runtime.bridge._helpers_sig import supports_kwarg
from backend.runtime.bridge._runtime_stats_flush import record_first_browser_call_for_ctx
from backend.runtime.bridge._session_loss_breadcrumb import (
    build_session_loss_breadcrumb,
    consume_pending_session_loss_breadcrumb,
    note_client_url_on_auth_error,
    record_session_lost_breadcrumb,
)
from backend.runtime.bridge._session_relogin import sync_fresh_login_disk_state
from backend.runtime.bridge.universe_guard import UniverseMismatchError, verify_or_stamp_live_universe
from backend.session._browser_restart import (
    read_browser_container_boot_id,
    restart_sentinel_paths,
    verify_client_game_ready,
)
from backend.session.auth import (
    AntiBotChallengeError,
    LoginRejectedError,
    SpaceInvasionAuthError,
    TwoFactorRequiredError,
)
from backend.session.client import RateLimitError
from backend.session.client._protocols import invalidate_client_shell_cache

_ClientT = TypeVar("_ClientT")

_LOGGER = logging.getLogger(__name__)
_ATTEMPTED_NO_BOOT_ID = "__attempted__"
_RECOVERY_ERRORS: tuple[type[BaseException], ...] = (
    AntiBotChallengeError,
    SpaceInvasionAuthError,
    UniverseMismatchError,
    RateLimitError,
    *BRIDGE_RUNTIME_ERRORS,
)


class _RecoveryStateCache(Protocol):
    def record_state(self, snap: GameState, *, update_snapshot_ts: bool = True) -> GameState: ...


class _SweepCountersProto(Protocol):
    arrow_steps_used: int


class _RecoverableBridgeProto(Protocol):
    @property
    def ctx(self) -> BridgeContext: ...
    @property
    def lifecycle(self) -> _RestartLifecycle: ...
    @property
    def state_cache(self) -> _RecoveryStateCache: ...


def seed_initial_browser_boot_id(ctx: BridgeContext) -> str:
    """Record current container `boot_id` on `ctx.browser_restart` if present."""
    cur_boot = str(read_browser_container_boot_id(restart_sentinel_paths(ctx.sessions_dir, ctx.account)[1]) or "")
    if cur_boot:
        ctx.browser_restart.last_known_boot_id = cur_boot
    return cur_boot


def note_browser_login_success(ctx: BridgeContext) -> None:
    """Clear any per-boot failed-login latch and record the active container `boot_id`."""
    seed_initial_browser_boot_id(ctx)
    ctx.browser_restart.failed_fresh_login_boot_id = ""


def clear_fresh_login_attempt_latch(ctx: BridgeContext) -> None:
    """Reset the single-attempt latch after operator resumes from a gate pause."""
    note_browser_login_success(ctx)


def _restart_timing_metrics(start_m: float, before_pages: int, attempt_ts: float) -> tuple[float, int, float]:
    elapsed_s = max(0.0, time.monotonic() - start_m)
    pages_loaded = max(0, ledger_restart_pages() - before_pages)
    return elapsed_s, pages_loaded, attempt_ts + elapsed_s


def _perform_fresh_self_login_locked(
    ctx: BridgeContext,
    state_cache: _RecoveryStateCache | None,
    lifecycle: _RestartLifecycle,
    *,
    reason: str,
    cur_boot: str,
    is_container_restart: bool,
    breadcrumb: Mapping[str, object] | None = None,
) -> bool:
    attempt_ts = time.time()
    start_m = time.monotonic()
    before_pages = ledger_restart_pages()
    eff_breadcrumb = dict(breadcrumb) if breadcrumb is not None else consume_pending_session_loss_breadcrumb(ctx)
    ctx.browser_restart.failed_fresh_login_boot_id = cur_boot or _ATTEMPTED_NO_BOOT_ID
    try:
        sync_fresh_login_disk_state(ctx.sessions_dir, ctx.account, enabled=True)
        with (
            command_context("browser_restart"),
            page_purpose("browser_restart", rank=RANK_ACTION),
            expect_login_form_scope(),
            capture_browser_login_outcome() as login_meta,
        ):
            login_start_m = time.monotonic()
            invalidate_bridge_client(ctx)
            record_first_browser_call_for_ctx(ctx, command_fallback="ensure_session")
            ctx.ensure_session_fn()
            login_seconds = round(max(0.0, time.monotonic() - login_start_m), 3)
            with ctx.client_factory(ctx.debug_port) as client:
                snap, cur_url = verify_client_game_ready(client)
            verify_or_stamp_live_universe(ctx, snap)
            if cur_url:
                ctx.last_url = cur_url
            if state_cache is not None:
                state_cache.record_state(snap, update_snapshot_ts=False)
            else:
                ctx.last_state = snap
        after_boot = str(read_browser_container_boot_id(restart_sentinel_paths(ctx.sessions_dir, ctx.account)[1]) or "")
        ctx.browser_restart.last_known_boot_id = after_boot or cur_boot or ctx.browser_restart.last_known_boot_id
        ctx.browser_restart.failed_fresh_login_boot_id = ""
        elapsed_s, pages_loaded, end_ts = _restart_timing_metrics(start_m, before_pages, attempt_ts)
        record_fresh_recovery_outcome(
            ctx,
            lifecycle,
            is_container_restart=is_container_restart,
            reason=reason,
            end_ts=end_ts,
            elapsed_s=elapsed_s,
            pages_loaded=pages_loaded,
            login_seconds=login_seconds,
            login_meta=login_meta,
            breadcrumb=eff_breadcrumb,
        )
        return True
    except RateLimitError as exc:
        ctx.browser_restart.failed_fresh_login_boot_id = ""
        if eff_breadcrumb is not None:
            record_session_lost_breadcrumb(ctx, exc=exc, source="command", breadcrumb=eff_breadcrumb)
        raise
    except _RECOVERY_ERRORS as exc:
        elapsed_s, pages_loaded, end_ts = _restart_timing_metrics(start_m, before_pages, attempt_ts)
        record_fresh_recovery_failure(
            ctx,
            lifecycle,
            is_container_restart=is_container_restart,
            exc=exc,
            reason=reason,
            elapsed_s=elapsed_s,
            pages_loaded=pages_loaded,
            end_ts=end_ts,
            breadcrumb=eff_breadcrumb,
        )
        raise


def _is_browser_currently_in_game(ctx: BridgeContext) -> bool:
    """Probe the attached browser tab via `ensure_in_game()` without forcing a login."""
    if ctx.debug_host not in ("127.0.0.1", "localhost", "::1") and not ctx.is_browser_port_open():
        return False

    def _probe_once() -> bool:
        record_first_browser_call_for_ctx(ctx, command_fallback="ensure_session")
        with ctx.client_factory(ctx.debug_port) as client:
            invalidate_client_shell_cache(client)
            client.ensure_in_game()
        return True

    try:
        return run_with_pooled_driver_retry(ctx, _probe_once, retry_enabled=True)
    except _RECOVERY_ERRORS as exc:
        if isinstance(exc, (AntiBotChallengeError, TwoFactorRequiredError, LoginRejectedError, RateLimitError)):
            raise
        return False


def detect_and_recover_self_restart_locked(
    ctx: BridgeContext,
    state_cache: _RecoveryStateCache | None,
    lifecycle: _RestartLifecycle,
    *,
    reason: str = "self_restart",
    force_on_auth_error: bool = False,
    breadcrumb: Mapping[str, object] | None = None,
) -> bool:
    """Recover ONCE under lock when fresh-login mode is enabled and the container restarted externally."""
    if not bool(ctx.strategy_config.browser_fresh_login_on_restart):
        return False
    bc = ctx.bot_control
    if bc.get("captcha_blocked") or bc.get("login_blocked") or ctx.browser_restart.in_progress:
        return False

    _req_path, boot_id_path = restart_sentinel_paths(ctx.sessions_dir, ctx.account)
    cur_boot = str(read_browser_container_boot_id(boot_id_path) or "")
    failed_boot = ctx.browser_restart.failed_fresh_login_boot_id
    if failed_boot:
        if cur_boot and cur_boot != failed_boot:
            ctx.browser_restart.failed_fresh_login_boot_id = ""
        else:
            err_msg = bounded_api_str(
                ctx.browser_restart.last_error or "Fresh login already attempted for this browser restart.",
                default="Fresh login already attempted for this browser restart.",
            )
            raise SpaceInvasionAuthError(redact_text(err_msg))

    last_boot = ctx.browser_restart.last_known_boot_id
    if not force_on_auth_error:
        if not cur_boot:
            return False
        if not last_boot:
            if _is_browser_currently_in_game(ctx):
                ctx.browser_restart.last_known_boot_id = cur_boot
                return False
        elif cur_boot == last_boot:
            return False

    is_container_restart = bool(cur_boot and (not last_boot or cur_boot != last_boot))
    return _perform_fresh_self_login_locked(
        ctx,
        state_cache,
        lifecycle,
        reason=reason,
        cur_boot=cur_boot,
        is_container_restart=is_container_restart,
        breadcrumb=breadcrumb,
    )


def _resolve_recovery_target(
    bridge: _RecoverableBridgeProto,
) -> tuple[BridgeContext, _RecoveryStateCache, _RestartLifecycle] | None:
    try:
        ctx = bridge.ctx
        if not isinstance(ctx, BridgeContext):
            return None
        state_cache = bridge.state_cache
        lifecycle = bridge.lifecycle
    except AttributeError:
        return None
    return ctx, state_cache, lifecycle


def recover_bridge_self_restart_locked(
    bridge: _RecoverableBridgeProto,
    *,
    force_on_auth_error: bool = False,
) -> bool:
    """Recover once under lock when `bridge` exposes full runtime context and container restarted."""
    target = _resolve_recovery_target(bridge)
    if target is None:
        return False
    ctx, state_cache, lifecycle = target
    return detect_and_recover_self_restart_locked(
        ctx,
        state_cache,
        lifecycle,
        reason="self_restart",
        force_on_auth_error=force_on_auth_error,
    )


def run_with_single_fresh_login_recovery(
    bridge: _RecoverableBridgeProto,
    run_once_fn: Callable[[], dict[str, object]],
    *,
    retry_fatal_driver: bool = False,
) -> dict[str, object]:
    """Run a browser command closure and recover once via fresh login when stale session hits login form."""
    target = _resolve_recovery_target(bridge)
    ctx_for_retry = target[0] if target is not None else None
    try:
        return run_with_pooled_driver_retry(ctx_for_retry, run_once_fn, retry_enabled=retry_fatal_driver)
    except SpaceInvasionAuthError as exc:
        if type(exc) is not SpaceInvasionAuthError or target is None:
            raise
        ctx, state_cache, lifecycle = target
        if ctx.bot_control.get("captcha_blocked") or ctx.bot_control.get("login_blocked"):
            raise
        breadcrumb = build_session_loss_breadcrumb(ctx, exc=exc)
        if (
            not bool(ctx.strategy_config.browser_fresh_login_on_restart)
            or ctx.browser_restart.failed_fresh_login_boot_id
        ):
            record_session_lost_breadcrumb(ctx, exc=exc, source="command", breadcrumb=breadcrumb)
            raise
        recovered = detect_and_recover_self_restart_locked(
            ctx,
            state_cache,
            lifecycle,
            reason="self_restart",
            force_on_auth_error=True,
            breadcrumb=breadcrumb,
        )
        if not recovered:
            record_session_lost_breadcrumb(ctx, exc=exc, source="command", breadcrumb=breadcrumb)
            raise
        return run_once_fn()


def fetch_sweep_step_with_guards(
    ctx: BridgeContext,
    lifecycle: _RestartLifecycle,
    counters: _SweepCountersProto,
    *,
    pure_arrows: bool,
    open_client_cm: Callable[[], AbstractContextManager[_ClientT]],
    close_holder_fn: Callable[[], None] | None,
    fetch_page_fn: Callable[..., tuple[str, int, int, bool]],
    observe_bounds_fn: Callable[..., int],
    step_idx: int,
    cur_gal: int,
    cur_sys: int,
    priority: str,
    on_intermediate: Callable[[str, int, int], None],
    on_publish_snapshot: Callable[[], None] | None,
    max_arrow_distance: int | None = None,
) -> tuple[str, int, int, int] | str:
    """Fetch one sweep sector page with self-restart recovery, rate-limit, and auth/anti-bot pauses."""
    if detect_and_recover_self_restart_locked(ctx, None, lifecycle, reason="self_restart"):
        if close_holder_fn is not None:
            close_holder_fn()
    client_cm = open_client_cm()
    with command_context("galaxy_sweep", overwrite=False):
        try:
            with client_cm as client:
                try:
                    fetch_kwargs: dict[str, object] = {
                        "step_idx": step_idx,
                        "cur_gal": cur_gal,
                        "cur_sys": cur_sys,
                        "priority": priority,
                        "pure_arrows": pure_arrows,
                        "on_intermediate": on_intermediate,
                    }
                    if max_arrow_distance is not None and supports_kwarg(fetch_page_fn, "max_arrow_distance"):
                        fetch_kwargs["max_arrow_distance"] = max_arrow_distance
                    html, actual_gal, actual_sys, used_arrow = fetch_page_fn(
                        ctx,
                        client,
                        **fetch_kwargs,
                    )
                except SpaceInvasionAuthError:
                    note_client_url_on_auth_error(ctx, client)
                    raise
                if used_arrow:
                    counters.arrow_steps_used += 1
                eff_max_g = observe_bounds_fn(client=client, html=html)
                return html, actual_gal, actual_sys, eff_max_g
        except RateLimitError as rl_exc:
            ctx.record_server_rate_limit(rl_exc)
            return f"Rate-limit cooldown triggered ({rl_exc.retry_after:.0f}s)."
        except AntiBotChallengeError as ab_exc:
            lifecycle.record_antibot_pause(ab_exc)
            if on_publish_snapshot is not None:
                on_publish_snapshot()
            return f"Anti-bot challenge detected: {ab_exc}"
        except (TwoFactorRequiredError, LoginRejectedError, SpaceInvasionAuthError) as auth_exc:
            record_session_lost_breadcrumb(ctx, exc=auth_exc, source="galaxy_sweep")
            if bool(ctx.strategy_config.browser_fresh_login_on_restart):
                lifecycle.record_login_pause(auth_exc)
                if on_publish_snapshot is not None:
                    on_publish_snapshot()
                return f"Login required during sweep: {auth_exc}"
            raise


__all__ = [
    "RESULT_FAILED",
    "clear_fresh_login_attempt_latch",
    "detect_and_recover_self_restart_locked",
    "fetch_sweep_step_with_guards",
    "note_browser_login_success",
    "recover_bridge_self_restart_locked",
    "run_with_single_fresh_login_recovery",
    "seed_initial_browser_boot_id",
    "sync_fresh_login_disk_state",
]
