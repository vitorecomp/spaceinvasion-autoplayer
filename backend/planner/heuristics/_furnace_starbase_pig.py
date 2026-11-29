"""Starbase-value saturated-Pig Blast furnace (`b2`) JIT colony controller."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.core.model import PlanetState
from backend.planner.heuristics._common import _safe_strategy_int
from backend.planner.heuristics._furnace_decision import (
    FurnaceDecision,
    decide_planet_blast_furnace,
    resolve_last_furnace_event,
)
from backend.planner.heuristics._furnace_jit_value import (
    DEFAULT_JIT_VALUE_CTX,
    JitValueContext,
    evaluate_jit_save_value,
    is_jit_save_exempt,
)
from backend.planner.heuristics._furnace_surplus import _ColonyNeed
from backend.planner.heuristics._types import (
    AI_SURPLUS_SMELT_REASON_PREFIX,
    SURPLUS_SMELT_METAL_FILL_MAX,
    PlannedAction,
)

STARBASE_PIG_JIT_PAUSE_BUFFER_H: float = 0.25
STARBASE_PIG_JIT_RESUME_BUFFER_H: float = 0.75
STARBASE_PIG_TOLERANCE_DELAY_MIN: float = 15.0
STARBASE_PIG_DEFICIT_STOP_HOURS: float = 1.0
STARBASE_PIG_DEFICIT_START_HOURS: float = 3.0
STARBASE_PIG_EMERGENCY_MIN_DELAY_MIN: float = 60.0
STARBASE_PIG_TOGGLE_WIDEN_THRESHOLD: int = 2
STARBASE_PIG_WIDEN_OFF_COOLDOWN_S: float = 8.0 * 3600.0
STARBASE_PIG_WIDEN_ON_COOLDOWN_S: float = 3.0 * 3600.0


def _next_p01_pig_requirement(
    local_waiting: Sequence[PlannedAction],
    *,
    energy_throttled: bool = False,
) -> tuple[int, PlannedAction | None]:
    """Return `(pig_cost, primary_pig_step)` covering only this colony's next P0/P1 build and research steps."""
    first_build: PlannedAction | None = None
    first_research: PlannedAction | None = None
    for act in local_waiting:
        if act.priority not in ("P0", "P1"):
            continue
        if act.kind == "RESEARCH":
            if first_research is None:
                first_research = act
        elif first_build is None:
            first_build = act
        if first_build is not None and first_research is not None:
            break
    b_pig = max(0, _safe_strategy_int(getattr(first_build.cost, "pig_iron", 0), 0)) if first_build is not None else 0
    r_pig = (
        max(0, _safe_strategy_int(getattr(first_research.cost, "pig_iron", 0), 0)) if first_research is not None else 0
    )
    need_pig = b_pig + r_pig
    cands = [s for s, p in ((first_build, b_pig), (first_research, r_pig)) if s is not None and p > 0]
    for cand in cands:
        if is_jit_save_exempt(cand, energy_throttled=energy_throttled)[0]:
            return need_pig, cand
    return need_pig, (cands[0] if cands else (first_build or first_research))


def _on_reason(w_pig: float, detail: str, *, pig_unprofitable: bool = False) -> str:
    tag = "colony Pig surplus" if pig_unprofitable else "marginal Pig iron saturated"
    return f"{AI_SURPLUS_SMELT_REASON_PREFIX} {tag} (w_pig={w_pig:.2f}); {detail}"


def _check_save_or_hold(
    *,
    planet_id: int,
    step: PlannedAction | None,
    gap: float,
    gross_pig_hr: float,
    net_pig_on: float,
    local_b2_metal_per_hour: float,
    rem_h: float,
    lmg: int,
    pig_gap_i: int,
    w_pig: float,
    jit_ctx: JitValueContext,
) -> tuple[bool, PlannedAction | None, int, int, str | None, bool] | None:
    """Return a stay-ON/resume decision when the `1.5x` Pig-save test rejects pausing, else `None`."""
    verdict = evaluate_jit_save_value(
        step,
        gap_pig=gap,
        gross_pig_hr=gross_pig_hr,
        net_pig_on=net_pig_on,
        local_b2_metal_per_hour=local_b2_metal_per_hour,
        rem_h=rem_h,
        weights=jit_ctx.weights,
        ai_plan_result=jit_ctx.ai_plan_result,
        energy_throttled=jit_ctx.energy_throttled,
    )
    if verdict.allow_off:
        return None
    if jit_ctx.held_save_sink is not None and verdict.held_reason:
        jit_ctx.held_save_sink[planet_id] = (step, verdict.held_reason)
    reason = _on_reason(w_pig, verdict.held_reason, pig_unprofitable=jit_ctx.pig_unprofitable)
    return True, step, lmg, pig_gap_i, reason, False


def _decide_surplus_mine_with_p01_pig(
    *,
    planet_id: int,
    cur_on: bool,
    need_pig: int,
    have_pig: float,
    gross_pig_hr: float,
    net_pig_on: float,
    local_b2_metal_per_hour: float,
    rem_h: float,
    step: PlannedAction | None,
    step_lbl: str,
    lmg: int,
    w_pig: float,
    jit_ctx: JitValueContext,
) -> tuple[bool, PlannedAction | None, int, int, str | None, bool]:
    gap = max(0.0, float(need_pig) - have_pig)
    pig_at_start = have_pig + net_pig_on * rem_h
    t_off_h = (gap / gross_pig_hr) if gross_pig_hr > 0.0 else (math.inf if gap > 0.0 else 0.0)
    pig_gap_i = int(math.ceil(gap))
    unprof = jit_ctx.pig_unprofitable

    if pig_at_start >= float(need_pig):
        detail = f"{step_lbl} Pig covered on mine net" if cur_on else f"{step_lbl} Pig covered; resume smelting Metal"
        return True, step, lmg, pig_gap_i, _on_reason(w_pig, detail, pig_unprofitable=unprof), False

    t_on_h = (gap / net_pig_on) if net_pig_on > 0.0 else math.inf
    extra_delay_min = max(0.0, (t_on_h - max(rem_h, t_off_h)) * 60.0) if math.isfinite(t_on_h) else math.inf
    if cur_on:
        if rem_h > t_off_h + STARBASE_PIG_JIT_PAUSE_BUFFER_H:
            detail = f"queue runway covers JIT Pig refill for {step_lbl}"
            return True, step, lmg, pig_gap_i, _on_reason(w_pig, detail, pig_unprofitable=unprof), False
        if extra_delay_min <= STARBASE_PIG_TOLERANCE_DELAY_MIN:
            detail = f"{step_lbl} Pig delay <= {STARBASE_PIG_TOLERANCE_DELAY_MIN:.0f}m"
            return True, step, lmg, pig_gap_i, _on_reason(w_pig, detail, pig_unprofitable=unprof), False

    held = _check_save_or_hold(
        planet_id=planet_id,
        step=step,
        gap=gap,
        gross_pig_hr=gross_pig_hr,
        net_pig_on=net_pig_on,
        local_b2_metal_per_hour=local_b2_metal_per_hour,
        rem_h=rem_h,
        lmg=lmg,
        pig_gap_i=pig_gap_i,
        w_pig=w_pig,
        jit_ctx=jit_ctx,
    )
    if held is not None:
        return held
    if cur_on:
        emg = rem_h <= 0.0 and gap > 0.0 and extra_delay_min >= STARBASE_PIG_EMERGENCY_MIN_DELAY_MIN
        msg = f"AI-Planner: {step_lbl} needs {max(1, pig_gap_i):,} more Pig iron (JIT save) — disable Blast furnace"
        return False, step, lmg, pig_gap_i, msg, emg
    if (not unprof) and rem_h > 0.0 and rem_h >= t_off_h + STARBASE_PIG_JIT_RESUME_BUFFER_H:
        return True, step, lmg, pig_gap_i, _on_reason(w_pig, f"{step_lbl} Pig covered; resume smelting Metal"), False
    return False, step, lmg, pig_gap_i, None, False


def _decide_deficit_mine_with_p01_pig(
    *,
    planet_id: int,
    cur_on: bool,
    need_pig: int,
    have_pig: float,
    gross_pig_hr: float,
    net_pig_on: float,
    local_b2_metal_per_hour: float,
    rem_h: float,
    step: PlannedAction | None,
    step_lbl: str,
    lmg: int,
    w_pig: float,
    jit_ctx: JitValueContext,
) -> tuple[bool, PlannedAction | None, int, int, str | None, bool]:
    gap = max(0.0, float(need_pig) - have_pig)
    pig_at_start = have_pig + net_pig_on * rem_h
    t_off_h = (gap / gross_pig_hr) if gross_pig_hr > 0.0 else (math.inf if gap > 0.0 else 0.0)
    deficit_hr = max(1e-6, -net_pig_on)
    spare_above = have_pig - float(need_pig)
    pig_gap_i = int(math.ceil(gap))
    unprof = jit_ctx.pig_unprofitable

    if cur_on:
        if pig_at_start >= float(need_pig) and spare_above >= deficit_hr * STARBASE_PIG_DEFICIT_STOP_HOURS:
            detail = f"spare Pig above {step_lbl} covers >= 1h"
            return True, step, lmg, pig_gap_i, _on_reason(w_pig, detail, pig_unprofitable=unprof), False
        if rem_h > t_off_h + STARBASE_PIG_JIT_PAUSE_BUFFER_H and have_pig >= deficit_hr * 0.5:
            detail = f"queue runway covers JIT Pig refill for {step_lbl}"
            return True, step, lmg, pig_gap_i, _on_reason(w_pig, detail, pig_unprofitable=unprof), False
    elif pig_at_start >= float(need_pig) and spare_above >= deficit_hr * STARBASE_PIG_DEFICIT_START_HOURS:
        detail = f"spare Pig above {step_lbl} covers >= 3h"
        return True, step, lmg, pig_gap_i, _on_reason(w_pig, detail, pig_unprofitable=unprof), False

    held = _check_save_or_hold(
        planet_id=planet_id,
        step=step,
        gap=gap,
        gross_pig_hr=gross_pig_hr,
        net_pig_on=net_pig_on,
        local_b2_metal_per_hour=local_b2_metal_per_hour,
        rem_h=rem_h,
        lmg=lmg,
        pig_gap_i=pig_gap_i,
        w_pig=w_pig,
        jit_ctx=jit_ctx,
    )
    if held is not None:
        return held
    if cur_on:
        emg = rem_h <= 0.0 and gap > 0.0
        msg = f"AI-Planner: {step_lbl} needs {max(1, pig_gap_i):,} more Pig iron (JIT save) — disable Blast furnace"
        return False, step, lmg, pig_gap_i, msg, emg
    return False, step, lmg, pig_gap_i, None, False


def starbase_pig_colony_smelt_decision(
    planet: PlanetState,
    need: _ColonyNeed,
    *,
    cur_b2_pct: int,
    metal_is_full: bool,
    empire_energy_ok: bool,
    projected_energy_ok: bool,
    local_b2_metal_per_hour: float,
    pig_mined_per_hour: float,
    w_pig: float,
    jit_ctx: JitValueContext = DEFAULT_JIT_VALUE_CTX,
) -> tuple[bool, PlannedAction | None, int, int, str | None, bool]:
    """Run furnace at 100% under Starbase valuation unless exempt or a Pig save passes the `1.5x` value test."""
    step, lmg, pg = need.active_step, need.local_metal_gap, need.pig_gap
    energy_ok = empire_energy_ok or (cur_b2_pct == 0 and projected_energy_ok)
    if not energy_ok:
        msg = "AI-Planner: insufficient free energy for Blast furnace — disable Blast furnace"
        return False, step, lmg, pg, msg, False
    if metal_is_full:
        return False, step, lmg, pg, None, False

    sto_met = _safe_strategy_int(getattr(planet.storage, "metal", 0), 0)
    res_met = _safe_strategy_int(getattr(planet.resources, "metal", 0), 0)
    if sto_met > 0 and res_met >= sto_met * SURPLUS_SMELT_METAL_FILL_MAX and lmg <= 0:
        cap_pct = int(round(SURPLUS_SMELT_METAL_FILL_MAX * 100))
        msg = (
            f"AI-Planner: Metal warehouse at >= {cap_pct}% capacity — disable Blast furnace to protect storage headroom"
        )
        return False, step, lmg, pg, msg, False

    bf_pig_hr = 2.0 * max(0.0, float(local_b2_metal_per_hour))
    gross_pig_hr = max(0.0, float(pig_mined_per_hour))
    net_pig_on = gross_pig_hr - bf_pig_hr
    need_p01_pig, p01_step = _next_p01_pig_requirement(need.local_waiting, energy_throttled=jit_ctx.energy_throttled)
    p01_lbl = p01_step.target_name if p01_step is not None else need.step_lbl
    cur_on = cur_b2_pct > 0

    if need_p01_pig > 0:
        fn = _decide_surplus_mine_with_p01_pig if net_pig_on >= 0.0 else _decide_deficit_mine_with_p01_pig
        return fn(
            planet_id=planet.planet_id,
            cur_on=cur_on,
            need_pig=need_p01_pig,
            have_pig=float(need.have_pig),
            gross_pig_hr=gross_pig_hr,
            net_pig_on=net_pig_on,
            local_b2_metal_per_hour=local_b2_metal_per_hour,
            rem_h=max(0.0, float(need.eff_rem_h)),
            step=p01_step or step,
            step_lbl=p01_lbl,
            lmg=lmg,
            w_pig=w_pig,
            jit_ctx=jit_ctx,
        )

    if gross_pig_hr > 0.0 or need.have_pig > 0:
        detail = "smelt Pig iron into Metal for Starbases"
        return True, step, lmg, 0, _on_reason(w_pig, detail, pig_unprofitable=jit_ctx.pig_unprofitable), False
    return False, step, lmg, 0, None, False


def starbase_pig_cooldown_suppressed(
    planet_id: int,
    decision: FurnaceDecision,
    *,
    starbase_value_saturated: bool,
    ref_now: float,
    cooldown_map: Mapping[int, float] | None,
    events_map: Mapping[int, object] | None,
    toggles_24h_map: Mapping[int, int] | None,
    was_overflow_paused: bool,
) -> bool:
    """Widen non-emergency toggle spacing when a colony already hit >= 2 toggles in the last 24h."""
    if not starbase_value_saturated or decision.action is None or decision.is_emergency:
        return False
    if not toggles_24h_map:
        return False
    recent_24h = max(0, _safe_strategy_int(toggles_24h_map.get(planet_id, 0), 0))
    if recent_24h < STARBASE_PIG_TOGGLE_WIDEN_THRESHOLD:
        return False
    last_ev = resolve_last_furnace_event(
        planet_id,
        cooldown_map=cooldown_map,
        events_map=events_map,
        was_overflow_paused=was_overflow_paused,
    )
    if last_ev is None:
        return False
    target_pct = _safe_strategy_int(decision.action.target_level, 0)
    min_gap = STARBASE_PIG_WIDEN_ON_COOLDOWN_S if target_pct > 0 else STARBASE_PIG_WIDEN_OFF_COOLDOWN_S
    return (ref_now - last_ev.ts) < min_gap


def finalize_ai_furnace_decision(
    planet: PlanetState,
    *,
    cur_b2_pct: int,
    target_pct: int,
    prio: str,
    reason: str | None,
    metal_full_with_pig_space: bool,
    metal_has_resume_space: bool,
    was_overflow_paused: bool,
    metal_cap_pct: float,
    bf_pig_used_full: float,
    ref_now: float,
    cooldown_map: Mapping[int, float] | None,
    events_map: Mapping[int, object] | None,
    toggles_24h_map: Mapping[int, int] | None,
    starbase_value_saturated: bool,
    negative_energy_emergency: bool,
    p01_blocked: bool,
    overflow_resume_reason: str,
    cleared_overflow_pids: set[int] | None,
) -> PlannedAction | None:
    """Run canonical cooldown/emergency gate plus optional 24h toggle-rate spacing for saturated-Pig mode."""
    decision = decide_planet_blast_furnace(
        planet,
        cur_b2_pct=cur_b2_pct,
        want_target_pct=target_pct,
        want_priority=prio,
        want_reason=reason,
        metal_full_with_pig_space=metal_full_with_pig_space,
        metal_has_resume_space=metal_has_resume_space,
        was_overflow_paused=was_overflow_paused,
        metal_cap_pct=metal_cap_pct,
        bf_pig_used_full=bf_pig_used_full,
        ref_now=ref_now,
        cooldown_map=cooldown_map,
        events_map=events_map,
        negative_energy_emergency=negative_energy_emergency,
        p01_blocked_now_emergency=p01_blocked,
        overflow_resume_reason=overflow_resume_reason,
    )
    if decision.clear_overflow_flag and cleared_overflow_pids is not None:
        cleared_overflow_pids.add(planet.planet_id)
    if starbase_pig_cooldown_suppressed(
        planet.planet_id,
        decision,
        starbase_value_saturated=starbase_value_saturated,
        ref_now=ref_now,
        cooldown_map=cooldown_map,
        events_map=events_map,
        toggles_24h_map=toggles_24h_map,
        was_overflow_paused=was_overflow_paused,
    ):
        return None
    return decision.action


__all__ = [
    "STARBASE_PIG_DEFICIT_START_HOURS",
    "STARBASE_PIG_DEFICIT_STOP_HOURS",
    "STARBASE_PIG_EMERGENCY_MIN_DELAY_MIN",
    "STARBASE_PIG_JIT_PAUSE_BUFFER_H",
    "STARBASE_PIG_JIT_RESUME_BUFFER_H",
    "STARBASE_PIG_TOGGLE_WIDEN_THRESHOLD",
    "STARBASE_PIG_TOLERANCE_DELAY_MIN",
    "STARBASE_PIG_WIDEN_OFF_COOLDOWN_S",
    "STARBASE_PIG_WIDEN_ON_COOLDOWN_S",
    "finalize_ai_furnace_decision",
    "starbase_pig_colony_smelt_decision",
    "starbase_pig_cooldown_suppressed",
]
