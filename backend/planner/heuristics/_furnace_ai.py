"""AI-Planner binary (`100%` / `0%`) Blast furnace pool, overflow, and per-colony dispatch helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
import math

from backend.core import catalog
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, is_in_flight_fleet_job
from backend.planner._boost_prep_plan import plan_boost_prep_furnace_lock_for_planet
from backend.planner._starbase_prices import PriceVec4
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._furnace_ai_adaptive import (
    _adaptive_colony_smelt_decision,
    _AdaptiveEmpireContext,
    _build_adaptive_empire_context,
)
from backend.planner.heuristics._furnace_jit_value import JitValueContext, annotate_held_save_step
from backend.planner.heuristics._furnace_starbase_pig import finalize_ai_furnace_decision
from backend.planner.heuristics._furnace_starvation import extract_externally_funded_pig_pids
from backend.planner.heuristics._furnace_surplus import _sum_action_cost
from backend.planner.heuristics._types import BLAST_FURNACE, METAL_OVERFLOW_RESUME_PCT, PlannedAction


@dataclass(frozen=True)
class _EmpirePoolContext:
    """Pooled empire smelting intent for non-adaptive multi-planet transport mode."""

    reserved_step: PlannedAction | None = None
    reserved_metal_gap: int = 0
    reserved_pig_gap: int = 0
    empire_wants_smelt: bool = False


def _build_empire_pool_context(
    state: GameState,
    normal_planets: Sequence[PlanetState],
    ready_ai: Sequence[PlannedAction],
    reserved_step: PlannedAction | None,
) -> _EmpirePoolContext:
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

    avail_empire_metal = max(0, empire_metal_stock - _sum_action_cost(ready_ai, "metal"))
    avail_empire_pig = max(0, empire_pig_stock - _sum_action_cost(ready_ai, "pig_iron"))
    if reserved_step is None:
        return _EmpirePoolContext()
    reserved_metal_gap = max(0, max(0, _safe_strategy_int(reserved_step.cost.metal, 0)) - avail_empire_metal)
    reserved_pig_gap = max(0, max(0, _safe_strategy_int(reserved_step.cost.pig_iron, 0)) - avail_empire_pig)
    return _EmpirePoolContext(
        reserved_step=reserved_step,
        reserved_metal_gap=reserved_metal_gap,
        reserved_pig_gap=reserved_pig_gap,
        empire_wants_smelt=reserved_metal_gap > 0,
    )


def _resolve_colony_smelt_intent(
    planet: PlanetState,
    *,
    adaptive: bool,
    use_empire_pool: bool,
    empire_ctx: _EmpirePoolContext,
    adaptive_ctx: _AdaptiveEmpireContext | None,
    waiting_ai: Sequence[PlannedAction],
    ready_ai: Sequence[PlannedAction],
    res_met: int,
    res_pig: int,
    e_prod: int,
    e_used: int,
    b2_lvl: int,
    cur_b2_pct: int,
    metal_is_full: bool,
    bf_pig_used_full: float,
    idle_complete: bool = False,
    prod_ratio: float = 1.0,
) -> tuple[bool, PlannedAction | None, int, int, str | None, str, bool]:
    extra_energy = int(math.ceil(catalog.mine_energy_needed(BLAST_FURNACE, b2_lvl) * (100 - cur_b2_pct) / 100.0))
    if idle_complete and not metal_is_full:
        energy_ok = (e_prod <= 0 and e_used <= 0) or (e_prod - e_used) >= extra_energy
        ready_pig = _sum_action_cost([a for a in ready_ai if a.planet_id == planet.planet_id], "pig_iron")
        if energy_ok and (max(0, res_pig - ready_pig) > 0 or (planet.building_level(1) > 0 and prod_ratio > 0.0)):
            return True, None, 0, 0, "AI-Planner idle_complete: smelting for the hub", "", False

    if adaptive and adaptive_ctx is not None:
        empire_energy_ok = (e_prod <= 0 and e_used <= 0) or (e_prod - e_used) >= extra_energy
        proj_e = adaptive_ctx.projected_energy_net_by_pid.get(planet.planet_id)
        projected_energy_ok = proj_e is not None and proj_e > (e_prod - e_used) and proj_e >= extra_energy
        energy_throttled = bool(prod_ratio < 1.0 - 1e-6 or (e_prod > 0 and e_prod < e_used))
        want_smelt, active_step, metal_gap, pig_gap, decision_reason, p01_blocked = _adaptive_colony_smelt_decision(
            planet,
            waiting_ai=waiting_ai,
            ready_ai=ready_ai,
            inbound=adaptive_ctx.inbound_map.get(planet.planet_id),
            rem_build_sec=_safe_strategy_float(adaptive_ctx.rem_q_map.get(planet.planet_id, 0.0) or 0.0, 0.0),
            rem_research_sec=adaptive_ctx.rem_research_sec,
            local_b2_metal_per_hour=bf_pig_used_full / 2.0,
            cur_b2_pct=cur_b2_pct,
            metal_is_full=metal_is_full,
            donor_need=adaptive_ctx.donor_need,
            donor_gap=adaptive_ctx.donor_gap,
            donor_hold=adaptive_ctx.donor_hold,
            empire_pig_tight=adaptive_ctx.empire_pig_tight,
            empire_pig_short=adaptive_ctx.empire_pig_short,
            empire_energy_ok=empire_energy_ok,
            projected_energy_ok=projected_energy_ok,
            surplus_smelting=adaptive_ctx.surplus_smelting,
            pig_mined_per_hour=adaptive_ctx.pig_mined_by_pid.get(planet.planet_id, 0.0),
            pig_unprofitable=adaptive_ctx.pig_unprofitable,
            starbase_value_saturated=adaptive_ctx.starbase_value_saturated,
            starbase_pig_weight=adaptive_ctx.starbase_pig_weight,
            lookahead=adaptive_ctx.pig_lookahead_by_pid.get(planet.planet_id),
            empire_horizon_covered=adaptive_ctx.empire_horizon_covered,
            lookahead_hours=adaptive_ctx.lookahead_hours,
            jit_ctx=replace(adaptive_ctx.jit_ctx, energy_throttled=energy_throttled),
        )
        return want_smelt, active_step, metal_gap, pig_gap, decision_reason, "", p01_blocked

    if use_empire_pool:
        step = empire_ctx.reserved_step
        want = empire_ctx.empire_wants_smelt
        p01_blk = bool(
            step is not None
            and step.priority in ("P0", "P1")
            and ((want and empire_ctx.reserved_metal_gap > 0) or (not want and empire_ctx.reserved_pig_gap > 0))
        )
        return want, step, empire_ctx.reserved_metal_gap, empire_ctx.reserved_pig_gap, None, "empire ", p01_blk

    local_waiting_ai = [a for a in waiting_ai if a.planet_id == planet.planet_id]
    local_ready_ai = [a for a in ready_ai if a.planet_id == planet.planet_id]
    active_step = local_waiting_ai[0] if local_waiting_ai else None
    if active_step is None:
        return False, None, 0, 0, None, "", False
    avail_local_metal = max(0, res_met - _sum_action_cost(local_ready_ai, "metal"))
    avail_local_pig = max(0, res_pig - _sum_action_cost(local_ready_ai, "pig_iron"))
    metal_gap = max(0, max(0, _safe_strategy_int(active_step.cost.metal, 0)) - avail_local_metal)
    pig_gap = max(0, max(0, _safe_strategy_int(active_step.cost.pig_iron, 0)) - avail_local_pig)
    p01_blk = bool(active_step.priority in ("P0", "P1") and (metal_gap > 0 or pig_gap > 0))
    return metal_gap > 0, active_step, metal_gap, pig_gap, None, "", p01_blk


def _format_binary_ai_intent(
    *,
    cur_b2_pct: int,
    bf_pig_used_full: float,
    want_smelt: bool,
    active_step: PlannedAction | None,
    step_lbl: str,
    metal_gap: int,
    pig_gap: int,
    intent_reason: str | None,
    scope_lbl: str,
) -> tuple[int, str, str | None]:
    if want_smelt:
        verb = "enable" if cur_b2_pct == 0 else "set"
        reason = (
            f"{intent_reason} — {verb} Blast furnace ({cur_b2_pct}% -> 100%)"
            if intent_reason
            else (
                f"AI-Planner: {step_lbl} needs {metal_gap:,} more {scope_lbl}Metal — "
                f"{verb} Blast furnace ({cur_b2_pct}% -> 100%)"
            )
        )
        return 100, "P1", reason

    if cur_b2_pct == 0:
        return 0, "P2", None
    tail = f"({cur_b2_pct}% -> 0%, saves +{bf_pig_used_full:.0f} Pig iron/h)"
    if intent_reason:
        prio = "P1" if (pig_gap > 0 or "needs " in intent_reason or "waits for" in intent_reason) else "P2"
        return 0, prio, f"{intent_reason} {tail}"
    if active_step is not None:
        if pig_gap > 0:
            why_m = (
                f"waits for {pig_gap:,} Pig iron while 2*w0 >= w1"
                if metal_gap > 0
                else f"already has enough {scope_lbl}Metal and needs {pig_gap:,} more Pig iron"
            )
            return 0, "P1", f"AI-Planner: {active_step.target_name} {why_m} — disable Blast furnace {tail}"
        return (
            0,
            "P2",
            f"AI-Planner: {active_step.target_name} already has enough {scope_lbl}Metal — disable Blast furnace {tail}",
        )
    return 0, "P2", f"AI-Planner: no waiting step requires Metal (idle) — disable Blast furnace {tail}"


def _plan_single_colony_ai_throttle(
    planet: PlanetState,
    *,
    speedup: float,
    ref_now: float,
    cooldown_map: Mapping[int, float],
    events_map: Mapping[int, object] | None,
    overflow_paused_set: set[int],
    cleared_overflow_pids: set[int] | None,
    adaptive: bool,
    use_empire_pool: bool,
    empire_ctx: _EmpirePoolContext,
    adaptive_ctx: _AdaptiveEmpireContext | None,
    waiting_ai: Sequence[PlannedAction],
    ready_ai: Sequence[PlannedAction],
    idle_complete_pids: AbstractSet[int] = frozenset(),
    toggles_24h_map: Mapping[int, int] | None = None,
) -> PlannedAction | None:
    b2_lvl = planet.building_level(BLAST_FURNACE)
    was_overflow_paused = planet.planet_id in overflow_paused_set
    if b2_lvl <= 0:
        if was_overflow_paused and cleared_overflow_pids is not None:
            cleared_overflow_pids.add(planet.planet_id)
        return None

    rates = getattr(planet, "economy_rates", None) or {}
    cur_b2_pct = max(0, min(100, _safe_strategy_int(rates.get("resource2", 100), 100)))
    e_prod = _safe_strategy_int(getattr(planet.energy, "produced", 0), 0)
    e_used = _safe_strategy_int(getattr(planet.energy, "used", 0), 0)
    res_pig, res_met = _safe_strategy_int(planet.resources.pig_iron, 0), _safe_strategy_int(planet.resources.metal, 0)
    sto_pig, sto_met = _safe_strategy_int(planet.storage.pig_iron, 0), _safe_strategy_int(planet.storage.metal, 0)
    metal_is_full = sto_met > 0 and res_met >= sto_met
    metal_full_with_pig_space = metal_is_full and (sto_pig <= 0 or res_pig < sto_pig)
    metal_has_resume_space = sto_met <= 0 or res_met * 100 < sto_met * METAL_OVERFLOW_RESUME_PCT
    metal_cap_pct = catalog.safe_big_ratio(res_met, sto_met, cap=1e200) if sto_met > 0 else 0.0
    prod_ratio = catalog.safe_big_ratio(e_prod, e_used, cap=1.0) if (e_used > 0 and e_prod < e_used) else 1.0
    bf_pig_used_full = catalog.blast_furnace_pig_iron_used(b2_lvl) * speedup * prod_ratio

    want_smelt, active_step, metal_gap, pig_gap, intent_reason, scope_lbl, p01_blocked = _resolve_colony_smelt_intent(
        planet,
        adaptive=adaptive,
        use_empire_pool=use_empire_pool,
        empire_ctx=empire_ctx,
        adaptive_ctx=adaptive_ctx,
        waiting_ai=waiting_ai,
        ready_ai=ready_ai,
        res_met=res_met,
        res_pig=res_pig,
        e_prod=e_prod,
        e_used=e_used,
        b2_lvl=b2_lvl,
        cur_b2_pct=cur_b2_pct,
        metal_is_full=metal_is_full,
        bf_pig_used_full=bf_pig_used_full,
        idle_complete=planet.planet_id in idle_complete_pids,
        prod_ratio=prod_ratio,
    )
    step_lbl = active_step.target_name if active_step is not None else "next step"
    target_pct, prio, reason = _format_binary_ai_intent(
        cur_b2_pct=cur_b2_pct,
        bf_pig_used_full=bf_pig_used_full,
        want_smelt=want_smelt,
        active_step=active_step,
        step_lbl=step_lbl,
        metal_gap=metal_gap,
        pig_gap=pig_gap,
        intent_reason=intent_reason,
        scope_lbl=scope_lbl,
    )
    detail = (
        intent_reason if (intent_reason and metal_gap <= 0) else f"{step_lbl} needs {metal_gap:,} more {scope_lbl}Metal"
    )
    overflow_resume_reason = (
        f"Metal overflow cleared ({metal_cap_pct * 100:.0f}% < {METAL_OVERFLOW_RESUME_PCT}%) — "
        f"auto-resume Blast furnace (0% -> 100%) for AI-Planner ({detail})"
    )
    return finalize_ai_furnace_decision(
        planet,
        cur_b2_pct=cur_b2_pct,
        target_pct=target_pct,
        prio=prio,
        reason=reason,
        metal_full_with_pig_space=metal_full_with_pig_space,
        metal_has_resume_space=metal_has_resume_space,
        was_overflow_paused=was_overflow_paused,
        metal_cap_pct=metal_cap_pct,
        bf_pig_used_full=bf_pig_used_full,
        ref_now=ref_now,
        cooldown_map=cooldown_map,
        events_map=events_map,
        toggles_24h_map=toggles_24h_map,
        starbase_value_saturated=bool(adaptive_ctx is not None and adaptive_ctx.starbase_value_saturated),
        negative_energy_emergency=bool(cur_b2_pct > 0 and target_pct == 0 and e_prod > 0 and e_prod < e_used),
        p01_blocked=p01_blocked,
        overflow_resume_reason=overflow_resume_reason,
        cleared_overflow_pids=cleared_overflow_pids,
    )


def _run_ai_colony_throttles(
    state: GameState,
    normal_planets: Sequence[PlanetState],
    target_planets: Sequence[PlanetState],
    ai_actions: Sequence[PlannedAction],
    cfg: StrategyConfig,
    *,
    ref_now: float,
    cooldown_map: Mapping[int, float],
    events_map: Mapping[int, object] | None,
    overflow_paused_set: set[int],
    cleared_overflow_pids: set[int] | None,
    inbound_cargo_by_planet: Mapping[int, object] | None,
    in_progress_rem_by_planet: Mapping[int, float] | None,
    in_progress_research_rem_seconds: float | None,
    enable_donor_smelting: bool,
    enable_surplus_smelting: bool,
    idle_complete_set: AbstractSet[int],
    ai_plan_result: Mapping[str, object] | None,
    pig_unprofitable: bool,
    starbase_value_saturated: bool = False,
    starbase_pig_weight: float = 0.0,
    value_weights: PriceVec4 = (0.0, 1.0, 1.0, 0.2),
    toggles_24h_map: Mapping[int, int] | None = None,
    fleet_actions: Sequence[PlannedAction] = (),
) -> list[PlannedAction]:
    adaptive = bool(getattr(cfg, "ai_adaptive_execution", False))
    speedup = max(1.0, _safe_strategy_float(getattr(state, "speedup_factor", 1.0), 1.0))
    ai_steps = [a for a in ai_actions if a.kind in ("BUILD", "WAIT_RESOURCES", "RESEARCH")]
    ready_ai = [a for a in ai_steps if a.executable_now]
    waiting_ai = [a for a in ai_steps if not a.executable_now and not a.missing.is_zero()]
    use_empire_pool = bool(cfg.allow_transport and cfg.allow_multi_planet) and not adaptive
    empire_ctx = _build_empire_pool_context(
        state,
        normal_planets if use_empire_pool else (),
        ready_ai if use_empire_pool else (),
        (waiting_ai[0] if waiting_ai else None) if use_empire_pool else None,
    )
    held_save_sink: dict[int, tuple[PlannedAction | None, str]] = {}
    funded = extract_externally_funded_pig_pids(state, fleet_actions, inbound_cargo_by_planet)
    jit_ctx = JitValueContext(
        value_weights, ai_plan_result, False, pig_unprofitable, held_save_sink, funded, ref_now, events_map
    )
    adaptive_ctx = (
        _build_adaptive_empire_context(
            state,
            normal_planets,
            waiting_ai,
            ready_ai,
            ref_now,
            inbound_cargo_by_planet=inbound_cargo_by_planet,
            in_progress_rem_by_planet=in_progress_rem_by_planet,
            in_progress_research_rem_seconds=in_progress_research_rem_seconds,
            enable_donor_smelting=enable_donor_smelting,
            enable_surplus_smelting=enable_surplus_smelting,
            cfg=cfg,
            ai_plan_result=ai_plan_result,
            pig_unprofitable=pig_unprofitable,
            starbase_value_saturated=starbase_value_saturated,
            starbase_pig_weight=starbase_pig_weight,
            jit_ctx=jit_ctx,
        )
        if adaptive
        else None
    )
    out: list[PlannedAction] = []
    for planet in target_planets:
        locked, lock_act = plan_boost_prep_furnace_lock_for_planet(state, planet, cfg, now_ts=ref_now)
        act = (
            lock_act
            if locked
            else _plan_single_colony_ai_throttle(
                planet,
                speedup=speedup,
                ref_now=ref_now,
                cooldown_map=cooldown_map,
                events_map=events_map,
                overflow_paused_set=overflow_paused_set,
                cleared_overflow_pids=cleared_overflow_pids,
                adaptive=adaptive,
                use_empire_pool=use_empire_pool,
                empire_ctx=empire_ctx,
                adaptive_ctx=adaptive_ctx,
                waiting_ai=waiting_ai,
                ready_ai=ready_ai,
                idle_complete_pids=idle_complete_set,
                toggles_24h_map=toggles_24h_map,
            )
        )
        if act is not None:
            out.append(act)
    for held_step, held_reason in held_save_sink.values():
        annotate_held_save_step(ai_actions, held_step, held_reason)
    return out
