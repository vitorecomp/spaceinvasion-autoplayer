"""Preflight system-scan cache, fresh-spy lookup, and debris estimation helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
import math
import re
import time
from typing import TYPE_CHECKING

from backend.combat.cargo import fleet_cargo_capacity
from backend.core import catalog as game_data
from backend.core.coords import normalize_coords, parse_coords
from backend.core.event_rules import RUBBLE_EVENT_PREFIX
from backend.core.galaxy_budget import (
    resolve_recycle_galaxy_hit_price_res,
    should_reject_recycle_by_galaxy_hit_price,
)
from backend.core.model import GameState, PlannedAction, extract_in_flight_recycle_s11_by_coords
from backend.parsing import GalaxySlot
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._event_planets import clear_special_rubble_for_ctx, sync_event_planets_for_ctx
from backend.runtime.bridge._exec_preflight_hostile import resolve_view_price_state_source
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int

if TYPE_CHECKING:
    from backend.runtime.bridge.state_cache import StateCacheService

_COORDS_3_RE = re.compile(r"(\d{1,2}):(\d{1,3}):(\d{1,2})", re.ASCII)


def extract_target_coords(planned: PlannedAction) -> tuple[int, int, int, str] | None:
    tname = game_data.safe_key(planned.target_name) if planned.target_name is not None else ""
    match = _COORDS_3_RE.search(tname)
    if not match:
        return None
    t_gal, t_sys, t_pos = int(match.group(1)), int(match.group(2)), int(match.group(3))
    return t_gal, t_sys, t_pos, f"{t_gal:02d}:{t_sys:03d}:{t_pos:02d}"


def trim_recycle_action_for_live_debris(
    state: GameState, planned: PlannedAction, live_slot: GalaxySlot
) -> PlannedAction:
    """Cap automated `RECYCLE` count to what live debris on `live_slot` actually needs."""
    trimmed, _ = reconcile_recycle_action_for_live_debris(state, planned, live_slot, str(live_slot.coords or ""))
    return trimmed


def reconcile_recycle_action_for_live_debris(
    state: GameState,
    planned: PlannedAction,
    live_slot: GalaxySlot,
    norm_target: str,
    *,
    outbound_s11: int = 0,
) -> tuple[PlannedAction, str | None]:
    """Subtract outbound `s11` from live debris; trim `target_level` or abort when already covered."""
    live_tot = debris_total_from_slot(live_slot)
    if live_tot <= 0:
        return planned, None
    miner_lvl = safe_api_int((state.specs or {}).get("miner", 0), 0)
    per_rec_cap = max(1, fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_lvl))
    rem_tot = live_tot - max(0, int(outbound_s11)) * per_rec_cap
    if rem_tot <= 0:
        return (
            planned,
            f"Aborted: live debris ({live_tot:,} res) at [{norm_target}] is already covered by {outbound_s11} outbound Recycler(s).",
        )
    needed_rec = max(1, math.ceil(rem_tot / per_rec_cap))
    updated = (
        replace(planned, target_level=needed_rec) if safe_api_int(planned.target_level, 0) > needed_rec else planned
    )
    return updated, None


def check_in_flight_recycle_abort_msg(
    ctx: BridgeContext,
    state: GameState,
    cmd: str,
    norm_target: str,
    t_gal: int,
    t_sys: int,
) -> tuple[str | None, int]:
    """Return `(abort_msg, outbound_s11)` when automated `RECYCLE` duplicates sufficient in-flight ships."""
    if cmd == "recycle":
        return None, 0
    outbound_s11 = extract_in_flight_recycle_s11_by_coords(state, outbound_only=True).get(norm_target, 0)
    if outbound_s11 == 0:
        return None, 0
    if outbound_s11 < 0:
        return f"Aborted: Recyclers are already in transit to [{norm_target}].", 0
    miner_lvl = safe_api_int((state.specs or {}).get("miner", 0), 0)
    per_rec_cap = max(1, fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_lvl))
    known_tot = lookup_known_debris_total(ctx, state, norm_target, t_gal, t_sys)
    if known_tot <= 0 or known_tot <= outbound_s11 * per_rec_cap:
        return f"Aborted: Recyclers ({outbound_s11}) are already in transit to [{norm_target}].", outbound_s11
    return None, outbound_s11


def _update_cached_system_slot_debris(
    ctx: BridgeContext, t_gal: int, t_sys: int, norm_target: str, live_slot: GalaxySlot | None
) -> None:
    key = (int(t_gal), int(t_sys))
    if (entry := ctx.preflight_galaxy_system_cache.get(key)) is None:
        return
    scan_ts, slots = entry
    new_slots = [
        s
        if normalize_coords(s.coords) != norm_target
        else (
            replace(s, has_debris=False, debris_pig_iron=0, debris_metal=0, debris_kryptonite=0, debris_spice=0)
            if live_slot is None
            else live_slot
        )
        for s in slots
    ]
    ctx.preflight_galaxy_system_cache[key] = (scan_ts, tuple(new_slots))


def _strip_target_debris_rows(rows: Sequence[Mapping[str, object]], norm_target: str) -> tuple[dict[str, object], ...]:
    out: list[dict[str, object]] = []
    for raw in rows:
        if not isinstance(raw, Mapping):
            continue
        item = dict(raw)
        if normalize_coords(str(item.get("coords") or item.get("target_coords") or "")) == norm_target:
            item["has_debris"] = False
            for k in ("debris_total", "debris_pig_iron", "debris_metal", "debris_kryptonite", "debris_spice"):
                if k in item:
                    item[k] = 0
        out.append(item)
    return tuple(out)


def clear_debris_in_runtime_caches(
    ctx: BridgeContext,
    state_cache: StateCacheService | None,
    state: GameState,
    norm_target: str,
    t_gal: int,
    t_sys: int,
) -> None:
    """Clear stale debris across DB, meta cache, system cache, `raid_targets(limit=None)`, and `last_state`."""
    if ctx.db is not None:
        ctx.db.set_target_debris(norm_target, False)
    ctx.galaxy_debris_amounts.pop(norm_target, None)
    clear_special_rubble_for_ctx(ctx, norm_target)
    _update_cached_system_slot_debris(ctx, t_gal, t_sys, norm_target, None)
    if state_cache is not None:
        state_cache.refresh_raid_targets_locked(limit=None, state_override=state)
    ctx.raid_targets = _strip_target_debris_rows(ctx.raid_targets, norm_target)
    if ctx.last_state is not None:
        ctx.last_state = replace(
            ctx.last_state, raid_targets=_strip_target_debris_rows(ctx.last_state.raid_targets, norm_target)
        )
    ctx.dash_ag_cache_json = None


def sync_live_debris_slot_to_runtime(
    ctx: BridgeContext, norm_target: str, t_gal: int, t_sys: int, live_slot: GalaxySlot, *, from_cache: bool = False
) -> None:
    """Update runtime debris amount caches immediately after reading a live galaxy slot."""
    p, m = max(0, int(live_slot.debris_pig_iron)), max(0, int(live_slot.debris_metal))
    k, s = max(0, int(live_slot.debris_kryptonite)), max(0, int(live_slot.debris_spice))
    if p + m + k + s > 0:
        ctx.galaxy_debris_amounts[norm_target] = {"pig_iron": p, "metal": m, "kryptonite": k, "spice": s}
    if not from_cache:
        sync_event_planets_for_ctx(ctx, (live_slot,))
    _update_cached_system_slot_debris(ctx, t_gal, t_sys, norm_target, live_slot)


def _debris_total_from_mapping(row: Mapping[str, object]) -> int:
    raw_deb = row.get("debris")
    if isinstance(raw_deb, Mapping):
        tot = sum(max(0, safe_api_int(raw_deb.get(k), 0)) for k in ("pig_iron", "metal", "kryptonite", "spice"))
        if tot > 0:
            return tot
    tot_field = safe_api_int(row.get("debris_total"), 0)
    if tot_field > 0:
        return tot_field
    prefixed = sum(
        max(0, safe_api_int(row.get(k), 0))
        for k in ("debris_pig_iron", "debris_metal", "debris_kryptonite", "debris_spice")
    )
    if prefixed > 0:
        return prefixed
    return sum(max(0, safe_api_int(row.get(k), 0)) for k in ("pig_iron", "metal", "kryptonite", "spice"))


def debris_total_from_slot(slot: GalaxySlot) -> int:
    """Return total known debris resources summed across all four types on `slot`."""
    return (
        max(0, int(slot.debris_pig_iron))
        + max(0, int(slot.debris_metal))
        + max(0, int(slot.debris_kryptonite))
        + max(0, int(slot.debris_spice))
    )


def lookup_known_debris_total(
    ctx: BridgeContext,
    state: GameState,
    norm_target: str,
    t_gal: int,
    t_sys: int,
) -> int:
    """Return known total debris resources for `norm_target` across runtime caches, DB state, or `0` if unknown."""
    amt_map = ctx.galaxy_debris_amounts.get(norm_target)
    if isinstance(amt_map, Mapping):
        tot = _debris_total_from_mapping(amt_map)
        if tot > 0:
            return tot
    cached = ctx.preflight_galaxy_system_cache.get((int(t_gal), int(t_sys)))
    if cached is not None:
        for slot in cached[1]:
            if normalize_coords(slot.coords) == norm_target and slot.has_debris:
                tot = debris_total_from_slot(slot)
                if tot > 0:
                    return tot
    for row in (*tuple(state.raid_targets or ()), *tuple(ctx.raid_targets or ())):
        if not isinstance(row, Mapping):
            continue
        rc = normalize_coords(str(row.get("coords") or row.get("target_coords") or ""))
        if rc != norm_target:
            continue
        tot = _debris_total_from_mapping(row)
        if tot > 0:
            return tot
    return 0


def lookup_spacia_latest_spy_ts(ctx: BridgeContext, state: GameState, norm_target: str) -> float:
    """Return newest known spy-report epoch seconds for `norm_target`, or `0.0` when unspied."""
    best_ts = 0.0
    for row in (*tuple(state.raid_targets or ()), *tuple(ctx.raid_targets or ())):
        if not isinstance(row, Mapping):
            continue
        rc = normalize_coords(str(row.get("coords") or row.get("target_coords") or ""))
        if rc != norm_target:
            continue
        best_ts = max(best_ts, safe_api_float(row.get("last_spied_ts"), 0.0), safe_api_float(row.get("spy_ts"), 0.0))
    if ctx.db is not None:
        st_row = ctx.db.get_spy_target_by_coords(norm_target)
        if isinstance(st_row, Mapping):
            best_ts = max(best_ts, safe_api_float(st_row.get("last_spied_ts"), 0.0))
        for rep in ctx.db.get_spy_reports(target_coords=norm_target, limit=3):
            if isinstance(rep, Mapping):
                best_ts = max(best_ts, safe_api_float(rep.get("ts"), 0.0))
    return best_ts


def _slot_from_db_row(ctx: BridgeContext, row: Mapping[str, object]) -> GalaxySlot:
    coords = normalize_coords(str(row.get("coords") or ""))
    amt_map = ctx.galaxy_debris_amounts.get(coords) if coords else None
    ep_map = ctx.event_planets.get(coords) if coords else None
    d_pig = max(0, safe_api_int(amt_map.get("pig_iron"), 0)) if isinstance(amt_map, Mapping) else 0
    d_met = max(0, safe_api_int(amt_map.get("metal"), 0)) if isinstance(amt_map, Mapping) else 0
    d_kry = max(0, safe_api_int(amt_map.get("kryptonite"), 0)) if isinstance(amt_map, Mapping) else 0
    d_spi = max(0, safe_api_int(amt_map.get("spice"), 0)) if isinstance(amt_map, Mapping) else 0
    has_deb = bool(row.get("has_debris"))
    return GalaxySlot(
        coords=coords or str(row.get("coords") or ""),
        position=safe_api_int(row.get("position"), 1),
        name=str(row.get("planet_name") or ""),
        owner=str(row.get("owner") or ""),
        status_color=str(row.get("status_color") or "free"),
        has_debris=has_deb,
        is_spacia=bool(row.get("is_spacia")),
        debris_pig_iron=d_pig,
        debris_metal=d_met,
        debris_kryptonite=d_kry,
        debris_spice=d_spi,
        is_event_planet=bool(ep_map.get("is_event_planet", False)) if isinstance(ep_map, Mapping) else False,
        event_planet_image=str(ep_map.get("image") or "") if isinstance(ep_map, Mapping) else "",
        is_special_rubble=bool(has_deb and ep_map.get("is_special_rubble", False))
        if isinstance(ep_map, Mapping)
        else False,
    )


def lookup_cached_system_slot(
    ctx: BridgeContext,
    t_gal: int,
    t_sys: int,
    norm_target: str,
    *,
    max_age_seconds: float,
    now_ts: float,
) -> tuple[bool, GalaxySlot | None]:
    """Return `(cache_hit, slot)` for `(t_gal, t_sys)` when scanned within `max_age_seconds`."""
    key = (int(t_gal), int(t_sys))
    entry = ctx.preflight_galaxy_system_cache.get(key)
    if entry is not None:
        scan_ts, slots = entry
        if slots and 0.0 <= (now_ts - float(scan_ts)) <= max_age_seconds:
            return True, next((s for s in slots if normalize_coords(s.coords) == norm_target), None)

    if ctx.db is not None:
        rows = ctx.db.get_galaxy_slots(galaxy=key[0], system=key[1], limit=20)
        if rows:
            max_ts = max((safe_api_float(r.get("last_scanned_ts"), 0.0) for r in rows), default=0.0)
            if max_ts > 0.0 and 0.0 <= (now_ts - max_ts) <= max_age_seconds:
                cached_slots = tuple(_slot_from_db_row(ctx, r) for r in rows)
                matched = next((s for s in cached_slots if normalize_coords(s.coords) == norm_target), None)
                if matched is not None or len(cached_slots) >= 16:
                    ctx.preflight_galaxy_system_cache[key] = (max_ts, cached_slots)
                    return True, matched
    return False, None


def check_recycle_hit_price_abort_msg(
    ctx: BridgeContext,
    state: GameState,
    planned: PlannedAction,
    norm_target: str,
    t_gal: int,
    t_sys: int,
    *,
    now_ts: float,
) -> str | None:
    """Return a hold message when non-event/non-tutorial RECYCLE falls below the galaxy-hit price gate."""
    vp_src = resolve_view_price_state_source(ctx, state)
    hit_enabled, hit_price_res, is_night = resolve_recycle_galaxy_hit_price_res(
        ctx.strategy_config, now_ts=now_ts, state_or_stats=vp_src
    )
    is_event_recycle = game_data.safe_key(planned.reason).startswith(RUBBLE_EVENT_PREFIX)
    is_tut_recycle = bool(state.tutorial is not None and not state.tutorial.can_complete)
    known_debris = lookup_known_debris_total(ctx, state, norm_target, t_gal, t_sys)
    if not should_reject_recycle_by_galaxy_hit_price(
        known_debris=known_debris,
        exp_rubble=None,
        hit_price_res=hit_price_res,
        is_night=is_night,
        is_event=is_event_recycle,
        is_tutorial=is_tut_recycle,
        enabled=hit_enabled,
    ):
        return None
    mode_label = "night quiet-hours" if is_night else "day"
    price_i = round(hit_price_res)
    detail = (
        f"unmeasured debris held at night (view-price: {price_i:,} res)"
        if known_debris <= 0
        else f"view-price: {known_debris:,} < {price_i:,} res"
    )
    return f"Held: RECYCLE [{norm_target}] skipped by {mode_label} galaxy-hit price gate ({detail})."


def cache_single_system_slots(
    ctx: BridgeContext, gal_slots: Sequence[GalaxySlot], *, now_ts: float | None = None
) -> None:
    """Populate `preflight_galaxy_system_cache` when `gal_slots` represents a single complete system."""
    sys_pairs: set[tuple[int, int]] = set()
    for slot in gal_slots:
        parsed = parse_coords(slot.coords)
        if parsed is not None:
            sys_pairs.add(parsed.sector())
    if len(sys_pairs) == 1:
        ts_val = round(float(now_ts) if now_ts is not None else time.time(), 3)
        ctx.preflight_galaxy_system_cache[next(iter(sys_pairs))] = (ts_val, tuple(gal_slots))


def lookup_attack_target_row(ctx: BridgeContext, t_coords: str) -> Mapping[str, object]:
    """Return known target metadata mapping for `t_coords` across cache and DB."""

    def _find(rows: Sequence[Mapping[str, object]]) -> Mapping[str, object] | None:
        return next(
            (r for r in rows if normalize_coords(str(r.get("coords") or r.get("target_coords") or "")) == t_coords),
            None,
        )

    target_row = _find(ctx.raid_targets or ())
    if target_row is None and ctx.db is not None:
        target_row = ctx.db.get_spy_target_by_coords(t_coords) or _find(ctx.db.get_spy_targets(limit=200))
    return target_row or {}


__all__ = [
    "cache_single_system_slots",
    "check_in_flight_recycle_abort_msg",
    "check_recycle_hit_price_abort_msg",
    "clear_debris_in_runtime_caches",
    "debris_total_from_slot",
    "extract_target_coords",
    "lookup_attack_target_row",
    "lookup_cached_system_slot",
    "lookup_known_debris_total",
    "lookup_spacia_latest_spy_ts",
    "reconcile_recycle_action_for_live_debris",
    "sync_live_debris_slot_to_runtime",
    "trim_recycle_action_for_live_debris",
]
