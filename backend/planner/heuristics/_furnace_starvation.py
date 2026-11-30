"""24 h starvation bound for no-payback `P1` Pig-iron saves (`furnace-duty` Commit 3).

When a non-manual, non-`P0` `P1` step has no payback figure on a planet whose net Pig iron
with the Blast furnace ON cannot fund the step within 24 hours (`net_pig_on <= 0` or
`gap / net_pig_on > 24h`), and neither the Hub lender nor a planned or in-flight transport
will fund Pig iron for that planet, allow pausing the local Blast furnace for at most the
hours the save needs (`gap / gross_pig_hr`) so new/single-planet or dry-hub accounts do not
starve indefinitely.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import TYPE_CHECKING

from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.model import GameState, PlanetState, PlannedAction, is_in_flight_fleet_job
from backend.planner._starbase_prices import PriceVec4
from backend.planner.heuristics._cargo_helpers import _fallback_inbound_cargo_by_planet, _inbound_resource_value
from backend.planner.heuristics._common import _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._furnace_decision import resolve_last_furnace_event

if TYPE_CHECKING:
    from backend.planner.heuristics._furnace_ai_adaptive import _AdaptiveEmpireContext

STARVATION_BOUND_HOURS: float = 24.0
STARVATION_PAUSE_BUFFER_H: float = 0.25
STARVATION_REASON_TAG: str = "24h starvation bound"


def extract_externally_funded_pig_pids(
    state: GameState,
    fleet_actions: Sequence[PlannedAction] = (),
    inbound_cargo_by_planet: Mapping[int, object] | None = None,
) -> frozenset[int]:
    """Return planet IDs that already have executable planned or in-flight Pig iron transports."""
    by_coords: dict[str, int] = {}
    valid_pids: set[int] = set()
    for p in state.planets or ():
        pid = _safe_strategy_int(p.planet_id, 0)
        if pid <= 0:
            continue
        valid_pids.add(pid)
        if norm_c := normalize_coords(p.coords or ""):
            by_coords[norm_c] = pid

    funded: set[int] = set()
    for act in fleet_actions or ():
        if act.kind != "TRANSPORT" or not act.executable_now:
            continue
        if _safe_strategy_int(getattr(act.cost, "pig_iron", 0), 0) <= 0:
            continue
        tid = _safe_strategy_int(act.target_id, 0)
        if tid > 0 and (not valid_pids or tid in valid_pids):
            funded.add(tid)
            continue
        if norm_t := normalize_coords(extract_coords_from_text(_safe_strategy_str(act.target_name)) or ""):
            if (mapped := by_coords.get(norm_t)) is not None:
                funded.add(mapped)

    inbound_map = (
        inbound_cargo_by_planet if inbound_cargo_by_planet is not None else _fallback_inbound_cargo_by_planet(state)
    )
    for raw_pid, cargo in inbound_map.items():
        pid = _safe_strategy_int(raw_pid, 0)
        if pid > 0 and _inbound_resource_value(cargo, "pig_iron") > 0:
            funded.add(pid)
    return frozenset(funded)


def starvation_pause_cap_exceeded(
    planet_id: int,
    step: PlannedAction | None,
    *,
    cur_b2_pct: int,
    gross_pig_hr: float,
    ref_now: float,
    events_map: Mapping[int, object] | None,
) -> bool:
    """Return True when a starvation-bound pause has already elapsed past the step's save duration."""
    if cur_b2_pct > 0 or step is None or gross_pig_hr <= 0.0 or ref_now <= 0.0 or not events_map:
        return False
    ev = resolve_last_furnace_event(planet_id, cooldown_map=None, events_map=events_map, was_overflow_paused=False)
    if ev is None or ev.target_pct != 0 or STARVATION_REASON_TAG not in ev.reason.lower():
        return False
    elapsed_h = (ref_now - ev.ts) / 3600.0
    if elapsed_h <= 0.0:
        return False
    cost_pig = max(0, _safe_strategy_int(getattr(step.cost, "pig_iron", 0), 0))
    gap_pig = max(0, _safe_strategy_int(getattr(step.missing, "pig_iron", 0), 0))
    ref_pig = max(cost_pig, gap_pig)
    if ref_pig <= 0:
        return False
    max_save_h = max(0.25, (float(ref_pig) / gross_pig_hr) * 1.15 + STARVATION_PAUSE_BUFFER_H)
    return elapsed_h >= max_save_h


def format_starvation_off_reason(step_lbl: str, pig_gap_i: int, save_h: float, net_pig_on: float) -> str:
    """Format the explicit throttle reason when the 24 h starvation bound allows pausing."""
    rate_txt = "net Pig <= 0" if net_pig_on <= 0.0 else "net Pig wait > 24h"
    return (
        f"AI-Planner: {step_lbl} needs {max(1, pig_gap_i):,} more Pig iron "
        f"({STARVATION_REASON_TAG}: no payback, {rate_txt}, no hub/transport funding; "
        f"pause <= {save_h:.1f}h) — disable Blast furnace"
    )


def evaluate_starvation_bound(
    step: PlannedAction | None,
    *,
    gap_pig: float,
    need_pig: float,
    gross_pig_hr: float,
    net_pig_on: float,
    bf_pig_hr: float,
    rem_h: float,
    pig_storage: int,
    externally_funded_pig: bool,
    cap_exceeded: bool,
) -> tuple[bool, float, str]:
    """Return `(allow_off, save_h, off_reason)` for the 24 h no-payback Pig starvation bound."""
    if step is None or step.priority != "P1" or step.manual_queue_id is not None:
        return False, 0.0, ""
    if gap_pig <= 0.0 or gross_pig_hr <= 0.0 or externally_funded_pig or cap_exceeded:
        return False, 0.0, ""
    if pig_storage > 0 and need_pig > float(pig_storage):
        return False, 0.0, ""
    if net_pig_on > 0.0 and (gap_pig / net_pig_on) <= STARVATION_BOUND_HOURS:
        return False, 0.0, ""

    t_off_h = gap_pig / gross_pig_hr
    if net_pig_on > 0.0 and rem_h > 0.0 and bf_pig_hr > 0.0:
        save_h = max(0.0, min(t_off_h, (gap_pig - net_pig_on * rem_h) / bf_pig_hr))
    else:
        save_h = t_off_h
    if save_h <= 0.0:
        return False, 0.0, ""

    if rem_h > 0.0:
        jit_limit = (max(float(need_pig), gap_pig) / gross_pig_hr) if net_pig_on < 0.0 else save_h
        if rem_h > jit_limit + STARVATION_PAUSE_BUFFER_H:
            return False, 0.0, ""

    step_lbl = _safe_strategy_str(step.target_name).strip() or "Upgrade"
    return True, save_h, format_starvation_off_reason(step_lbl, int(math.ceil(gap_pig)), save_h, net_pig_on)


@dataclass(frozen=True)
class EmpirePoolContext:
    """Pooled empire smelting intent for non-adaptive multi-planet transport mode."""

    reserved_step: PlannedAction | None = None
    reserved_metal_gap: int = 0
    reserved_pig_gap: int = 0
    empire_wants_smelt: bool = False


def build_empire_pool_context(
    state: GameState,
    normal_planets: Sequence[PlanetState],
    ready_ai: Sequence[PlannedAction],
    reserved_step: PlannedAction | None,
) -> EmpirePoolContext:
    """Compute empire-wide Metal and Pig gaps for non-adaptive multi-planet smelting."""
    empire_metal_stock = sum(max(0, _safe_strategy_int(getattr(p.resources, "metal", 0), 0)) for p in normal_planets)
    empire_pig_stock = sum(max(0, _safe_strategy_int(getattr(p.resources, "pig_iron", 0), 0)) for p in normal_planets)
    for fq in getattr(state, "active_queues", None) or ():
        if not is_in_flight_fleet_job(fq) or getattr(fq, "cargo", None) is None:
            continue
        fq_txt = (
            f"{_safe_strategy_str(getattr(fq, 'name', ''))} {_safe_strategy_str(getattr(fq, 'detail', ''))}".lower()
        )
        if "hostile" in fq_txt or "enemy" in fq_txt:
            continue
        if any(tok in fq_txt for tok in ("transport", "station", "return")):
            empire_metal_stock += max(0, _safe_strategy_int(getattr(fq.cargo, "metal", 0), 0))
            empire_pig_stock += max(0, _safe_strategy_int(getattr(fq.cargo, "pig_iron", 0), 0))
    avail_empire_metal = max(
        0, empire_metal_stock - sum(max(0, _safe_strategy_int(getattr(a.cost, "metal", 0), 0)) for a in ready_ai)
    )
    avail_empire_pig = max(
        0, empire_pig_stock - sum(max(0, _safe_strategy_int(getattr(a.cost, "pig_iron", 0), 0)) for a in ready_ai)
    )
    if reserved_step is None:
        return EmpirePoolContext()
    reserved_metal_gap = max(0, max(0, _safe_strategy_int(reserved_step.cost.metal, 0)) - avail_empire_metal)
    reserved_pig_gap = max(0, max(0, _safe_strategy_int(reserved_step.cost.pig_iron, 0)) - avail_empire_pig)
    return EmpirePoolContext(
        reserved_step=reserved_step,
        reserved_metal_gap=reserved_metal_gap,
        reserved_pig_gap=reserved_pig_gap,
        empire_wants_smelt=reserved_metal_gap > 0,
    )


def build_ai_colony_contexts(
    state: GameState,
    normal_planets: Sequence[PlanetState],
    waiting_ai: Sequence[PlannedAction],
    ready_ai: Sequence[PlannedAction],
    cfg: StrategyConfig,
    *,
    adaptive: bool,
    use_empire_pool: bool,
    ref_now: float,
    events_map: Mapping[int, object] | None,
    inbound_cargo_by_planet: Mapping[int, object] | None,
    in_progress_rem_by_planet: Mapping[int, float] | None,
    in_progress_research_rem_seconds: float | None,
    enable_donor_smelting: bool,
    enable_surplus_smelting: bool,
    ai_plan_result: Mapping[str, object] | None,
    pig_unprofitable: bool,
    starbase_value_saturated: bool,
    starbase_pig_weight: float,
    value_weights: PriceVec4,
    fleet_actions: Sequence[PlannedAction],
    rank_demand_only: bool,
) -> tuple[EmpirePoolContext, _AdaptiveEmpireContext | None, dict[int, tuple[PlannedAction | None, str]]]:
    """Assemble empire-pool, adaptive/rank smelting, and JIT held-save contexts for AI furnace control."""
    from backend.planner.heuristics._furnace_ai_adaptive import _build_adaptive_empire_context
    from backend.planner.heuristics._furnace_jit_value import JitValueContext
    from backend.planner.heuristics._furnace_rank import filter_rank_donor_waiting_actions

    empire_ctx = build_empire_pool_context(
        state,
        normal_planets if use_empire_pool else (),
        ready_ai if use_empire_pool else (),
        (waiting_ai[0] if waiting_ai else None) if use_empire_pool else None,
    )
    held_save_sink: dict[int, tuple[PlannedAction | None, str]] = {}
    if not (adaptive or rank_demand_only):
        return empire_ctx, None, held_save_sink
    funded = extract_externally_funded_pig_pids(state, fleet_actions, inbound_cargo_by_planet)
    jit_ctx = JitValueContext(
        value_weights, ai_plan_result, False, pig_unprofitable, held_save_sink, funded, ref_now, events_map
    )
    donor_waiting = (
        filter_rank_donor_waiting_actions(
            state, normal_planets, waiting_ai, in_progress_rem_by_planet, in_progress_research_rem_seconds, ref_now
        )
        if rank_demand_only
        else waiting_ai
    )
    adaptive_ctx = _build_adaptive_empire_context(
        state,
        normal_planets,
        donor_waiting,
        ready_ai,
        ref_now,
        inbound_cargo_by_planet=inbound_cargo_by_planet,
        in_progress_rem_by_planet=in_progress_rem_by_planet,
        in_progress_research_rem_seconds=in_progress_research_rem_seconds,
        enable_donor_smelting=enable_donor_smelting,
        enable_surplus_smelting=(False if rank_demand_only else enable_surplus_smelting),
        cfg=cfg,
        ai_plan_result=ai_plan_result,
        pig_unprofitable=pig_unprofitable,
        starbase_value_saturated=(False if rank_demand_only else starbase_value_saturated),
        starbase_pig_weight=starbase_pig_weight,
        jit_ctx=jit_ctx,
        fleet_actions=fleet_actions,
    )
    return empire_ctx, adaptive_ctx, held_save_sink


__all__ = [
    "STARVATION_BOUND_HOURS",
    "STARVATION_PAUSE_BUFFER_H",
    "STARVATION_REASON_TAG",
    "EmpirePoolContext",
    "build_ai_colony_contexts",
    "build_empire_pool_context",
    "evaluate_starvation_bound",
    "extract_externally_funded_pig_pids",
    "format_starvation_off_reason",
    "starvation_pause_cap_exceeded",
]
