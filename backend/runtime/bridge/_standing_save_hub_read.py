"""1-page `F_planets` Hub overview fetch on matured standing-save return ETA (`save-relaunch-first`)."""

from __future__ import annotations

from collections.abc import Callable
import threading
import time
from weakref import WeakKeyDictionary

from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.model import GameState
from backend.core.standing_save_priority import (
    STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS,
    STANDING_SAVE_HUB_RECHECK_COOLDOWN_SECONDS,
    has_matured_non_standing_fleet_queue,
    has_matured_standing_save_return,
    matured_standing_save_keys,
    standing_save_enabled_in_config,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge._lock_timing import timed_state_phase
from backend.runtime.bridge._resume_safe import is_stale_resume_observe_only
from backend.runtime.bridge._state_freshness import has_matured_fleet_queue
from backend.session.client import GameBrowserClient

_ETA_LOCK = threading.Lock()
_ETA_CHECKED_BY_CTX: WeakKeyDictionary[BridgeContext, dict[tuple[int, int], tuple[float, bool]]] = WeakKeyDictionary()


def _eta_map(ctx: BridgeContext) -> dict[tuple[int, int], tuple[float, bool]]:
    with _ETA_LOCK:
        entry = _ETA_CHECKED_BY_CTX.get(ctx)
        if entry is None:
            entry = {}
            _ETA_CHECKED_BY_CTX[ctx] = entry
        return dict(entry)


def mark_standing_save_hub_eta_checked(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    now_wall: float,
    now_mono: float | None = None,
) -> None:
    """Record monotonic check timestamps for currently matured standing-save return ETAs."""
    matured = matured_standing_save_keys(state, ctx.strategy_config, now_wall=now_wall)
    if not matured:
        return
    eff_mono = time.monotonic() if now_mono is None else float(now_mono)
    buf = STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS
    with _ETA_LOCK:
        entry = _ETA_CHECKED_BY_CTX.get(ctx)
        if entry is None:
            entry = {}
            _ETA_CHECKED_BY_CTX[ctx] = entry
        for pid, eta_key, eta_ts in matured:
            entry[(pid, eta_key)] = (eff_mono, now_wall >= eta_ts + buf)
        if len(entry) > 64:
            cutoff = eff_mono - (STANDING_SAVE_HUB_RECHECK_COOLDOWN_SECONDS * 20.0)
            for k in [key for key, (m_ts, _) in entry.items() if m_ts < cutoff]:
                entry.pop(k, None)


def should_run_standing_save_hub_read(
    ctx: BridgeContext,
    *,
    now_mono: float,
    now_wall: float | None = None,
    state_override: GameState | None = None,
) -> bool:
    """Return True when a matured standing-save return ETA warrants a 1-page Hub overview read first."""
    st = state_override if state_override is not None else ctx.last_state
    if st is None or ctx.last_snapshot_at < 0.0 or not ctx.last_home_fetched or ctx.last_home_at is None:
        return False
    if has_active_hostile_attack(st) or is_stale_resume_observe_only(ctx):
        return False
    eff_wall = resolve_bridge_now_wall(ctx, st, now_wall)
    return has_matured_standing_save_return(
        st,
        ctx.strategy_config,
        now_wall=eff_wall,
        checked_etas=_eta_map(ctx),
        now_mono=now_mono,
    )


def standing_save_hub_cache_miss_due(
    ctx: BridgeContext,
    cached_state: GameState,
    *,
    wall_now: float,
    now_mono: float,
) -> bool:
    """Return True when cached state holds a matured standing-save return needing a 1-page Hub read."""
    return should_run_standing_save_hub_read(
        ctx,
        now_mono=now_mono,
        now_wall=wall_now,
        state_override=cached_state,
    )


def has_cache_blocking_matured_fleet_or_save(
    ctx: BridgeContext,
    cached_state: GameState,
    *,
    wall_now: float,
    now_mono: float,
) -> bool:
    """Return True when cached state has a matured fleet queue or a due standing-save Hub check."""
    use_hub_standing = standing_save_enabled_in_config(ctx.strategy_config) and not has_active_hostile_attack(
        cached_state
    )
    matured_fleet = (
        has_matured_non_standing_fleet_queue(cached_state, now_wall=wall_now)
        if use_hub_standing
        else has_matured_fleet_queue(cached_state, now_wall=wall_now)
    )
    return matured_fleet or standing_save_hub_cache_miss_due(ctx, cached_state, wall_now=wall_now, now_mono=now_mono)


def run_standing_save_hub_overview_fetch_locked(
    ctx: BridgeContext,
    client: GameBrowserClient,
    *,
    record_state_fn: Callable[..., GameState],
) -> GameState:
    """Read ONLY `F_planets` (1 page), update docked `s16`/resources, prune arrived save queue, and publish."""
    prev_state = ctx.last_state
    with timed_state_phase("read_snapshot_s"):
        call_with_optional_priority(client.ensure_in_game, priority="interactive")
        raw_snap = client.read_planets_overview(refresh=True, priority="interactive")
        if not isinstance(raw_snap, GameState):
            raise TypeError(f"Expected GameState from read_planets_overview, got {type(raw_snap).__name__}")
    wall_now = resolve_bridge_now_wall(ctx, raw_snap)
    mark_standing_save_hub_eta_checked(ctx, prev_state, now_wall=wall_now, now_mono=time.monotonic())
    with timed_state_phase("record_state_s"):
        return record_state_fn(
            raw_snap,
            fetched_buildings=False,
            fetched_research=False,
            fetched_shipyard=False,
            fetched_home=False,
            observed_active_planet=False,
            update_snapshot_ts=True,
        )


def try_standing_save_hub_overview_fetch_locked(
    ctx: BridgeContext,
    client: GameBrowserClient,
    *,
    include_home: bool = False,
    include_buildings: bool = False,
    need_research: bool = False,
    need_shipyard: bool = False,
    record_state_fn: Callable[..., GameState],
) -> GameState | None:
    """When only a matured standing-save return triggers a read, run the 1-page `F_planets` Hub check."""
    if include_home or include_buildings or need_research or need_shipyard:
        return None
    if not should_run_standing_save_hub_read(ctx, now_mono=time.monotonic()):
        return None
    return run_standing_save_hub_overview_fetch_locked(ctx, client, record_state_fn=record_state_fn)


def fetch_hub_or_full_snapshot_locked(
    ctx: BridgeContext,
    client: GameBrowserClient,
    *,
    include_home: bool,
    include_buildings: bool,
    need_research: bool,
    need_shipyard: bool,
    fast_resume: bool,
    research_planet_id: int | None,
    permit: object,
    read_snapshot_fn: Callable[..., GameState],
    sync_spio_fn: Callable[[GameBrowserClient, GameState, str], int] | None,
    record_state_fn: Callable[..., GameState],
    persist_runtime_fn: Callable[[], None] | None,
    record_full_fn: Callable[..., GameState],
) -> GameState:
    """Run either the 1-page standing-save Hub overview fetch or the full live snapshot + post syncs."""
    hub_st = try_standing_save_hub_overview_fetch_locked(
        ctx,
        client,
        include_home=include_home,
        include_buildings=include_buildings,
        need_research=need_research,
        need_shipyard=need_shipyard,
        record_state_fn=record_state_fn,
    )
    if hub_st is not None:
        return hub_st
    state = read_snapshot_fn(
        client,
        include_buildings=include_buildings,
        include_research=need_research,
        include_shipyard=need_shipyard,
        include_home=include_home,
        return_home=False,
        priority="normal",
        research_planet_id=research_planet_id,
    )
    return record_full_fn(
        ctx,
        client,
        state,
        requested_buildings=include_buildings,
        requested_research=need_research,
        requested_shipyard=need_shipyard,
        include_home=include_home,
        fast_resume=fast_resume,
        permit=permit,
        sync_spio_fn=sync_spio_fn,
        record_state_fn=record_state_fn,
        persist_runtime_fn=persist_runtime_fn,
    )


__all__ = [
    "fetch_hub_or_full_snapshot_locked",
    "has_cache_blocking_matured_fleet_or_save",
    "mark_standing_save_hub_eta_checked",
    "run_standing_save_hub_overview_fetch_locked",
    "should_run_standing_save_hub_read",
    "standing_save_hub_cache_miss_due",
    "try_standing_save_hub_overview_fetch_locked",
]
