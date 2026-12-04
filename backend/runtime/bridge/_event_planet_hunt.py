"""Shared Full-Events Event Planet hunt predicates and home-sweep staleness cap."""

from __future__ import annotations

from collections.abc import Mapping

from backend.core.event_rules import EVENT_TREASURE_CHESTS, active_event_from_calendar
from backend.core.full_events import has_active_fleet_special_event
from backend.core.model import GameState
from backend.core.treasure_chests_rules import resolve_treasure_chests_event_state
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._event_planets import count_ready_event_planets_for_ctx
from backend.runtime.bridge._sweep_format import sweep_view_price_source

EVENT_PLANET_HUNT_READY_THRESHOLD: int = 5
EVENT_PLANET_HUNT_HOME_MAX_AGE_MINUTES: int = 360


def _extract_event_calendar(src: object) -> Mapping[str, object] | None:
    if isinstance(src, GameState):
        rs = src.raid_stats
        cal = rs.get("event_calendar") if isinstance(rs, Mapping) else None
        return cal if isinstance(cal, Mapping) else None
    if isinstance(src, Mapping):
        raw_rs = src.get("raid_stats")
        rs_map = raw_rs if isinstance(raw_rs, Mapping) else src
        cal = rs_map.get("event_calendar")
        return cal if isinstance(cal, Mapping) else None
    return None


def is_event_planet_hunt_active(ctx: BridgeContext, *, now_ts: float | None = None) -> bool:
    """Return True when Full Events mode is on or Treasure Chests Space Pass chests remain needed."""
    src = sweep_view_price_source(ctx)
    tc_state = resolve_treasure_chests_event_state(src, ctx.strategy_config, now_ts=now_ts)
    if bool(tc_state.get("needs_space_pass_chests")):
        return True
    if not bool(ctx.strategy_config.full_events_mode):
        return False
    if has_active_fleet_special_event(src, now_ts=now_ts):
        return True
    ev_cal = _extract_event_calendar(src)
    return active_event_from_calendar(ev_cal, now_ts=now_ts).get("slug") == EVENT_TREASURE_CHESTS


def is_event_planet_hunt_debris_bypass(ctx: BridgeContext, *, now_ts: float | None = None) -> bool:
    """Return True when Event Planet hunting is active with fewer than 5 ready event planets."""
    return (
        is_event_planet_hunt_active(ctx, now_ts=now_ts)
        and count_ready_event_planets_for_ctx(ctx, now_ts=now_ts) < EVENT_PLANET_HUNT_READY_THRESHOLD
    )


__all__ = [
    "EVENT_PLANET_HUNT_HOME_MAX_AGE_MINUTES",
    "EVENT_PLANET_HUNT_READY_THRESHOLD",
    "is_event_planet_hunt_active",
    "is_event_planet_hunt_debris_bypass",
]
