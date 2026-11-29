"""Harvest wave candidate metrics, formatting, and fragment sizing guards."""

from __future__ import annotations

from collections.abc import Mapping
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
from backend.core._open_price_missions import evaluate_recycle_open_price
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.event_rules import RUBBLE_EVENT_PREFIX
from backend.core.hub_drain import harvest_fragment_hold_reason
from backend.core.hub_slot_pricing import priced_slot_rph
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
    allow_open_price_hold: bool = False,
) -> _RecycleCandidate | None:
    """Recompute cargo, flight time, RPH, and cost/floor eligibility for a dynamically sized wave."""
    if qty <= 0:
        return None
    if qty == base.qty and (entry.known_debris <= 0 or rem_debris >= base.exp_rubble):
        if allow_open_price_hold:
            return base
        verdict = evaluate_recycle_open_price(
            state,
            planet_id=base.planet.planet_id,
            known_debris=entry.known_debris,
            exp_rubble=base.exp_rubble,
            debris_resources=entry.debris_resources,
            is_tutorial=ctx.tutorial_recycle_pending,
            now_ts=ctx.ref_now,
        )
        return base if verdict.allowed else None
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
    if not allow_open_price_hold:
        verdict = evaluate_recycle_open_price(
            state,
            planet_id=base.planet.planet_id,
            known_debris=entry.known_debris,
            exp_rubble=exp_rubble,
            debris_resources=entry.debris_resources,
            is_tutorial=ctx.tutorial_recycle_pending,
            now_ts=ctx.ref_now,
        )
        if not verdict.allowed:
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
    extra_hold_note: str = "",
    state: GameState | None = None,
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
    elif extra_hold_note:
        rec_reason += f" {extra_hold_note}" if extra_hold_note.startswith("[Hold:") else f" [Hold: {extra_hold_note}]"
    eff_state = state or ctx.state
    verdict = evaluate_recycle_open_price(
        eff_state,
        planet_id=rp.planet_id,
        known_debris=entry.known_debris,
        exp_rubble=best_rc.exp_rubble,
        debris_resources=entry.debris_resources,
        is_tutorial=ctx.tutorial_recycle_pending,
        now_ts=ctx.ref_now,
    )
    eff_can_exec = bool(best_rc.can_exec and verdict.allowed)
    if not verdict.allowed and verdict.hold_reason and verdict.hold_reason not in rec_reason:
        rec_reason += f" {verdict.hold_reason}"
    base_sort = priced_slot_rph(
        best_rc.rph, state=eff_state, planet_id=rp.planet_id, duration_h=best_rc.flight_s / 3600.0
    )
    sort_rph = (
        max(base_sort, OWN_PLANET_RUBBLE_SORT_FLOOR + base_sort)
        if (own_same_planet_boost and eff_can_exec)
        else base_sort
    )
    return (
        (0 if eff_can_exec else 1, -sort_rph, -best_rc.exp_rubble, best_rc.flight_s),
        PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=rp.planet_id,
            planet_coords=_safe_strategy_str(rp.coords),
            target_id=11,
            target_level=best_rc.qty,
            target_name=rec_lbl,
            reason=rec_reason,
            executable_now=eff_can_exec,
        ),
    )


def fragment_hold_for_wave(
    ctx: _FleetContext,
    entry: _DebrisEntry,
    dyn: _RecycleCandidate,
    rem_debris: int,
    per_rec_cap: int,
    *,
    is_event: bool,
    incoming_1h_by_pid: Mapping[int, int] | None,
    docked_s11_by_pid: Mapping[int, int] | None,
) -> str | None:
    """Return a concise fragment-sizing hold string when `dyn` is too small for its trip/incoming hulls."""
    if ctx.tutorial_recycle_pending or is_event:
        return None
    eff_rem = rem_debris if entry.known_debris > 0 else DEFAULT_UNKNOWN_DEBRIS_RESOURCES
    need_s11 = max(1, math.ceil(eff_rem / per_rec_cap))
    pid = dyn.planet.planet_id
    max_other = max((v for k, v in (docked_s11_by_pid or {}).items() if k != pid), default=0)
    return harvest_fragment_hold_reason(
        qty=dyn.qty,
        need_s11=need_s11,
        flight_s=dyn.flight_s,
        rem_debris=eff_rem,
        incoming_1h=(incoming_1h_by_pid or {}).get(pid, 0),
        max_other_docked=max_other,
    )


__all__ = [
    "OWN_PLANET_RUBBLE_SORT_FLOOR",
    "_DebrisWorkPayload",
    "_HarvestSortKey",
    "_RecycleCandidate",
    "build_recycle_harvest_entry",
    "compute_wave_candidate_metrics",
    "fragment_hold_for_wave",
    "is_same_planet_coords",
]
