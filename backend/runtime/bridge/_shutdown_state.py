"""Stdlib-only shutdown state container, error type, and HTTP drain tracking (cycle-free leaf)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
import threading
from typing import Protocol, runtime_checkable
from weakref import WeakKeyDictionary

HTTP_RESPONSE_DRAIN_BUDGET_S: float = 1.0


class BridgeShuttingDownError(RuntimeError):
    """Raised when a new browser command or refresh starts after shutdown began."""


@dataclass
class ShutdownState:
    """Mutable per-bridge shutdown drain and active-command state."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    shutting_down: bool = False
    active_browser_cmd: dict[str, object] | None = None
    active_browser_tid: int | None = None
    active_marker_cleared: bool = True
    active_done_ev: threading.Event = field(default_factory=threading.Event)
    inflight_http_count: int = 0
    http_done_ev: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self) -> None:
        self.active_done_ev.set()
        self.http_done_ev.set()


_REGISTRY_LOCK = threading.Lock()
_BY_CTX: WeakKeyDictionary[object, ShutdownState] = WeakKeyDictionary()


def get_shutdown_state(ctx: object, *, create: bool = True) -> ShutdownState | None:
    """Return or create the per-bridge `ShutdownState` tracked by weak reference."""
    with _REGISTRY_LOCK:
        try:
            st = _BY_CTX.get(ctx)
            if st is None and create:
                st = ShutdownState()
                _BY_CTX[ctx] = st
            return st
        except TypeError:
            return None


def is_shutting_down(ctx: object) -> bool:
    """Return True once reload/shutdown drain has started for `ctx`."""
    st = get_shutdown_state(ctx, create=False)
    return bool(st.shutting_down) if st is not None else False


def raise_if_shutting_down(ctx: object, *, label: str = "browser command") -> None:
    """Reject new browser commands once shutdown has started."""
    if is_shutting_down(ctx):
        raise BridgeShuttingDownError(f"API server is shutting down for reload; rejected {label}.")


def has_inflight_browser_command(ctx: object) -> bool:
    """Return True when another thread is currently executing a tracked browser command."""
    st = get_shutdown_state(ctx, create=False)
    if st is None:
        return False
    cur_tid = threading.get_ident()
    with st.lock:
        return st.active_browser_cmd is not None and st.active_browser_tid != cur_tid


@runtime_checkable
class _HasCtx(Protocol):
    ctx: object


@contextmanager
def inflight_http_request_scope(bridge_or_ctx: object) -> Iterator[None]:
    """Track an active HTTP handler response so reload shutdown lets the drained response flush."""
    key = bridge_or_ctx.ctx if isinstance(bridge_or_ctx, _HasCtx) else bridge_or_ctx
    st = get_shutdown_state(key, create=True)
    if st is None:
        yield
        return
    with st.lock:
        st.inflight_http_count += 1
        st.http_done_ev.clear()
    try:
        yield
    finally:
        with st.lock:
            st.inflight_http_count = max(0, st.inflight_http_count - 1)
            if st.inflight_http_count == 0:
                st.http_done_ev.set()


def wait_for_inflight_http_responses(
    bridge_ctx: object,
    *,
    timeout_s: float = HTTP_RESPONSE_DRAIN_BUDGET_S,
) -> bool:
    """Wait briefly for the drained HTTP handler thread to finish writing its response socket."""
    st = get_shutdown_state(bridge_ctx, create=False)
    if st is None:
        return True
    return bool(st.http_done_ev.wait(timeout=max(0.0, float(timeout_s))))


__all__ = [
    "BridgeShuttingDownError",
    "HTTP_RESPONSE_DRAIN_BUDGET_S",
    "ShutdownState",
    "get_shutdown_state",
    "has_inflight_browser_command",
    "inflight_http_request_scope",
    "is_shutting_down",
    "raise_if_shutting_down",
    "wait_for_inflight_http_responses",
]
