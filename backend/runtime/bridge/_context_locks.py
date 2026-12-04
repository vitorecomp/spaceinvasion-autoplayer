"""Tracked browser-lock waiter wrapper and default browser factory builders for `BridgeContext`."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
import threading
from typing import Protocol
from weakref import WeakKeyDictionary

from backend.core.config import StrategyConfig
from backend.runtime._lock_hold_context import resolve_current_lock_meta
from backend.runtime.bridge._driver_pool import ReusableAttachedClientPool
from backend.runtime.bridge._helpers import ensure_debug_browser_ready, is_expect_login_form_scope, safe_api_int
from backend.runtime.bridge._lock_hold_meter import MeteredBrowserLock
from backend.runtime.bridge._lock_timing import AcquirableLock, acquire_timed_lock, timed_lock
from backend.runtime.bridge._shutdown_state import raise_if_shutting_down
from backend.session.client import GameBrowserClient, PageViewLimiter

ClientFactory = Callable[[int], AbstractContextManager[GameBrowserClient]]
_P0_WAITERS_LOCK = threading.Lock()
_P0_WAITERS_BY_TARGET: WeakKeyDictionary[object, int] = WeakKeyDictionary()
DEFAULT_EXECUTOR_ACTION_DELAY_RANGE: tuple[float, float] = (0.4, 0.9)
_LAST_SYNCED_FULL_BOOST: WeakKeyDictionary[object, bool] = WeakKeyDictionary()


def has_pending_p0_browser_waiter(target: object) -> bool:
    """Return True while at least one P0 caller is queued on `TrackedBrowserLock` for `target`."""
    with _P0_WAITERS_LOCK:
        try:
            return int(_P0_WAITERS_BY_TARGET.get(target, 0)) > 0
        except TypeError:
            return False


class _WaiterLockTarget(Protocol):
    @property
    def lock(self) -> AcquirableLock: ...

    state_lock: threading.RLock
    inflight_browser_waiters: int


class TrackedBrowserLock:
    """Context manager tracking queued/active non-restart browser callers across `ctx.lock`."""

    def __init__(self, target: _WaiterLockTarget) -> None:
        self._target = target

    def _adjust_p0_waiter(self, delta: int) -> None:
        with _P0_WAITERS_LOCK:
            try:
                cur = int(_P0_WAITERS_BY_TARGET.get(self._target, 0))
            except TypeError:
                return
            nxt = max(0, cur + delta)
            if nxt > 0:
                _P0_WAITERS_BY_TARGET[self._target] = nxt
            else:
                _P0_WAITERS_BY_TARGET.pop(self._target, None)

    def __enter__(self) -> None:
        raise_if_shutting_down(self._target)
        is_p0 = resolve_current_lock_meta()[1] == "P0"
        with timed_lock(self._target.state_lock, name="state_lock", caller="TrackedBrowserLock.enter"):
            self._target.inflight_browser_waiters += 1
        p0_pending = False
        if is_p0:
            self._adjust_p0_waiter(1)
            p0_pending = True
        acquired = False
        completed = False
        try:
            acquire_timed_lock(self._target.lock, name="browser_lock", caller="TrackedBrowserLock.enter")
            acquired = True
            if p0_pending:
                self._adjust_p0_waiter(-1)
                p0_pending = False
            raise_if_shutting_down(self._target)
            completed = True
        finally:
            if p0_pending:
                self._adjust_p0_waiter(-1)
            if not completed:
                if acquired:
                    self._target.lock.release()
                with self._target.state_lock:
                    self._target.inflight_browser_waiters = max(0, self._target.inflight_browser_waiters - 1)

    def __exit__(self, *_exc: object) -> None:
        try:
            self._target.lock.release()
        finally:
            with timed_lock(self._target.state_lock, name="state_lock", caller="TrackedBrowserLock.exit"):
                self._target.inflight_browser_waiters = max(0, self._target.inflight_browser_waiters - 1)


def build_default_browser_factories_with_pool(
    *,
    debug_host: str,
    debug_port: int,
    env_file: Path,
    account: str,
    page_limiter: PageViewLimiter,
    max_limiter_wait: float,
    client_factory: ClientFactory | None,
    ensure_session_fn: Callable[[], None] | None,
    sessions_dir: Path | None = None,
    fresh_login_fn: Callable[[], bool] | None = None,
) -> tuple[ClientFactory, Callable[[], None], ReusableAttachedClientPool | None]:
    """Return `(client_factory, ensure_session_fn, client_pool)`, reusing one driver when default."""

    def _attach_once(port: int) -> GameBrowserClient:
        if debug_host == "127.0.0.1":
            return GameBrowserClient.attach(port=port, page_limiter=page_limiter, max_limiter_wait=max_limiter_wait)
        return GameBrowserClient.attach(
            port=port, host=debug_host, page_limiter=page_limiter, max_limiter_wait=max_limiter_wait
        )

    client_pool = ReusableAttachedClientPool(attach_fn=_attach_once) if client_factory is None else None
    resolved_cf = client_factory if client_factory is not None else client_pool.checkout  # type: ignore[union-attr]

    def _default_ensure_session() -> None:
        if client_pool is not None:
            client_pool.invalidate()
        eff_fresh = bool(fresh_login_fn()) if fresh_login_fn is not None else False
        eff_expect = eff_fresh and is_expect_login_form_scope()
        if debug_host == "127.0.0.1":
            ensure_debug_browser_ready(
                debug_port=debug_port,
                env_file=env_file,
                account=account,
                sessions_dir=sessions_dir,
                fresh_login=eff_fresh,
                expect_login_form=eff_expect,
            )
        else:
            ensure_debug_browser_ready(
                debug_port=debug_port,
                debug_host=debug_host,
                env_file=env_file,
                account=account,
                sessions_dir=sessions_dir,
                fresh_login=eff_fresh,
                expect_login_form=eff_expect,
            )

    return resolved_cf, ensure_session_fn or _default_ensure_session, client_pool


def build_default_browser_factories(
    *,
    debug_host: str,
    debug_port: int,
    env_file: Path,
    account: str,
    page_limiter: PageViewLimiter,
    max_limiter_wait: float,
    client_factory: ClientFactory | None,
    ensure_session_fn: Callable[[], None] | None,
    sessions_dir: Path | None = None,
    fresh_login_fn: Callable[[], bool] | None = None,
) -> tuple[ClientFactory, Callable[[], None]]:
    """Return explicit client factory and session-ensure callbacks for `BridgeContext`."""
    resolved_cf, resolved_esf, _pool = build_default_browser_factories_with_pool(
        debug_host=debug_host,
        debug_port=debug_port,
        env_file=env_file,
        account=account,
        page_limiter=page_limiter,
        max_limiter_wait=max_limiter_wait,
        client_factory=client_factory,
        ensure_session_fn=ensure_session_fn,
        sessions_dir=sessions_dir,
        fresh_login_fn=fresh_login_fn,
    )
    return resolved_cf, resolved_esf


def configure_page_limiter_from_config(page_limiter: PageViewLimiter, cfg: StrategyConfig) -> None:
    """Apply `StrategyConfig.page_view_limit_per_minute` rate & delay bounds to `PageViewLimiter`."""
    if bool(cfg.full_boost_enabled):
        limit = max(600, safe_api_int(cfg.page_view_limit_per_minute, 60))
        page_limiter.configure(max_views_per_minute=limit, min_delay_range=(0.0, 0.0), reserved_interactive_views=6)
        page_limiter.clear_cautious_and_resume_ramp()
        return
    limit = max(6, min(600, safe_api_int(cfg.page_view_limit_per_minute, 60)))
    if limit <= 24:
        delay_range = (0.9, 1.8)
    else:
        scale = min(1.0, 24.0 / float(limit))
        delay_range = (max(0.25, round(0.9 * scale, 2)), max(0.45, round(1.8 * scale, 2)))
    reserve = min(6, max(1, limit // 4))
    page_limiter.configure(max_views_per_minute=limit, min_delay_range=delay_range, reserved_interactive_views=reserve)


class _ActionDelayExecutor(Protocol):
    action_delay_range: tuple[float, float]


class _ExecutorDelayContext(Protocol):
    @property
    def strategy_config(self) -> StrategyConfig: ...

    @property
    def live_executor(self) -> _ActionDelayExecutor | None: ...

    @property
    def dry_executor(self) -> _ActionDelayExecutor | None: ...


def resolve_executor_action_delay_range(cfg: StrategyConfig) -> tuple[float, float]:
    """Return `(0.0, 0.0)` under Full Boost, restoring `(0.4, 0.9)` otherwise."""
    return (0.0, 0.0) if bool(cfg.full_boost_enabled) else DEFAULT_EXECUTOR_ACTION_DELAY_RANGE


def sync_executor_action_delay_range(ctx: _ExecutorDelayContext, *, force: bool = False) -> None:
    """Propagate Full Boost zero action delay (or default `(0.4, 0.9)`) to live and dry executors."""
    try:
        cfg = ctx.strategy_config
    except AttributeError:
        return
    if not isinstance(cfg, StrategyConfig):
        return
    cur_boost = bool(cfg.full_boost_enabled)
    try:
        prev_boost = _LAST_SYNCED_FULL_BOOST.get(ctx)
        _LAST_SYNCED_FULL_BOOST[ctx] = cur_boost
    except TypeError:
        prev_boost = None
    if not force and prev_boost is cur_boost:
        return
    if not force and prev_boost is None and not cur_boost:
        return
    delay_range = resolve_executor_action_delay_range(cfg)
    try:
        live_exec = ctx.live_executor
    except AttributeError:
        live_exec = None
    if live_exec is not None:
        live_exec.action_delay_range = delay_range
    try:
        dry_exec = ctx.dry_executor
    except AttributeError:
        dry_exec = None
    if dry_exec is not None:
        dry_exec.action_delay_range = delay_range


__all__ = [
    "DEFAULT_EXECUTOR_ACTION_DELAY_RANGE",
    "ClientFactory",
    "MeteredBrowserLock",
    "TrackedBrowserLock",
    "build_default_browser_factories",
    "build_default_browser_factories_with_pool",
    "configure_page_limiter_from_config",
    "has_pending_p0_browser_waiter",
    "resolve_executor_action_delay_range",
    "sync_executor_action_delay_range",
]
