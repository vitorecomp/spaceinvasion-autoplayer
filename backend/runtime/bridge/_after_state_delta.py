"""Compact after-state delta scope and payload builder for autonomous Commander ticks."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
from contextvars import ContextVar
from dataclasses import asdict

from backend.core.hostile_fast import is_p0_escape_action
from backend.core.model import FLEET_SLOTS_FILLED_KEY, GameState, PlannedAction
from backend.planner.heuristics._fleet_slot_limits import FLEET_SLOT_LIMITS_KEY
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import sanitize_finite_json, sanitize_json_dict
from backend.runtime.bridge._ledgers_fleet import observed_fleet_slot_limits, observed_fleet_slots_filled_map

_BOT_COMPACT_STATE: ContextVar[bool] = ContextVar("si_bot_compact_state", default=False)
_DETAIL_OFFER_KINDS: frozenset[str] = frozenset({"BUILD", "DEMOLISH_BUILDING", "BUILD_SHIP", "CLAIM_TUTORIAL"})


def is_bot_compact_state() -> bool:
    """Return True inside a Commander `POST /command` asking for compact `state_delta`."""
    return bool(_BOT_COMPACT_STATE.get())


@contextlib.contextmanager
def bot_compact_state_scope(enabled: bool = True) -> Iterator[None]:
    """Scope compact execution `state_delta` response (`X-SpaceInvasion-State: delta`)."""
    token = _BOT_COMPACT_STATE.set(bool(enabled))
    try:
        yield
    finally:
        _BOT_COMPACT_STATE.reset(token)


def build_compact_after_state_delta(
    ctx: BridgeContext,
    after_state: GameState,
    action: PlannedAction,
) -> dict[str, object]:
    """Serialize only queues, alerts, slot maps, and per-planet stocks/ships/rates (~2 KB)."""
    detail_offers = action.kind in _DETAIL_OFFER_KINDS
    planets_out: list[dict[str, object]] = []
    for planet in after_state.planets or ():
        entry: dict[str, object] = {
            "planet_id": planet.planet_id,
            "resources": asdict(planet.resources),
            "ships": dict(planet.ships or {}),
            "economy_rates": dict(planet.economy_rates or {}),
        }
        if detail_offers and planet.planet_id == action.planet_id:
            entry["buildings"] = dict(planet.buildings or {})
            entry["building_offers"] = [asdict(o) for o in (planet.building_offers or ())]
            entry["ship_offers"] = [asdict(o) for o in (planet.ship_offers or ())]
        planets_out.append(entry)

    payload: dict[str, object] = {
        "active_planet_id": after_state.active_planet_id,
        "timestamp": after_state.timestamp,
        "active_queues": [asdict(q) for q in (after_state.active_queues or ())],
        "fleet_alerts": [asdict(fa) for fa in (after_state.fleet_alerts or ())],
        "planets": planets_out,
    }
    slots_filled = observed_fleet_slots_filled_map(ctx, after_state)
    if slots_filled:
        payload[FLEET_SLOTS_FILLED_KEY] = slots_filled
    slot_limits = observed_fleet_slot_limits(ctx, after_state)
    if slot_limits:
        payload[FLEET_SLOT_LIMITS_KEY] = {str(k): v for k, v in slot_limits.items()}
    return sanitize_json_dict(payload)


def attach_after_state_payload(
    summary: dict[str, object],
    ctx: BridgeContext,
    after_state: GameState,
    action: PlannedAction,
    *,
    attach_raid_stats_fn: Callable[[GameState], GameState] | None,
) -> None:
    """Attach compact `state_delta` on bot-delta requests, else full serialized `state`."""
    if is_bot_compact_state():
        summary["state_delta"] = build_compact_after_state_delta(ctx, after_state, action)
        return
    use_raid_stats = attach_raid_stats_fn is not None and not is_p0_escape_action(action)
    enriched = (
        attach_raid_stats_fn(after_state) if (use_raid_stats and attach_raid_stats_fn is not None) else after_state
    )
    summary["state"] = sanitize_finite_json(asdict(enriched))


__all__ = [
    "attach_after_state_payload",
    "bot_compact_state_scope",
    "build_compact_after_state_delta",
    "is_bot_compact_state",
]
