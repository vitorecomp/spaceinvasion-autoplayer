"""Post-`api_boot` probation state, limiter/cache persistence across restarts, and 60m SPY telemetry."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import logging
import threading
import time
from weakref import WeakKeyDictionary

from backend.core._limiter_persist import DEFAULT_LIMITER_STALE_SECONDS
from backend.core.gate_probation import DEFAULT_BOOT_PROBATION_MINUTES, resolve_seconds_since_api_boot
from backend.core.page_purpose import spy_fleet_opens_since
from backend.runtime.bridge._boot_probation_caches import (
    HOME_CACHE_FRESH_MAX_AGE_S as HOME_CACHE_FRESH_MAX_AGE_S,
)
from backend.runtime.bridge._boot_probation_caches import (
    PREFLIGHT_GALAXY_FRESH_MAX_AGE_S as PREFLIGHT_GALAXY_FRESH_MAX_AGE_S,
)
from backend.runtime.bridge._boot_probation_caches import (
    STATE_SNAPSHOT_FRESH_MAX_AGE_S as STATE_SNAPSHOT_FRESH_MAX_AGE_S,
)
from backend.runtime.bridge._boot_probation_caches import (
    hydrate_aux_caches,
    hydrate_sync_subcaches,
    mono_from_wall,
    serialize_aux_and_sync_fields,
    wall_from_mono,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, safe_api_int

_LOGGER = logging.getLogger(__name__)
BOOT_PROBATION_SECONDS: float = float(DEFAULT_BOOT_PROBATION_MINUTES) * 60.0


@dataclass
class _BootRuntimeState:
    api_boot_ts: float = 0.0
    snapshot_wall_ts: float = 0.0
    hydrated_snap_wall_ts: float = 0.0
    hydrated_snap_mono: float = 0.0
    limiter_initialized: bool = False


_BOOT_LOCK = threading.Lock()
_BOOT_BY_CTX: WeakKeyDictionary[BridgeContext, _BootRuntimeState] = WeakKeyDictionary()


def _boot_rt(ctx: BridgeContext) -> _BootRuntimeState:
    with _BOOT_LOCK:
        rt = _BOOT_BY_CTX.get(ctx)
        if rt is None:
            rt = _BootRuntimeState()
            _BOOT_BY_CTX[ctx] = rt
        return rt


def stamp_api_boot_ts(ctx: BridgeContext, *, now_ts: float | None = None, overwrite: bool = False) -> float:
    """Stamp `api_boot` UNIX epoch once for this `BridgeContext` and return it."""
    eff = round(max(0.0, time.time() if now_ts is None else float(now_ts)), 3)
    rt = _boot_rt(ctx)
    with _BOOT_LOCK:
        if overwrite or rt.api_boot_ts <= 0.0:
            rt.api_boot_ts = eff
        return rt.api_boot_ts


def get_api_boot_ts(ctx: BridgeContext) -> float:
    """Return this bridge instance's `api_boot` UNIX timestamp (`0.0` if unstamped)."""
    rt = _boot_rt(ctx)
    with _BOOT_LOCK:
        return float(rt.api_boot_ts)


def note_snapshot_wall_ts(ctx: BridgeContext, *, now_wall: float | None = None) -> None:
    """Record wall-clock time of the most recent live `GameState` snapshot and clear hydrated marker."""
    eff = round(max(0.0, time.time() if now_wall is None else float(now_wall)), 3)
    rt = _boot_rt(ctx)
    with _BOOT_LOCK:
        rt.snapshot_wall_ts = eff
        rt.hydrated_snap_wall_ts = 0.0
        rt.hydrated_snap_mono = 0.0


def is_snapshot_cache_fresh(
    ctx: BridgeContext,
    *,
    now_mono: float,
    now_wall: float,
    ttl_s: float,
) -> bool:
    """Check snapshot cache freshness across monotonic ticks and post-reboot hydration."""
    if ctx.last_state is None or ctx.last_snapshot_at <= 0.0:
        return False
    rt = _boot_rt(ctx)
    with _BOOT_LOCK:
        hyd_wall = float(rt.hydrated_snap_wall_ts)
        hyd_mono = float(rt.hydrated_snap_mono)
    if hyd_wall > 0.0 and hyd_mono > 0.0 and abs(ctx.last_snapshot_at - hyd_mono) < 1e-9:
        return 0.0 <= (now_wall - hyd_wall) <= ttl_s
    return 0.0 <= (now_mono - ctx.last_snapshot_at) <= ttl_s


def resolve_boot_elapsed_seconds(ctx: BridgeContext, *, now_ts: float | None = None) -> float | None:
    """Return elapsed seconds since `api_boot` for `ctx`, or `None`."""
    return resolve_seconds_since_api_boot(get_api_boot_ts(ctx), now_ts=now_ts)


def is_boot_probation_active(ctx: BridgeContext, *, now_ts: float | None = None) -> bool:
    """Return True when `ctx` is inside the 10-minute post-`api_boot` probation window."""
    if (
        bool(ctx.strategy_config.full_boost_enabled)
        or ctx.bot_control.get("captcha_blocked")
        or ctx.bot_control.get("login_blocked")
    ):
        return False
    boot_ts = get_api_boot_ts(ctx)
    if boot_ts <= 0.0:
        return False
    eff_now = time.time() if now_ts is None else float(now_ts)
    elapsed = eff_now - boot_ts
    return -1.0 <= elapsed < BOOT_PROBATION_SECONDS


def boot_probation_remaining_seconds(ctx: BridgeContext, *, now_ts: float | None = None) -> float:
    """Return remaining seconds inside the 10-minute post-`api_boot` probation window."""
    if not is_boot_probation_active(ctx, now_ts=now_ts):
        return 0.0
    boot_ts = get_api_boot_ts(ctx)
    eff_now = time.time() if now_ts is None else float(now_ts)
    return round(max(0.0, (boot_ts + BOOT_PROBATION_SECONDS) - eff_now), 3)


def count_spy_opens_last_60m(ctx: BridgeContext, *, now_ts: float | None = None) -> int:
    """Return `SPY` `internalFleet` opens in `[now - 3600, now]` across live tracking & DB."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    lo = max(0.0, eff_now - 3600.0)
    mem_cnt = max(0, int(spy_fleet_opens_since(lo, now_ts=eff_now)))
    db_cnt = 0
    if ctx.db is not None:
        try:
            db_cnt = max(0, safe_api_int(ctx.db.count_spy_fleet_opens_since(since_ts=lo, until_ts=eff_now), 0))
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to query spy fleet opens from action_history", exc_info=True)
    return max(mem_cnt, db_cnt)


def serialize_boot_and_limiter_payload(
    ctx: BridgeContext,
    *,
    now_wall: float,
    now_mono: float,
) -> dict[str, object]:
    """Serialize `PageViewLimiter` state, SPY opens, state timestamps, and cooldown caches."""
    rt = _boot_rt(ctx)
    with _BOOT_LOCK:
        raw_snap_wall = float(rt.snapshot_wall_ts)
        hyd_wall = float(rt.hydrated_snap_wall_ts)
        hyd_mono = float(rt.hydrated_snap_mono)
    if ctx.last_state is None or ctx.last_snapshot_at <= 0.0:
        snap_wall = 0.0
    elif hyd_wall > 0.0 and hyd_mono > 0.0 and abs(ctx.last_snapshot_at - hyd_mono) < 1e-9:
        snap_wall = hyd_wall
    elif raw_snap_wall > 0.0:
        snap_wall = raw_snap_wall
    else:
        snap_wall = wall_from_mono(ctx.last_snapshot_at, now_wall=now_wall, now_mono=now_mono)
    return serialize_aux_and_sync_fields(ctx, now_wall=now_wall, now_mono=now_mono, snap_wall=snap_wall)


def _hydrate_snapshot_caches(
    ctx: BridgeContext,
    rt: _BootRuntimeState,
    rt_data: Mapping[str, object] | None,
    *,
    now_wall: float,
    now_mono: float,
) -> None:
    snap_wall = safe_api_float(rt_data.get("snapshot_at_wall") if isinstance(rt_data, Mapping) else 0.0, 0.0)
    snap_mono = mono_from_wall(
        snap_wall, now_wall=now_wall, now_mono=now_mono, max_age_s=STATE_SNAPSHOT_FRESH_MAX_AGE_S
    )
    if snap_mono is None:
        ctx.last_snapshot_at, ctx.active_planet_confirmed, ctx.last_home_fetched = -1e9, False, False
        ctx.last_home_at, ctx.last_research_sync_at, ctx.last_shipyard_sync_at = None, 0.0, 0.0
        with _BOOT_LOCK:
            rt.snapshot_wall_ts, rt.hydrated_snap_wall_ts, rt.hydrated_snap_mono = 0.0, 0.0, 0.0
        return
    hydrated_mono = snap_mono if snap_mono > 0.0 else 1e-6
    ctx.last_snapshot_at = hydrated_mono
    with _BOOT_LOCK:
        rt.snapshot_wall_ts = snap_wall
        rt.hydrated_snap_wall_ts = snap_wall
        rt.hydrated_snap_mono = hydrated_mono
    if isinstance(rt_data, Mapping):
        hydrate_sync_subcaches(ctx, rt_data, now_wall=now_wall, now_mono=now_mono)


def hydrate_boot_and_limiter_payload(
    ctx: BridgeContext,
    rt_data: Mapping[str, object] | None,
    *,
    now_wall: float,
    now_mono: float,
    has_persisted_state: bool,
) -> str:
    """Restore persisted limiter and state/cooldown caches across `api_boot` (missing/old = cautious)."""
    stamp_api_boot_ts(ctx, now_ts=now_wall)
    raw_lim = rt_data.get("page_view_limiter") if isinstance(rt_data, Mapping) else None
    lim_payload = raw_lim if isinstance(raw_lim, Mapping) else None
    boost = bool(ctx.strategy_config.full_boost_enabled)
    status = ctx.page_limiter.restore_runtime_state(
        lim_payload,
        now_wall=now_wall,
        stale_after_seconds=DEFAULT_LIMITER_STALE_SECONDS,
        seed_cautious_if_stale=not boost,
    )
    if boost:
        ctx.page_limiter.clear_cautious_and_resume_ramp()
    rt = _boot_rt(ctx)
    with _BOOT_LOCK:
        rt.limiter_initialized = True
    if isinstance(rt_data, Mapping):
        hydrate_aux_caches(ctx, rt_data, now_wall=now_wall)
    if has_persisted_state:
        _hydrate_snapshot_caches(ctx, rt, rt_data, now_wall=now_wall, now_mono=now_mono)
    return status


def ensure_boot_probation_initialized(ctx: BridgeContext, *, now_wall: float | None = None) -> None:
    """Guarantee `api_boot` timestamp and cautious limiter initialization even without a DB."""
    eff = time.time() if now_wall is None else float(now_wall)
    stamp_api_boot_ts(ctx, now_ts=eff)
    rt = _boot_rt(ctx)
    with _BOOT_LOCK:
        already_init = bool(rt.limiter_initialized)
        rt.limiter_initialized = True
    if not already_init:
        boost = bool(ctx.strategy_config.full_boost_enabled)
        ctx.page_limiter.restore_runtime_state(
            None,
            now_wall=eff,
            stale_after_seconds=DEFAULT_LIMITER_STALE_SECONDS,
            seed_cautious_if_stale=not boost,
        )
        if boost:
            ctx.page_limiter.clear_cautious_and_resume_ramp()


__all__ = [
    "BOOT_PROBATION_SECONDS",
    "HOME_CACHE_FRESH_MAX_AGE_S",
    "PREFLIGHT_GALAXY_FRESH_MAX_AGE_S",
    "STATE_SNAPSHOT_FRESH_MAX_AGE_S",
    "boot_probation_remaining_seconds",
    "count_spy_opens_last_60m",
    "ensure_boot_probation_initialized",
    "get_api_boot_ts",
    "hydrate_boot_and_limiter_payload",
    "is_boot_probation_active",
    "is_snapshot_cache_fresh",
    "note_snapshot_wall_ts",
    "resolve_boot_elapsed_seconds",
    "serialize_boot_and_limiter_payload",
    "stamp_api_boot_ts",
]
