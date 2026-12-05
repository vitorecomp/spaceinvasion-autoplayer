"""Two-pass inter-planet transport selection, plan-order loans, cargo top-up, and action formatting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat.cargo import fleet_cargo_capacity, pack_transport_cargo, select_transport_ships
from backend.combat.flight import estimate_fleet_flight_seconds, estimate_resource_per_hour
from backend.core.model import GameState, PlanetState, Resources
from backend.core.transport_hulls import TRANSPORT_HULL_ORDER, spare_fill_hulls
from backend.planner.heuristics._end_date import arrives_before_end
from backend.planner.heuristics._transport_format import check_rubble_or_p1_withhold, solve_transport_topup
from backend.planner.heuristics._transport_guards import Pass1ResourceFlow, can_donor_lend_to_borrower
from backend.planner.heuristics._transport_helpers import (
    _DonorPools,
    _PlannedTrip,
    _PlanOrderContext,
    _TransportDemand,
    _TripCandidate,
)
from backend.planner.heuristics._transport_pooling import (
    borrow_demand_info as _borrow_demand_info,
)
from backend.planner.heuristics._transport_pooling import (
    borrower_hourly_rates as _borrower_hourly_rates,
)
from backend.planner.heuristics._transport_pooling import (
    plan_pass1_demand_wave,
)
from backend.planner.heuristics._types import _PLAN_ORDER_NO_RANK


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
    borrow_cap: Sequence[int] | None = None,
    borrower_rates: tuple[float, float, float, float] | None = None,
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
    if borrow_cap is not None and borrower_rates is not None:
        one_way_h = flight_c / 7200.0
        if all(borrow_cap[i] <= borrower_rates[i] * one_way_h for i in range(4) if borrow_cap[i] > 0):
            return None
    rph_c = estimate_resource_per_hour(cargo_tot_c, flight_c)
    cand = _TripCandidate(
        rph=rph_c, cargo_tot=cargo_tot_c, donor=donor, cargo=cargo_c, chosen_ships=ships_c, flight_s=flight_c
    )
    return check_rubble_or_p1_withhold(
        state,
        donor,
        dest,
        ships_avail,
        cand=cand,
        urgency=urgency,
        need_tot=need_tot,
        ready_rubble_rph=ready_rubble_rph,
        eval_fn=lambda sh: _evaluate_trip_candidate(
            state,
            donor,
            dest,
            sh,
            avail_vals,
            need_res,
            dest_free,
            urgency=urgency,
            need_tot=need_tot,
            miner_spec=miner_spec,
            rem_end_h=rem_end_h,
            ready_rubble_rph=ready_rubble_rph,
            prefer_fast_override=prefer_fast,
            raid_s3_reserve=raid_s3_reserve,
        ),
    )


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
    need_override: Resources | None = None,
    exclude_donor_pids: frozenset[int] | set[int] = frozenset(),
    step_missing_rem: Sequence[int] | None = None,
    flow: Pass1ResourceFlow | None = None,
) -> tuple[_TripCandidate, bool] | None:
    """Pick the best spare-stock or Plan-v4 plan-order loan candidate for `demand`."""
    dest = demand.dest
    need_res = need_override if need_override is not None else demand.need_res
    need_tot = need_res.pig_iron + need_res.metal + need_res.kryptonite + need_res.spice
    dest_rank, borrow_cap, borrower_rates, loan_floor = _borrow_demand_info(
        state, demand, plan_ctx, need_res, need_tot, step_missing_rem=step_missing_rem
    )

    best_cand: _TripCandidate | None = None
    best_loan: _TripCandidate | None = None
    r_s3_map = raid_s3_by_pid or {}
    for d_pid, d_ships in pools.ships_rem.items():
        if d_pid == dest.planet_id or d_pid in exclude_donor_pids or not d_ships:
            continue
        donor = planet_by_id[d_pid]
        raid_res_d = max(0, int(r_s3_map.get(d_pid, 0)))
        raw_surp = pools.surplus_rem.get(d_pid, [0, 0, 0, 0])
        raw_lend = pools.lend_rem.get(d_pid) if borrow_cap is not None else None
        surp_vals, lend_vals = (
            flow.filter_donor_vals(d_pid, raw_surp, raw_lend) if flow is not None else (raw_surp, raw_lend)
        )

        def _eval_cand(
            av: Sequence[int],
            dn: PlanetState = donor,
            sh: Mapping[str, int] = d_ships,
            rs3: int = raid_res_d,
            b_cap: Sequence[int] | None = None,
            b_rates: tuple[float, float, float, float] | None = None,
        ) -> _TripCandidate | None:
            return _evaluate_trip_candidate(
                state,
                dn,
                dest,
                sh,
                av,
                need_res,
                dest_free,
                urgency=demand.urgency,
                need_tot=need_tot,
                miner_spec=miner_spec,
                rem_end_h=plan_ctx.rem_end_h,
                ready_rubble_rph=ready_rubble_rph,
                raid_s3_reserve=rs3,
                borrow_cap=b_cap,
                borrower_rates=b_rates,
            )

        if sum(surp_vals) > 0:
            cand = _eval_cand(surp_vals)
            if cand is not None and (
                best_cand is None or (cand.rph, cand.cargo_tot) > (best_cand.rph, best_cand.cargo_tot)
            ):
                best_cand = cand
        if (
            lend_vals
            and borrow_cap is not None
            and can_donor_lend_to_borrower(
                d_pid=d_pid,
                dest_pid=dest.planet_id,
                donor_rank=plan_ctx.step_rank_by_pid.get(d_pid, _PLAN_ORDER_NO_RANK),
                dest_rank=dest_rank,
                busy_builder_pids=plan_ctx.busy_builder_pids,
                busy_long_donor_pids=plan_ctx.busy_long_donor_pids,
            )
        ):
            loan_vals = [max(surp_vals[i], min(surp_vals[i] + lend_vals[i], borrow_cap[i])) for i in range(4)]
            if loan_vals != list(surp_vals):
                loan = _eval_cand(loan_vals, b_cap=borrow_cap, b_rates=borrower_rates)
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
    flow: Pass1ResourceFlow | None = None,
    exclude_donors_by_dest: Mapping[int, frozenset[int] | set[int]] | None = None,
) -> list[_PlannedTrip]:
    """Pass 1: converge multi-donor waves onto highest-priority demands in strict priority order."""
    planned_trips: list[_PlannedTrip] = []
    r_s3_map = raid_s3_by_pid or {}
    excl_map = exclude_donors_by_dest or {}
    for demand in demands:
        dest = demand.dest
        b_step = (
            plan_ctx.waiting_step_by_pid.get(dest.planet_id)
            if (plan_ctx.plan_order_on and demand.urgency == -1 and demand.need_by_sec <= 0.0)
            else None
        )
        b_rates = _borrower_hourly_rates(state, dest) if b_step is not None else None

        def _pick_cb(
            c_n: Resources,
            c_f: Resources,
            ex_d: frozenset[int] | set[int],
            sm_r: Sequence[int] | None,
            d: _TransportDemand = demand,
        ) -> tuple[_TripCandidate, bool] | None:
            return _pick_best_trip_for_demand(
                state,
                d,
                c_f,
                pools,
                planet_by_id,
                plan_ctx,
                miner_spec=miner_spec,
                ready_rubble_rph=ready_rubble_rph,
                raid_s3_by_pid=raid_s3_by_pid,
                need_override=c_n,
                exclude_donor_pids=ex_d,
                step_missing_rem=sm_r,
                flow=flow,
            )

        def _eval_frag_cb(
            d_p: int,
            av: Sequence[int],
            c_n: Resources,
            c_f: Resources,
            b_c: Sequence[int] | None,
            is_l: bool,
            d: _TransportDemand = demand,
            dst: PlanetState = dest,
            br: tuple[float, float, float, float] | None = b_rates,
        ) -> _TripCandidate | None:
            return _evaluate_trip_candidate(
                state,
                planet_by_id[d_p],
                dst,
                pools.ships_rem.get(d_p, {}),
                av,
                c_n,
                c_f,
                urgency=d.urgency,
                need_tot=c_n.pig_iron + c_n.metal + c_n.kryptonite + c_n.spice,
                miner_spec=miner_spec,
                rem_end_h=plan_ctx.rem_end_h,
                ready_rubble_rph=ready_rubble_rph,
                raid_s3_reserve=max(0, int(r_s3_map.get(d_p, 0))),
                borrow_cap=b_c if is_l else None,
                borrower_rates=br if is_l else None,
            )

        plan_pass1_demand_wave(
            demand,
            pools,
            plan_ctx,
            planned_trips,
            borrow_step=b_step,
            borrower_rates=b_rates,
            pick_trip_fn=_pick_cb,
            eval_frag_trip_fn=_eval_frag_cb,
            flow=flow,
            init_exclude_donors=excl_map.get(dest.planet_id, frozenset()),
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
    flow: Pass1ResourceFlow | None = None,
) -> tuple[Resources, dict[str, int], int, int]:
    """Pass 2: top up a planned transport with remaining spare donor resources."""
    cargo, chosen_ships = trip.cargo, trip.chosen_ships
    orig_cargo_tot = cargo.pig_iron + cargo.metal + cargo.kryptonite + cargo.spice
    d_pid = trip.donor.planet_id
    d_rem_ships = pools.ships_rem.get(d_pid, {})
    d_rem_surp = pools.surplus_rem.get(d_pid, [0, 0, 0, 0])
    filt_surp = flow.filter_topup_surp(d_pid, trip.dest.planet_id, d_rem_surp) if flow is not None else d_rem_surp
    eff_spice_surp = 0 if skip_spice else filt_surp[3]
    if filt_surp[0] + filt_surp[1] + filt_surp[2] + eff_spice_surp <= 0:
        return cargo, chosen_ships, orig_cargo_tot, 0

    avail_ships = spare_fill_hulls(chosen_ships, d_rem_ships)
    rem_surp_res = Resources(filt_surp[0], filt_surp[1], filt_surp[2], eff_spice_surp)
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

    delta = (
        max(0, topped.pig_iron - cargo.pig_iron),
        max(0, topped.metal - cargo.metal),
        max(0, topped.kryptonite - cargo.kryptonite),
        max(0, topped.spice - cargo.spice),
    )
    for idx_r in range(4):
        d_rem_surp[idx_r] = max(0, d_rem_surp[idx_r] - delta[idx_r])
    if flow is not None:
        flow.record(d_pid, trip.dest.planet_id, Resources(*delta))
    pools.ships_rem[d_pid] = {
        sk: left_q
        for sk in TRANSPORT_HULL_ORDER
        if (left_q := d_rem_ships.get(sk, 0) + chosen_ships.get(sk, 0) - new_ships.get(sk, 0)) > 0
    }
    return topped, new_ships, topped_tot, topped_tot - orig_cargo_tot
