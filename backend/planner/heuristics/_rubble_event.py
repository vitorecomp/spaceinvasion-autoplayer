"""Rubblefields-week single-shot full-clear debris selection (nearest first up to Space Pass goal)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import math
import re

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import estimate_fleet_flight_seconds, estimate_resource_per_hour
from backend.combat.harvest_floor import MAX_RECYCLE_OUTBOUND_SECONDS
from backend.combat.slot_yardstick import SlotYardstickSnapshot
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.config import StrategyConfig
from backend.core.event_rules import resolve_rubblefields_event_state
from backend.core.model import GameState, PlanetState
from backend.planner.heuristics._common import _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._end_game import round_trip_clears_end_margin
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


def select_rubblefields_event_choices(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    debris_entries: Sequence[_DebrisEntry],
    *,
    yardstick: SlotYardstickSnapshot | None,
    per_rec_cap: int,
    miner_spec: int,
) -> tuple[dict[str, _EventRecycleEntry], float]:
    """Return `({norm_coords: nearest-sorted full-clear cands}, sort_anchor_rph)` when Rubblefields goal is open."""
    if ctx.tutorial_recycle_pending or not debris_entries:
        return {}, 0.0
    ev = resolve_rubblefields_event_state(state, cfg, now_ts=ctx.ref_now)
    if not bool(ev.get("active")):
        return {}, 0.0
    in_flight_rec = len(getattr(ctx, "in_flight_recycle_coords", ()) or ())
    rem_goal = max(0, _safe_strategy_int(ev.get("remaining"), 0) - in_flight_rec)
    max_conc = _safe_strategy_int(ev.get("max_concurrent_slots"), 0)
    if max_conc > 0:
        rem_goal = min(rem_goal, max(0, max_conc - in_flight_rec))
    if rem_goal <= 0:
        return {}, 0.0

    best_per_entry: list[tuple[float, int, _EventRecycleEntry]] = []
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=ctx.ref_now)
    for entry in debris_entries:
        if entry.known_debris <= 0:
            continue
        cands: list[_EventRecycleChoice] = []
        for rp in ctx.pools.recycler_planets:
            avail_s11 = max(0, _safe_strategy_int(rp.ships.get("s11", 0), 0))
            if avail_s11 <= 0 or (avail_s11 * per_rec_cap) < entry.known_debris:
                continue
            qty = max(1, min(avail_s11, math.ceil(entry.known_debris / per_rec_cap)))
            cap = fleet_cargo_capacity({"s11": qty}, miner_spec_level=miner_spec)
            exp_rubble = min(entry.known_debris, cap)
            flight_s = estimate_fleet_flight_seconds(
                str(rp.coords or ""), entry.norm_coords, {"s11": qty}, researches=state.researches, round_trip=True
            )
            if (flight_s / 2.0) > MAX_RECYCLE_OUTBOUND_SECONDS + 1e-6:
                continue
            if not round_trip_clears_end_margin(flight_s, rem_end_h):
                continue
            if flight_s > 12.0 * 3600.0:
                m_rp = _GALAXY_PREFIX_RE.match(_safe_strategy_str(rp.coords).strip())
                m_tg = _GALAXY_PREFIX_RE.match(entry.norm_coords)
                if m_rp and m_tg and int(m_rp.group(1)) != int(m_tg.group(1)):
                    continue
            rph = estimate_resource_per_hour(exp_rubble, flight_s)
            can_exec = bool(cfg.allow_raids or cfg.allow_galaxy_scan)
            cands.append(_EventRecycleChoice(entry, rp, qty, exp_rubble, flight_s, rph, can_exec, False))
        if cands:
            cands.sort(key=lambda c: (c.flight_s, c.qty, c.planet.planet_id))
            best_per_entry.append(
                (cands[0].flight_s, cands[0].planet.planet_id, _EventRecycleEntry(entry, cands[0].flight_s, cands))
            )

    best_per_entry.sort(key=lambda item: (item[0], item[1], item[2].entry.norm_coords))
    selected = {item[2].entry.norm_coords: item[2] for item in best_per_entry[:rem_goal]}
    anchor = float(yardstick.empire.R_hi) if (yardstick is not None and yardstick.empire.R_hi) else 100_000.0
    return selected, anchor


__all__ = ["_EventRecycleChoice", "_EventRecycleEntry", "select_rubblefields_event_choices"]
