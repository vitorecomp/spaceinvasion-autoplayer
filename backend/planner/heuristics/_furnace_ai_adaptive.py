"""Plan v2/v4 adaptive per-colony and empire smelting decision helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from backend.combat.flight import normalize_coords
from backend.core import catalog
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState
from backend.planner._merchant_pig_reserve import PlanetPigLookahead, compute_empire_pig_lookahead_map
from backend.planner.eta import estimate_planet_hourly_economy
from backend.planner.heuristics._cargo_helpers import (
    _fallback_inbound_cargo_by_planet,
    _friendly_cargo_flights,
    _inbound_resource_value,
)
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._furnace_jit_value import DEFAULT_JIT_VALUE_CTX, JitValueContext
from backend.planner.heuristics._furnace_starbase_pig import starbase_pig_colony_smelt_decision
from backend.planner.heuristics._furnace_surplus import (
    _adaptive_empire_arm_reason,
    _ColonyNeed,
    _resolve_colony_need,
    _sum_action_cost,
    _surplus_local_metal_decision,
    _surplus_mode_decision,
)
from backend.planner.heuristics._queues import _effective_building_levels_and_energy
from backend.planner.heuristics._types import (
    BLAST_FURNACE,
    EMPIRE_SMELT_HOLD_RATIO,
    FURNACE_SHORT_LOOKAHEAD_HOURS,
    PlannedAction,
)


@dataclass(frozen=True)
class _AdaptiveEmpireContext:
    """Per-colony adaptive queues, inbound cargo, and Plan v4 empire smelting flags."""

    inbound_map: Mapping[int, object]
    rem_q_map: Mapping[int, float]
    rem_research_sec: float
    donor_need: bool = False
    donor_hold: bool = False
    donor_gap: int = 0
    empire_pig_tight: bool = False
    empire_pig_short: bool = False
    surplus_smelting: bool = False
    pig_unprofitable: bool = False
    starbase_value_saturated: bool = False
    starbase_pig_weight: float = 0.0
    empire_horizon_covered: bool = False
    lookahead_hours: float = 24.0
    pig_mined_by_pid: Mapping[int, float] = field(default_factory=dict)
    pig_lookahead_by_pid: Mapping[int, PlanetPigLookahead] = field(default_factory=dict)
    projected_energy_net_by_pid: Mapping[int, int] = field(default_factory=dict)
    jit_ctx: JitValueContext = field(default_factory=JitValueContext)
    fleet_actions: Sequence[PlannedAction] = ()


def _fallback_queue_remaining_seconds(state: GameState, now_ts: float) -> tuple[dict[int, float], float]:
    """Derive `(build_rem_by_planet_id, research_rem_seconds)` from `state.active_queues`."""
    build_rem: dict[int, float] = {}
    res_rem = 0.0
    by_coords = {
        nc: p.planet_id for p in (getattr(state, "planets", None) or ()) if (nc := normalize_coords(p.coords or ""))
    }
    active_p = state.active_planet()
    active_pid = active_p.planet_id if active_p is not None else None
    ref_ts = max(0.0, _safe_strategy_float(now_ts, 0.0)) or max(0.0, _safe_strategy_float(state.timestamp, 0.0))

    for q in getattr(state, "active_queues", None) or ():
        cat = _safe_strategy_str(getattr(q, "category", "")).strip().lower()
        if cat not in ("building", "research"):
            continue
        fin_ts = _safe_strategy_float(getattr(q, "finish_ts", None), 0.0)
        rem_s = (
            max(0.0, fin_ts - ref_ts)
            if (fin_ts > 0.0 and ref_ts > 0.0)
            else max(0.0, _safe_strategy_float(getattr(q, "remaining_seconds", None), 0.0))
        )
        if rem_s <= 0.0:
            continue
        if cat == "research":
            res_rem = max(res_rem, rem_s)
        else:
            orig_c = normalize_coords(getattr(q, "origin_coords", "") or "")
            pid = by_coords.get(orig_c) if orig_c else active_pid
            if pid is not None:
                build_rem[pid] = max(build_rem.get(pid, 0.0), rem_s)
    return build_rem, res_rem


def _dispatch_adaptive_surplus(
    planet: PlanetState,
    need: _ColonyNeed,
    *,
    cur_b2_pct: int,
    metal_is_full: bool,
    pig_unprofitable: bool,
    starbase_value_saturated: bool,
    starbase_pig_weight: float,
    empire_pig_short: bool,
    empire_energy_ok: bool,
    projected_energy_ok: bool,
    local_b2_metal_per_hour: float,
    pig_mined_per_hour: float,
    lookahead: PlanetPigLookahead | None,
    empire_horizon_covered: bool,
    lookahead_hours: float,
    donor_need: bool,
    donor_hold: bool,
    donor_gap: int,
    empire_pig_tight: bool,
    jit_ctx: JitValueContext = DEFAULT_JIT_VALUE_CTX,
) -> tuple[bool, PlannedAction | None, int, int, str | None, bool]:
    if starbase_value_saturated:
        return starbase_pig_colony_smelt_decision(
            planet,
            need,
            cur_b2_pct=cur_b2_pct,
            metal_is_full=metal_is_full,
            empire_energy_ok=empire_energy_ok,
            projected_energy_ok=projected_energy_ok,
            local_b2_metal_per_hour=local_b2_metal_per_hour,
            pig_mined_per_hour=pig_mined_per_hour,
            w_pig=starbase_pig_weight,
            jit_ctx=jit_ctx,
        )
    return _surplus_mode_decision(
        planet,
        need,
        cur_b2_pct=cur_b2_pct,
        metal_is_full=metal_is_full,
        pig_unprofitable=pig_unprofitable,
        empire_pig_short=empire_pig_short,
        empire_energy_ok=empire_energy_ok,
        projected_energy_ok=projected_energy_ok,
        local_b2_metal_per_hour=local_b2_metal_per_hour,
        pig_mined_per_hour=pig_mined_per_hour,
        lookahead=lookahead or PlanetPigLookahead(0, 0, 0, 0),
        empire_horizon_covered=empire_horizon_covered,
        lookahead_hours=lookahead_hours,
        donor_need=donor_need,
        donor_hold=donor_hold,
        donor_gap=donor_gap,
        empire_pig_tight=empire_pig_tight,
        jit_ctx=jit_ctx,
    )


def _adaptive_colony_smelt_decision(
    planet: PlanetState,
    *,
    waiting_ai: Sequence[PlannedAction],
    ready_ai: Sequence[PlannedAction],
    inbound: object,
    rem_build_sec: float,
    rem_research_sec: float,
    local_b2_metal_per_hour: float,
    cur_b2_pct: int,
    metal_is_full: bool,
    donor_need: bool,
    donor_gap: int,
    donor_hold: bool = False,
    empire_pig_tight: bool = False,
    empire_pig_short: bool = False,
    empire_energy_ok: bool = True,
    projected_energy_ok: bool = False,
    surplus_smelting: bool = False,
    pig_mined_per_hour: float = 0.0,
    pig_unprofitable: bool = False,
    starbase_value_saturated: bool = False,
    starbase_pig_weight: float = 0.0,
    lookahead: PlanetPigLookahead | None = None,
    empire_horizon_covered: bool = False,
    lookahead_hours: float = 24.0,
    jit_ctx: JitValueContext = DEFAULT_JIT_VALUE_CTX,
) -> tuple[bool, PlannedAction | None, int, int, str | None, bool]:
    """Per-colony furnace decision: `(want_smelt, step, metal_gap, pig_gap, reason, p01_blocked_now)`."""
    need = _resolve_colony_need(
        planet,
        waiting_ai=waiting_ai,
        ready_ai=ready_ai,
        inbound=inbound,
        rem_build_sec=rem_build_sec,
        rem_research_sec=rem_research_sec,
    )
    if surplus_smelting:
        return _dispatch_adaptive_surplus(
            planet,
            need,
            cur_b2_pct=cur_b2_pct,
            metal_is_full=metal_is_full,
            pig_unprofitable=pig_unprofitable,
            starbase_value_saturated=starbase_value_saturated,
            starbase_pig_weight=starbase_pig_weight,
            empire_pig_short=empire_pig_short,
            empire_energy_ok=empire_energy_ok,
            projected_energy_ok=projected_energy_ok,
            local_b2_metal_per_hour=local_b2_metal_per_hour,
            pig_mined_per_hour=pig_mined_per_hour,
            lookahead=lookahead,
            empire_horizon_covered=empire_horizon_covered,
            lookahead_hours=lookahead_hours,
            donor_need=donor_need,
            donor_hold=donor_hold,
            donor_gap=donor_gap,
            empire_pig_tight=empire_pig_tight,
            jit_ctx=jit_ctx,
        )
    if (
        loc := _surplus_local_metal_decision(
            need,
            cur_b2_pct=cur_b2_pct,
            local_b2_metal_per_hour=local_b2_metal_per_hour,
            stay_note=" (stay smelting)",
        )
    ) is not None:
        return loc
    if (
        emp_reason := _adaptive_empire_arm_reason(
            need,
            cur_b2_pct=cur_b2_pct,
            metal_is_full=metal_is_full,
            donor_need=donor_need,
            donor_hold=donor_hold,
            donor_gap=donor_gap,
            empire_pig_tight=empire_pig_tight,
            empire_pig_short=empire_pig_short,
            empire_energy_ok=empire_energy_ok,
            local_b2_metal_per_hour=local_b2_metal_per_hour,
        )
    ) is not None:
        return True, need.active_step, donor_gap, need.pig_gap, emp_reason, False
    return False, need.active_step, need.local_metal_gap, need.pig_gap, None, False


def _build_surplus_lookahead_bundle(
    state: GameState,
    normal_planets: Sequence[PlanetState],
    waiting_ai: Sequence[PlannedAction],
    ready_ai: Sequence[PlannedAction],
    *,
    cfg: StrategyConfig | None,
    ai_plan_result: Mapping[str, object] | None,
    ref_now: float,
    pooled_pig: int,
    emp_need_pig: int,
) -> tuple[dict[int, float], dict[int, PlanetPigLookahead], dict[int, int], bool, float]:
    pig_mined = {
        p.planet_id: max(
            0.0, _safe_strategy_float(estimate_planet_hourly_economy(state, p).get("pig_iron_gross_per_hr"), 0.0)
        )
        for p in normal_planets
    }
    lookahead = (
        compute_empire_pig_lookahead_map(
            state,
            normal_planets,
            cfg,
            waiting_ai=waiting_ai,
            ready_ai=ready_ai,
            ai_plan_result=ai_plan_result,
            now_ts=ref_now,
            short_hours=FURNACE_SHORT_LOOKAHEAD_HOURS,
        )
        if (cfg is not None and ai_plan_result is not None)
        else {}
    )
    keep_hours = max(0.0, _safe_strategy_float(getattr(cfg, "merchant_pig_keep_hours", 24.0), 24.0)) if cfg else 24.0
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=ref_now) if cfg is not None else None
    if rem_end_h is not None:
        keep_hours = min(keep_hours, rem_end_h)
    speedup = max(1.0, _safe_strategy_float(getattr(state, "speedup_factor", 1.0), 1.0))
    covered = False
    if lookahead:
        total_burn = sum(
            catalog.blast_furnace_pig_iron_used(p.building_level(BLAST_FURNACE)) * speedup
            for p in normal_planets
            if p.building_level(BLAST_FURNACE) > 0
        )
        total_net_hr = sum(pig_mined.values()) - total_burn
        covered = (pooled_pig + max(0.0, total_net_hr) * keep_hours) >= (
            emp_need_pig + sum(lk.window_pig for lk in lookahead.values())
        )
    proj_e: dict[int, int] = {}
    if getattr(state, "active_queues", None):
        active_p = state.active_planet()
        active_pid = active_p.planet_id if active_p is not None else None
        for p in normal_planets:
            _, proj_net = _effective_building_levels_and_energy(state, p, is_active_planet=(active_pid == p.planet_id))
            proj_e[p.planet_id] = proj_net
    return pig_mined, lookahead, proj_e, covered, keep_hours


def _build_adaptive_empire_context(
    state: GameState,
    normal_planets: Sequence[PlanetState],
    waiting_ai: Sequence[PlannedAction],
    ready_ai: Sequence[PlannedAction],
    ref_now: float,
    *,
    inbound_cargo_by_planet: Mapping[int, object] | None,
    in_progress_rem_by_planet: Mapping[int, float] | None,
    in_progress_research_rem_seconds: float | None,
    enable_donor_smelting: bool,
    enable_surplus_smelting: bool = False,
    cfg: StrategyConfig | None = None,
    ai_plan_result: Mapping[str, object] | None = None,
    pig_unprofitable: bool = False,
    starbase_value_saturated: bool = False,
    starbase_pig_weight: float = 0.0,
    jit_ctx: JitValueContext = DEFAULT_JIT_VALUE_CTX,
    fleet_actions: Sequence[PlannedAction] = (),
) -> _AdaptiveEmpireContext:
    fb_build_rem, fb_res_rem = _fallback_queue_remaining_seconds(state, ref_now)
    rem_q_map = in_progress_rem_by_planet if in_progress_rem_by_planet is not None else fb_build_rem
    rem_research_sec = (
        max(0.0, _safe_strategy_float(in_progress_research_rem_seconds, 0.0))
        if in_progress_research_rem_seconds is not None
        else fb_res_rem
    )
    inbound_map: Mapping[int, object] = (
        inbound_cargo_by_planet if inbound_cargo_by_planet is not None else _fallback_inbound_cargo_by_planet(state)
    )
    if not (enable_donor_smelting or enable_surplus_smelting):
        return _AdaptiveEmpireContext(
            inbound_map=inbound_map,
            rem_q_map=rem_q_map,
            rem_research_sec=rem_research_sec,
            pig_unprofitable=pig_unprofitable,
            starbase_value_saturated=starbase_value_saturated,
            starbase_pig_weight=starbase_pig_weight,
            jit_ctx=jit_ctx,
            fleet_actions=fleet_actions,
        )

    flying_cargo = [cargo for cargo, _d, _o, _r in _friendly_cargo_flights(state)]

    def _empire_need_and_pool(res_key: str) -> tuple[int, int]:
        need, ready = _sum_action_cost(waiting_ai, res_key), _sum_action_cost(ready_ai, res_key)
        stock = sum(max(0, _safe_strategy_int(getattr(p.resources, res_key, 0), 0)) for p in normal_planets)
        return need, max(0, stock - ready) + sum(_inbound_resource_value(cargo, res_key) for cargo in flying_cargo)

    emp_need_metal, pooled_metal = _empire_need_and_pool("metal")
    donor_gap = max(0, emp_need_metal - pooled_metal)
    emp_need_pig, pooled_pig = _empire_need_and_pool("pig_iron")
    pig_mined, lookahead, proj_e, covered, keep_hours = (
        _build_surplus_lookahead_bundle(
            state,
            normal_planets,
            waiting_ai,
            ready_ai,
            cfg=cfg,
            ai_plan_result=ai_plan_result,
            ref_now=ref_now,
            pooled_pig=pooled_pig,
            emp_need_pig=emp_need_pig,
        )
        if enable_surplus_smelting
        else ({}, {}, {}, False, 24.0)
    )
    return _AdaptiveEmpireContext(
        inbound_map=inbound_map,
        rem_q_map=rem_q_map,
        rem_research_sec=rem_research_sec,
        donor_need=enable_donor_smelting and donor_gap > 0,
        donor_hold=enable_donor_smelting
        and emp_need_metal > 0
        and pooled_metal < emp_need_metal * EMPIRE_SMELT_HOLD_RATIO,
        donor_gap=donor_gap if enable_donor_smelting else 0,
        empire_pig_short=pooled_pig < emp_need_pig,
        empire_pig_tight=pooled_pig < emp_need_pig * EMPIRE_SMELT_HOLD_RATIO,
        surplus_smelting=enable_surplus_smelting,
        pig_unprofitable=pig_unprofitable,
        starbase_value_saturated=starbase_value_saturated,
        starbase_pig_weight=starbase_pig_weight,
        empire_horizon_covered=covered,
        lookahead_hours=keep_hours,
        pig_mined_by_pid=pig_mined,
        pig_lookahead_by_pid=lookahead,
        projected_energy_net_by_pid=proj_e,
        jit_ctx=jit_ctx,
        fleet_actions=fleet_actions,
    )
