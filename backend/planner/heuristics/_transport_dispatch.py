"""Two-pass inter-planet transport selection, plan-order loans, cargo top-up, and action formatting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat.cargo import fleet_cargo_capacity, pack_transport_cargo, select_transport_ships
from backend.combat.flight import estimate_fleet_flight_seconds, estimate_resource_per_hour
from backend.core.model import GameState, PlanetState, Resources
from backend.core.rubble_withhold import trim_pool_for_p1_rubble
from backend.core.transport_hulls import TRANSPORT_HULL_ORDER, spare_fill_hulls
from backend.planner.eta import estimate_planet_hourly_economy
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int
from backend.planner.heuristics._end_date import arrives_before_end
from backend.planner.heuristics._rubble_fleet_avail import should_withhold_recycler_for_rubble, solve_transport_topup
from backend.planner.heuristics._transport_helpers import (
    _dest_free_for_demand,
    _DonorPools,
    _PlannedTrip,
    _PlanOrderContext,
    _TransportDemand,
    _TripCandidate,
)
from backend.planner.heuristics._types import (
    _PLAN_ORDER_NO_RANK,
    PLAN_ORDER_LOAN_MIN_CARGO,
    PLAN_ORDER_LOAN_MIN_SHARE,
)


def _evaluate_trip_candidate(
    state: GameState,
    donor: PlanetState,
    dest: PlanetState,
    ships_avail: Mapping[str, int],
    avail_vals: Sequence[int],
    need_res: Resources,
    dest_free: Resources,
    *,
    urgency: int,
    need_tot: int,
    miner_spec: int,
    rem_end_h: float | None = None,
    ready_rubble_rph: Mapping[int, float] | None = None,
    prefer_fast_override: bool | None = None,
    raid_s3_reserve: int = 0,
) -> _TripCandidate | None:
    """Evaluate a single donor->dest transport trip candidate and return throughput metrics."""
    max_cap = fleet_cargo_capacity(ships_avail, miner_spec_level=miner_spec)
    if max_cap <= 0:
        return None
    avail_res = Resources(avail_vals[0], avail_vals[1], avail_vals[2], avail_vals[3])
    cargo_c = pack_transport_cargo(need_res, avail_res, dest_free, max_cap)
    cargo_tot_c = cargo_c.pig_iron + cargo_c.metal + cargo_c.kryptonite + cargo_c.spice
    if cargo_tot_c <= 0 or (cargo_tot_c < 500 and not (urgency <= 1 and cargo_tot_c >= need_tot)):
        return None
    prefer_fast = bool(ready_rubble_rph) if prefer_fast_override is None else prefer_fast_override
    ships_c = select_transport_ships(
        ships_avail,
        cargo_tot_c,
        miner_spec_level=miner_spec,
        prefer_fast_before_recycler=prefer_fast,
        raid_s3_reserve=raid_s3_reserve,
    )
    if not ships_c:
        return None
    flight_c = estimate_fleet_flight_seconds(
        donor.coords, dest.coords, ships_c, researches=state.researches, round_trip=True
    )
    if not arrives_before_end(flight_c, rem_end_h, round_trip=True):
        return None
    rph_c = estimate_resource_per_hour(cargo_tot_c, flight_c)
    cand = _TripCandidate(
        rph=rph_c, cargo_tot=cargo_tot_c, donor=donor, cargo=cargo_c, chosen_ships=ships_c, flight_s=flight_c
    )
    p1_trimmed = trim_pool_for_p1_rubble(
        state, donor, dest.coords, ships_avail, ships_c, cargo_tot_c, researches=state.researches
    )
    if p1_trimmed is not None:
        if not p1_trimmed:
            return None
        return _evaluate_trip_candidate(
            state,
            donor,
            dest,
            p1_trimmed,
            avail_vals,
            need_res,
            dest_free,
            urgency=urgency,
            need_tot=need_tot,
            miner_spec=miner_spec,
            rem_end_h=rem_end_h,
            prefer_fast_override=prefer_fast,
            raid_s3_reserve=raid_s3_reserve,
        )
    if (
        ships_c.get("s11", 0) > 0
        and ready_rubble_rph
        and should_withhold_recycler_for_rubble(ready_rubble_rph, donor.planet_id, rph_c, is_p01=(urgency <= 0))
    ):
        ships_no_s11 = {k: v for k, v in ships_avail.items() if k != "s11"}
        alt = (
            _evaluate_trip_candidate(
                state,
                donor,
                dest,
                ships_no_s11,
                avail_vals,
                need_res,
                dest_free,
                urgency=urgency,
                need_tot=need_tot,
                miner_spec=miner_spec,
                rem_end_h=rem_end_h,
                prefer_fast_override=prefer_fast,
                raid_s3_reserve=raid_s3_reserve,
            )
            if ships_no_s11
            else None
        )
        if alt is not None and alt.cargo_tot >= min(need_tot, cargo_tot_c):
            return alt
    return cand


def _borrower_hourly_rates(state: GameState, dest: PlanetState) -> tuple[float, float, float, float]:
    econ_d = estimate_planet_hourly_economy(state, dest)
    return (
        max(0.0, _safe_strategy_float(econ_d.get("pig_iron_per_hr"), 0.0)),
        max(0.0, _safe_strategy_float(econ_d.get("metal_per_hr"), 0.0)),
        max(0.0, _safe_strategy_float(econ_d.get("kryptonite_per_hr"), 0.0)),
        max(0.0, _safe_strategy_float(econ_d.get("spice_per_hr"), 0.0)),
    )


def _borrow_demand_info(
    state: GameState,
    demand: _TransportDemand,
    plan_ctx: _PlanOrderContext,
    need_res: Resources,
    need_tot: int,
) -> tuple[int, list[int] | None, tuple[float, float, float, float] | None, int]:
    dest = demand.dest
    borrow_step = (
        plan_ctx.waiting_step_by_pid.get(dest.planet_id)
        if (plan_ctx.plan_order_on and demand.urgency == -1 and demand.need_by_sec <= 0.0)
        else None
    )
    dest_rank = plan_ctx.step_rank_by_pid.get(dest.planet_id, _PLAN_ORDER_NO_RANK)
    borrow_cap = (
        [
            min(need_res.pig_iron, max(0, _safe_strategy_int(borrow_step.missing.pig_iron, 0))),
            min(need_res.metal, max(0, _safe_strategy_int(borrow_step.missing.metal, 0))),
            min(need_res.kryptonite, max(0, _safe_strategy_int(borrow_step.missing.kryptonite, 0))),
            min(need_res.spice, max(0, _safe_strategy_int(borrow_step.missing.spice, 0))),
        ]
        if borrow_step is not None
        else None
    )
    borrower_rates = _borrower_hourly_rates(state, dest) if borrow_cap is not None else None
    loan_floor = min(need_tot, max(PLAN_ORDER_LOAN_MIN_CARGO, int(PLAN_ORDER_LOAN_MIN_SHARE * need_tot)))
    return dest_rank, borrow_cap, borrower_rates, loan_floor


def _pick_best_trip_for_demand(
    state: GameState,
    demand: _TransportDemand,
    dest_free: Resources,
    pools: _DonorPools,
    planet_by_id: Mapping[int, PlanetState],
    plan_ctx: _PlanOrderContext,
    *,
    miner_spec: int,
    ready_rubble_rph: Mapping[int, float] | None = None,
    raid_s3_by_pid: Mapping[int, int] | None = None,
) -> tuple[_TripCandidate, bool] | None:
    """Pick the best spare-stock or Plan-v4 plan-order loan candidate for `demand`."""
    dest, need_res = demand.dest, demand.need_res
    need_tot = need_res.pig_iron + need_res.metal + need_res.kryptonite + need_res.spice
    dest_rank, borrow_cap, borrower_rates, loan_floor = _borrow_demand_info(state, demand, plan_ctx, need_res, need_tot)

    best_cand: _TripCandidate | None = None
    best_loan: _TripCandidate | None = None
    r_s3_map = raid_s3_by_pid or {}
    for d_pid, d_ships in pools.ships_rem.items():
        if d_pid == dest.planet_id or not d_ships:
            continue
        donor = planet_by_id[d_pid]
        raid_res_d = max(0, int(r_s3_map.get(d_pid, 0)))
        surp_vals = pools.surplus_rem.get(d_pid, [0, 0, 0, 0])
        if sum(surp_vals) > 0:
            cand = _evaluate_trip_candidate(
                state,
                donor,
                dest,
                d_ships,
                surp_vals,
                need_res,
                dest_free,
                urgency=demand.urgency,
                need_tot=need_tot,
                miner_spec=miner_spec,
                rem_end_h=plan_ctx.rem_end_h,
                ready_rubble_rph=ready_rubble_rph,
                raid_s3_reserve=raid_res_d,
            )
            if cand is not None and (
                best_cand is None or (cand.rph, cand.cargo_tot) > (best_cand.rph, best_cand.cargo_tot)
            ):
                best_cand = cand
        lend_vals = pools.lend_rem.get(d_pid) if borrow_cap is not None else None
        if (
            lend_vals
            and borrow_cap is not None
            and plan_ctx.step_rank_by_pid.get(d_pid, _PLAN_ORDER_NO_RANK) > dest_rank
        ):
            loan_vals = [max(surp_vals[i], min(surp_vals[i] + lend_vals[i], borrow_cap[i])) for i in range(4)]
            if loan_vals != list(surp_vals):
                loan = _evaluate_trip_candidate(
                    state,
                    donor,
                    dest,
                    d_ships,
                    loan_vals,
                    need_res,
                    dest_free,
                    urgency=demand.urgency,
                    need_tot=need_tot,
                    miner_spec=miner_spec,
                    rem_end_h=plan_ctx.rem_end_h,
                    ready_rubble_rph=ready_rubble_rph,
                    raid_s3_reserve=raid_res_d,
                )
                if loan is not None and borrower_rates is not None:
                    one_way_h = loan.flight_s / 7200.0
                    if all(borrow_cap[i] <= borrower_rates[i] * one_way_h for i in range(4) if borrow_cap[i] > 0):
                        loan = None
                if (
                    loan is not None
                    and loan.cargo_tot >= loan_floor
                    and (best_loan is None or (loan.cargo_tot, loan.rph) > (best_loan.cargo_tot, best_loan.rph))
                ):
                    best_loan = loan

    use_loan = best_loan is not None and (
        best_cand is None or (best_cand.cargo_tot < need_tot and best_loan.cargo_tot > best_cand.cargo_tot)
    )
    chosen = best_loan if use_loan else best_cand
    return (chosen, use_loan) if chosen is not None else None


def _deduct_pass1_trip(cand: _TripCandidate, use_loan: bool, pools: _DonorPools) -> int:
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
    d_rem_surp[0] = max(0, d_rem_surp[0] - cargo.pig_iron)
    d_rem_surp[1] = max(0, d_rem_surp[1] - cargo.metal)
    d_rem_surp[2] = max(0, d_rem_surp[2] - cargo.kryptonite)
    d_rem_surp[3] = max(0, d_rem_surp[3] - cargo.spice)
    return lent_tot


def _plan_pass1_trips(
    state: GameState,
    demands: Sequence[_TransportDemand],
    pools: _DonorPools,
    planet_by_id: Mapping[int, PlanetState],
    plan_ctx: _PlanOrderContext,
    *,
    miner_spec: int,
    ready_rubble_rph: Mapping[int, float] | None = None,
    raid_s3_by_pid: Mapping[int, int] | None = None,
) -> list[_PlannedTrip]:
    """Pass 1: satisfy concrete requested shortfalls in strict priority order first."""
    planned_trips: list[_PlannedTrip] = []
    for demand in demands:
        dest = demand.dest
        need_res = demand.need_res
        dest_free = _dest_free_for_demand(dest, need_res, demand.cap_ratio)
        picked = _pick_best_trip_for_demand(
            state,
            demand,
            dest_free,
            pools,
            planet_by_id,
            plan_ctx,
            miner_spec=miner_spec,
            ready_rubble_rph=ready_rubble_rph,
            raid_s3_by_pid=raid_s3_by_pid,
        )
        if picked is None:
            continue
        best_cand, use_loan = picked
        lent_tot = _deduct_pass1_trip(best_cand, use_loan, pools)
        planned_trips.append(
            _PlannedTrip(
                donor=best_cand.donor,
                dest=dest,
                need_res=need_res,
                need_label=demand.need_label,
                dest_free=dest_free,
                cargo=best_cand.cargo,
                chosen_ships=dict(best_cand.chosen_ships),
                lent_tot=lent_tot,
                lender_rank=plan_ctx.step_rank_by_pid.get(best_cand.donor.planet_id),
                borrower_rank=plan_ctx.step_rank_by_pid.get(dest.planet_id),
                is_p01=(demand.urgency <= 0),
            )
        )
    return planned_trips


def _top_up_trip_cargo(
    trip: _PlannedTrip,
    pools: _DonorPools,
    *,
    miner_spec: int,
    fuel_reserve: int,
    state: GameState | None = None,
    ready_rubble_rph: Mapping[int, float] | None = None,
    skip_spice: bool = False,
    raid_s3_reserve: int = 0,
) -> tuple[Resources, dict[str, int], int, int]:
    """Pass 2: top up a planned transport with remaining spare donor resources."""
    cargo, chosen_ships = trip.cargo, trip.chosen_ships
    orig_cargo_tot = cargo.pig_iron + cargo.metal + cargo.kryptonite + cargo.spice
    d_pid = trip.donor.planet_id
    d_rem_ships = pools.ships_rem.get(d_pid, {})
    d_rem_surp = pools.surplus_rem.get(d_pid, [0, 0, 0, 0])
    eff_spice_surp = 0 if skip_spice else d_rem_surp[3]
    if d_rem_surp[0] + d_rem_surp[1] + d_rem_surp[2] + eff_spice_surp <= 0:
        return cargo, chosen_ships, orig_cargo_tot, 0

    avail_ships = spare_fill_hulls(chosen_ships, d_rem_ships)
    rem_surp_res = Resources(d_rem_surp[0], d_rem_surp[1], d_rem_surp[2], eff_spice_surp)
    topped, new_ships, topped_tot = solve_transport_topup(
        cargo=cargo,
        need_res=trip.need_res,
        dest_free=trip.dest_free,
        chosen_ships=chosen_ships,
        avail_ships=avail_ships,
        rem_surp_res=rem_surp_res,
        orig_cargo_tot=orig_cargo_tot,
        miner_spec=miner_spec,
        fuel_reserve=fuel_reserve,
        donor=trip.donor,
        dest=trip.dest,
        state=state,
        ready_rubble_rph=ready_rubble_rph,
        is_p01=trip.is_p01,
        raid_s3_reserve=raid_s3_reserve,
    )
    if topped_tot <= orig_cargo_tot:
        return cargo, chosen_ships, orig_cargo_tot, 0

    d_rem_surp[0] = max(0, d_rem_surp[0] - max(0, topped.pig_iron - cargo.pig_iron))
    d_rem_surp[1] = max(0, d_rem_surp[1] - max(0, topped.metal - cargo.metal))
    d_rem_surp[2] = max(0, d_rem_surp[2] - max(0, topped.kryptonite - cargo.kryptonite))
    d_rem_surp[3] = max(0, d_rem_surp[3] - max(0, topped.spice - cargo.spice))
    pools.ships_rem[d_pid] = {
        sk: left_q
        for sk in TRANSPORT_HULL_ORDER
        if (left_q := d_rem_ships.get(sk, 0) + chosen_ships.get(sk, 0) - new_ships.get(sk, 0)) > 0
    }
    return topped, new_ships, topped_tot, topped_tot - orig_cargo_tot
