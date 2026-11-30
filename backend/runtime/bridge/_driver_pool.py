"""Process-scoped persistent `GameBrowserClient` / ChromeDriver reuse pool with auto re-attach."""

from __future__ import annotations

import atexit
from collections.abc import Callable, Iterator
import contextlib
import logging
import sys
import threading
from typing import Protocol, TypeVar, runtime_checkable
import weakref

from selenium.common.exceptions import WebDriverException

from backend.session.auth import SpaceInvasionAuthError
from backend.session.browser import is_attached_driver_alive, is_fatal_driver_error
from backend.session.client import GameBrowserClient
from backend.session.client._protocols import release_pooled_client_checkout, set_client_shell_verify_ttl

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")
DEFAULT_SHELL_VERIFY_TTL_SECONDS: float = 15.0
_CLOSE_ERRORS: tuple[type[BaseException], ...] = (
    SpaceInvasionAuthError,
    WebDriverException,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    TypeError,
    AttributeError,
)


@runtime_checkable
class HasClientPoolProto(Protocol):
    """Structural protocol for runtime bridge contexts carrying an optional reusable driver pool."""

    client_pool: ReusableAttachedClientPool | None


def _detach_client_quietly(client: GameBrowserClient) -> None:
    try:
        client.close()
    except _CLOSE_ERRORS:
        _LOGGER.debug("Failed detaching/closing pooled GameBrowserClient cleanly", exc_info=True)


def _on_interpreter_exit(pool_ref: weakref.ref[ReusableAttachedClientPool]) -> None:
    pool = pool_ref()
    if pool is not None:
        pool.close()


class ReusableAttachedClientPool:
    """Keeps one attached ChromeDriver client alive across API calls and re-attaches on failure."""

    def __init__(
        self,
        *,
        attach_fn: Callable[[int], GameBrowserClient],
        shell_verify_ttl_s: float = DEFAULT_SHELL_VERIFY_TTL_SECONDS,
    ) -> None:
        self._attach_fn = attach_fn
        self._shell_verify_ttl_s = max(0.0, float(shell_verify_ttl_s))
        self._lock = threading.RLock()
        self._client: GameBrowserClient | None = None
        self._port: int | None = None
        self._closed: bool = False
        self._checkout_depth: int = 0
        self._owner_thread_id: int | None = None
        self._pending_invalidate: bool = False
        self.attach_count: int = 0
        self.reuse_count: int = 0
        self.reattach_count: int = 0
        self.invalidate_count: int = 0
        self.fatal_drop_count: int = 0
        self.ephemeral_count: int = 0
        weak_self = weakref.ref(self)
        self._atexit_cb: Callable[[], None] = lambda: _on_interpreter_exit(weak_self)
        atexit.register(self._atexit_cb)

    def has_cached_client(self) -> bool:
        """Return True when an attached `GameBrowserClient` is currently held in the pool."""
        with self._lock:
            return self._client is not None

    def invalidate(self) -> None:
        """Tear down any idle cached driver (or mark active checkout to tear down on release)."""
        to_close: GameBrowserClient | None = None
        with self._lock:
            if self._checkout_depth > 0:
                if self._client is not None:
                    self._pending_invalidate = True
                return
            if self._client is not None:
                to_close = self._client
                self._client = None
                self._port = None
                self._pending_invalidate = False
                self.invalidate_count += 1
        if to_close is not None:
            _detach_client_quietly(to_close)

    def close(self) -> None:
        """Detach this pool's cached driver (or mark active checkout to close on exit) and unregister hook."""
        to_close: GameBrowserClient | None = None
        with self._lock:
            self._closed = True
            self._pending_invalidate = True
            if self._checkout_depth == 0 and self._client is not None:
                to_close = self._client
                self._client = None
                self._port = None
                self.invalidate_count += 1
        if to_close is not None:
            _detach_client_quietly(to_close)
        try:
            atexit.unregister(self._atexit_cb)
        except (ValueError, RuntimeError):
            pass

    @contextlib.contextmanager
    def _ephemeral_checkout(self, port: int) -> Iterator[GameBrowserClient]:
        client = self._attach_fn(port)
        self.ephemeral_count += 1
        try:
            yield client
        finally:
            _detach_client_quietly(client)

    def _acquire_pooled_client(self, port: int, cur_tid: int) -> GameBrowserClient | None:
        stale_client: GameBrowserClient | None = None
        need_reattach_stat = False
        with self._lock:
            if self._closed or (self._owner_thread_id is not None and self._owner_thread_id != cur_tid):
                return None
            if self._checkout_depth == 0 and self._client is not None:
                if self._port != port or not is_attached_driver_alive(self._client.driver):
                    _LOGGER.warning(
                        "Pooled ChromeDriver session unhealthy or port changed; re-attaching (port=%s)", port
                    )
                    stale_client = self._client
                    self._client = None
                    self._port = None
                    self._pending_invalidate = False
                    self.invalidate_count += 1
                    need_reattach_stat = True
        if stale_client is not None:
            _detach_client_quietly(stale_client)

        with self._lock:
            if self._closed or (self._owner_thread_id is not None and self._owner_thread_id != cur_tid):
                return None
            if self._client is None:
                attached = self._attach_fn(port)
                set_client_shell_verify_ttl(attached, self._shell_verify_ttl_s)
                self._client = attached
                self._port = port
                self._pending_invalidate = False
                self.attach_count += 1
                if need_reattach_stat:
                    self.reattach_count += 1
            else:
                set_client_shell_verify_ttl(self._client, self._shell_verify_ttl_s)
                self.reuse_count += 1
            self._checkout_depth += 1
            self._owner_thread_id = cur_tid
            return self._client

    def _release_pooled_client(self, client: GameBrowserClient, exc_val: BaseException | None) -> None:
        release_ok = release_pooled_client_checkout(client)
        should_drop = (not release_ok) or (exc_val is not None and is_fatal_driver_error(exc_val, client.driver))
        to_close: GameBrowserClient | None = None
        with self._lock:
            self._checkout_depth = max(0, self._checkout_depth - 1)
            if should_drop:
                self._pending_invalidate = True
                self.fatal_drop_count += 1
            if self._checkout_depth == 0:
                self._owner_thread_id = None
                if (self._pending_invalidate or self._closed) and self._client is client:
                    to_close = self._client
                    self._client = None
                    self._port = None
                    self._pending_invalidate = False
                    if should_drop:
                        self.invalidate_count += 1
        if to_close is not None:
            _detach_client_quietly(to_close)

    @contextlib.contextmanager
    def checkout(self, port: int) -> Iterator[GameBrowserClient]:
        """Borrow the persistent attached `GameBrowserClient` (or re-attach cleanly on failure)."""
        cur_tid = threading.get_ident()
        client = self._acquire_pooled_client(port, cur_tid)
        if client is None:
            with self._ephemeral_checkout(port) as eph_client:
                yield eph_client
            return
        normal_return = False
        try:
            yield client
            normal_return = True
        finally:
            exc_val = None if normal_return else sys.exc_info()[1]
            self._release_pooled_client(client, exc_val)


def invalidate_bridge_client(ctx: object) -> None:
    """Tear down any cached attached driver on `ctx` cleanly before fresh-login or browser restart."""
    if isinstance(ctx, HasClientPoolProto) and ctx.client_pool is not None:
        ctx.client_pool.invalidate()


def close_bridge_client(ctx: object) -> None:
    """Close/detach this bridge's cached attached driver cleanly on shutdown."""
    if isinstance(ctx, HasClientPoolProto) and ctx.client_pool is not None:
        ctx.client_pool.close()


def run_with_pooled_driver_retry(
    ctx: object,
    fn: Callable[[], _T],
    *,
    retry_enabled: bool,
) -> _T:
    """Run read-only `fn()` and retry once when a pooled driver fails with a fatal transport error."""
    pool = ctx.client_pool if isinstance(ctx, HasClientPoolProto) else None
    if not (retry_enabled and pool is not None):
        return fn()
    drop_before = pool.fatal_drop_count
    try:
        return fn()
    except (WebDriverException, OSError, TimeoutError, SpaceInvasionAuthError) as exc:
        if isinstance(exc, SpaceInvasionAuthError) and type(exc) is not SpaceInvasionAuthError:
            raise
        if not (pool.fatal_drop_count > drop_before or is_fatal_driver_error(exc)):
            raise
        invalidate_bridge_client(ctx)
        return fn()


__all__ = [
    "DEFAULT_SHELL_VERIFY_TTL_SECONDS",
    "HasClientPoolProto",
    "ReusableAttachedClientPool",
    "close_bridge_client",
    "invalidate_bridge_client",
    "run_with_pooled_driver_retry",
]
