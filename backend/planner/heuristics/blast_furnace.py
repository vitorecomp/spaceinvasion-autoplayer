"""Blast furnace (`b2`) heuristic and AI-Planner throttling policies."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
import time

from backend.core.config import StrategyConfig
from backend.core.economy_focus import uses_demand_driven_furnaces
from backend.core.model import GameState, PlanetState
from backend.planner._boost_prep_plan import plan_boost_prep_furnace_lock_for_planet
from backend.planner._starbase_pig_value import extract_ai_pig_metal_weights, pig_smelting_unprofitable
from backend.planner._starbase_value_state import compute_state_starbase_value
from backend.planner.heuristics._common import (
    _norm_planet_type,
    _resolve_storage_warn_ratio,
    _safe_strategy_float,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._furnace_ai import _run_ai_colony_throttles
from backend.planner.heuristics._furnace_ai_adaptive import (
    _adaptive_colony_smelt_decision,
    _fallback_queue_remaining_seconds,
)
from backend.planner.heuristics._furnace_decision import decide_planet_blast_furnace
from backend.planner.heuristics._furnace_heuristic import (
    PreThrottlePlanFn,
    _build_furnace_snapshot,
    _build_post_throttle_state,
    _extract_furnace_demand_signals,
    _FurnaceDemandSignals,
    _FurnaceSnapshot,
    _plan_active_furnace_pause,
    _run_pre_throttle_plan,
)
from backend.planner.heuristics._furnace_jit_value import extract_value_plan_weights
from backend.planner.heuristics._furnace_rank import rank_heuristic_furnace_candidate
from backend.planner.heuristics._furnace_resume import (
    _compute_p1_resume_pct,
    _plan_non_p1_furnace_resume,
)
from backend.planner.heuristics._types import (
    _METAL_CONSUMER_KINDS,
    AI_THROTTLE_COOLDOWN_SECONDS,
    BLAST_FURNACE,
    EMPIRE_SMELT_HOLD_RATIO,
    EMPIRE_SMELT_MIN_SPARE_PIG,
    FUSION_PLANT,
    METAL_OVERFLOW_RESUME_PCT,
    SOLAR_CELLS_ID,
    THERMOSOLAR_PLANT,
    THROTTLE_COOLDOWN_SECONDS,
    PlannedAction,
)

METAL_OVERFLOW_PAUSE_PCT: int = 100

__all__ = [
    "AI_THROTTLE_COOLDOWN_SECONDS",
    "EMPIRE_SMELT_HOLD_RATIO",
    "EMPIRE_SMELT_MIN_SPARE_PIG",
    "METAL_OVERFLOW_PAUSE_PCT",
    "METAL_OVERFLOW_RESUME_PCT",
    "THROTTLE_COOLDOWN_SECONDS",
    "_adaptive_colony_smelt_decision",
    "_fallback_queue_remaining_seconds",
    "_plan_blast_furnace_throttle",
    "p1_metal_shortfall",
    "plan_ai_blast_furnace_throttles",
    "plan_p1_metal_resume_throttle",
]


def p1_metal_shortfall(
    planet: PlanetState,
    actions: Sequence[PlannedAction],
) -> tuple[int, PlannedAction | None]:
    """Largest Metal shortfall among `P0`/`P1` resource-consuming actions on `planet`."""
    sto_met = _safe_strategy_int(getattr(planet.storage, "metal", 0), 0)
    best_miss = 0
    best_act: PlannedAction | None = None
    for act in actions:
        if act.planet_id != planet.planet_id or act.priority not in ("P0", "P1"):
            continue
        if act.kind not in _METAL_CONSUMER_KINDS:
            continue
        miss_m = _safe_strategy_int(getattr(act.missing, "metal", 0), 0)
        if miss_m <= 0:
            continue
        rsn_low = _safe_strategy_str(act.reason).lower()
        if (
            "[unmet prereqs:" in rsn_low
            or "(requires research lab" in rsn_low
            or "(requires weapons factory" in rsn_low
        ):
            continue
        cost_mult = (
            max(1, _safe_strategy_int(act.target_level, 1))
            if (act.kind == "BUILD_SHIP" and act.manual_queue_id is None)
            else 1
        )
        if sto_met > 0 and _safe_strategy_int(getattr(act.cost, "metal", 0), 0) * cost_mult > sto_met:
            continue
        if miss_m > best_miss:
            best_miss = miss_m
            best_act = act
    return best_miss, best_act


def plan_p1_metal_resume_throttle(
    state: GameState,
    planet: PlanetState,
    p1_metal_need: int,
    p1_metal_act: PlannedAction,
) -> PlannedAction | None:
    """Resume a paused (`0%`) Blast furnace at the highest energy-safe (and Pig-iron-sustainable) % for a P0/P1 item."""
    if _norm_planet_type(planet) in ("asteroid", "raid") or p1_metal_need <= 0:
        return None
    b2_lvl = planet.building_level(BLAST_FURNACE)
    if b2_lvl <= 0:
        return None
    rates = getattr(planet, "economy_rates", None) or {}
    cur_b2_pct = max(0, min(100, _safe_strategy_int(rates.get("resource2", 100), 100)))
    if cur_b2_pct > 0:
        return None
    cur_b1_pct = max(0, min(100, _safe_strategy_int(rates.get("resource1", 100), 100)))
    res_pig = _safe_strategy_int(getattr(planet.resources, "pig_iron", 0), 0)
    res_met = _safe_strategy_int(getattr(planet.resources, "metal", 0), 0)
    sto_pig = _safe_strategy_int(getattr(planet.storage, "pig_iron", 0), 0)
    sto_met = _safe_strategy_int(getattr(planet.storage, "metal", 0), 0)
    if (sto_met > 0 and res_met * 100 >= sto_met * 98) and (sto_pig <= 0 or res_pig * 100 < sto_pig * 99):
        return None

    e_prod = _safe_strategy_int(getattr(planet.energy, "produced", 0), 0)
    e_used = _safe_strategy_int(getattr(planet.energy, "used", 0), 0)
    e_net = _safe_strategy_int(getattr(planet.energy, "net", 0), 0)
    is_power_p1 = p1_metal_act.kind in ("BUILD", "WAIT_RESOURCES", "BUILD_SHIP") and p1_metal_act.target_id in (
        FUSION_PLANT,
        THERMOSOLAR_PLANT,
        SOLAR_CELLS_ID,
    )
    if e_net < 0 and not is_power_p1:
        return None

    target_pct, pct_notes = _compute_p1_resume_pct(
        state,
        planet,
        b2_lvl,
        cur_b1_pct,
        p1_metal_need,
        e_prod=e_prod,
        e_used=e_used,
        e_net=e_net,
        res_pig=res_pig,
    )
    note_s = f" ({', '.join(pct_notes)})" if pct_notes else ""
    return PlannedAction(
        priority="P1",
        kind="THROTTLE_BUILDING",
        planet_id=planet.planet_id,
        planet_coords=_safe_strategy_str(planet.coords),
        target_id=BLAST_FURNACE,
        target_name=f"Blast furnace {target_pct}%",
        target_level=target_pct,
        reason=(
            f"P1 {p1_metal_act.target_name} needs {p1_metal_need:,} more Metal: "
            f"resume Blast furnace to {target_pct}%{note_s}"
        ),
        executable_now=True,
    )


def _heuristic_candidate_with_bounce(
    state: GameState,
    planet: PlanetState,
    existing_plan: list[PlannedAction],
    cfg: StrategyConfig,
    *,
    snap: _FurnaceSnapshot,
    sig: _FurnaceDemandSignals,
    p1_metal_need: int,
    p1_metal_act: PlannedAction | None,
    now_ts: float | None,
    warn_ratio: float,
    check_bounce: bool,
    pre_throttle_plan_fn: PreThrottlePlanFn | None,
) -> tuple[PlannedAction | None, bool]:
    candidate: PlannedAction | None = None
    p1_resume_override = False
    if snap.cur_b2_pct > 0:
        candidate = _plan_active_furnace_pause(
            planet,
            snap,
            p1_metal_need=p1_metal_need,
            top_needs_pig_only=sig.top_needs_pig_only,
            top_pig_storage_capped=sig.top_pig_storage_capped,
            metal_starved_with_positive_pig=sig.metal_starved_with_positive_pig,
            any_needs_metal=sig.any_needs_metal,
        )
    elif not snap.metal_full_with_pig_space:
        if p1_metal_need > 0 and p1_metal_act is not None:
            candidate = plan_p1_metal_resume_throttle(state, planet, p1_metal_need, p1_metal_act)
            p1_resume_override = candidate is not None
        else:
            candidate = _plan_non_p1_furnace_resume(
                state,
                planet,
                cfg,
                snap,
                sig.p_acts,
                top_needs_pig_only=sig.top_needs_pig_only,
                top_needs_metal=sig.top_needs_metal,
                any_needs_metal=sig.any_needs_metal,
                metal_starved_with_positive_pig=sig.metal_starved_with_positive_pig,
            )

    if candidate is not None and check_bounce and not p1_resume_override and not snap.metal_full_with_pig_space:
        post_state, post_planet = _build_post_throttle_state(state, planet, snap, candidate)
        post_plan = _run_pre_throttle_plan(
            post_state, warn_ratio=warn_ratio, cfg=cfg, pre_throttle_plan_fn=pre_throttle_plan_fn
        )
        if (
            post_plan is not None
            and _plan_blast_furnace_throttle(
                post_state,
                post_planet,
                post_plan,
                cfg,
                now_ts=now_ts,
                storage_warn_ratio=warn_ratio,
                _check_bounce=False,
                pre_throttle_plan_fn=pre_throttle_plan_fn,
            )
            is not None
        ):
            candidate = None
    return candidate, p1_resume_override


def _plan_blast_furnace_throttle(
    state: GameState,
    planet: PlanetState,
    existing_plan: list[PlannedAction],
    cfg: StrategyConfig,
    *,
    last_throttle_ts: float | None = None,
    now_ts: float | None = None,
    storage_warn_ratio: float | None = None,
    _check_bounce: bool = True,
    pre_throttle_plan_fn: PreThrottlePlanFn | None = None,
    throttle_events: Mapping[int, object] | None = None,
) -> PlannedAction | None:
    """Pause Blast furnace (`0%`) to stop 2:1 Pig iron drain when Iron-starved, or resume (`100%`)."""
    if _norm_planet_type(planet) in ("asteroid", "raid") or (b2_lvl := planet.building_level(BLAST_FURNACE)) <= 0:
        return None
    warn_ratio = _resolve_storage_warn_ratio(cfg, storage_warn_ratio)
    snap = _build_furnace_snapshot(state, planet, b2_lvl, warn_ratio=warn_ratio)
    ref_now = _safe_strategy_float(now_ts, time.time()) if now_ts is not None else time.time()
    rank_demand = uses_demand_driven_furnaces(cfg)
    if not rank_demand and (lock_res := plan_boost_prep_furnace_lock_for_planet(state, planet, cfg, now_ts=ref_now))[0]:
        return lock_res[1]
    cooldown_map = (
        {planet.planet_id: _safe_strategy_float(last_throttle_ts, -1.0)} if last_throttle_ts is not None else {}
    )
    sig = _extract_furnace_demand_signals(planet, existing_plan, snap)
    if rank_demand:
        candidate, p1_resume_override = rank_heuristic_furnace_candidate(
            planet,
            existing_plan,
            cur_b2_pct=snap.cur_b2_pct,
            e_net=snap.e_net,
            b2_full_energy=snap.b2_full_energy,
            metal_is_full=(snap.sto_met > 0 and snap.res_met >= snap.sto_met),
            bf_pig_used_full=snap.bf_pig_used_full,
        )
    else:
        p1_metal_need, p1_metal_act = p1_metal_shortfall(planet, sig.p_acts)
        candidate, p1_resume_override = _heuristic_candidate_with_bounce(
            state,
            planet,
            existing_plan,
            cfg,
            snap=snap,
            sig=sig,
            p1_metal_need=p1_metal_need,
            p1_metal_act=p1_metal_act,
            now_ts=now_ts,
            warn_ratio=warn_ratio,
            check_bounce=_check_bounce,
            pre_throttle_plan_fn=pre_throttle_plan_fn,
        )
    neg_e_emg = bool(
        snap.e_net < 0 and snap.cur_b2_pct > 0 and candidate is not None and (candidate.target_level or 0) == 0
    )
    want_pct = _safe_strategy_int(candidate.target_level, 0) if candidate is not None else snap.cur_b2_pct
    want_prio = candidate.priority if candidate is not None else "P2"
    want_reason: str | None = candidate.reason if candidate is not None else None
    p01_blk_emg = bool(
        p1_resume_override
        or (snap.cur_b2_pct > 0 and candidate is not None and sig.top_needs_pig_only and not sig.top_pig_storage_capped)
    )
    return decide_planet_blast_furnace(
        planet,
        cur_b2_pct=snap.cur_b2_pct,
        want_target_pct=want_pct,
        want_priority=want_prio,
        want_reason=want_reason,
        metal_full_with_pig_space=snap.metal_full_with_pig_space,
        metal_has_resume_space=True,
        was_overflow_paused=False,
        metal_cap_pct=snap.metal_cap_pct,
        bf_pig_used_full=snap.bf_pig_used_full,
        ref_now=ref_now,
        cooldown_map=cooldown_map,
        events_map=throttle_events,
        negative_energy_emergency=neg_e_emg,
        p01_blocked_now_emergency=p01_blk_emg,
    ).action


def _resolve_idle_complete_pids(cfg: StrategyConfig, idle_complete_pids: Iterable[int] | None) -> AbstractSet[int]:
    val = str(getattr(cfg, "planner_valuation", "starbase") or "starbase").strip().lower()
    if val != "starbase" or not idle_complete_pids:
        return frozenset()
    return frozenset(pid_v for raw_pid in idle_complete_pids if (pid_v := _safe_strategy_int(raw_pid, 0)) > 0)


def plan_ai_blast_furnace_throttles(
    state: GameState,
    ai_actions: Sequence[PlannedAction],
    fleet_actions: Sequence[PlannedAction],
    cfg: StrategyConfig,
    *,
    throttle_cooldowns: Mapping[int, float] | None = None,
    now_ts: float | None = None,
    storage_warn_ratio: float | None = None,
    metal_overflow_paused: Iterable[int] | None = None,
    cleared_overflow_pids: set[int] | None = None,
    inbound_cargo_by_planet: Mapping[int, object] | None = None,
    in_progress_rem_by_planet: Mapping[int, float] | None = None,
    in_progress_research_rem_seconds: float | None = None,
    enable_donor_smelting: bool = False,
    enable_surplus_smelting: bool = False,
    idle_complete_pids: Iterable[int] | None = None,
    ai_plan_result: Mapping[str, object] | None = None,
    throttle_events: Mapping[int, object] | None = None,
    throttle_toggles_24h: Mapping[int, int] | None = None,
) -> list[PlannedAction]:
    """Strict binary (`100%` / `0%`) Blast furnace (`b2`) control for active `ai_planner` mode."""
    _ = storage_warn_ratio
    if not cfg.auto_throttle_blast_furnace or cfg.merchant_mode or (active := state.active_planet()) is None:
        return []
    normal_planets = [p for p in (state.planets or ()) if _norm_planet_type(p) == "normal"]
    target_planets = (
        normal_planets if cfg.allow_multi_planet else ([active] if _norm_planet_type(active) == "normal" else [])
    )
    if not target_planets:
        return []

    ref_now = _safe_strategy_float(now_ts, time.time()) if now_ts is not None else time.time()
    overflow_paused_set = {
        pid_v for raw_pid in (metal_overflow_paused or ()) if (pid_v := _safe_strategy_int(raw_pid, 0)) > 0
    }
    if cleared_overflow_pids is not None:
        cleared_overflow_pids.update(overflow_paused_set - {p.planet_id for p in target_planets})
    rank_demand_only = uses_demand_driven_furnaces(cfg)
    sb_val = compute_state_starbase_value(state, cfg, existing_plan=ai_actions, now_ts=ref_now)
    sb_active = False if rank_demand_only else bool(sb_val.active)
    hub_truth_vec = sb_val.weights.as_tuple() if sb_val.meta.get("source") == "hub_truth" else None
    pig_unprofitable = pig_smelting_unprofitable(hub_truth_vec or extract_ai_pig_metal_weights(ai_plan_result, cfg))
    value_weights = extract_value_plan_weights(ai_plan_result, sb_val.weights.as_tuple() if sb_active else None)
    idle_complete_set = frozenset() if rank_demand_only else _resolve_idle_complete_pids(cfg, idle_complete_pids)
    return _run_ai_colony_throttles(
        state,
        normal_planets,
        target_planets,
        ai_actions,
        cfg,
        ref_now=ref_now,
        cooldown_map=throttle_cooldowns or {},
        events_map=throttle_events,
        overflow_paused_set=overflow_paused_set,
        cleared_overflow_pids=cleared_overflow_pids,
        inbound_cargo_by_planet=inbound_cargo_by_planet,
        in_progress_rem_by_planet=in_progress_rem_by_planet,
        in_progress_research_rem_seconds=in_progress_research_rem_seconds,
        enable_donor_smelting=enable_donor_smelting,
        enable_surplus_smelting=(False if rank_demand_only else enable_surplus_smelting),
        idle_complete_set=idle_complete_set,
        ai_plan_result=ai_plan_result,
        pig_unprofitable=pig_unprofitable,
        starbase_value_saturated=sb_active,
        starbase_pig_weight=sb_val.weights.pig_iron,
        value_weights=value_weights,
        toggles_24h_map=throttle_toggles_24h,
        fleet_actions=fleet_actions,
        rank_demand_only=rank_demand_only,
    )
