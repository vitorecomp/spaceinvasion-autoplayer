"""Scheduled and on-demand browser container restart orchestration and readiness status."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import threading
import time

from backend.core.browser_restart import BROWSER_RESTART_PORT_WAIT_TIMEOUT_SECONDS
from backend.core.model import GameState
from backend.core.page_purpose import RANK_ACTION, command_context, page_purpose
from backend.runtime.bridge._browser_restart_state import (
    handle_restart_failure,
    hydrate_browser_restart_state,
    note_standing_save_launched,
    record_restart_success,
    serialize_browser_restart_payload,
)
from backend.runtime.bridge._browser_restart_status import (
    blockers_summary,
    build_browser_restart_status,
    build_busy_restart_blocked_response,
    ledger_restart_pages,
)
from backend.runtime.bridge._browser_restart_status import (
    build_restart_blocked_response as _blocked_response,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._driver_pool import invalidate_bridge_client
from backend.runtime.bridge._fresh_login import note_browser_login_success, sync_fresh_login_disk_state
from backend.runtime.bridge._helpers import (
    BRIDGE_RUNTIME_ERRORS,
    bounded_api_str,
    expect_login_form_scope,
    sanitize_json_dict,
)
from backend.runtime.bridge._ledgers_plan_eval import bind_bridge_bounded_wait_sink
from backend.runtime.bridge._lock_hold_meter import browser_lock_context
from backend.runtime.bridge._planet_switch_hold import reset_planet_switch_hold_baseline
from backend.runtime.bridge._restart_hold import clear_restart_priority_hold
from backend.runtime.bridge.lifecycle import BridgeLifecycleService
from backend.runtime.bridge.state_cache import StateCacheService
from backend.runtime.bridge.universe_guard import UniverseMismatchError, verify_or_stamp_live_universe
from backend.session._browser_restart import (
    clear_browser_restart_sentinel,
    close_browser_via_client_cdp,
    read_browser_container_boot_id,
    read_cdp_version_info,
    restart_sentinel_paths,
    verify_client_game_ready,
    wait_for_browser_restart_reopen,
    write_browser_restart_sentinel,
)
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import RateLimitError

_RESTART_RUNTIME_ERRORS: tuple[type[BaseException], ...] = (
    AntiBotChallengeError,
    SpaceInvasionAuthError,
    UniverseMismatchError,
    RateLimitError,
    *BRIDGE_RUNTIME_ERRORS,
)


def _perform_restart_recovery_locked(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    *,
    fresh_login: bool = False,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> tuple[GameState, str | None, int, float | None]:
    before_pages = ledger_restart_pages()
    login_seconds: float | None = None
    with (
        command_context("browser_restart"),
        page_purpose("browser_restart", rank=RANK_ACTION),
        expect_login_form_scope(enabled=fresh_login),
    ):
        login_t0 = monotonic_fn()
        invalidate_bridge_client(ctx)
        ctx.ensure_session_fn()
        if fresh_login:
            login_seconds = round(max(0.0, monotonic_fn() - login_t0), 3)
        with ctx.client_factory(ctx.debug_port) as client:
            snap, cur_url = verify_client_game_ready(client)
        verify_or_stamp_live_universe(ctx, snap)
        if cur_url:
            ctx.last_url = cur_url
        state_cache.record_state(
            snap,
            fetched_buildings=False,
            fetched_research=False,
            fetched_shipyard=False,
            fetched_home=False,
            observed_active_planet=False,
            update_snapshot_ts=False,
        )
        note_browser_login_success(ctx)
    after_pages = ledger_restart_pages()
    return snap, cur_url, max(0, after_pages - before_pages), login_seconds


def _run_locked_restart_sequence(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    lifecycle: BridgeLifecycleService,
    *,
    reason: str,
    wait_timeout_s: float,
    poll_s: float,
    sleep_fn: Callable[[float], None],
    monotonic_fn: Callable[[], float],
    version_fn: Callable[[int, str], dict[str, str] | None] | None,
    now_ts: float | None,
) -> dict[str, object]:
    start_m = monotonic_fn()
    attempt_ts = float(now_ts) if now_ts is not None else time.time()
    fresh_mode = bool(ctx.strategy_config.browser_fresh_login_on_restart)
    sync_fresh_login_disk_state(ctx.sessions_dir, ctx.account, enabled=fresh_mode)
    req_path, boot_id_path = restart_sentinel_paths(ctx.sessions_dir, ctx.account)
    pre_boot_id = read_browser_container_boot_id(boot_id_path)
    eff_ver_fn = version_fn or (lambda p, h: read_cdp_version_info(p, h, timeout=1.5))
    pre_ver = eff_ver_fn(ctx.debug_port, ctx.debug_host)
    pre_ws = str(pre_ver.get("webSocketDebuggerUrl") or "") if isinstance(pre_ver, Mapping) else ""
    pre_port_open = bool(ctx.is_browser_port_open() or (pre_ver is not None))
    pages_loaded = 0
    login_seconds: float | None = None

    try:
        write_browser_restart_sentinel(
            req_path, account=ctx.account, reason=reason, boot_id_before=pre_boot_id, ts=attempt_ts
        )
        with ctx.client_factory(ctx.debug_port) as client:
            close_browser_via_client_cdp(client)
        invalidate_bridge_client(ctx)

        reopened, container_restarted, wait_err = wait_for_browser_restart_reopen(
            host=ctx.debug_host,
            port=ctx.debug_port,
            pre_ws_url=pre_ws,
            pre_boot_id=pre_boot_id,
            req_path=req_path,
            boot_id_path=boot_id_path,
            pre_port_open=pre_port_open,
            timeout_s=wait_timeout_s,
            poll_s=poll_s,
            port_open_fn=lambda _p, _h: ctx.is_browser_port_open(),
            version_fn=eff_ver_fn,
            sleep_fn=sleep_fn,
            monotonic_fn=monotonic_fn,
        )
        if not reopened:
            raise SpaceInvasionAuthError(wait_err or "Browser debug port did not reopen after Browser.close.")

        clear_browser_restart_sentinel(req_path)
        _snap, _url, pages_loaded, login_seconds = _perform_restart_recovery_locked(
            ctx,
            state_cache,
            fresh_login=fresh_mode,
            monotonic_fn=monotonic_fn,
        )
        reset_planet_switch_hold_baseline(ctx, clear_blocked_hold=True)
        elapsed_s = max(0.0, monotonic_fn() - start_m)
        end_ts = (attempt_ts + elapsed_s) if now_ts is not None else time.time()
        return record_restart_success(
            ctx,
            lifecycle,
            reason=reason,
            elapsed_s=elapsed_s,
            pages_loaded=pages_loaded,
            container_restarted=container_restarted,
            end_ts=end_ts,
            fresh_login=fresh_mode,
            login_seconds=login_seconds,
        )
    except _RESTART_RUNTIME_ERRORS as exc:
        clear_browser_restart_sentinel(req_path)
        if fresh_mode:
            post_boot = read_browser_container_boot_id(boot_id_path)
            ctx.browser_restart.last_known_boot_id = post_boot or pre_boot_id or ctx.browser_restart.last_known_boot_id
            ctx.browser_restart.failed_fresh_login_boot_id = post_boot or "__attempted__"
        elapsed_s = max(0.0, monotonic_fn() - start_m)
        end_ts = (attempt_ts + elapsed_s) if now_ts is not None else time.time()
        return handle_restart_failure(
            ctx,
            lifecycle,
            exc=exc,
            reason=reason,
            elapsed_s=elapsed_s,
            pages_loaded=pages_loaded,
            now_ts=end_ts,
            fresh_login=fresh_mode,
            login_seconds=login_seconds,
        )


def _run_and_release_locked(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    lifecycle: BridgeLifecycleService,
    *,
    reason: str,
    wait_timeout_s: float,
    poll_s: float,
    sleep_fn: Callable[[float], None],
    monotonic_fn: Callable[[], float],
    version_fn: Callable[[int, str], dict[str, str] | None] | None,
    publish_fn: Callable[[], object] | None,
    now_ts: float | None,
) -> dict[str, object]:
    try:
        with bind_bridge_bounded_wait_sink(ctx, command="browser_restart"):
            return _run_locked_restart_sequence(
                ctx,
                state_cache,
                lifecycle,
                reason=reason,
                wait_timeout_s=wait_timeout_s,
                poll_s=poll_s,
                sleep_fn=sleep_fn,
                monotonic_fn=monotonic_fn,
                version_fn=version_fn,
                now_ts=now_ts,
            )
    finally:
        with ctx.state_lock:
            ctx.browser_restart.in_progress = False
            ctx.bot_control.pop("browser_restart_in_progress", None)
        clear_restart_priority_hold(ctx, reset_cooldown=True)
        ctx.lock.release()
        if publish_fn is not None:
            publish_fn()


def _claim_restart_lock_and_start(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    lifecycle: BridgeLifecycleService,
    *,
    norm_reason: str,
    background: bool,
    ignore_boot_cooldown: bool,
    wait_timeout_s: float,
    poll_s: float,
    sleep_fn: Callable[[float], None],
    monotonic_fn: Callable[[], float],
    version_fn: Callable[[int, str], dict[str, str] | None] | None,
    publish_fn: Callable[[], object] | None,
    in_progress_publish_fn: Callable[[], object] | None,
    now_ts: float | None,
) -> dict[str, object]:
    with browser_lock_context("browser_restart"):
        acquired = ctx.lock.acquire(blocking=False)
    if not acquired:
        return build_busy_restart_blocked_response(
            ctx,
            reason=norm_reason,
            ignore_boot_cooldown=ignore_boot_cooldown,
            now_ts=now_ts,
            message="Browser restart blocked: browser lock is busy.",
        )

    with ctx.state_lock:
        if ctx.browser_restart.in_progress or ctx.inflight_browser_waiters > 0 or bool(ctx.sweep_in_progress):
            ctx.lock.release()
            return build_busy_restart_blocked_response(
                ctx,
                reason=norm_reason,
                ignore_boot_cooldown=ignore_boot_cooldown,
                now_ts=now_ts,
                message="Browser restart blocked: concurrent browser work appeared.",
            )
        ctx.browser_restart.in_progress = True
        ctx.bot_control["browser_restart_in_progress"] = True
    clear_restart_priority_hold(ctx, reset_cooldown=True)
    if (eff_pub := in_progress_publish_fn or publish_fn) is not None:
        eff_pub()

    kwargs_run: dict[str, object] = {
        "reason": norm_reason,
        "wait_timeout_s": wait_timeout_s,
        "poll_s": poll_s,
        "sleep_fn": sleep_fn,
        "monotonic_fn": monotonic_fn,
        "version_fn": version_fn,
        "publish_fn": publish_fn,
        "now_ts": now_ts,
    }
    if background:
        threading.Thread(
            target=_run_and_release_locked,
            args=(ctx, state_cache, lifecycle),
            kwargs=kwargs_run,
            name="spaceinvasion-browser-restart",
            daemon=True,
        ).start()
        in_prog = build_browser_restart_status(ctx, reason=norm_reason, mem_only=True, now_ts=now_ts)
        return sanitize_json_dict(
            {
                "ok": True,
                "command": "restart_browser",
                "dry_run": False,
                "executed": False,
                "accepted": True,
                "started": True,
                "in_progress": True,
                "reason": norm_reason,
                "message": "Browser restart started in background.",
                "browser_restart": in_prog,
                **in_prog,
            }
        )

    return _run_and_release_locked(
        ctx,
        state_cache,
        lifecycle,
        reason=norm_reason,
        wait_timeout_s=wait_timeout_s,
        poll_s=poll_s,
        sleep_fn=sleep_fn,
        monotonic_fn=monotonic_fn,
        version_fn=version_fn,
        publish_fn=publish_fn,
        now_ts=now_ts,
    )


def execute_browser_restart(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    lifecycle: BridgeLifecycleService,
    *,
    reason: str = "manual",
    dry_run: bool = True,
    background: bool = False,
    ignore_boot_cooldown: bool = False,
    wait_timeout_s: float = BROWSER_RESTART_PORT_WAIT_TIMEOUT_SECONDS,
    poll_s: float = 0.5,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    version_fn: Callable[[int, str], dict[str, str] | None] | None = None,
    publish_fn: Callable[[], object] | None = None,
    in_progress_publish_fn: Callable[[], object] | None = None,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Evaluate restart readiness or execute a safe CDP browser container restart under `ctx.lock`."""
    norm_reason = bounded_api_str(reason or "manual", default="manual").strip().lower()[:64] or "manual"
    status = build_browser_restart_status(
        ctx, reason=norm_reason, ignore_boot_cooldown=ignore_boot_cooldown, now_ts=now_ts, for_command=True
    )
    blockers_txt = blockers_summary(status)
    eligible_key = "scheduled_ready" if norm_reason == "scheduled" else "manual_eligible"
    can_start = bool(status.get(eligible_key))
    if dry_run:
        msg = (
            "Dry-run: all restart conditions hold."
            if can_start
            else f"Dry-run blocked: {blockers_txt or 'restart preconditions not met'}"
        )
        return _blocked_response(status, dry_run=True, eligible=can_start, message=msg)

    if not can_start:
        return _blocked_response(
            status,
            dry_run=False,
            eligible=False,
            message=f"Browser restart blocked: {blockers_txt or 'restart preconditions not met'}",
        )

    return _claim_restart_lock_and_start(
        ctx,
        state_cache,
        lifecycle,
        norm_reason=norm_reason,
        background=background,
        ignore_boot_cooldown=ignore_boot_cooldown,
        wait_timeout_s=wait_timeout_s,
        poll_s=poll_s,
        sleep_fn=sleep_fn,
        monotonic_fn=monotonic_fn,
        version_fn=version_fn,
        publish_fn=publish_fn,
        in_progress_publish_fn=in_progress_publish_fn,
        now_ts=now_ts,
    )


__all__ = [
    "build_browser_restart_status",
    "execute_browser_restart",
    "hydrate_browser_restart_state",
    "note_standing_save_launched",
    "serialize_browser_restart_payload",
]
