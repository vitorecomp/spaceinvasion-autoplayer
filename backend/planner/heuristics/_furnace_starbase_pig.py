"""Starbase-value saturated-Pig Blast furnace (`b2`) JIT colony controller."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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
    evaluate_surplus_mode_pig_save,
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
    b_pig = max(0, _safe_strategy_int(first_build.cost.pig_iron, 0)) if first_build is not None else 0
    r_pig = max(0, _safe_strategy_int(first_research.cost.pig_iron, 0)) if first_research is not None else 0
    need_pig = b_pig + r_pig
    cands = [s for s, p in ((first_build, b_pig), (first_research, r_pig)) if s is not None and p > 0]
    exempt = next((c for c in cands if is_jit_save_exempt(c, energy_throttled=energy_throttled)[0]), None)
    return need_pig, (exempt or (cands[0] if cands else (first_build or first_research)))


def _on_reason(w_pig: float, detail: str, *, pig_unprofitable: bool = False) -> str:
    tag = "colony Pig surplus" if pig_unprofitable else "marginal Pig iron saturated"
    return f"{AI_SURPLUS_SMELT_REASON_PREFIX} {tag} (w_pig={w_pig:.2f}); {detail}"


@dataclass(frozen=True)
class _P01PigCtx:
    """Bundled per-colony Pig save inputs for surplus/deficit furnace dispatch."""

    planet_id: int
    cur_on: bool
    need_pig: int
    pig_storage: int
    have_pig: float
    gross_pig_hr: float
    net_pig_on: float
    b2_m_hr: float
    rem_h: float
    step: PlannedAction | None
    step_lbl: str
    lmg: int
    w_pig: float
    jit_ctx: JitValueContext


def _check_save_or_hold(
    c: _P01PigCtx,
    gap: float,
    pig_gap_i: int,
) -> tuple[tuple[bool, PlannedAction | None, int, int, str | None, bool] | None, str]:
    """Return `(stay_on_decision, off_reason)` evaluating `1.5x` value bar and 24 h starvation bound."""
    allow_off, msg = evaluate_surplus_mode_pig_save(
        c.planet_id,
        c.step,
        gap_pig=gap,
        gross_pig_hr=c.gross_pig_hr,
        net_pig_on=c.net_pig_on,
        local_b2_metal_per_hour=c.b2_m_hr,
        rem_h=c.rem_h,
        jit_ctx=c.jit_ctx,
        cur_b2_pct=100 if c.cur_on else 0,
        need_pig=c.need_pig,
        pig_storage=c.pig_storage,
        require_sb_plan=False,
    )
    if allow_off:
        return None, msg
    return (
        True,
        c.step,
        c.lmg,
        pig_gap_i,
        _on_reason(c.w_pig, msg, pig_unprofitable=c.jit_ctx.pig_unprofitable),
        False,
    ), ""


def _decide_surplus_mine_with_p01_pig(c: _P01PigCtx) -> tuple[bool, PlannedAction | None, int, int, str | None, bool]:
    gap = max(0.0, float(c.need_pig) - c.have_pig)
    pig_at_start = c.have_pig + c.net_pig_on * c.rem_h
    t_off_h = (gap / c.gross_pig_hr) if c.gross_pig_hr > 0.0 else (math.inf if gap > 0.0 else 0.0)
    pig_gap_i = int(math.ceil(gap))
    unprof = c.jit_ctx.pig_unprofitable

    if pig_at_start >= float(c.need_pig):
        detail = (
            f"{c.step_lbl} Pig covered on mine net" if c.cur_on else f"{c.step_lbl} Pig covered; resume smelting Metal"
        )
        return True, c.step, c.lmg, pig_gap_i, _on_reason(c.w_pig, detail, pig_unprofitable=unprof), False

    t_on_h = (gap / c.net_pig_on) if c.net_pig_on > 0.0 else math.inf
    extra_delay_min = max(0.0, (t_on_h - max(c.rem_h, t_off_h)) * 60.0) if math.isfinite(t_on_h) else math.inf
    if c.cur_on:
        if c.rem_h > t_off_h + STARBASE_PIG_JIT_PAUSE_BUFFER_H:
            detail = f"queue runway covers JIT Pig refill for {c.step_lbl}"
            return True, c.step, c.lmg, pig_gap_i, _on_reason(c.w_pig, detail, pig_unprofitable=unprof), False
        if extra_delay_min <= STARBASE_PIG_TOLERANCE_DELAY_MIN:
            detail = f"{c.step_lbl} Pig delay <= {STARBASE_PIG_TOLERANCE_DELAY_MIN:.0f}m"
            return True, c.step, c.lmg, pig_gap_i, _on_reason(c.w_pig, detail, pig_unprofitable=unprof), False

    held, starv_reason = _check_save_or_hold(c, gap, pig_gap_i)
    if held is not None:
        return held
    if c.cur_on:
        emg = c.rem_h <= 0.0 and gap > 0.0 and extra_delay_min >= STARBASE_PIG_EMERGENCY_MIN_DELAY_MIN
        msg = starv_reason or (
            f"AI-Planner: {c.step_lbl} needs {max(1, pig_gap_i):,} more Pig iron (JIT save) — disable Blast furnace"
        )
        return False, c.step, c.lmg, pig_gap_i, msg, emg
    if (not unprof) and c.rem_h > 0.0 and c.rem_h >= t_off_h + STARBASE_PIG_JIT_RESUME_BUFFER_H:
        return (
            True,
            c.step,
            c.lmg,
            pig_gap_i,
            _on_reason(c.w_pig, f"{c.step_lbl} Pig covered; resume smelting Metal"),
            False,
        )
    return False, c.step, c.lmg, pig_gap_i, None, False


def _decide_deficit_mine_with_p01_pig(c: _P01PigCtx) -> tuple[bool, PlannedAction | None, int, int, str | None, bool]:
    gap = max(0.0, float(c.need_pig) - c.have_pig)
    pig_at_start = c.have_pig + c.net_pig_on * c.rem_h
    t_off_h = (gap / c.gross_pig_hr) if c.gross_pig_hr > 0.0 else (math.inf if gap > 0.0 else 0.0)
    deficit_hr = max(1e-6, -c.net_pig_on)
    spare_above = c.have_pig - float(c.need_pig)
    pig_gap_i = int(math.ceil(gap))
    unprof = c.jit_ctx.pig_unprofitable

    if c.cur_on:
        if pig_at_start >= float(c.need_pig) and spare_above >= deficit_hr * STARBASE_PIG_DEFICIT_STOP_HOURS:
            detail = f"spare Pig above {c.step_lbl} covers >= 1h"
            return True, c.step, c.lmg, pig_gap_i, _on_reason(c.w_pig, detail, pig_unprofitable=unprof), False
        if c.rem_h > t_off_h + STARBASE_PIG_JIT_PAUSE_BUFFER_H and c.have_pig >= deficit_hr * 0.5:
            detail = f"queue runway covers JIT Pig refill for {c.step_lbl}"
            return True, c.step, c.lmg, pig_gap_i, _on_reason(c.w_pig, detail, pig_unprofitable=unprof), False
    elif pig_at_start >= float(c.need_pig) and spare_above >= deficit_hr * STARBASE_PIG_DEFICIT_START_HOURS:
        detail = f"spare Pig above {c.step_lbl} covers >= 3h"
        return True, c.step, c.lmg, pig_gap_i, _on_reason(c.w_pig, detail, pig_unprofitable=unprof), False

    held, starv_reason = _check_save_or_hold(c, gap, pig_gap_i)
    if held is not None:
        return held
    if c.cur_on:
        emg = c.rem_h <= 0.0 and gap > 0.0
        msg = starv_reason or (
            f"AI-Planner: {c.step_lbl} needs {max(1, pig_gap_i):,} more Pig iron (JIT save) — disable Blast furnace"
        )
        return False, c.step, c.lmg, pig_gap_i, msg, emg
    return False, c.step, c.lmg, pig_gap_i, None, False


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
    if not (empire_energy_ok or (cur_b2_pct == 0 and projected_energy_ok)):
        return (
            False,
            step,
            lmg,
            pg,
            "AI-Planner: insufficient free energy for Blast furnace — disable Blast furnace",
            False,
        )
    if metal_is_full:
        return False, step, lmg, pg, None, False
    sto_met, res_met = _safe_strategy_int(planet.storage.metal, 0), _safe_strategy_int(planet.resources.metal, 0)
    if sto_met > 0 and res_met >= sto_met * SURPLUS_SMELT_METAL_FILL_MAX and lmg <= 0:
        cap = int(round(SURPLUS_SMELT_METAL_FILL_MAX * 100))
        return (
            False,
            step,
            lmg,
            pg,
            f"AI-Planner: Metal warehouse at >= {cap}% capacity — disable Blast furnace to protect storage headroom",
            False,
        )
    bf_pig_hr, gross_pig_hr = 2.0 * max(0.0, float(local_b2_metal_per_hour)), max(0.0, float(pig_mined_per_hour))
    net_pig_on = gross_pig_hr - bf_pig_hr
    need_p01_pig, p01_step = _next_p01_pig_requirement(need.local_waiting, energy_throttled=jit_ctx.energy_throttled)
    p01_lbl, cur_on = (p01_step.target_name if p01_step is not None else need.step_lbl), (cur_b2_pct > 0)

    if need_p01_pig > 0:
        fn = _decide_surplus_mine_with_p01_pig if net_pig_on >= 0.0 else _decide_deficit_mine_with_p01_pig
        return fn(
            _P01PigCtx(
                planet.planet_id,
                cur_on,
                need_p01_pig,
                need.sto_pig,
                float(need.have_pig),
                gross_pig_hr,
                net_pig_on,
                local_b2_metal_per_hour,
                max(0.0, float(need.eff_rem_h)),
                p01_step or step,
                p01_lbl,
                lmg,
                w_pig,
                jit_ctx,
            )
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
    if (
        not starbase_value_saturated
        or decision.action is None
        or decision.is_emergency
        or not toggles_24h_map
        or max(0, _safe_strategy_int(toggles_24h_map.get(planet_id, 0), 0)) < STARBASE_PIG_TOGGLE_WIDEN_THRESHOLD
    ):
        return False
    last_ev = resolve_last_furnace_event(
        planet_id, cooldown_map=cooldown_map, events_map=events_map, was_overflow_paused=was_overflow_paused
    )
    if last_ev is None:
        return False
    min_gap = (
        STARBASE_PIG_WIDEN_ON_COOLDOWN_S
        if _safe_strategy_int(decision.action.target_level, 0) > 0
        else STARBASE_PIG_WIDEN_OFF_COOLDOWN_S
    )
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
    suppressed = starbase_pig_cooldown_suppressed(
        planet.planet_id,
        decision,
        starbase_value_saturated=starbase_value_saturated,
        ref_now=ref_now,
        cooldown_map=cooldown_map,
        events_map=events_map,
        toggles_24h_map=toggles_24h_map,
        was_overflow_paused=was_overflow_paused,
    )
    return None if suppressed else decision.action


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
