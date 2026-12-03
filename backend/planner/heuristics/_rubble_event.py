"""Rubblefields-week value-ranked single-shot full-clear debris selection with Space Pass pace guard."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import math
import re

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import estimate_fleet_flight_seconds, estimate_resource_per_hour
from backend.combat.harvest_floor import (
    MAX_RECYCLE_OUTBOUND_SECONDS,
    RecycleCostGate,
    effective_colony_harvest_floor,
)
from backend.combat.slot_yardstick import SlotYardstickSnapshot
from backend.core._rubble_pace import (
    RUBBLE_EVENT_HIGH_VALUE_MIN,
    RUBBLE_EVENT_SHORT_RT_MAX_SECONDS,
    resolve_rubble_pace_state,
)
from backend.core.config import StrategyConfig
from backend.core.event_rules import find_rubble_space_pass_task, resolve_rubblefields_event_state
from backend.core.model import GameState, PlanetState
from backend.planner.heuristics._common import _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._fleet_context import _DebrisEntry, _FleetContext

_GALAXY_PREFIX_RE = re.compile(r"(\d{1,2}):", re.ASCII)


@dataclass(frozen=True)
class _EventRecycleChoice:
    entry: _DebrisEntry
    planet: PlanetState
    qty: int
    exp_rubble: int
    flight_s: float
    rph: float
    can_exec: bool
    hold_inflight: bool


@dataclass(frozen=True)
class _EventRecycleEntry:
    entry: _DebrisEntry
    nearest_flight_s: float
    candidates: list[_EventRecycleChoice]
    is_valuable: bool = False
    priority_boost: bool = False


def _full_clear_qty(avail_s11: int, known_debris: int, per_rec_cap: int, miner_spec: int) -> int | None:
    if avail_s11 <= 0 or fleet_cargo_capacity({"s11": avail_s11}, miner_spec_level=miner_spec) < known_debris:
        return None
    qty = max(1, min(avail_s11, math.ceil(known_debris / per_rec_cap)))
    while qty < avail_s11 and fleet_cargo_capacity({"s11": qty}, miner_spec_level=miner_spec) < known_debris:
        qty += 1
    return qty


def select_rubblefields_event_choices(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    debris_entries: Sequence[_DebrisEntry],
    *,
    yardstick: SlotYardstickSnapshot | None,
    per_rec_cap: int,
    miner_spec: int,
    cost_gate: RecycleCostGate | None = None,
) -> tuple[dict[str, _EventRecycleEntry], float]:
    """Return `({norm_coords: value-sorted full-clear cands}, sort_anchor_rph)` when Rubblefields goal is open."""
    if ctx.tutorial_recycle_pending or not debris_entries:
        return {}, 0.0
    ev = resolve_rubblefields_event_state(state, cfg, now_ts=ctx.ref_now)
    full_events_override = bool(ev.get("full_events_override", False))
    if not bool(ev.get("active")) and not full_events_override:
        return {}, 0.0
    in_flight_rec = len(getattr(ctx, "in_flight_recycle_coords", ()) or ())
    if full_events_override:
        rem_goal = len(debris_entries)
    else:
        rem_goal = max(0, _safe_strategy_int(ev.get("remaining"), 0) - in_flight_rec)
        max_conc = _safe_strategy_int(ev.get("max_concurrent_slots"), 0)
        if max_conc > 0:
            rem_goal = min(rem_goal, max(0, max_conc - in_flight_rec))
    if rem_goal <= 0:
        return {}, 0.0

    rs = getattr(state, "raid_stats", None) or {}
    sp_status = rs.get("space_pass_status") if isinstance(rs, dict) else None
    sp_task = find_rubble_space_pass_task(sp_status)
    pace = resolve_rubble_pace_state(ev, sp_status, sp_task, in_flight_rec=in_flight_rec, now_ts=ctx.ref_now)
    pace_behind = bool(pace.get("pace_behind", False)) or full_events_override

    best_per_entry: list[tuple[float, float, int, _EventRecycleEntry]] = []
    for entry in debris_entries:
        if entry.known_debris <= 0:
            continue
        is_valuable = entry.known_debris >= RUBBLE_EVENT_HIGH_VALUE_MIN
        cands: list[_EventRecycleChoice] = []
        for rp in ctx.pools.recycler_planets:
            avail_s11 = max(0, _safe_strategy_int(rp.ships.get("s11", 0), 0))
            qty = _full_clear_qty(avail_s11, entry.known_debris, per_rec_cap, miner_spec)
            if qty is None:
                continue
            cap = fleet_cargo_capacity({"s11": qty}, miner_spec_level=miner_spec)
            exp_rubble = min(entry.known_debris, cap)
            flight_s = estimate_fleet_flight_seconds(
                str(rp.coords or ""), entry.norm_coords, {"s11": qty}, researches=state.researches, round_trip=True
            )
            if (flight_s / 2.0) > MAX_RECYCLE_OUTBOUND_SECONDS + 1e-6:
                continue
            if flight_s > 12.0 * 3600.0:
                m_rp = _GALAXY_PREFIX_RE.match(_safe_strategy_str(rp.coords).strip())
                m_tg = _GALAXY_PREFIX_RE.match(entry.norm_coords)
                if m_rp and m_tg and int(m_rp.group(1)) != int(m_tg.group(1)):
                    continue
            if not is_valuable and flight_s > RUBBLE_EVENT_SHORT_RT_MAX_SECONDS + 1e-6:
                continue
            rph = estimate_resource_per_hour(exp_rubble, flight_s)
            if not is_valuable and not pace_behind:
                if cost_gate is not None and cost_gate.rejects(
                    known_debris=entry.known_debris,
                    exp_rubble=exp_rubble,
                    is_event=False,
                    is_tutorial=ctx.tutorial_recycle_pending,
                ):
                    continue
                eff_floor = effective_colony_harvest_floor(cfg, yardstick, rp.planet_id)
                if eff_floor > 0.0 and rph < eff_floor - 1e-6:
                    continue
            can_exec = bool(cfg.allow_raids or cfg.allow_galaxy_scan)
            cands.append(_EventRecycleChoice(entry, rp, qty, exp_rubble, flight_s, rph, can_exec, False))
        if cands:
            cands.sort(key=lambda c: (-c.rph, c.flight_s, c.qty, c.planet.planet_id))
            top = cands[0]
            min_ft = min(c.flight_s for c in cands)
            ev_entry = _EventRecycleEntry(
                entry,
                min_ft,
                cands,
                is_valuable=is_valuable,
                priority_boost=is_valuable or pace_behind,
            )
            best_per_entry.append((top.rph, top.flight_s, top.planet.planet_id, ev_entry))

    best_per_entry.sort(key=lambda item: (-item[0], item[1], item[2], item[3].entry.norm_coords))
    selected = {item[3].entry.norm_coords: item[3] for item in best_per_entry[:rem_goal]}
    anchor = float(yardstick.empire.R_hi) if (yardstick is not None and yardstick.empire.R_hi) else 100_000.0
    return selected, anchor
