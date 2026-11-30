"""Deferred post-`Listening` boot warm-up coordination for `ModularGameApiBridge`."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
import logging
import threading
from typing import overload
from weakref import WeakKeyDictionary

from backend.core.model import GameState
from backend.runtime.bridge._boot_probation import ensure_boot_probation_initialized
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.runtime.bridge._shutdown_state import is_shutting_down
from backend.runtime.bridge.rank_watch import get_rank_watch_status
from backend.runtime.bridge.specialization import check_specialization_env_on_startup

_LOGGER = logging.getLogger(__name__)


@dataclass
class _BootWarmupState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    raid_targets_pending: bool = False
    colony_seen_pending: bool = False
    rank_watch_pending: bool = False
    boot_event_pending: bool = False
    refresh_raid_targets_fn: Callable[[], object] | None = None
    hydrate_colony_seen_fn: Callable[[], object] | None = None
    record_boot_event_fn: Callable[[], object] | None = None


_LOCK = threading.Lock()
_BY_CTX: WeakKeyDictionary[BridgeContext, _BootWarmupState] = WeakKeyDictionary()


def _get_state(ctx: BridgeContext, *, create: bool = False) -> _BootWarmupState | None:
    try:
        with _LOCK:
            st = _BY_CTX.get(ctx)
            if st is None and create:
                st = _BootWarmupState()
                _BY_CTX[ctx] = st
            return st
    except TypeError:
        return None


def mark_boot_warmup_pending(
    ctx: BridgeContext,
    *,
    refresh_raid_targets_fn: Callable[[], object],
    hydrate_colony_seen_fn: Callable[[], object],
    record_boot_event_fn: Callable[[], object],
) -> None:
    """Register deferred post-`Listening` boot warm-up tasks for `ctx`."""
    st = _get_state(ctx, create=True)
    if st is None:
        return
    with st.lock:
        st.raid_targets_pending = True
        st.colony_seen_pending = True
        st.rank_watch_pending = True
        st.boot_event_pending = True
        st.refresh_raid_targets_fn = refresh_raid_targets_fn
        st.hydrate_colony_seen_fn = hydrate_colony_seen_fn
        st.record_boot_event_fn = record_boot_event_fn


def is_boot_warmup_pending(ctx: BridgeContext) -> bool:
    """Return True when any deferred boot warm-up step has not yet completed."""
    st = _get_state(ctx)
    if st is None:
        return False
    return bool(st.raid_targets_pending or st.colony_seen_pending or st.rank_watch_pending or st.boot_event_pending)


def ensure_boot_colony_seen_ready(ctx: BridgeContext) -> bool:
    """Idempotently hydrate deferred `colony_attempt_seen` cache without triggering raid-target load."""
    st = _get_state(ctx)
    if st is None or not st.colony_seen_pending:
        return False
    if is_shutting_down(ctx) or ctx.db is None or ctx.db_closed:
        return False
    with st.lock:
        if not st.colony_seen_pending or is_shutting_down(ctx) or ctx.db is None or ctx.db_closed:
            return False
        fn_c = st.hydrate_colony_seen_fn
        if fn_c is not None:
            try:
                res_c = fn_c()
            except BRIDGE_RUNTIME_ERRORS:
                _LOGGER.debug("Deferred boot colony_attempt_seen warm-up failed; keeping pending", exc_info=True)
                return False
            if res_c is False:
                return False
        st.colony_seen_pending = False
        return True


def ensure_boot_decision_caches_ready(ctx: BridgeContext) -> bool:
    """Idempotently hydrate deferred raid-target and colony-attempt caches before planning/decisions."""
    st = _get_state(ctx)
    if st is None or (not st.raid_targets_pending and not st.colony_seen_pending):
        return False
    if is_shutting_down(ctx) or ctx.db is None or ctx.db_closed:
        return False
    ran = False
    hydrated_rt: tuple[dict[str, object], ...] | None = None
    with st.lock:
        if st.raid_targets_pending and not is_shutting_down(ctx) and ctx.db is not None and not ctx.db_closed:
            fn = st.refresh_raid_targets_fn
            ok_rt = True
            if fn is not None:
                try:
                    fn()
                except BRIDGE_RUNTIME_ERRORS:
                    _LOGGER.debug("Deferred boot raid_targets warm-up failed; keeping pending", exc_info=True)
                    ok_rt = False
            if ok_rt:
                hydrated_rt = ctx.raid_targets
                st.raid_targets_pending = False
                ran = True
    if hydrated_rt:
        with ctx.state_lock:
            if isinstance(ctx.last_state, GameState) and ctx.last_state.raid_targets != hydrated_rt:
                was_recorded = ctx.last_state is ctx.last_recorded_state_obj
                ctx.last_state = replace(ctx.last_state, raid_targets=hydrated_rt)
                if was_recorded:
                    ctx.last_recorded_state_obj = ctx.last_state
    if ensure_boot_colony_seen_ready(ctx):
        ran = True
    return ran


@overload
def refresh_state_for_boot_warmup(ctx: BridgeContext, state: GameState) -> GameState: ...


@overload
def refresh_state_for_boot_warmup(ctx: BridgeContext, state: None) -> None: ...


def refresh_state_for_boot_warmup(ctx: BridgeContext, state: GameState | None) -> GameState | None:
    """Hydrate deferred boot decision caches if pending and return `state` with fresh `raid_targets`."""
    ran = ensure_boot_decision_caches_ready(ctx)
    if state is None:
        return None
    rt = ctx.raid_targets
    if rt and (ran or not state.raid_targets) and state.raid_targets != rt:
        return replace(state, raid_targets=rt)
    return state


def run_deferred_boot_warmup(ctx: BridgeContext) -> bool:
    """Run all remaining post-`Listening` boot warm-up steps idempotently."""
    st = _get_state(ctx)
    if st is None or not is_boot_warmup_pending(ctx):
        return False
    ran = ensure_boot_decision_caches_ready(ctx)
    if is_shutting_down(ctx) or ctx.db is None or ctx.db_closed:
        return ran
    with st.lock:
        if st.rank_watch_pending and not is_shutting_down(ctx) and ctx.db is not None and not ctx.db_closed:
            try:
                get_rank_watch_status(ctx)
            except BRIDGE_RUNTIME_ERRORS:
                _LOGGER.debug("Deferred boot rank_watch warm-up failed; keeping pending", exc_info=True)
            else:
                st.rank_watch_pending = False
                ran = True
        if st.boot_event_pending and not is_shutting_down(ctx) and ctx.db is not None and not ctx.db_closed:
            fn_b = st.record_boot_event_fn
            ok_b = True
            if fn_b is not None:
                try:
                    fn_b()
                except BRIDGE_RUNTIME_ERRORS:
                    _LOGGER.debug("Deferred boot api_boot event warm-up failed; keeping pending", exc_info=True)
                    ok_b = False
            if ok_b:
                st.boot_event_pending = False
                ran = True
    return ran


def run_bridge_boot_hydration(
    ctx: BridgeContext,
    *,
    defer_initial_snapshot: bool,
    refresh_raid_targets_fn: Callable[..., object],
    hydrate_colony_seen_fn: Callable[[], object],
    record_boot_event_fn: Callable[[], object],
    check_unclean_fn: Callable[[], object],
) -> None:
    """Run startup probation/spec checks and synchronous or deferred post-hydrate DB warm-up."""
    ensure_boot_probation_initialized(ctx)
    check_specialization_env_on_startup(ctx)
    ctx.init_executors()
    if ctx.db is None:
        return
    check_unclean_fn()
    if defer_initial_snapshot:
        mark_boot_warmup_pending(
            ctx,
            refresh_raid_targets_fn=refresh_raid_targets_fn,
            hydrate_colony_seen_fn=hydrate_colony_seen_fn,
            record_boot_event_fn=record_boot_event_fn,
        )
        return
    if ctx.raid_targets_cache_key is None:
        refresh_raid_targets_fn(limit=100)
    hydrate_colony_seen_fn()
    record_boot_event_fn()


__all__ = [
    "ensure_boot_colony_seen_ready",
    "ensure_boot_decision_caches_ready",
    "is_boot_warmup_pending",
    "mark_boot_warmup_pending",
    "refresh_state_for_boot_warmup",
    "run_bridge_boot_hydration",
    "run_deferred_boot_warmup",
]
