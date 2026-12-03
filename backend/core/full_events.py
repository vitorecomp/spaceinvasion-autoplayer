"""Canonical stdlib-only fleet event classifiers and Full Events priority helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Any, cast

from backend.core.catch_up_value import is_blast_furnace_on_throttle
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.colony_escape_reserve import is_p1_colony_escape_reserve_station
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.event_rules import (
    EVENT_RUBBLEFIELDS,
    EVENT_TREASURE_CHESTS,
    active_event_from_calendar,
    extract_special_events,
    is_rubble_event_action,
)
from backend.core.hub_slot_pricing import priced_action_rph
from backend.core.standing_save import is_standing_save_action

FULL_EVENTS_HOLD_MARKER: str = "full events mode reserves this slot for event fleets"
_CHRISTMAS_ACTIVE_MAX_AGE_SECONDS: float = 14.0 * 86400.0
_NON_FLEET_SPECIAL_EVENT_TOKENS: tuple[str, ...] = ("pioneer_path", "pioneer path", "mebula")
_ACTIVE_GIFT_O_MAT_STATES: frozenset[str] = frozenset({"running", "ready", "idle"})
_DIRECT_EVENT_KINDS: frozenset[str] = frozenset(
    {"ALIEN_ATTACK", "ALIEN_PROBE", "TREASURE_HUNT", "SANTA_FLIGHT", "EVENT_FLIGHT"}
)
_TREASURE_TEXT_KINDS: frozenset[str] = frozenset({"SPY", "RECYCLE", "ATTACK", "EXPEDITION", "TREASURE_HUNT"})
_SPECIAL_TEXT_KINDS: frozenset[str] = frozenset(
    {"ATTACK", "RECYCLE", "SPY", "EXPEDITION", "SANTA_FLIGHT", "TREASURE_HUNT", "EVENT_FLIGHT"}
)
_PROTECTED_KINDS: frozenset[str] = frozenset({"ALERT_HOSTILE", "ESCAPE_FLIGHT", "RECALL_FLEET"})

_SPACIA_WORD_RE = re.compile(r"\bspacia\b", re.IGNORECASE | re.ASCII)
_TREASURE_HUNT_RE = re.compile(
    r"\b(?:treasure\s*(?:hunt|chests?)|schatztruhen?|treasure_chests)\b",
    re.IGNORECASE | re.ASCII,
)
_TREASURE_WEEK_SLOT_RE = re.compile(r"\b(?:treasure|chests?|truhen?)\b", re.IGNORECASE | re.ASCII)
_SPECIAL_EVENT_FLEET_RE = re.compile(
    r"\b(?:santa|gift\s+planet|christmas|xmas|weihnacht\w*|grumpel|easter|halloween|"
    r"treasure\s*(?:hunt|chests?)|schatztruhen?|geschenk\w*|event\s+planet|special\s+event)\b",
    re.IGNORECASE | re.ASCII,
)


def format_full_events_hold_tag(used: int, total: int) -> str:
    """Return canonical `[Hold: ...]` tag reserving a slot for event fleets."""
    return (
        f"[Hold: Full Events mode reserves this slot for event fleets "
        f"({max(0, int(used))}/{max(0, int(total))} fleets in flight)]"
    )


def _extract_raid_stats_map(state_or_stats: object) -> Mapping[str, object]:
    if state_or_stats is None:
        return {}
    rs_obj = getattr(state_or_stats, "raid_stats", state_or_stats)
    if isinstance(rs_obj, Mapping) and isinstance(rs_obj.get("raid_stats"), Mapping):
        rs_obj = rs_obj["raid_stats"]
    return rs_obj if isinstance(rs_obj, Mapping) else {}


def _is_recent_ts(ts: float, now_ts: float | None) -> bool:
    if ts <= 0.0:
        return False
    if now_ts is None or now_ts <= 0.0:
        return True
    return (float(now_ts) - ts) <= _CHRISTMAS_ACTIVE_MAX_AGE_SECONDS


def has_active_fleet_special_event(state_or_stats: object, *, now_ts: float | None = None) -> bool:
    """Return True when a fleet-dependent special/seasonal event (e.g. Christmas) is currently active."""
    rs = _extract_raid_stats_map(state_or_stats)
    if not rs:
        return False
    eff_now = float(now_ts) if (now_ts is not None and float(now_ts) > 0.0) else None
    raw_xmas = rs.get("christmas_event")
    if not isinstance(raw_xmas, Mapping):
        raw_xmas = rs.get("christmas_event_state")
    if not isinstance(raw_xmas, Mapping) and ("gifts_seen_ts" in rs or "gift_o_mat" in rs or "treasure_hunt" in rs):
        raw_xmas = rs
    if isinstance(raw_xmas, Mapping):
        gifts_seen_ts = coerce_finite_float(raw_xmas.get("gifts_seen_ts"), 0.0)
        if _is_recent_ts(gifts_seen_ts, eff_now):
            return True
        gom = raw_xmas.get("gift_o_mat")
        shop_ts = coerce_finite_float(raw_xmas.get("shop_last_seen_ts"), 0.0)
        gom_st = str(gom.get("state") or "").strip().lower() if isinstance(gom, Mapping) else ""
        if gom_st in _ACTIVE_GIFT_O_MAT_STATES and (
            (gom_st in ("running", "ready") and shop_ts <= 0.0) or _is_recent_ts(shop_ts, eff_now)
        ):
            return True
        th = raw_xmas.get("treasure_hunt")
        if isinstance(th, Mapping) and coerce_int(th.get("weekly_max"), 0) > 0:
            latest_ts = max(gifts_seen_ts, shop_ts)
            if latest_ts <= 0.0 or _is_recent_ts(latest_ts, eff_now):
                return True
    entries: list[Mapping[str, object]] = []
    cal = rs.get("event_calendar")
    if isinstance(cal, Mapping):
        entries.extend(extract_special_events(cal, now_ts=eff_now))
    raw_se = rs.get("special_events")
    if isinstance(raw_se, Sequence) and not isinstance(raw_se, (str, bytes, bytearray)):
        entries.extend(item for item in raw_se if isinstance(item, Mapping))
    for entry in entries:
        if not bool(entry.get("active")):
            continue
        blob = f"{entry.get('id') or ''} {entry.get('key') or ''} {entry.get('name') or ''}".lower()
        if any(tok in blob for tok in _NON_FLEET_SPECIAL_EVENT_TOKENS):
            continue
        return True
    return False


def is_recycle_event_active(
    state_or_stats: object,
    config: object | None = None,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True when `RECYCLE` flights earn event progress (`EVENT_RUBBLEFIELDS` or active fleet special event)."""
    if state_or_stats is None:
        return False
    rs = _extract_raid_stats_map(state_or_stats)
    cal_enabled = bool(getattr(config, "event_calendar_enabled", True)) if config is not None else True
    if (
        cal_enabled
        and active_event_from_calendar(rs.get("event_calendar"), now_ts=now_ts).get("slug") == EVENT_RUBBLEFIELDS
    ):
        return True
    return has_active_fleet_special_event(state_or_stats, now_ts=now_ts)


def is_spacia_action(action: object, *, state: object | None = None) -> bool:
    """Return True when `action` is an `ATTACK` or `SPY` targeting a Spacia planet."""
    kind = str(getattr(action, "kind", "") or "").strip().upper()
    if kind not in ("ATTACK", "SPY"):
        return False
    tname = str(getattr(action, "target_name", "") or "")
    rsn = str(getattr(action, "reason", "") or "")
    if _SPACIA_WORD_RE.search(tname) is not None or _SPACIA_WORD_RE.search(rsn) is not None:
        return True
    if state is not None:
        coords = extract_coords_from_text(tname) or extract_coords_from_text(rsn)
        if coords:
            raw_targets = getattr(state, "raid_targets", None)
            if isinstance(raw_targets, Sequence) and not isinstance(raw_targets, (str, bytes, bytearray)):
                for row in raw_targets:
                    if not isinstance(row, Mapping):
                        continue
                    rc = normalize_coords(str(row.get("coords") or row.get("target_coords") or ""))
                    if rc == coords and (
                        bool(row.get("is_spacia")) or str(row.get("owner") or "").strip().lower() == "spacia"
                    ):
                        return True
    return False


def is_treasure_hunt_action(
    action: object,
    *,
    state: object | None = None,
    config: object | None = None,
    now_ts: float | None = None,
) -> bool:
    """Return True when `action` is a Treasure Chests / Treasure Hunt event mission."""
    kind = str(getattr(action, "kind", "") or "").strip().upper()
    if kind == "TREASURE_HUNT":
        return True
    if kind not in _TREASURE_TEXT_KINDS:
        return False
    blob = f"{getattr(action, 'target_name', '') or ''} {getattr(action, 'reason', '') or ''}"
    if _TREASURE_HUNT_RE.search(blob) is not None:
        return True
    if state is not None and kind in ("RECYCLE", "SPY"):
        cal_enabled = bool(getattr(config, "event_calendar_enabled", True)) if config is not None else True
        rs = _extract_raid_stats_map(state)
        if (
            cal_enabled
            and active_event_from_calendar(rs.get("event_calendar"), now_ts=now_ts).get("slug") == EVENT_TREASURE_CHESTS
            and _TREASURE_WEEK_SLOT_RE.search(blob) is not None
        ):
            return True
    return False


def is_special_event_fleet_action(action: object) -> bool:
    """Return True when a fleet mission carries seasonal/special-event markers (word-boundary matched)."""
    kind = str(getattr(action, "kind", "") or "").strip().upper()
    if kind in ("SANTA_FLIGHT", "TREASURE_HUNT", "EVENT_FLIGHT"):
        return True
    if kind not in _SPECIAL_TEXT_KINDS:
        return False
    blob = f"{getattr(action, 'target_name', '') or ''} {getattr(action, 'reason', '') or ''}"
    return _SPECIAL_EVENT_FLEET_RE.search(blob) is not None


def is_recycle_event_action(
    action: object,
    *,
    state: object | None = None,
    config: object | None = None,
    now_ts: float | None = None,
) -> bool:
    """Return True when `RECYCLE` is prioritized for Rubblefields week or an active fleet special event."""
    if is_rubble_event_action(action):
        return True
    if str(getattr(action, "kind", "") or "").strip().upper() != "RECYCLE":
        return False
    return is_recycle_event_active(state, config, now_ts=now_ts)


def is_full_events_priority_action(
    action: object,
    *,
    state: object | None = None,
    config: object | None = None,
    now_ts: float | None = None,
) -> bool:
    """Return True for any fleet-dependent weekly or seasonal/special event mission."""
    kind = str(getattr(action, "kind", "") or "").strip().upper()
    if kind in _DIRECT_EVENT_KINDS:
        return True
    if is_spacia_action(action, state=state):
        return True
    if is_treasure_hunt_action(action, state=state, config=config, now_ts=now_ts):
        return True
    if is_special_event_fleet_action(action):
        return True
    return is_recycle_event_action(action, state=state, config=config, now_ts=now_ts)


def is_protected_from_full_events_hold(action: object) -> bool:
    """Return True for safety actions (`P0`, standing saves, colony escape reserve) never held by Full Events."""
    if str(getattr(action, "priority", "") or "").strip().upper() == "P0":
        return True
    if str(getattr(action, "kind", "") or "").strip().upper() in _PROTECTED_KINDS:
        return True
    if is_standing_save_action(action):
        return True
    return is_p1_colony_escape_reserve_station(cast(Any, action))


def _is_emergency_throttle(action: object) -> bool:
    if is_blast_furnace_on_throttle(action):
        return True
    if str(getattr(action, "kind", "") or "").strip().upper() != "THROTTLE_BUILDING":
        return False
    rsn_l = str(getattr(action, "reason", "") or "").lower()
    return "negative energy" in rsn_l or "metal storage full" in rsn_l or "metal overflow cleared" in rsn_l


def full_events_sort_override(
    action: object,
    *,
    state: object | None = None,
    config: object | None = None,
    now_ts: float | None = None,
) -> tuple[int, int, tuple[int, int]] | None:
    """Return `(1, 0, subrank)` placing protected P1 then ready event fleets ahead of normal P1/P2 work."""
    prio = str(getattr(action, "priority", "") or "").strip().upper()
    if prio == "P0" or not bool(getattr(action, "executable_now", False)):
        return None
    kind = str(getattr(action, "kind", "") or "").strip().upper()
    if _is_emergency_throttle(action):
        return (1, 0, (-2, 0))
    if prio == "P1" and kind in ("ESCAPE_FLIGHT", "RECALL_FLEET", "CLAIM_TUTORIAL"):
        return (1, 0, (-2, 1))
    if is_p1_colony_escape_reserve_station(cast(Any, action)):
        return (1, 0, (-2, 2))
    if is_full_events_priority_action(action, state=state, config=config, now_ts=now_ts):
        rph_i = min(1_000_000_000, max(0, round(priced_action_rph(cast(Any, action), state=state))))
        if kind in ("EVENT_FLIGHT", "SANTA_FLIGHT", "TREASURE_HUNT"):
            return (1, 0, (-1, -3_000_000_000))
        if "special event rubble:" in str(getattr(action, "reason", "") or "").lower():
            return (1, 0, (-1, -1_500_000_000 - rph_i))
        return (1, 0, (-1, -rph_i))
    return None


def full_events_heuristic_pick_group(action: object, *, state: object | None = None) -> int:
    """Return stable priority bucket (`0` protected/emergency, `1` ready event fleet, `2` other) for Commander picks."""
    if is_protected_from_full_events_hold(action) or _is_emergency_throttle(action):
        return 0
    if is_full_events_priority_action(action, state=state):
        return 1
    return 2


__all__ = [
    "FULL_EVENTS_HOLD_MARKER",
    "format_full_events_hold_tag",
    "full_events_heuristic_pick_group",
    "full_events_sort_override",
    "has_active_fleet_special_event",
    "is_full_events_priority_action",
    "is_protected_from_full_events_hold",
    "is_recycle_event_action",
    "is_recycle_event_active",
    "is_spacia_action",
    "is_special_event_fleet_action",
    "is_treasure_hunt_action",
]
