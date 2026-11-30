"""Demand-driven Blast furnace (`b2`) control for `economy_focus='rank'`.

In `'rank'` mode, Blast furnaces NEVER smelt for the Starbase sink (`s16`) or speculative surplus.
They run ON (`100%`) ONLY when:
1. A funded non-starbase step needs Metal inside its start horizon (local Metal gap with Pig
   covered, or empire donor Metal gap across funded non-starbase waiting steps), OR
2. Local Pig iron storage hits the overflow backstop with `99%` ON / `95%` OFF hysteresis
   (provided Metal storage is not full and free energy is available).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.core import catalog
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.model import GameState, PlanetState
from backend.planner._starbase_counts import STARBASE_SHIP_ID
from backend.planner.heuristics._cargo_helpers import _friendly_cargo_flights, _inbound_resource_value
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._furnace_ai_adaptive import _AdaptiveEmpireContext, _fallback_queue_remaining_seconds
from backend.planner.heuristics._furnace_surplus import (
    _adaptive_empire_arm_reason,
    _resolve_colony_need,
    _sum_action_cost,
)
from backend.planner.heuristics._types import BLAST_FURNACE, PlannedAction

RANK_PIG_OVERFLOW_ON_PCT: int = 99
RANK_PIG_OVERFLOW_OFF_PCT: int = 95
RANK_DONOR_START_HORIZON_SECONDS: float = 7200.0
_RANK_STAY_ON_HORIZON_MULT: float = 1.15


def is_starbase_sink_or_ship_action(act: PlannedAction) -> bool:
    """Return True when `act` is an Imperial starbase (`s16`) ship build or sink order."""
    if act.kind == "BUILD_SHIP":
        if act.target_id == STARBASE_SHIP_ID:
            return True
        if "starbase" in _safe_strategy_str(act.target_name).lower():
            return True
    rsn = _safe_strategy_str(act.reason).lower()
    return "[starbase" in rsn and act.kind == "BUILD_SHIP"


def filter_rank_non_starbase_actions(actions: Sequence[PlannedAction]) -> list[PlannedAction]:
    """Exclude Imperial starbase (`s16`) build/sink orders from Metal demand in `'rank'` mode."""
    return [act for act in actions if not is_starbase_sink_or_ship_action(act)]


def planned_outgoing_pig_for_planet(planet_id: int, actions: Sequence[PlannedAction]) -> int:
    """Return executable outgoing `TRANSPORT` Pig iron cargo leaving `planet_id` this tick."""
    return sum(
        max(0, _safe_strategy_int(act.cost.pig_iron, 0))
        for act in actions
        if act.executable_now and act.kind == "TRANSPORT" and act.planet_id == planet_id
    )


def _local_available_resources(
    planet: PlanetState,
    local_ready: Sequence[PlannedAction],
    inbound: object,
    fleet_actions: Sequence[PlannedAction],
) -> dict[str, int]:
    pid, norm_c = int(planet.planet_id), normalize_coords(_safe_strategy_str(planet.coords))
    in_loans = [
        a
        for a in fleet_actions
        if a.executable_now
        and a.kind == "TRANSPORT"
        and a.planet_id != pid
        and (
            (a.target_id is not None and int(a.target_id) == pid)
            or (norm_c and norm_c == normalize_coords(extract_coords_from_text(_safe_strategy_str(a.target_name))))
        )
    ]
    return {
        k: max(0, _safe_strategy_int(getattr(planet.resources, k, 0), 0) - _sum_action_cost(local_ready, k))
        + _inbound_resource_value(inbound, k)
        + _sum_action_cost(in_loans, k)
        for k in ("pig_iron", "metal", "kryptonite", "spice")
    }


def _rank_local_metal_decision(
    local_waiting: Sequence[PlannedAction],
    avail: Mapping[str, int],
    *,
    rem_build_sec: float,
    rem_research_sec: float,
    cur_b2_pct: int,
    local_b2_metal_per_hour: float,
) -> tuple[bool, PlannedAction | None, int, int, str | None, bool] | None:
    """Evaluate local non-Metal funding & start-horizon per waiting step (and funded pair) independently."""
    rate_m_hr = max(1e-6, float(local_b2_metal_per_hour))
    h_mult = _RANK_STAY_ON_HORIZON_MULT if cur_b2_pct > 0 else 1.0
    rem_b, rem_r = max(0.0, float(rem_build_sec)), max(0.0, float(rem_research_sec))
    funded = sorted(
        (
            a
            for a in local_waiting
            if all(
                max(0, _safe_strategy_int(getattr(a.cost, k, 0), 0)) <= avail[k]
                for k in ("pig_iron", "kryptonite", "spice")
            )
        ),
        key=lambda a: (0 if a.kind == "RESEARCH" else 1, 0 if a.priority in ("P0", "P1") else 1),
    )
    for act in funded:
        gap_m = max(0, max(0, _safe_strategy_int(act.cost.metal, 0)) - avail["metal"])
        rem_s = rem_r if act.kind == "RESEARCH" else rem_b
        raw_s = (gap_m / rate_m_hr) * 3600.0
        if gap_m > 0 and rem_s <= raw_s * h_mult:
            msg = f"Rank focus: {act.target_name} needs {gap_m:,} more Metal (queue free in {rem_s / 60.0:.0f} min, smelt {raw_s / 60.0:.0f} min)"
            return True, act, gap_m, 0, msg, bool(act.priority in ("P0", "P1") and rem_s <= 0.0)
    if len(funded) >= 2 and all(_sum_action_cost(funded, k) <= avail[k] for k in ("pig_iron", "kryptonite", "spice")):
        comb_m = max(0, _sum_action_cost(funded, "metal") - avail["metal"])
        comb_rem = max((rem_r if a.kind == "RESEARCH" else rem_b) for a in funded)
        raw_s = (comb_m / rate_m_hr) * 3600.0
        if comb_m > 0 and comb_rem <= raw_s * h_mult:
            lead = funded[0]
            msg = f"Rank focus: {lead.target_name} + sibling funded step need {comb_m:,} more Metal (queue {comb_rem / 60.0:.0f} min, smelt {raw_s / 60.0:.0f} min)"
            return True, lead, comb_m, 0, msg, bool(lead.priority in ("P0", "P1") and comb_rem <= 0.0)
    return None


def filter_rank_donor_waiting_actions(
    state: GameState,
    normal_planets: Sequence[PlanetState],
    waiting_ai: Sequence[PlannedAction],
    in_progress_rem_by_planet: Mapping[int, float] | None,
    in_progress_research_rem_seconds: float | None,
    ref_now: float,
) -> list[PlannedAction]:
    """Keep only funded non-starbase waiting steps inside their start horizon for `'rank'` donor smelting."""
    fb_build, fb_res = _fallback_queue_remaining_seconds(state, ref_now)
    rem_q = in_progress_rem_by_planet if in_progress_rem_by_planet is not None else fb_build
    rem_res = (
        max(0.0, _safe_strategy_float(in_progress_research_rem_seconds, 0.0))
        if in_progress_research_rem_seconds is not None
        else fb_res
    )
    speedup = max(1.0, _safe_strategy_float(getattr(state, "speedup_factor", 1.0), 1.0))
    emp_b2_m_hr = sum(
        0.5 * catalog.blast_furnace_pig_iron_used(p.building_level(BLAST_FURNACE)) * speedup
        for p in normal_planets
        if p.building_level(BLAST_FURNACE) > 0
    )
    kry_by_pid = {p.planet_id: max(0, _safe_strategy_int(p.resources.kryptonite, 0)) for p in normal_planets}
    sp_by_pid = {p.planet_id: max(0, _safe_strategy_int(p.resources.spice, 0)) for p in normal_planets}
    flying = [cargo for cargo, _d, _o, _r in _friendly_cargo_flights(state)]
    pool_k = sum(kry_by_pid.values()) + sum(_inbound_resource_value(c, "kryptonite") for c in flying)
    pool_s = sum(sp_by_pid.values()) + sum(_inbound_resource_value(c, "spice") for c in flying)
    out: list[PlannedAction] = []
    for act in filter_rank_non_starbase_actions(waiting_ai):
        miss_m, miss_p = (
            max(0, _safe_strategy_int(act.missing.metal, 0)),
            max(0, _safe_strategy_int(act.missing.pig_iron, 0)),
        )
        miss_k, miss_s = (
            max(0, _safe_strategy_int(act.missing.kryptonite, 0)),
            max(0, _safe_strategy_int(act.missing.spice, 0)),
        )
        other_k, other_s = (
            max(0, pool_k - kry_by_pid.get(act.planet_id, 0)),
            max(0, pool_s - sp_by_pid.get(act.planet_id, 0)),
        )
        cost_k, cost_s = (
            max(0, _safe_strategy_int(act.cost.kryptonite, 0)),
            max(0, _safe_strategy_int(act.cost.spice, 0)),
        )
        if miss_m <= 0 or miss_p > 0 or miss_k > other_k or miss_s > other_s or cost_k > pool_k or cost_s > pool_s:
            continue
        rem_s = (
            rem_res if act.kind == "RESEARCH" else max(0.0, _safe_strategy_float(rem_q.get(act.planet_id, 0.0), 0.0))
        )
        smelt_s = (miss_m / max(1.0, emp_b2_m_hr)) * 3600.0 if emp_b2_m_hr > 0.0 else 0.0
        if rem_s <= max(RANK_DONOR_START_HORIZON_SECONDS, smelt_s):
            out.append(act)
    return out


def rank_pig_overflow_backstop(
    planet: PlanetState,
    *,
    cur_b2_pct: int,
    metal_is_full: bool,
    energy_ok: bool,
    planned_outgoing_pig: int = 0,
) -> tuple[bool, str | None]:
    """Return `(want_on, reason)` for the `99%` ON / `95%` OFF Pig-warehouse overflow backstop."""
    if metal_is_full or not energy_ok:
        return False, None
    sto_pig = max(0, _safe_strategy_int(getattr(planet.storage, "pig_iron", 0), 0))
    raw_pig = max(0, _safe_strategy_int(getattr(planet.resources, "pig_iron", 0), 0))
    res_pig = max(0, raw_pig - max(0, int(planned_outgoing_pig)))
    if sto_pig <= 0:
        return False, None
    if cur_b2_pct > 0:
        if res_pig * 100 < sto_pig * RANK_PIG_OVERFLOW_OFF_PCT:
            return False, None
        return (
            True,
            f"Rank focus: Pig iron storage at >= {RANK_PIG_OVERFLOW_OFF_PCT}% hysteresis ({res_pig:,}/{sto_pig:,}) — keep Blast furnace ON to prevent overflow",
        )
    if res_pig * 100 >= sto_pig * RANK_PIG_OVERFLOW_ON_PCT:
        return (
            True,
            f"Rank focus: Pig iron storage full (>= {RANK_PIG_OVERFLOW_ON_PCT}%, {res_pig:,}/{sto_pig:,}) — enable Blast furnace to prevent overflow",
        )
    return False, None


def _make_rank_throttle(planet: PlanetState, coords: str, target_pct: int, priority: str, reason: str) -> PlannedAction:
    return PlannedAction(
        priority=priority,
        kind="THROTTLE_BUILDING",
        planet_id=planet.planet_id,
        planet_coords=coords,
        target_id=BLAST_FURNACE,
        target_name=f"Blast furnace {target_pct}%",
        target_level=target_pct,
        reason=reason,
        executable_now=True,
    )


def rank_heuristic_furnace_candidate(
    planet: PlanetState,
    existing_plan: Sequence[PlannedAction],
    *,
    cur_b2_pct: int,
    e_net: int,
    b2_full_energy: int,
    metal_is_full: bool,
    bf_pig_used_full: float,
) -> tuple[PlannedAction | None, bool]:
    """Heuristic-mode demand-driven furnace candidate for `'rank'` focus."""
    coords = _safe_strategy_str(planet.coords)
    funded_act = next(
        (
            a
            for a in filter_rank_non_starbase_actions(existing_plan)
            if a.planet_id == planet.planet_id
            and a.priority in ("P0", "P1")
            and a.kind in ("BUILD", "WAIT_RESOURCES", "RESEARCH")
            and a.missing.metal > 0
            and a.missing.pig_iron <= 0
            and a.missing.kryptonite <= 0
            and a.missing.spice <= 0
        ),
        None,
    )
    resume_e = int(math.ceil(b2_full_energy * max(0, 100 - cur_b2_pct) / 100.0))
    energy_ok = e_net >= resume_e if cur_b2_pct == 0 else (e_net >= 0)

    if funded_act is not None and not metal_is_full and energy_ok:
        if cur_b2_pct > 0:
            return None, False
        rsn = f"Rank focus: {funded_act.target_name} needs {int(funded_act.missing.metal):,} more Metal — enable Blast furnace (0% -> 100%)"
        return _make_rank_throttle(planet, coords, 100, "P1", rsn), True

    ov_on, ov_reason = rank_pig_overflow_backstop(
        planet,
        cur_b2_pct=cur_b2_pct,
        metal_is_full=metal_is_full,
        energy_ok=energy_ok,
        planned_outgoing_pig=planned_outgoing_pig_for_planet(planet.planet_id, existing_plan),
    )
    if ov_on:
        return (
            (None, False)
            if cur_b2_pct > 0
            else (
                _make_rank_throttle(
                    planet,
                    coords,
                    100,
                    "P2",
                    ov_reason or "Rank focus: Pig iron overflow backstop — enable Blast furnace 100%",
                ),
                False,
            )
        )

    if cur_b2_pct > 0:
        rsn = f"Rank focus: no funded non-starbase Metal gap — disable Blast furnace ({cur_b2_pct}% -> 0%, saves +{bf_pig_used_full:.0f} Pig iron/h)"
        return _make_rank_throttle(planet, coords, 0, "P2", rsn), False
    return None, False


def resolve_rank_colony_smelt(
    planet: PlanetState,
    adaptive_ctx: _AdaptiveEmpireContext,
    *,
    waiting_ai: Sequence[PlannedAction],
    ready_ai: Sequence[PlannedAction],
    e_prod: int,
    e_used: int,
    extra_energy: int,
    cur_b2_pct: int,
    metal_is_full: bool,
    bf_pig_used_full: float,
) -> tuple[bool, PlannedAction | None, int, int, str | None, str, bool]:
    """Strict demand-driven AI furnace intent for `'rank'` focus from `adaptive_ctx` (never smelts for sink)."""
    fleet_actions = adaptive_ctx.fleet_actions
    empire_energy_ok = (e_prod <= 0 and e_used <= 0) or (e_prod - e_used) >= extra_energy
    proj_e = adaptive_ctx.projected_energy_net_by_pid.get(planet.planet_id)
    projected_energy_ok = proj_e is not None and proj_e > (e_prod - e_used) and proj_e >= extra_energy
    inbound = adaptive_ctx.inbound_map.get(planet.planet_id)
    need = _resolve_colony_need(
        planet,
        waiting_ai=filter_rank_non_starbase_actions(waiting_ai),
        ready_ai=filter_rank_non_starbase_actions(ready_ai),
        inbound=inbound,
        rem_build_sec=_safe_strategy_float(adaptive_ctx.rem_q_map.get(planet.planet_id, 0.0) or 0.0, 0.0),
        rem_research_sec=adaptive_ctx.rem_research_sec,
    )
    energy_ok = empire_energy_ok or (cur_b2_pct == 0 and projected_energy_ok)
    if not energy_ok:
        return (
            False,
            need.active_step,
            need.local_metal_gap,
            need.pig_gap,
            "Rank focus: insufficient free energy — disable Blast furnace",
            "",
            False,
        )
    local_b2_m_hr = bf_pig_used_full / 2.0
    avail = _local_available_resources(planet, need.local_ready, inbound, fleet_actions)
    if not metal_is_full and need.local_waiting:
        loc = _rank_local_metal_decision(
            need.local_waiting,
            avail,
            rem_build_sec=need.rem_build_sec,
            rem_research_sec=need.rem_research_sec,
            cur_b2_pct=cur_b2_pct,
            local_b2_metal_per_hour=local_b2_m_hr,
        )
        if loc is not None:
            return loc[0], loc[1], loc[2], loc[3], loc[4], "", loc[5]

    if (
        emp_reason := _adaptive_empire_arm_reason(
            need,
            cur_b2_pct=cur_b2_pct,
            metal_is_full=metal_is_full,
            donor_need=adaptive_ctx.donor_need,
            donor_hold=adaptive_ctx.donor_hold,
            donor_gap=adaptive_ctx.donor_gap,
            empire_pig_tight=adaptive_ctx.empire_pig_tight,
            empire_pig_short=adaptive_ctx.empire_pig_short,
            empire_energy_ok=empire_energy_ok,
            local_b2_metal_per_hour=local_b2_m_hr,
        )
    ) is not None:
        return True, need.active_step, adaptive_ctx.donor_gap, need.pig_gap, f"Rank focus: {emp_reason}", "", False

    ov_on, ov_reason = rank_pig_overflow_backstop(
        planet,
        cur_b2_pct=cur_b2_pct,
        metal_is_full=metal_is_full,
        energy_ok=energy_ok,
        planned_outgoing_pig=planned_outgoing_pig_for_planet(planet.planet_id, fleet_actions),
    )
    if ov_on:
        return True, need.active_step, 0, need.pig_gap, ov_reason, "", False

    pig_short = next(
        (
            (a, gap_p)
            for a in need.local_waiting
            if (gap_p := max(0, max(0, _safe_strategy_int(a.cost.pig_iron, 0)) - avail["pig_iron"])) > 0
        ),
        None,
    )
    if pig_short is not None:
        short_act, short_pig = pig_short
        off_reason = f"Rank focus: {short_act.target_name} needs {short_pig:,} more Pig iron before smelting — disable Blast furnace"
        return False, short_act, need.local_metal_gap, short_pig, off_reason, "", short_act.priority in ("P0", "P1")
    off_reason = "Rank focus: no funded non-starbase Metal gap (never smelt for Starbase sink) — disable Blast furnace"
    return False, need.active_step, need.local_metal_gap, 0, off_reason, "", False


__all__ = [
    "RANK_DONOR_START_HORIZON_SECONDS",
    "RANK_PIG_OVERFLOW_OFF_PCT",
    "RANK_PIG_OVERFLOW_ON_PCT",
    "filter_rank_donor_waiting_actions",
    "filter_rank_non_starbase_actions",
    "is_starbase_sink_or_ship_action",
    "planned_outgoing_pig_for_planet",
    "rank_heuristic_furnace_candidate",
    "rank_pig_overflow_backstop",
    "resolve_rank_colony_smelt",
]
