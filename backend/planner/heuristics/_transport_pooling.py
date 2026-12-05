"""Concentrated one-colony build pooling, busy-builder detection, and fragmented donor convergence."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.planner.eta import estimate_planet_hourly_economy
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int
from backend.planner.heuristics._transport_guards import Pass1ResourceFlow, can_donor_lend_to_borrower
from backend.planner.heuristics._transport_helpers import (
    _dest_free_for_demand,
    _DonorPools,
    _PlannedTrip,
    _PlanOrderContext,
    _res_vec,
    _TransportDemand,
    _TripCandidate,
)
from backend.planner.heuristics._types import (
    _PLAN_ORDER_NO_RANK,
    PLAN_ORDER_LOAN_MIN_CARGO,
    PLAN_ORDER_LOAN_MIN_SHARE,
)

MAX_CONVERGE_DONORS_PER_DEST: int = 4
MAX_FRAGMENTED_CONVERGE_DONORS: int = 6
_EvalFragTripFn = Callable[
    [int, Sequence[int], Resources, Resources, Sequence[int] | None, bool], _TripCandidate | None
]


def borrower_hourly_rates(state: GameState, dest: PlanetState) -> tuple[float, float, float, float]:
    econ_d = estimate_planet_hourly_economy(state, dest)
    return (
        max(0.0, _safe_strategy_float(econ_d.get("pig_iron_per_hr"), 0.0)),
        max(0.0, _safe_strategy_float(econ_d.get("metal_per_hr"), 0.0)),
        max(0.0, _safe_strategy_float(econ_d.get("kryptonite_per_hr"), 0.0)),
        max(0.0, _safe_strategy_float(econ_d.get("spice_per_hr"), 0.0)),
    )


def borrow_demand_info(
    state: GameState,
    demand: _TransportDemand,
    plan_ctx: _PlanOrderContext,
    need_res: Resources,
    need_tot: int,
    *,
    step_missing_rem: Sequence[int] | None = None,
) -> tuple[int, list[int] | None, tuple[float, float, float, float] | None, int]:
    dest = demand.dest
    borrow_step = (
        plan_ctx.waiting_step_by_pid.get(dest.planet_id)
        if (plan_ctx.plan_order_on and demand.urgency == -1 and demand.need_by_sec <= 0.0)
        else None
    )
    dest_rank = plan_ctx.step_rank_by_pid.get(dest.planet_id, _PLAN_ORDER_NO_RANK)
    if borrow_step is None:
        borrow_cap = None
    else:
        need_vec = (need_res.pig_iron, need_res.metal, need_res.kryptonite, need_res.spice)
        src_miss = (
            step_missing_rem
            if step_missing_rem is not None
            else [getattr(borrow_step.missing, rk, 0) for rk in ("pig_iron", "metal", "kryptonite", "spice")]
        )
        borrow_cap = [min(need_vec[i], max(0, _safe_strategy_int(src_miss[i], 0))) for i in range(4)]
    borrower_rates = borrower_hourly_rates(state, dest) if borrow_cap is not None else None
    loan_floor = min(need_tot, max(PLAN_ORDER_LOAN_MIN_CARGO, int(PLAN_ORDER_LOAN_MIN_SHARE * need_tot)))
    return dest_rank, borrow_cap, borrower_rates, loan_floor


def _donor_avail_vals(
    surp_vals: Sequence[int], lend_vals: Sequence[int] | None, sim_cap: Sequence[int], use_loan: bool
) -> list[int]:
    if not use_loan or lend_vals is None:
        return list(surp_vals)
    return [max(surp_vals[i], min(surp_vals[i] + lend_vals[i], sim_cap[i])) for i in range(4)]


def _rank_fragmented_donors(
    dest_pid: int,
    rem_need: Resources,
    rem_dest_free: Resources,
    sim_cap: Sequence[int],
    pools: _DonorPools,
    plan_ctx: _PlanOrderContext,
    *,
    exclude_donor_pids: set[int] | frozenset[int],
    dest_rank: int,
    borrower_rates: tuple[float, float, float, float] | None,
    eval_donor_trip_fn: _EvalFragTripFn,
    flow: Pass1ResourceFlow | None = None,
) -> list[tuple[int, float, int, bool]]:
    rem_tot = rem_need.pig_iron + rem_need.metal + rem_need.kryptonite + rem_need.spice
    ranked: list[tuple[int, float, int, bool]] = []
    for d_pid, d_ships in pools.ships_rem.items():
        if d_pid == dest_pid or d_pid in exclude_donor_pids or not d_ships:
            continue
        raw_surp = pools.surplus_rem.get(d_pid, [0, 0, 0, 0])
        raw_lend = pools.lend_rem.get(d_pid)
        surp_vals, lend_vals = (
            flow.filter_donor_vals(d_pid, raw_surp, raw_lend) if flow is not None else (raw_surp, raw_lend)
        )
        donor_rank = plan_ctx.step_rank_by_pid.get(d_pid, _PLAN_ORDER_NO_RANK)
        can_lend = bool(
            lend_vals
            and can_donor_lend_to_borrower(
                d_pid=d_pid,
                dest_pid=dest_pid,
                donor_rank=donor_rank,
                dest_rank=dest_rank,
                busy_builder_pids=plan_ctx.busy_builder_pids,
                busy_long_donor_pids=plan_ctx.busy_long_donor_pids,
            )
        )
        loan_cand: _TripCandidate | None = None
        if can_lend and lend_vals is not None:
            loan_vals = _donor_avail_vals(surp_vals, lend_vals, sim_cap, True)
            if loan_vals != list(surp_vals):
                loan_cand = eval_donor_trip_fn(d_pid, loan_vals, rem_need, rem_dest_free, sim_cap, True)
                if loan_cand is not None and borrower_rates is not None:
                    one_way_h = loan_cand.flight_s / 7200.0
                    if all(sim_cap[i] <= borrower_rates[i] * one_way_h for i in range(4) if sim_cap[i] > 0):
                        loan_cand = None
        surp_cand = (
            eval_donor_trip_fn(d_pid, surp_vals, rem_need, rem_dest_free, None, False) if sum(surp_vals) > 0 else None
        )
        use_loan = loan_cand is not None and (surp_cand is None or loan_cand.cargo_tot > surp_cand.cargo_tot)
        cand = loan_cand if use_loan else surp_cand
        if cand is not None and cand.cargo_tot >= min(rem_tot, PLAN_ORDER_LOAN_MIN_CARGO if use_loan else 500):
            ranked.append((cand.cargo_tot, cand.rph, d_pid, use_loan))
    ranked.sort(key=lambda row: (-row[0], -row[1], row[2]))
    return ranked


def find_fragmented_convergence_wave(
    demand: _TransportDemand,
    rem_need: Resources,
    rem_dest_free: Resources,
    pools: _DonorPools,
    plan_ctx: _PlanOrderContext,
    *,
    exclude_donor_pids: set[int] | frozenset[int],
    dest_rank: int,
    step_missing_rem: Sequence[int] | None,
    borrower_rates: tuple[float, float, float, float] | None,
    eval_donor_trip_fn: _EvalFragTripFn,
    max_donors: int,
    flow: Pass1ResourceFlow | None = None,
) -> list[tuple[_TripCandidate, bool]]:
    """Pool distinct fragmented donors for an idle target ONLY if jointly closing >=100% of `rem_need`."""
    dest = demand.dest
    if (
        max_donors <= 0
        or demand.urgency != -1
        or demand.need_by_sec > 0.0
        or dest.planet_id in plan_ctx.busy_builder_pids
        or step_missing_rem is None
    ):
        return []
    sim_need = [rem_need.pig_iron, rem_need.metal, rem_need.kryptonite, rem_need.spice]
    sim_free = [rem_dest_free.pig_iron, rem_dest_free.metal, rem_dest_free.kryptonite, rem_dest_free.spice]
    if sum(sim_need) <= 0 or sum(sim_free) <= 0:
        return []
    sim_cap = [min(sim_need[i], max(0, _safe_strategy_int(step_missing_rem[i], 0))) for i in range(4)]
    ranked = _rank_fragmented_donors(
        dest.planet_id,
        rem_need,
        rem_dest_free,
        sim_cap,
        pools,
        plan_ctx,
        exclude_donor_pids=exclude_donor_pids,
        dest_rank=dest_rank,
        borrower_rates=borrower_rates,
        eval_donor_trip_fn=eval_donor_trip_fn,
        flow=flow,
    )
    if not ranked:
        return []

    wave: list[tuple[_TripCandidate, bool]] = []
    for _c_tot, _rph, d_pid, use_loan in ranked:
        if len(wave) >= max_donors or sum(sim_need) <= 0 or sum(sim_free) <= 0:
            break
        cur_need_res, cur_free_res = Resources(*sim_need), Resources(*sim_free)
        raw_surp, raw_lend = pools.surplus_rem.get(d_pid, [0, 0, 0, 0]), pools.lend_rem.get(d_pid)
        surp_v, lend_v = flow.filter_donor_vals(d_pid, raw_surp, raw_lend) if flow is not None else (raw_surp, raw_lend)
        avail_vals = _donor_avail_vals(surp_v, lend_v, sim_cap, use_loan)
        trip = eval_donor_trip_fn(
            d_pid, avail_vals, cur_need_res, cur_free_res, sim_cap if use_loan else None, use_loan
        )
        if trip is None:
            continue
        cur_tot = sum(sim_need)
        min_req = PLAN_ORDER_LOAN_MIN_CARGO if use_loan else 500
        if trip.cargo_tot < min(cur_tot, min_req):
            continue
        wave.append((trip, use_loan))
        c_vec = (trip.cargo.pig_iron, trip.cargo.metal, trip.cargo.kryptonite, trip.cargo.spice)
        for i in range(4):
            sim_need[i] = max(0, sim_need[i] - c_vec[i])
            sim_free[i] = max(0, sim_free[i] - c_vec[i])
            sim_cap[i] = max(0, min(sim_need[i], sim_cap[i] - c_vec[i]))

    return wave if sum(sim_need) <= 0 else []


def deduct_pass1_trip(cand: _TripCandidate, use_loan: bool, pools: _DonorPools) -> int:
    """Deduct Pass-1 reserved ships, spare stock, and loan draw from donor pools; return `lent_tot`."""
    d_pid = cand.donor.planet_id
    d_rem_ships = pools.ships_rem[d_pid]
    for sk, sq in cand.chosen_ships.items():
        left_q = max(0, d_rem_ships.get(sk, 0) - sq)
        if left_q > 0:
            d_rem_ships[sk] = left_q
        else:
            d_rem_ships.pop(sk, None)
    d_rem_surp = pools.surplus_rem[d_pid]
    cargo = cand.cargo
    cargo_vals = (cargo.pig_iron, cargo.metal, cargo.kryptonite, cargo.spice)
    lent_tot = 0
    if use_loan:
        d_rem_lend = pools.lend_rem[d_pid]
        for idx_r in range(4):
            lent_r = max(0, cargo_vals[idx_r] - d_rem_surp[idx_r])
            d_rem_lend[idx_r] = max(0, d_rem_lend[idx_r] - lent_r)
            lent_tot += lent_r
    for idx_r in range(4):
        d_rem_surp[idx_r] = max(0, d_rem_surp[idx_r] - cargo_vals[idx_r])
    return lent_tot


def plan_pass1_demand_wave(
    demand: _TransportDemand,
    pools: _DonorPools,
    plan_ctx: _PlanOrderContext,
    planned_trips: list[_PlannedTrip],
    *,
    borrow_step: PlannedAction | None,
    borrower_rates: tuple[float, float, float, float] | None,
    pick_trip_fn: Callable[
        [Resources, Resources, frozenset[int] | set[int], Sequence[int] | None],
        tuple[_TripCandidate, bool] | None,
    ],
    eval_frag_trip_fn: _EvalFragTripFn,
    flow: Pass1ResourceFlow | None = None,
    init_exclude_donors: frozenset[int] | set[int] = frozenset(),
) -> None:
    """Converge multi-donor waves (plus fragmented pool fallback) onto a single demand."""
    dest, need_res = demand.dest, demand.need_res
    pre_v = _res_vec(demand.pre_covered)
    raw_free = _res_vec(_dest_free_for_demand(dest, need_res, demand.cap_ratio))
    rem_free = [max(0, raw_free[i] - pre_v[i]) for i in range(4)]
    rem_need = [need_res.pig_iron, need_res.metal, need_res.kryptonite, need_res.spice]
    rks = ("pig_iron", "metal", "kryptonite", "spice")
    step_missing_rem = (
        [max(0, _safe_strategy_int(getattr(borrow_step.missing, rk, 0), 0) - pre_v[i]) for i, rk in enumerate(rks)]
        if borrow_step is not None
        else None
    )
    if flow is not None:
        for i in range(4):
            if not flow.can_dest_receive(dest.planet_id, i):
                rem_need[i] = 0
                if step_missing_rem is not None:
                    step_missing_rem[i] = 0
    if sum(rem_need) <= 0 or sum(rem_free) <= 0:
        return
    eff_need_res = Resources(*rem_need)
    used_donors: set[int] = set(init_exclude_donors)

    def _commit(cand: _TripCandidate, use_loan: bool, cur_free: Resources) -> None:
        lent_tot = deduct_pass1_trip(cand, use_loan, pools)
        used_donors.add(cand.donor.planet_id)
        if flow is not None:
            flow.record(cand.donor.planet_id, dest.planet_id, cand.cargo)
        c_vec = _res_vec(cand.cargo)
        for idx in range(4):
            rem_need[idx] = max(0, rem_need[idx] - c_vec[idx])
            rem_free[idx] = max(0, rem_free[idx] - c_vec[idx])
            if step_missing_rem is not None:
                step_missing_rem[idx] = max(0, step_missing_rem[idx] - c_vec[idx])
        planned_trips.append(
            _PlannedTrip(
                donor=cand.donor,
                dest=dest,
                need_res=eff_need_res,
                need_label=demand.need_label,
                dest_free=cur_free,
                cargo=cand.cargo,
                chosen_ships=dict(cand.chosen_ships),
                lent_tot=lent_tot,
                lender_rank=plan_ctx.step_rank_by_pid.get(cand.donor.planet_id),
                borrower_rank=plan_ctx.step_rank_by_pid.get(dest.planet_id),
                is_p01=(demand.urgency <= 0),
            )
        )

    max_donors = MAX_CONVERGE_DONORS_PER_DEST if demand.urgency <= 0 else 1
    trips_for_dest = 0
    while trips_for_dest < max_donors and sum(rem_need) > 0 and sum(rem_free) > 0:
        cur_need_res, cur_free_res = Resources(*rem_need), Resources(*rem_free)
        picked = pick_trip_fn(cur_need_res, cur_free_res, used_donors, step_missing_rem)
        if picked is not None:
            _commit(picked[0], picked[1], cur_free_res)
            trips_for_dest += 1
            continue
        rem_frag = max(0, MAX_FRAGMENTED_CONVERGE_DONORS - trips_for_dest)
        dest_rank = plan_ctx.step_rank_by_pid.get(dest.planet_id, _PLAN_ORDER_NO_RANK)
        frag_wave = find_fragmented_convergence_wave(
            demand,
            cur_need_res,
            cur_free_res,
            pools,
            plan_ctx,
            exclude_donor_pids=used_donors,
            dest_rank=dest_rank,
            step_missing_rem=step_missing_rem,
            borrower_rates=borrower_rates,
            max_donors=rem_frag,
            eval_donor_trip_fn=eval_frag_trip_fn,
            flow=flow,
        )
        for f_cand, f_loan in frag_wave:
            _commit(f_cand, f_loan, Resources(*rem_free))
        break


__all__ = [
    "MAX_CONVERGE_DONORS_PER_DEST",
    "MAX_FRAGMENTED_CONVERGE_DONORS",
    "borrow_demand_info",
    "borrower_hourly_rates",
    "deduct_pass1_trip",
    "find_fragmented_convergence_wave",
    "plan_pass1_demand_wave",
]
