"""Multi-wave debris harvest candidate sizing, action formatting, and priority-queue helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import math

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import (
    DEFAULT_UNKNOWN_DEBRIS_RESOURCES,
    estimate_fleet_flight_seconds,
    estimate_resource_per_hour,
    format_flight_duration,
)
from backend.combat.harvest_floor import (
    MAX_RECYCLE_OUTBOUND_SECONDS,
    RecycleCostGate,
    effective_colony_harvest_floor,
)
from backend.combat.slot_yardstick import SlotYardstickSnapshot
from backend.core import catalog
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.event_rules import RUBBLE_EVENT_PREFIX
from backend.core.model import GameState, PlanetState
from backend.planner.heuristics._common import _safe_strategy_str
from backend.planner.heuristics._fleet_context import _DebrisEntry, _FleetContext
from backend.planner.heuristics._types import PlannedAction

_HarvestSortKey = tuple[int, float, int, float]
OWN_PLANET_RUBBLE_SORT_FLOOR: float = 1e12


@dataclass(frozen=True)
class _RecycleCandidate:
    planet: PlanetState
    qty: int
    exp_rubble: int
    flight_s: float
    rph: float
    can_exec: bool
    hold_inflight: bool


@dataclass(frozen=True)
class _DebrisWorkPayload:
    entry: _DebrisEntry
    candidates: list[_RecycleCandidate]
    is_event: bool = False


def is_same_planet_coords(planet: PlanetState, norm_target: str) -> bool:
    """Return True when `planet` sits on the exact same slot as `norm_target`."""
    pc = normalize_coords(_safe_strategy_str(getattr(planet, "coords", "")))
    return bool(pc and pc == norm_target)


def compute_wave_candidate_metrics(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    entry: _DebrisEntry,
    base: _RecycleCandidate,
    qty: int,
    rem_debris: int,
    *,
    miner_spec: int,
    cost_gate: RecycleCostGate,
    yardstick: SlotYardstickSnapshot | None,
) -> _RecycleCandidate | None:
    """Recompute cargo, flight time, RPH, and cost/floor eligibility for a dynamically sized wave."""
    if qty <= 0:
        return None
    if qty == base.qty and (entry.known_debris <= 0 or rem_debris >= base.exp_rubble):
        return base
    cap = fleet_cargo_capacity({"s11": qty}, miner_spec_level=miner_spec)
    eff_known = rem_debris if rem_debris > 0 else DEFAULT_UNKNOWN_DEBRIS_RESOURCES
    exp_rubble = min(cap, eff_known)
    flight_s = estimate_fleet_flight_seconds(
        base.planet.coords, entry.norm_coords, {"s11": qty}, researches=state.researches, round_trip=True
    )
    if (flight_s / 2.0) > MAX_RECYCLE_OUTBOUND_SECONDS + 1e-6:
        return None
    if not ctx.tutorial_recycle_pending and flight_s > 12.0 * 3600.0:
        orig_gal = _safe_strategy_str(base.planet.coords).strip().split(":", 1)[0].lstrip("0")
        tgt_gal = entry.norm_coords.split(":", 1)[0].lstrip("0")
        if orig_gal != tgt_gal:
            return None
    rph = estimate_resource_per_hour(exp_rubble, flight_s)
    eff_floor = effective_colony_harvest_floor(cfg, yardstick, base.planet.planet_id)
    if not ctx.tutorial_recycle_pending and eff_floor > 0.0 and rph < eff_floor - 1e-6:
        return None
    if cost_gate.rejects(
        known_debris=max(0, rem_debris) if entry.known_debris > 0 else 0,
        exp_rubble=exp_rubble,
        is_tutorial=ctx.tutorial_recycle_pending,
    ):
        return None
    return _RecycleCandidate(base.planet, qty, exp_rubble, flight_s, rph, base.can_exec, base.hold_inflight)


def build_recycle_harvest_entry(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    entry: _DebrisEntry,
    best_rc: _RecycleCandidate,
    *,
    is_event: bool,
    own_same_planet_boost: bool = False,
) -> tuple[_HarvestSortKey, PlannedAction]:
    """Format one scored `RECYCLE` `PlannedAction` and sort key tuple."""
    rp = best_rc.planet
    rec_dur_txt = format_flight_duration(best_rc.flight_s)
    rec_rph_txt = catalog.fmt_compact_int(round(best_rc.rph), grouped=True)
    rec_res_txt = catalog.fmt_compact_int(best_rc.exp_rubble, grouped=True)
    rec_lbl = f"Rubble -> {entry.norm_coords}" + (
        f" ({entry.owner or entry.pname})" if (entry.owner or entry.pname) else ""
    )
    rec_prefix = (
        "Tutorial recycle: " if ctx.tutorial_recycle_pending else (f"{RUBBLE_EVENT_PREFIX} " if is_event else "")
    )
    est_tag = "est. " if entry.known_debris <= 0 else ""
    clear_tag = "1x clear · " if is_event else ""
    rec_reason = (
        f"{rec_prefix}Harvest ~{rec_res_txt} {est_tag}rubble at {entry.norm_coords} with {best_rc.qty} Recycler(s) "
        f"({clear_tag}{rec_dur_txt} RT · {rec_rph_txt} res/h)"
    )
    if best_rc.hold_inflight:
        rec_reason += " [Hold: Own fleet in transit]"
    elif not (cfg.allow_raids or cfg.allow_galaxy_scan):
        rec_reason += " [Hold: allow_raids/allow_galaxy_scan disabled in Config]"
    sort_rph = (
        max(best_rc.rph, OWN_PLANET_RUBBLE_SORT_FLOOR + best_rc.rph)
        if (own_same_planet_boost and best_rc.can_exec)
        else best_rc.rph
    )
    return (
        (0 if best_rc.can_exec else 1, -sort_rph, -best_rc.exp_rubble, best_rc.flight_s),
        PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=rp.planet_id,
            planet_coords=_safe_strategy_str(rp.coords),
            target_id=11,
            target_level=best_rc.qty,
            target_name=rec_lbl,
            reason=rec_reason,
            executable_now=best_rc.can_exec,
        ),
    )


def _select_best_exec_wave(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    payload: _DebrisWorkPayload,
    soft_s11: Mapping[int, int],
    tier_fn: Callable[[_RecycleCandidate], tuple[int, int]],
    *,
    wave_num: int,
    rem_debris: int,
    per_rec_cap: int,
    miner_spec: int,
    debris_count: int,
    cost_gate: RecycleCostGate,
    yardstick: SlotYardstickSnapshot | None,
) -> tuple[_RecycleCandidate | None, bool]:
    entry = payload.entry
    exec_waves: list[tuple[tuple[int, float, int, float, int], _RecycleCandidate]] = []
    for base in payload.candidates:
        t0, t1 = tier_fn(base)
        avail_now = max(0, soft_s11.get(base.planet.planet_id, 0))
        if t0 != 0 or t1 != 0 or avail_now <= 0 or base.hold_inflight:
            continue
        if payload.is_event:
            dyn: _RecycleCandidate | None = base if avail_now >= base.qty else None
        else:
            if ctx.tutorial_recycle_pending or (wave_num == 0 and debris_count <= 1):
                qty = avail_now
            elif rem_debris > 0:
                qty = max(1, min(avail_now, math.ceil(rem_debris / per_rec_cap)))
            else:
                qty = min(avail_now, base.qty)
            dyn = compute_wave_candidate_metrics(
                state,
                cfg,
                ctx,
                entry,
                base,
                qty,
                rem_debris if entry.known_debris > 0 else 0,
                miner_spec=miner_spec,
                cost_gate=cost_gate,
                yardstick=yardstick,
            )
        if dyn is None:
            continue
        same_p = 0 if is_same_planet_coords(dyn.planet, entry.norm_coords) else 1
        exec_waves.append(((same_p, -dyn.rph, -dyn.exp_rubble, dyn.flight_s, dyn.planet.planet_id), dyn))
    if not exec_waves:
        return None, False
    best_key, best_rc = min(exec_waves, key=lambda item: item[0])
    return best_rc, (best_key[0] == 0)


def assign_recycle_wave(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    payload: _DebrisWorkPayload,
    soft_s11: dict[int, int],
    tier_fn: Callable[[_RecycleCandidate], tuple[int, int]],
    consume_slot_fn: Callable[[_RecycleCandidate], bool],
    *,
    cost_gate: RecycleCostGate,
    yardstick: SlotYardstickSnapshot | None,
    per_rec_cap: int,
    miner_spec: int,
    debris_count: int,
    remaining_by_coord: dict[str, int],
    waves_by_coord: dict[str, int],
) -> tuple[tuple[_HarvestSortKey, PlannedAction] | None, float | None]:
    """Assign the next `RECYCLE` wave and return `(action_entry, next_wave_rph)`."""
    entry = payload.entry
    wave_num = waves_by_coord.get(entry.norm_coords, 0)
    rem_debris = remaining_by_coord.get(entry.norm_coords, entry.known_debris)
    best_rc, is_own_same = _select_best_exec_wave(
        state,
        cfg,
        ctx,
        payload,
        soft_s11,
        tier_fn,
        wave_num=wave_num,
        rem_debris=rem_debris,
        per_rec_cap=per_rec_cap,
        miner_spec=miner_spec,
        debris_count=debris_count,
        cost_gate=cost_gate,
        yardstick=yardstick,
    )
    if best_rc is None:
        if wave_num > 0:
            return None, None
        best_rc = min(
            payload.candidates,
            key=lambda c: (
                *tier_fn(c),
                0 if soft_s11.get(c.planet.planet_id, 0) >= c.qty else 1,
                0 if is_same_planet_coords(c.planet, entry.norm_coords) else 1,
                -c.rph,
                -c.exp_rubble,
                c.planet.planet_id,
            ),
        )
    consumed = consume_slot_fn(best_rc)
    if consumed:
        soft_s11[best_rc.planet.planet_id] = max(0, soft_s11.get(best_rc.planet.planet_id, 0) - best_rc.qty)
    waves_by_coord[entry.norm_coords] = wave_num + 1

    followup_rph: float | None = None
    if consumed and not payload.is_event and not ctx.tutorial_recycle_pending and entry.known_debris > 0:
        rem_next = rem_debris - best_rc.qty * per_rec_cap
        remaining_by_coord[entry.norm_coords] = rem_next
        if rem_next > 0:
            followup_rph = pick_best_followup_wave_rph(
                state,
                cfg,
                ctx,
                payload,
                rem_next,
                soft_s11,
                tier_fn,
                per_rec_cap=per_rec_cap,
                miner_spec=miner_spec,
                cost_gate=cost_gate,
                yardstick=yardstick,
            )
    action_entry = build_recycle_harvest_entry(
        cfg,
        ctx,
        entry,
        best_rc,
        is_event=payload.is_event,
        own_same_planet_boost=(is_own_same and consumed),
    )
    return action_entry, followup_rph


def pick_best_followup_wave_rph(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    payload: _DebrisWorkPayload,
    rem_debris: int,
    soft_s11: Mapping[int, int],
    slot_tiers_fn: Callable[[_RecycleCandidate], tuple[int, int]],
    *,
    per_rec_cap: int,
    miner_spec: int,
    cost_gate: RecycleCostGate,
    yardstick: SlotYardstickSnapshot | None,
) -> float | None:
    """Return best positive RPH among remaining hull/slot-ready planets for `rem_debris`, else None."""
    if rem_debris <= 0 or payload.is_event or ctx.tutorial_recycle_pending:
        return None
    need_s11 = max(1, math.ceil(rem_debris / per_rec_cap))
    best_rph: float | None = None
    for base in payload.candidates:
        if not base.can_exec or base.hold_inflight:
            continue
        t0, t1 = slot_tiers_fn(base)
        avail = max(0, int(soft_s11.get(base.planet.planet_id, 0)))
        if t0 != 0 or t1 != 0 or avail <= 0:
            continue
        cand = compute_wave_candidate_metrics(
            state,
            cfg,
            ctx,
            payload.entry,
            base,
            min(avail, need_s11),
            rem_debris,
            miner_spec=miner_spec,
            cost_gate=cost_gate,
            yardstick=yardstick,
        )
        if cand is not None and (best_rph is None or cand.rph > best_rph):
            best_rph = cand.rph
    return best_rph


__all__ = [
    "OWN_PLANET_RUBBLE_SORT_FLOOR",
    "_DebrisWorkPayload",
    "_HarvestSortKey",
    "_RecycleCandidate",
    "assign_recycle_wave",
    "build_recycle_harvest_entry",
    "compute_wave_candidate_metrics",
    "is_same_planet_coords",
    "pick_best_followup_wave_rph",
]
