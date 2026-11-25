"""Surplus smelting-ahead (`#472`) and empire-arm evaluation helpers for Blast furnace control."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import math

from backend.core.model import PlanetState
from backend.planner._merchant_pig_reserve import PlanetPigLookahead
from backend.planner.heuristics._cargo_helpers import _inbound_resource_value
from backend.planner.heuristics._common import _safe_strategy_int
from backend.planner.heuristics._types import (
    AI_SURPLUS_SMELT_REASON_PREFIX,
    EMPIRE_SMELT_MIN_SPARE_PIG,
    FURNACE_SHORT_LOOKAHEAD_HOURS,
    SURPLUS_SMELT_METAL_FILL_MAX,
    SURPLUS_SMELT_START_HOURS,
    SURPLUS_SMELT_STOP_HOURS,
    PlannedAction,
)


@dataclass(frozen=True)
class _ColonyNeed:
    """Resolved per-colony waiting/ready requirements and queue wait runway."""

    active_step: PlannedAction | None
    step_lbl: str
    local_waiting: list[PlannedAction]
    local_ready: list[PlannedAction]
    need_pig: int
    have_metal: int
    have_pig: int
    local_metal_gap: int
    pig_gap: int
    res_pig: int
    sto_pig: int
    rem_build_sec: float
    rem_research_sec: float
    eff_rem_h: float


def _sum_action_cost(acts: Sequence[PlannedAction], key: str) -> int:
    return sum(max(0, _safe_strategy_int(getattr(a.cost, key, 0), 0)) for a in acts)


def _compute_local_adaptive_trigger(
    local_waiting: Sequence[PlannedAction],
    *,
    have_metal: int,
    local_metal_gap: int,
    rate_m_hr: float,
    rem_build_sec: float,
    rem_research_sec: float,
    step_lbl: str,
) -> tuple[float | None, float | None, str]:
    build_waiting = [a for a in local_waiting if a.kind != "RESEARCH"]
    res_waiting = [a for a in local_waiting if a.kind == "RESEARCH"]
    eff_rem_b, eff_rem_r = max(0.0, float(rem_build_sec)), max(0.0, float(rem_research_sec))

    if build_waiting and (b_gap := max(0, _sum_action_cost(build_waiting, "metal") - have_metal)) > 0:
        b_smelt = (b_gap / rate_m_hr) * 3600.0
        if eff_rem_b <= b_smelt:
            return eff_rem_b, b_smelt, build_waiting[0].target_name
    if res_waiting and (r_gap := max(0, _sum_action_cost(res_waiting, "metal") - have_metal)) > 0:
        r_smelt = (r_gap / rate_m_hr) * 3600.0
        if eff_rem_r <= r_smelt:
            return eff_rem_r, r_smelt, res_waiting[0].target_name
    if build_waiting and res_waiting:
        comb_rem, comb_smelt = max(eff_rem_b, eff_rem_r), (local_metal_gap / rate_m_hr) * 3600.0
        if comb_rem <= comb_smelt:
            return comb_rem, comb_smelt, step_lbl
    return None, None, step_lbl


def _resolve_colony_need(
    planet: PlanetState,
    *,
    waiting_ai: Sequence[PlannedAction],
    ready_ai: Sequence[PlannedAction],
    inbound: object,
    rem_build_sec: float,
    rem_research_sec: float,
) -> _ColonyNeed:
    pid = planet.planet_id
    local_waiting = [a for a in waiting_ai if a.planet_id == pid]
    local_ready = [a for a in ready_ai if a.planet_id == pid]
    active_step = local_waiting[0] if local_waiting else None
    res_met = _safe_strategy_int(getattr(planet.resources, "metal", 0), 0)
    res_pig = _safe_strategy_int(getattr(planet.resources, "pig_iron", 0), 0)
    sto_pig = _safe_strategy_int(getattr(planet.storage, "pig_iron", 0), 0)
    need_metal, need_pig = _sum_action_cost(local_waiting, "metal"), _sum_action_cost(local_waiting, "pig_iron")
    have_metal = max(0, res_met - _sum_action_cost(local_ready, "metal")) + _inbound_resource_value(inbound, "metal")
    have_pig = max(0, res_pig - _sum_action_cost(local_ready, "pig_iron")) + _inbound_resource_value(
        inbound, "pig_iron"
    )
    has_bld = any(a.kind != "RESEARCH" for a in local_waiting)
    eff_rem_h = max(0.0, float(rem_build_sec if has_bld else rem_research_sec)) / 3600.0
    return _ColonyNeed(
        active_step=active_step,
        step_lbl=active_step.target_name if active_step is not None else "next step",
        local_waiting=local_waiting,
        local_ready=local_ready,
        need_pig=need_pig,
        have_metal=have_metal,
        have_pig=have_pig,
        local_metal_gap=max(0, need_metal - have_metal) if local_waiting else 0,
        pig_gap=max(0, need_pig - have_pig) if local_waiting else 0,
        res_pig=res_pig,
        sto_pig=sto_pig,
        rem_build_sec=rem_build_sec,
        rem_research_sec=rem_research_sec,
        eff_rem_h=eff_rem_h,
    )


def _adaptive_empire_arm_reason(
    need: _ColonyNeed,
    *,
    cur_b2_pct: int,
    metal_is_full: bool,
    donor_need: bool,
    donor_hold: bool,
    donor_gap: int,
    empire_pig_tight: bool,
    empire_pig_short: bool,
    empire_energy_ok: bool,
    local_b2_metal_per_hour: float,
) -> str | None:
    """Plan v4 empire smelting arm: return reason string when colony should smelt spare Pig iron."""
    furnace_on = cur_b2_pct > 0
    empire_short = donor_need or (furnace_on and donor_hold)
    pig_blocked = empire_pig_short or (empire_pig_tight and not furnace_on)
    if not (empire_short and empire_energy_ok and not metal_is_full and not pig_blocked):
        return None
    pig_per_hour = 2.0 * max(0.0, float(local_b2_metal_per_hour))
    pig_spare = max(0, need.res_pig - _sum_action_cost(need.local_ready, "pig_iron")) - need.need_pig
    pig_fine = (
        pig_spare > 0
        if furnace_on
        else (
            pig_spare >= max(EMPIRE_SMELT_MIN_SPARE_PIG, pig_per_hour)
            or (need.sto_pig > 0 and pig_spare * 2 >= need.sto_pig)
        )
    )
    if not pig_fine:
        return None
    why = (
        f"empire waiting steps need {donor_gap:,} more Metal than pooled + in-flight stock"
        if donor_gap > 0
        else "pooled Metal is still within 10% of what the empire's waiting steps need"
    )
    return f"AI-Planner empire: {why}; smelt this colony's spare Pig iron ({pig_spare:,} above its own steps)"


def _adaptive_surplus_arm_reason(
    planet: PlanetState,
    *,
    enabled: bool,
    furnace_on: bool,
    pig_spare: int,
    local_b2_metal_per_hour: float,
    pig_mined_per_hour: float,
) -> tuple[str | None, str | None]:
    """Return `(on_reason, off_reason)` evaluating invariant Pig surplus vs upcoming steps."""
    pig_per_hour = 2.0 * max(0.0, float(local_b2_metal_per_hour))
    if not enabled or pig_per_hour <= 0.0:
        return None, None
    sto_met = _safe_strategy_int(getattr(planet.storage, "metal", 0), 0)
    res_met = _safe_strategy_int(getattr(planet.resources, "metal", 0), 0)
    if sto_met > 0 and res_met >= sto_met * SURPLUS_SMELT_METAL_FILL_MAX:
        return None, (
            f"AI-Planner: Metal warehouse at >= {int(round(SURPLUS_SMELT_METAL_FILL_MAX * 100))}% capacity — "
            "disable Blast furnace to protect storage headroom"
        )
    if pig_spare <= 0:
        return None, (
            "AI-Planner: colony Pig iron stock + mine output needed for upcoming planned steps — "
            "disable Blast furnace to preserve build Pig iron"
        )
    head = f"{AI_SURPLUS_SMELT_REASON_PREFIX} this colony holds {pig_spare:,} Pig iron above its own steps"
    tail = "smelt ahead for the Metal the next steps will ask for"
    shortfall = pig_per_hour - max(0.0, float(pig_mined_per_hour))
    if shortfall <= 0.0:
        if not furnace_on and pig_spare < max(EMPIRE_SMELT_MIN_SPARE_PIG, pig_per_hour):
            return None, None
        return f"{head} and its mine makes more than the furnace uses; {tail}", None
    hours = pig_spare / shortfall
    if hours < SURPLUS_SMELT_STOP_HOURS:
        return None, (
            f"AI-Planner: spare Pig iron covers only {hours:.1f}h (< {SURPLUS_SMELT_STOP_HOURS:.0f}h stop margin) — "
            "disable Blast furnace"
        )
    if not furnace_on and hours < SURPLUS_SMELT_START_HOURS:
        return None, None
    return f"{head}, {hours:,.0f} h of what the furnace uses beyond the mine; {tail}", None


def _surplus_local_metal_decision(
    need: _ColonyNeed,
    *,
    cur_b2_pct: int,
    local_b2_metal_per_hour: float,
    stay_note: str,
) -> tuple[bool, PlannedAction | None, int, int, str | None, bool] | None:
    if need.local_metal_gap <= 0:
        return None
    p01_met = bool(need.active_step is not None and need.active_step.priority in ("P0", "P1") and need.eff_rem_h <= 0.0)
    if cur_b2_pct > 0:
        msg = f"AI-Planner: {need.step_lbl} needs {need.local_metal_gap:,} more Metal on this colony{stay_note}"
        return True, need.active_step, need.local_metal_gap, need.pig_gap, msg, p01_met
    t_rem, t_smelt, t_lbl = _compute_local_adaptive_trigger(
        need.local_waiting,
        have_metal=need.have_metal,
        local_metal_gap=need.local_metal_gap,
        rate_m_hr=max(1e-6, float(local_b2_metal_per_hour)),
        rem_build_sec=need.rem_build_sec,
        rem_research_sec=need.rem_research_sec,
        step_lbl=need.step_lbl,
    )
    if t_rem is None or t_smelt is None:
        return None
    msg = (
        f"AI-Planner: {t_lbl} needs {need.local_metal_gap:,} more Metal on this colony "
        f"(queue free in {t_rem / 60.0:.0f} min, smelting closes gap in {t_smelt / 60.0:.0f} min)"
    )
    return True, need.active_step, need.local_metal_gap, need.pig_gap, msg, p01_met


def _surplus_unprofitable_decision(
    need: _ColonyNeed,
    *,
    cur_b2_pct: int,
    local_b2_metal_per_hour: float,
    p01_emg: bool,
) -> tuple[bool, PlannedAction | None, int, int, str | None, bool]:
    step, lmg, pg = need.active_step, need.local_metal_gap, need.pig_gap
    if pg > 0:
        msg = f"AI-Planner: {need.step_lbl} waits for {pg:,} Pig iron while 2*w0 >= w1 — disable Blast furnace"
        return False, step, lmg, pg, msg, p01_emg
    loc = _surplus_local_metal_decision(
        need, cur_b2_pct=cur_b2_pct, local_b2_metal_per_hour=local_b2_metal_per_hour, stay_note=""
    )
    if loc is not None:
        return loc
    return (
        False,
        step,
        lmg,
        pg,
        "AI-Planner: Pig iron smelting unprofitable (2*w0 >= w1) — disable Blast furnace",
        False,
    )


def _surplus_empire_or_ahead(
    planet: PlanetState,
    need: _ColonyNeed,
    *,
    cur_b2_pct: int,
    metal_is_full: bool,
    energy_ok: bool,
    donor_need: bool,
    donor_hold: bool,
    donor_gap: int,
    empire_pig_tight: bool,
    empire_pig_short: bool,
    local_b2_metal_per_hour: float,
    pig_mined_per_hour: float,
    net_pig_hr_on: float,
    lookahead: PlanetPigLookahead,
    empire_horizon_covered: bool,
    lookahead_hours: float,
) -> tuple[bool, PlannedAction | None, int, int, str | None, bool]:
    step, lmg, pg = need.active_step, need.local_metal_gap, need.pig_gap
    emp_r = _adaptive_empire_arm_reason(
        need,
        cur_b2_pct=cur_b2_pct,
        metal_is_full=metal_is_full,
        donor_need=donor_need,
        donor_hold=donor_hold,
        donor_gap=donor_gap,
        empire_pig_tight=empire_pig_tight,
        empire_pig_short=empire_pig_short,
        empire_energy_ok=energy_ok,
        local_b2_metal_per_hour=local_b2_metal_per_hour,
    )
    if emp_r is not None:
        return True, step, donor_gap, pg, emp_r, False
    shortfall = 2.0 * max(0.0, float(local_b2_metal_per_hour)) - max(0.0, float(pig_mined_per_hour))
    win_pig, win_h = (
        (lookahead.short_pig, FURNACE_SHORT_LOOKAHEAD_HOURS)
        if shortfall <= 0.0
        else (lookahead.window_pig, lookahead_hours)
    )
    upcoming_keep = max(0, math.ceil(float(win_pig) - max(0.0, net_pig_hr_on) * win_h))
    pig_at_q = max(0, need.res_pig - _sum_action_cost(need.local_ready, "pig_iron")) + round(
        max(0.0, net_pig_hr_on) * need.eff_rem_h
    )
    on_r, off_r = _adaptive_surplus_arm_reason(
        planet,
        enabled=not metal_is_full,
        furnace_on=cur_b2_pct > 0,
        pig_spare=pig_at_q - need.need_pig - upcoming_keep,
        local_b2_metal_per_hour=local_b2_metal_per_hour,
        pig_mined_per_hour=pig_mined_per_hour,
    )
    return (True, step, 0, pg, on_r, False) if on_r is not None else (False, step, lmg, pg, off_r, False)


def _surplus_mode_decision(
    planet: PlanetState,
    need: _ColonyNeed,
    *,
    cur_b2_pct: int,
    metal_is_full: bool,
    pig_unprofitable: bool,
    empire_pig_short: bool,
    empire_energy_ok: bool,
    projected_energy_ok: bool,
    local_b2_metal_per_hour: float,
    pig_mined_per_hour: float,
    lookahead: PlanetPigLookahead,
    empire_horizon_covered: bool,
    lookahead_hours: float,
    donor_need: bool,
    donor_hold: bool,
    donor_gap: int,
    empire_pig_tight: bool,
) -> tuple[bool, PlannedAction | None, int, int, str | None, bool]:
    """Rule #472: ON whenever smelting pays (`w_1 > 2*w_0`) and Pig + mine covers planned steps."""
    bf_pig_hr = 2.0 * max(0.0, float(local_b2_metal_per_hour))
    net_pig_hr_on = max(0.0, float(pig_mined_per_hour)) - bf_pig_hr
    step, lmg, pg = need.active_step, need.local_metal_gap, need.pig_gap
    p01_emg = bool(step is not None and step.priority in ("P0", "P1") and need.eff_rem_h <= 0.0)

    if pig_unprofitable:
        return _surplus_unprofitable_decision(
            need, cur_b2_pct=cur_b2_pct, local_b2_metal_per_hour=local_b2_metal_per_hour, p01_emg=p01_emg
        )

    if need.need_pig > 0 and (
        float(need.have_pig) + (net_pig_hr_on * need.eff_rem_h if need.eff_rem_h > 0.0 else 0.0)
    ) < float(need.need_pig):
        msg = f"AI-Planner: {need.step_lbl} needs {max(1, need.need_pig - need.have_pig):,} more Pig iron — disable Blast furnace"
        return False, step, lmg, pg, msg, p01_emg
    if empire_pig_short:
        return (
            False,
            step,
            lmg,
            pg,
            "AI-Planner: empire waiting steps are short of Pig iron — disable Blast furnace",
            False,
        )

    if not metal_is_full:
        loc = _surplus_local_metal_decision(
            need, cur_b2_pct=cur_b2_pct, local_b2_metal_per_hour=local_b2_metal_per_hour, stay_note=" (stay smelting)"
        )
        if loc is not None:
            return loc

    energy_ok = empire_energy_ok or (cur_b2_pct == 0 and projected_energy_ok)
    if not energy_ok:
        return (
            False,
            step,
            lmg,
            pg,
            "AI-Planner: insufficient free energy for Blast furnace — disable Blast furnace",
            False,
        )

    return _surplus_empire_or_ahead(
        planet,
        need,
        cur_b2_pct=cur_b2_pct,
        metal_is_full=metal_is_full,
        energy_ok=energy_ok,
        donor_need=donor_need,
        donor_hold=donor_hold,
        donor_gap=donor_gap,
        empire_pig_tight=empire_pig_tight,
        empire_pig_short=empire_pig_short,
        local_b2_metal_per_hour=local_b2_metal_per_hour,
        pig_mined_per_hour=pig_mined_per_hour,
        net_pig_hr_on=net_pig_hr_on,
        lookahead=lookahead,
        empire_horizon_covered=empire_horizon_covered,
        lookahead_hours=lookahead_hours,
    )
