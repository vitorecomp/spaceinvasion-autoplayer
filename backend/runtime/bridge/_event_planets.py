"""Bridge runtime state, DB meta sync, cooldown tracking, and summaries for Event Planets & special rubble."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import time
from typing import Protocol, runtime_checkable

from backend.core.coercion import coerce_finite_float
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.flight_math import estimate_fleet_flight_seconds
from backend.core.model import GameState
from backend.db.repos._event_planets_sync import EVENT_PLANET_PRUNE_AGE_SECONDS, EVENT_PLANETS_META_KEY
from backend.parsing.models import GalaxySlot
from backend.planner.heuristics._fleet_event_flights import extract_in_flight_event_flight_coords
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._context_init import BridgeConstants
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_float, safe_api_int
from backend.session.executor import ExecutionResult

_LOGGER = logging.getLogger(__name__)
EVENT_FLIGHT_DEFAULT_COOLDOWN_S: float = 300.0
EVENT_FLIGHT_ALREADY_VISITED_COOLDOWN_S: float = 21600.0
_ALREADY_VISITED_MARKERS: tuple[str, ...] = (
    "already",
    "visited",
    "limit",
    "once",
    "bereits",
    "besucht",
    "einmal",
    "nicht mehr anfliegen",
    "bereits angeflogen",
    "nicht mehr",
)
_GONE_MARKERS: tuple[str, ...] = ("not an event", "event planet gone", "no event planet", "kein eventplanet")


def _normalize_event_entry(raw: object, *, now_ts: float) -> dict[str, object] | None:
    if not isinstance(raw, Mapping):
        return None
    is_ev = bool(raw.get("is_event_planet", False))
    is_sp = bool(raw.get("is_special_rubble", False))
    if not (is_ev or is_sp):
        return None
    last_seen = safe_api_float(raw.get("last_seen_ts"), 0.0)
    if last_seen > 0.0 and (now_ts - last_seen) > EVENT_PLANET_PRUNE_AGE_SECONDS:
        return None
    return {
        "is_event_planet": is_ev,
        "image": bounded_api_str(raw.get("image") or "", default="")[:128],
        "is_special_rubble": is_sp,
        "last_seen_ts": round(last_seen, 3),
        "last_launched_ts": round(safe_api_float(raw.get("last_launched_ts"), 0.0), 3),
        "cooldown_until_ts": round(safe_api_float(raw.get("cooldown_until_ts"), 0.0), 3),
    }


def load_event_planets_meta(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, dict[str, object]]:
    """Load and prune persisted `meta['event_planets_state']` into a normalized map."""
    if ctx.db is None:
        return {}
    eff_now = float(now_ts) if now_ts is not None and now_ts > 0.0 else time.time()
    try:
        raw = ctx.db.load_meta_json(EVENT_PLANETS_META_KEY)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to load event_planets_state meta", exc_info=True)
        return {}
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, dict[str, object]] = {}
    for k, v in raw.items():
        nc = normalize_coords(str(k or ""))
        if not nc:
            continue
        norm = _normalize_event_entry(v, now_ts=eff_now)
        if norm is not None:
            out[nc] = norm
    return out


def save_event_planets_meta(ctx: BridgeContext, *, now_ts: float | None = None) -> None:
    """Prune stale entries from `ctx.event_planets` and persist to `meta['event_planets_state']`."""
    eff_now = float(now_ts) if now_ts is not None and now_ts > 0.0 else time.time()
    cleaned: dict[str, dict[str, object]] = {}
    for k, v in list(ctx.event_planets.items()):
        nc = normalize_coords(str(k or ""))
        if not nc:
            continue
        norm = _normalize_event_entry(v, now_ts=eff_now)
        if norm is not None:
            cleaned[nc] = norm
    ctx.event_planets = cleaned
    if ctx.db is not None:
        try:
            ctx.db.save_meta_json(EVENT_PLANETS_META_KEY, dict(cleaned), ts=eff_now)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to persist event_planets_state meta", exc_info=True)


def sync_event_planets_for_ctx(
    ctx: BridgeContext,
    slots: Sequence[GalaxySlot],
    *,
    now_ts: float | None = None,
) -> None:
    """Update in-memory `ctx.event_planets` from parsed `GalaxySlot` objects."""
    if not slots:
        return
    eff_now = float(now_ts) if now_ts is not None and now_ts > 0.0 else time.time()
    now_r = round(eff_now, 3)
    for slot in slots:
        nc = normalize_coords(slot.coords or "")
        if not nc:
            continue
        is_ev = bool(slot.is_event_planet)
        is_sp = bool(slot.has_debris and slot.is_special_rubble)
        if is_ev or is_sp:
            prev = ctx.event_planets.get(nc)
            ctx.event_planets[nc] = {
                "is_event_planet": is_ev,
                "image": bounded_api_str(slot.event_planet_image or (prev.get("image") if prev else ""), default="")[
                    :128
                ],
                "is_special_rubble": is_sp,
                "last_seen_ts": now_r,
                "last_launched_ts": round(safe_api_float(prev.get("last_launched_ts"), 0.0), 3) if prev else 0.0,
                "cooldown_until_ts": round(safe_api_float(prev.get("cooldown_until_ts"), 0.0), 3) if prev else 0.0,
            }
        else:
            ctx.event_planets.pop(nc, None)
    cutoff = eff_now - EVENT_PLANET_PRUNE_AGE_SECONDS
    for coord in [k for k, v in ctx.event_planets.items() if safe_api_float(v.get("last_seen_ts"), 0.0) < cutoff]:
        ctx.event_planets.pop(coord, None)


@runtime_checkable
class _HasEventPlanetsProto(Protocol):
    event_planets: dict[str, dict[str, object]]


@runtime_checkable
class _HasDebrisAmountsProto(Protocol):
    galaxy_debris_amounts: Mapping[str, Mapping[str, object]]


@runtime_checkable
class _HasLastStateProto(Protocol):
    last_state: GameState | None


def _event_planets_map(ctx: object) -> dict[str, dict[str, object]]:
    if isinstance(ctx, _HasEventPlanetsProto) and isinstance(ctx.event_planets, dict):
        return ctx.event_planets
    return {}


def _debris_amounts_map(ctx: object) -> Mapping[str, Mapping[str, object]]:
    if isinstance(ctx, _HasDebrisAmountsProto) and isinstance(ctx.galaxy_debris_amounts, Mapping):
        return ctx.galaxy_debris_amounts
    return {}


def _last_state_of(ctx: object) -> GameState | None:
    return ctx.last_state if isinstance(ctx, _HasLastStateProto) else None


def clear_special_rubble_for_ctx(ctx: BridgeContext, coords: str) -> None:
    """Clear `is_special_rubble` in memory when a debris field is cleared."""
    nc = normalize_coords(coords or "")
    ep_map = _event_planets_map(ctx)
    if not nc or nc not in ep_map:
        return
    cur = dict(ep_map[nc])
    if not bool(cur.get("is_event_planet", False)):
        ep_map.pop(nc, None)
    else:
        cur["is_special_rubble"] = False
        ep_map[nc] = cur


def _apply_event_cooldown(
    ctx: BridgeContext,
    nc: str,
    *,
    eff_now: float,
    cooldown_s: float,
    mark_launched: bool = False,
) -> None:
    prev = dict(ctx.event_planets.get(nc) or {})
    prev.setdefault("is_event_planet", True)
    prev.setdefault("image", "")
    prev.setdefault("is_special_rubble", False)
    prev["last_seen_ts"] = round(max(safe_api_float(prev.get("last_seen_ts"), 0.0), eff_now), 3)
    if mark_launched:
        prev["last_launched_ts"] = round(eff_now, 3)
    prev["cooldown_until_ts"] = round(max(safe_api_float(prev.get("cooldown_until_ts"), 0.0), eff_now + cooldown_s), 3)
    ctx.event_planets[nc] = prev
    save_event_planets_meta(ctx, now_ts=eff_now)


def record_event_flight_outcome(
    ctx: BridgeContext,
    state: GameState,
    res: ExecutionResult,
    *,
    now_ts: float | None = None,
) -> None:
    """Update `ctx.event_planets` cooldown or clear target after live `EVENT_FLIGHT` execution."""
    if res.action.kind != "EVENT_FLIGHT" or bool(res.dry_run):
        return
    details = res.details if isinstance(res.details, Mapping) else {}
    raw_tc = str(details.get("target_coords") or "")
    nc = normalize_coords(raw_tc) or normalize_coords(
        extract_coords_from_text(res.action.target_name or "") or extract_coords_from_text(res.action.reason or "")
    )
    if not nc:
        return
    eff_now = float(now_ts) if now_ts is not None and now_ts > 0.0 else time.time()
    err_l = f"{details.get('error') or ''} {res.validation_error or ''} {res.message or ''}".lower()
    target_gone = bool(details.get("target_gone", False))
    still_ev = details.get("target_still_event_planet")
    if target_gone or still_ev is False or any(tok in err_l for tok in _GONE_MARKERS):
        cur = ctx.event_planets.get(nc)
        if cur is not None:
            if bool(cur.get("is_special_rubble", False)):
                updated = dict(cur)
                updated["is_event_planet"] = False
                ctx.event_planets[nc] = updated
            else:
                ctx.event_planets.pop(nc, None)
        save_event_planets_meta(ctx, now_ts=eff_now)
        return

    if res.executed:
        origin_p = next((p for p in (state.planets or ()) if p.planet_id == res.action.planet_id), None)
        orig_c = normalize_coords(str(res.action.planet_coords or (origin_p.coords if origin_p is not None else "")))
        rt_s = 0.0
        if orig_c:
            rt_est = estimate_fleet_flight_seconds(orig_c, nc, {"s10": 1}, researches=state.researches, round_trip=True)
            if rt_est > 0.0:
                rt_s = float(rt_est)
        _apply_event_cooldown(
            ctx, nc, eff_now=eff_now, cooldown_s=max(rt_s + 30.0, EVENT_FLIGHT_DEFAULT_COOLDOWN_S), mark_launched=True
        )
        return

    if any(tok in err_l for tok in _ALREADY_VISITED_MARKERS):
        _apply_event_cooldown(ctx, nc, eff_now=eff_now, cooldown_s=EVENT_FLIGHT_ALREADY_VISITED_COOLDOWN_S)
        return
    if any(marker in err_l for marker in BridgeConstants.FLEET_SLOT_BUSY_MARKERS):
        return
    _apply_event_cooldown(ctx, nc, eff_now=eff_now, cooldown_s=EVENT_FLIGHT_DEFAULT_COOLDOWN_S)


def inject_event_planet_rows(
    ctx: BridgeContext,
    merged: list[dict[str, object]],
    seen_coords: set[str],
    *,
    now_ts: float | None = None,
) -> None:
    """Inject synthetic target rows for active Event Planets (and special rubble) absent from `merged`."""
    ep_map = _event_planets_map(ctx)
    if not ep_map:
        return
    eff_now = float(now_ts) if now_ts is not None and now_ts > 0.0 else time.time()
    deb_all = _debris_amounts_map(ctx)
    for nc, meta in ep_map.items():
        if nc in seen_coords:
            continue
        norm = _normalize_event_entry(meta, now_ts=eff_now)
        if norm is None:
            continue
        is_ev = bool(norm["is_event_planet"])
        is_sp = bool(norm["is_special_rubble"])
        deb_map = deb_all.get(nc) if isinstance(deb_all, Mapping) else None
        has_deb = isinstance(deb_map, Mapping) and (
            safe_api_int(deb_map.get("pig_iron"), 0)
            + safe_api_int(deb_map.get("metal"), 0)
            + safe_api_int(deb_map.get("kryptonite"), 0)
            + safe_api_int(deb_map.get("spice"), 0)
            > 0
        )
        if not is_ev and not (is_sp and has_deb):
            continue
        row: dict[str, object] = {
            "coords": nc,
            "target_coords": nc,
            "owner": "",
            "planet_name": "Event Planet" if is_ev else "",
            "status_color": "free",
            "is_spacia": False,
            "has_debris": has_deb,
            "is_event_planet": is_ev,
            "event_planet_image": norm["image"],
            "is_special_rubble": is_sp and has_deb,
            "event_cooldown_until_ts": norm["cooldown_until_ts"],
            "event_last_seen_ts": norm["last_seen_ts"],
            "last_seen_ts": norm["last_seen_ts"],
        }
        seen_coords.add(nc)
        merged.append(row)


def apply_event_planet_fields_to_item(ctx: BridgeContext, item: dict[str, object], coords: str) -> None:
    """Attach event-planet and special-rubble flags from `ctx.event_planets` onto one raid target row."""
    ep_map = _event_planets_map(ctx)
    if not coords or not ep_map:
        return
    ep = ep_map.get(coords)
    if not isinstance(ep, Mapping):
        return
    item["is_event_planet"] = bool(ep.get("is_event_planet", False))
    item["event_planet_image"] = bounded_api_str(ep.get("image") or "", default="")
    item["is_special_rubble"] = bool(item.get("has_debris", False) and ep.get("is_special_rubble", False))
    item["event_cooldown_until_ts"] = safe_api_float(ep.get("cooldown_until_ts"), 0.0)
    item["event_last_seen_ts"] = safe_api_float(ep.get("last_seen_ts"), 0.0)


def count_ready_event_planets_for_ctx(ctx: BridgeContext, *, now_ts: float | None = None) -> int:
    """Count active non-cooldown, non-in-flight Event Planets tracked in `ctx.event_planets`."""
    ep_map = _event_planets_map(ctx)
    if not ep_map:
        return 0
    eff_now = float(now_ts) if now_ts is not None and now_ts > 0.0 else time.time()
    last_st = _last_state_of(ctx)
    in_flight = extract_in_flight_event_flight_coords(last_st) if last_st is not None else frozenset()
    ready = 0
    for nc, meta in ep_map.items():
        norm = _normalize_event_entry(meta, now_ts=eff_now)
        if norm is None or not bool(norm["is_event_planet"]):
            continue
        if nc in in_flight:
            continue
        if coerce_finite_float(norm.get("cooldown_until_ts"), 0.0) > eff_now:
            continue
        ready += 1
    return ready


def summarize_event_planets_for_ctx(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return read-only telemetry summary of tracked Event Planets and special glowing rubble."""
    ep_map = _event_planets_map(ctx)
    eff_now = float(now_ts) if now_ts is not None and now_ts > 0.0 else time.time()
    last_st = _last_state_of(ctx)
    in_flight = extract_in_flight_event_flight_coords(last_st) if last_st is not None else frozenset()
    active_ev = 0
    ready_ev = 0
    special_rubble = 0
    entries: list[dict[str, object]] = []
    for nc in sorted(ep_map):
        norm = _normalize_event_entry(ep_map[nc], now_ts=eff_now)
        if norm is None:
            continue
        is_ev = bool(norm["is_event_planet"])
        is_sp = bool(norm["is_special_rubble"])
        cd_ts = coerce_finite_float(norm.get("cooldown_until_ts"), 0.0)
        if is_ev:
            active_ev += 1
            if nc not in in_flight and cd_ts <= eff_now:
                ready_ev += 1
        if is_sp:
            special_rubble += 1
        entries.append(
            {
                "coords": nc,
                "is_event_planet": is_ev,
                "image": norm["image"],
                "is_special_rubble": is_sp,
                "in_flight": nc in in_flight,
                "cooldown_until_ts": cd_ts,
                "last_seen_ts": norm["last_seen_ts"],
            }
        )
    return {
        "active_event_planets": active_ev,
        "ready_event_planets": ready_ev,
        "special_rubble_count": special_rubble,
        "entries": entries[:50],
    }


__all__ = [
    "EVENT_FLIGHT_ALREADY_VISITED_COOLDOWN_S",
    "EVENT_FLIGHT_DEFAULT_COOLDOWN_S",
    "apply_event_planet_fields_to_item",
    "clear_special_rubble_for_ctx",
    "count_ready_event_planets_for_ctx",
    "inject_event_planet_rows",
    "load_event_planets_meta",
    "record_event_flight_outcome",
    "save_event_planets_meta",
    "summarize_event_planets_for_ctx",
    "sync_event_planets_for_ctx",
]
