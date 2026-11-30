"""Lightweight execution metadata injector for TRANSPORT, STATION, and ATTACK actions."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Protocol
import weakref

from backend.core.colony_escape_reserve import (
    COLONY_PEAK_MKS_24H_META_KEY,
    COLONY_RESERVE_HUB_RAID_24H_META_KEY,
    COLONY_RESERVE_LEDGER_META_KEY,
)
from backend.core.model import FLEET_SLOTS_FILLED_KEY, GameState, PlannedAction
from backend.planner.heuristics import FLEET_SLOT_LIMITS_KEY
from backend.runtime.bridge._boot_warmup import refresh_state_for_boot_warmup
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._escape_fuel_runtime import attach_escape_fuel_raid_stats
from backend.runtime.bridge._event_calendar import attach_event_rubble_stats
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge._ledgers_fleet import observed_fleet_slot_limits, observed_fleet_slots_filled_map
from backend.runtime.bridge._ledgers_universe import get_universe_status
from backend.runtime.bridge._shipyard_ledger import (
    get_colony_reserve_orders_mem,
    get_shipyard_orders_mem,
    merge_colony_escape_reserve_ledgers,
    merge_shipyard_orders_maps,
)
from backend.runtime.bridge._space_pass import get_space_pass_status


class _RaidStatsHooks(Protocol):
    on_attach_raid_stats: Callable[[GameState], GameState] | None


# Cache `(colony_peak_mks_24h, colony_escape_reserve_orders, colony_escape_hub_raid_24h, shipyard_orders)`
# by `(db.change_token(), minute_bucket)` per BridgeContext.
_RESERVE_META_CACHE: weakref.WeakKeyDictionary[BridgeContext, tuple[object, dict[str, object]]] = (
    weakref.WeakKeyDictionary()
)
_RESERVE_ACTION_KINDS: frozenset[str] = frozenset({"TRANSPORT", "STATION", "ATTACK"})


def _load_db_reserve_bundle(ctx: BridgeContext, *, now_ts: float) -> dict[str, object] | None:
    db = ctx.db
    if db is None:
        return {}
    try:
        db.flush_pending_state_writes()
    except AttributeError:
        pass
    tok = ctx.db_total_changes_token()
    minute_bucket = int(max(0.0, float(now_ts)) // 60.0)
    cache_key = (tok, minute_bucket) if tok is not None else None
    cached = _RESERVE_META_CACHE.get(ctx)
    if cache_key is not None and cached is not None and cached[0] == cache_key:
        return dict(cached[1])
    try:
        get_stats_fn = db.get_colony_escape_reserve_stats
    except AttributeError:
        return None
    raw = get_stats_fn(now=now_ts)
    clean = dict(raw) if isinstance(raw, Mapping) else {}
    if cache_key is not None:
        _RESERVE_META_CACHE[ctx] = (cache_key, clean)
    return dict(clean)


def attach_reserve_exec_metadata(
    ctx: BridgeContext,
    state: GameState,
    *,
    include_transport_rules: bool = True,
    on_attach_raid_stats: Callable[[GameState], GameState] | None = None,
) -> GameState:
    """Attach reserve/shipyard/fleet-slot keys (plus Rubble/fuel/debris for TRANSPORT) cleanly."""
    now_ts = resolve_bridge_now_wall(ctx, state)
    db_bundle = _load_db_reserve_bundle(ctx, now_ts=now_ts)
    if db_bundle is None:
        return on_attach_raid_stats(state) if on_attach_raid_stats is not None else state

    base_rs: dict[str, object] = dict(state.raid_stats) if isinstance(state.raid_stats, Mapping) else {}
    slot_limits = observed_fleet_slot_limits(ctx, state)
    if slot_limits:
        base_rs[FLEET_SLOT_LIMITS_KEY] = slot_limits
    else:
        base_rs.pop(FLEET_SLOT_LIMITS_KEY, None)
    slots_filled = observed_fleet_slots_filled_map(ctx, state)
    if slots_filled:
        base_rs[FLEET_SLOTS_FILLED_KEY] = slots_filled
    else:
        base_rs.pop(FLEET_SLOTS_FILLED_KEY, None)

    for key in (COLONY_PEAK_MKS_24H_META_KEY, COLONY_RESERVE_HUB_RAID_24H_META_KEY):
        if key in db_bundle:
            base_rs[key] = db_bundle[key]
    merged_so = merge_shipyard_orders_maps(
        db_bundle.get("shipyard_orders") if db_bundle else base_rs.get("shipyard_orders"),
        get_shipyard_orders_mem(ctx),
    )
    if merged_so:
        base_rs["shipyard_orders"] = merged_so
    merged_resv = merge_colony_escape_reserve_ledgers(
        db_bundle.get(COLONY_RESERVE_LEDGER_META_KEY) if db_bundle else base_rs.get(COLONY_RESERVE_LEDGER_META_KEY),
        get_colony_reserve_orders_mem(ctx),
    )
    if merged_resv:
        base_rs[COLONY_RESERVE_LEDGER_META_KEY] = merged_resv

    if include_transport_rules:
        attach_escape_fuel_raid_stats(ctx, base_rs, now_ts=now_ts)
        base_rs["universe_status"] = get_universe_status(ctx)
        attach_event_rubble_stats(ctx, base_rs, space_pass_status=get_space_pass_status(ctx), now_ts=now_ts)
        if ctx.galaxy_debris_amounts and "galaxy_debris_amounts" not in base_rs:
            base_rs["galaxy_debris_amounts"] = dict(ctx.galaxy_debris_amounts)
    return replace(state, raid_stats=base_rs)


def attach_transport_exec_metadata(
    ctx: BridgeContext,
    state: GameState,
    *,
    planet_id: int,
) -> GameState:
    """Attach all `raid_stats` keys read by `execute_transport` without scanning full raid history."""
    _ = planet_id
    return attach_reserve_exec_metadata(ctx, state, include_transport_rules=True)


def prepare_execution_state(
    ctx: BridgeContext,
    state: GameState,
    planned: PlannedAction,
    *,
    hooks: _RaidStatsHooks | None = None,
    on_attach_raid_stats: Callable[[GameState], GameState] | None = None,
) -> GameState:
    """Enrich `state` for `planned.kind`: full on ESCAPE_FLIGHT, fast reserve/rubble bundle on fleet moves."""
    attach_fn = hooks.on_attach_raid_stats if hooks is not None else on_attach_raid_stats
    if planned.kind == "ESCAPE_FLIGHT" and attach_fn is not None:
        return attach_fn(state)
    if planned.kind != "ESCAPE_FLIGHT":
        state = refresh_state_for_boot_warmup(ctx, state)
    if planned.kind in _RESERVE_ACTION_KINDS:
        return attach_reserve_exec_metadata(
            ctx,
            state,
            include_transport_rules=(planned.kind == "TRANSPORT"),
            on_attach_raid_stats=attach_fn,
        )
    return state


__all__ = [
    "attach_reserve_exec_metadata",
    "attach_transport_exec_metadata",
    "prepare_execution_state",
]
