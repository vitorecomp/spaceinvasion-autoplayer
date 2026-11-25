"""Plan v2/v4 adaptive per-colony and empire smelting decision helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from backend.combat.flight import normalize_coords
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState
from backend.planner._merchant_pig_reserve import compute_empire_pig_keep_map
from backend.planner.eta import estimate_planet_hourly_economy
from backend.planner.heuristics._cargo_helpers import (
    _fallback_inbound_cargo_by_planet,
    _friendly_cargo_flights,
    _inbound_resource_value,
)
from backend.planner.heuristics._common import (
    _safe_strategy_float,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._types import (
    AI_SURPLUS_SMELT_REASON_PREFIX,
    EMPIRE_SMELT_HOLD_RATIO,
    EMPIRE_SMELT_MIN_SPARE_PIG,
    SURPLUS_SMELT_METAL_FILL_MAX,
    SURPLUS_SMELT_START_HOURS,
    SURPLUS_SMELT_STOP_HOURS,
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
    pig_mined_by_pid: Mapping[int, float] = field(default_factory=dict)
    pig_keep_by_pid: Mapping[int, int] = field(default_factory=dict)


def _sum_action_cost(acts: Sequence[PlannedAction], key: str) -> int:
    return sum(max(0, _safe_strategy_int(getattr(a.cost, key, 0), 0)) for a in acts)


def _fallback_queue_remaining_seconds(
    state: GameState,
    now_ts: float,
) -> tuple[dict[int, float], float]:
    """Derive `(build_rem_by_planet_id, research_rem_seconds)` from `state.active_queues`."""
    build_rem: dict[int, float] = {}
    res_rem = 0.0
    by_coords: dict[str, int] = {}
    for p in getattr(state, "planets", None) or ():
        nc = normalize_coords(getattr(p, "coords", "") or "")
        if nc:
            by_coords[nc] = p.planet_id
    active_p = state.active_planet()
    active_pid = active_p.planet_id if active_p is not None else None
    ref_ts = max(0.0, _safe_strategy_float(now_ts, 0.0))
    if ref_ts <= 0.0:
        ref_ts = max(0.0, _safe_strategy_float(getattr(state, "timestamp", 0.0), 0.0))

    for q in getattr(state, "active_queues", None) or ():
        cat = _safe_strategy_str(getattr(q, "category", "")).strip().lower()
        if cat not in ("building", "research"):
            continue
        fin_ts = _safe_strategy_float(getattr(q, "finish_ts", None), 0.0)
        if fin_ts > 0.0 and ref_ts > 0.0:
            rem_s = max(0.0, fin_ts - ref_ts)
        else:
            rem_s = max(0.0, _safe_strategy_float(getattr(q, "remaining_seconds", None), 0.0))
        if rem_s <= 0.0:
            continue
        if cat == "research":
            if rem_s > res_rem:
                res_rem = rem_s
        else:
            orig_c = normalize_coords(getattr(q, "origin_coords", "") or "")
            pid = by_coords.get(orig_c) if orig_c else active_pid
            if pid is not None and rem_s > build_rem.get(pid, 0.0):
                build_rem[pid] = rem_s
    return build_rem, res_rem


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
    eff_rem_build = max(0.0, float(rem_build_sec))
    eff_rem_res = max(0.0, float(rem_research_sec))

    if build_waiting:
        b_gap = max(0, _sum_action_cost(build_waiting, "metal") - have_metal)
        if b_gap > 0:
            b_smelt = (b_gap / rate_m_hr) * 3600.0
            if eff_rem_build <= b_smelt:
                return eff_rem_build, b_smelt, build_waiting[0].target_name
    if res_waiting:
        r_gap = max(0, _sum_action_cost(res_waiting, "metal") - have_metal)
        if r_gap > 0:
            r_smelt = (r_gap / rate_m_hr) * 3600.0
            if eff_rem_res <= r_smelt:
                return eff_rem_res, r_smelt, res_waiting[0].target_name
    if build_waiting and res_waiting:
        comb_rem = max(eff_rem_build, eff_rem_res)
        comb_smelt = (local_metal_gap / rate_m_hr) * 3600.0
        if comb_rem <= comb_smelt:
            return comb_rem, comb_smelt, step_lbl
    return None, None, step_lbl


def _adaptive_empire_arm_reason(
    *,
    cur_b2_pct: int,
    metal_is_full: bool,
    donor_need: bool,
    donor_hold: bool,
    donor_gap: int,
    empire_pig_tight: bool,
    empire_pig_short: bool,
    empire_energy_ok: bool,
    res_pig: int,
    sto_pig: int,
    local_ready: Sequence[PlannedAction],
    need_pig: int,
    local_b2_metal_per_hour: float,
) -> str | None:
    """Plan v4 empire smelting arm: return reason string when colony should smelt spare Pig iron."""
    furnace_on = cur_b2_pct > 0
    empire_short = donor_need or (furnace_on and donor_hold)
    pig_blocked = empire_pig_short or (empire_pig_tight and not furnace_on)
    if not (empire_short and empire_energy_ok and not metal_is_full and not pig_blocked):
        return None
    pig_per_hour = 2.0 * max(0.0, float(local_b2_metal_per_hour))
    pig_spare = max(0, res_pig - _sum_action_cost(local_ready, "pig_iron")) - need_pig
    if furnace_on:
        pig_fine = pig_spare > 0
    else:
        pig_fine = pig_spare >= max(EMPIRE_SMELT_MIN_SPARE_PIG, pig_per_hour) or (
            sto_pig > 0 and pig_spare * 2 >= sto_pig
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
    pig_blocked: bool,
    pig_spare: int,
    local_b2_metal_per_hour: float,
    pig_mined_per_hour: float,
) -> str | None:
    """Smelting ahead: return the reason when the colony should smelt Pig iron its own steps do not need.

    Steps ask for Metal in lumps and a furnace makes it at a steady rate. A furnace that stops whenever
    the waiting steps are paid for leaves the next Metal step to wait for hours while Pig iron piles up.
    It therefore keeps running on the spare: the Pig iron above the cost of the colony's own waiting steps.

    Where the mine makes more Pig iron than the furnace uses, smelting never eats into that spare, so the
    furnace starts once the spare is a real reserve (the larger of `EMPIRE_SMELT_MIN_SPARE_PIG` and an
    hour of its use) and runs while any spare is left. Where the furnace uses more than the mine makes,
    it starts with `SURPLUS_SMELT_START_HOURS` of that shortfall in spare and stops below
    `SURPLUS_SMELT_STOP_HOURS`. It never runs while the empire's waiting steps are short of Pig iron,
    without the energy, or once the colony's Metal warehouse is `SURPLUS_SMELT_METAL_FILL_MAX` full.
    """
    pig_per_hour = 2.0 * max(0.0, float(local_b2_metal_per_hour))
    if not enabled or pig_blocked or pig_per_hour <= 0.0 or pig_spare <= 0:
        return None
    sto_met = _safe_strategy_int(getattr(planet.storage, "metal", 0), 0)
    res_met = _safe_strategy_int(getattr(planet.resources, "metal", 0), 0)
    if sto_met > 0 and res_met >= sto_met * SURPLUS_SMELT_METAL_FILL_MAX:
        return None
    head = f"{AI_SURPLUS_SMELT_REASON_PREFIX} this colony holds {pig_spare:,} Pig iron above its own steps"
    tail = "smelt ahead for the Metal the next steps will ask for"
    shortfall = pig_per_hour - max(0.0, float(pig_mined_per_hour))
    if shortfall <= 0.0:
        if not furnace_on and pig_spare < max(EMPIRE_SMELT_MIN_SPARE_PIG, pig_per_hour):
            return None
        return f"{head} and its mine makes more than the furnace uses; {tail}"
    hours = pig_spare / shortfall
    if hours < (SURPLUS_SMELT_STOP_HOURS if furnace_on else SURPLUS_SMELT_START_HOURS):
        return None
    return f"{head}, {hours:,.0f} h of what the furnace uses beyond the mine; {tail}"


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
    surplus_smelting: bool = False,
    pig_mined_per_hour: float = 0.0,
    pig_unprofitable: bool = False,
    upcoming_pig_keep: int = 0,
) -> tuple[bool, PlannedAction | None, int, int, str | None]:
    """Per-colony furnace decision for adaptive mode: `(want_smelt, step, metal_gap, pig_gap, on_reason)`."""
    pid = planet.planet_id
    local_waiting = [a for a in waiting_ai if a.planet_id == pid]
    local_ready = [a for a in ready_ai if a.planet_id == pid]
    active_step = local_waiting[0] if local_waiting else None

    res_met = _safe_strategy_int(getattr(planet.resources, "metal", 0), 0)
    res_pig = _safe_strategy_int(getattr(planet.resources, "pig_iron", 0), 0)
    sto_pig = _safe_strategy_int(getattr(planet.storage, "pig_iron", 0), 0)
    need_metal, need_pig = _sum_action_cost(local_waiting, "metal"), _sum_action_cost(local_waiting, "pig_iron")
    have_metal = max(0, res_met - _sum_action_cost(local_ready, "metal")) + _inbound_resource_value(inbound, "metal")
    in_pig = _inbound_resource_value(inbound, "pig_iron")
    have_pig = max(0, res_pig - _sum_action_cost(local_ready, "pig_iron")) + in_pig
    local_metal_gap = max(0, need_metal - have_metal) if local_waiting else 0
    pig_gap = max(0, need_pig - have_pig) if local_waiting else 0
    step_lbl = active_step.target_name if active_step is not None else "next step"
    if pig_unprofitable and pig_gap > 0:
        return False, active_step, local_metal_gap, pig_gap, None

    if local_metal_gap > 0:
        if cur_b2_pct > 0:
            msg = f"AI-Planner: {step_lbl} needs {local_metal_gap:,} more Metal on this colony (stay smelting)"
            return True, active_step, local_metal_gap, pig_gap, msg
        trigger_rem, trigger_smelt, trigger_lbl = _compute_local_adaptive_trigger(
            local_waiting,
            have_metal=have_metal,
            local_metal_gap=local_metal_gap,
            rate_m_hr=max(1e-6, float(local_b2_metal_per_hour)),
            rem_build_sec=rem_build_sec,
            rem_research_sec=rem_research_sec,
            step_lbl=step_lbl,
        )
        if trigger_rem is not None and trigger_smelt is not None:
            return (
                True,
                active_step,
                local_metal_gap,
                pig_gap,
                f"AI-Planner: {trigger_lbl} needs {local_metal_gap:,} more Metal on this colony "
                f"(queue free in {trigger_rem / 60.0:.0f} min, smelting closes gap in {trigger_smelt / 60.0:.0f} min)",
            )

    empire_reason = _adaptive_empire_arm_reason(
        cur_b2_pct=cur_b2_pct,
        metal_is_full=metal_is_full,
        donor_need=donor_need,
        donor_hold=donor_hold,
        donor_gap=donor_gap,
        empire_pig_tight=empire_pig_tight,
        empire_pig_short=empire_pig_short or pig_unprofitable,
        empire_energy_ok=empire_energy_ok,
        res_pig=res_pig,
        sto_pig=sto_pig,
        local_ready=local_ready,
        need_pig=need_pig,
        local_b2_metal_per_hour=local_b2_metal_per_hour,
    )
    if empire_reason is not None:
        return True, active_step, donor_gap, pig_gap, empire_reason

    surplus_reason = _adaptive_surplus_arm_reason(
        planet,
        enabled=surplus_smelting and empire_energy_ok and not metal_is_full and not pig_unprofitable,
        furnace_on=cur_b2_pct > 0,
        pig_blocked=empire_pig_short or pig_unprofitable or (empire_pig_tight and cur_b2_pct <= 0),
        pig_spare=max(0, res_pig - _sum_action_cost(local_ready, "pig_iron")) - need_pig - max(0, upcoming_pig_keep),
        local_b2_metal_per_hour=local_b2_metal_per_hour,
        pig_mined_per_hour=pig_mined_per_hour,
    )
    if surplus_reason is not None:
        return True, active_step, 0, pig_gap, surplus_reason
    return False, active_step, local_metal_gap, pig_gap, None


def _pig_mined_by_planet(state: GameState, planets: Sequence[PlanetState]) -> dict[int, float]:
    """Pig iron each colony's mine makes per hour, before its furnace takes any."""
    return {
        p.planet_id: max(
            0.0, _safe_strategy_float(estimate_planet_hourly_economy(state, p).get("pig_iron_gross_per_hr"), 0.0)
        )
        for p in planets
    }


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
        )

    flying_cargo = [cargo for cargo, _d, _o, _r in _friendly_cargo_flights(state)]

    def _empire_need_and_pool(res_key: str) -> tuple[int, int]:
        need = _sum_action_cost(waiting_ai, res_key)
        ready = _sum_action_cost(ready_ai, res_key)
        stock = sum(max(0, _safe_strategy_int(getattr(p.resources, res_key, 0), 0)) for p in normal_planets)
        flying = sum(_inbound_resource_value(cargo, res_key) for cargo in flying_cargo)
        return need, max(0, stock - ready) + flying

    emp_need_metal, pooled_metal = _empire_need_and_pool("metal")
    donor_gap = max(0, emp_need_metal - pooled_metal)
    emp_need_pig, pooled_pig = _empire_need_and_pool("pig_iron")
    pig_keep_by_pid = (
        compute_empire_pig_keep_map(
            state,
            normal_planets,
            cfg,
            waiting_ai=waiting_ai,
            ready_ai=ready_ai,
            ai_plan_result=ai_plan_result,
            now_ts=ref_now,
        )
        if (enable_surplus_smelting and cfg is not None and ai_plan_result is not None)
        else {}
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
        pig_mined_by_pid=_pig_mined_by_planet(state, normal_planets) if enable_surplus_smelting else {},
        pig_keep_by_pid=pig_keep_by_pid,
    )
