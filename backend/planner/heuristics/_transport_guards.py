"""Busy-builder guards, Hub wait-step deferral, demand deduction, and Pass-1 ping-pong prevention."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
import math

from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.planner._starbase_counts import job_on_planet
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._hub_lender_reserve import resolve_now_ts
from backend.planner.heuristics._transport_helpers import (
    _DonorPools,
    _PlannedTrip,
    _PlanOrderContext,
    _res_vec,
    _TransportDemand,
)
from backend.planner.heuristics._types import _AI_PLAN_STEP_RANK_RE, _PLAN_ORDER_NO_RANK

BUSY_DONOR_MIN_QUEUE_SECONDS: float = 7200.0


def _building_job_rem_seconds(job: object, ref_ts: float) -> float | None:
    raw_fin = getattr(job, "finish_ts", None)
    if raw_fin is not None:
        fin = _safe_strategy_float(raw_fin, 0.0)
        if math.isfinite(fin) and fin > 0.0 and ref_ts > 0.0:
            return max(0.0, fin - ref_ts)
    raw_rem = getattr(job, "remaining_seconds", None)
    if raw_rem is not None:
        rem = _safe_strategy_float(raw_rem, -1.0)
        if math.isfinite(rem) and rem >= 0.0:
            return rem
    return None


def detect_busy_builders(
    state: GameState,
    existing_plan: Sequence[PlannedAction],
    *,
    now_ts: float | None = None,
) -> tuple[frozenset[int], dict[int, float], frozenset[int]]:
    """Return `(busy_pids, build_rem_sec_by_pid, busy_long_donor_pids)` for colonies."""
    ref_ts = resolve_now_ts(state, now_ts)
    max_rem_by_pid: dict[int, float] = {}
    unknown_pids: set[int] = set()
    planets = getattr(state, "planets", None) or ()
    queues = getattr(state, "active_queues", None) or ()
    for job in queues:
        if _safe_strategy_str(getattr(job, "category", "")).strip().lower() != "building":
            continue
        rem_s = _building_job_rem_seconds(job, ref_ts)
        if rem_s is not None and rem_s <= 0.0:
            continue
        for p in planets:
            if not job_on_planet(state, p, job):
                continue
            if rem_s is None:
                unknown_pids.add(p.planet_id)
            else:
                max_rem_by_pid[p.planet_id] = max(max_rem_by_pid.get(p.planet_id, 0.0), rem_s)

    reason_busy_pids: set[int] = {
        act.planet_id
        for act in existing_plan
        if act.kind == "WAIT_RESOURCES" and "(build queue full)" in _safe_strategy_str(act.reason).lower()
    }
    busy_pids = frozenset(unknown_pids | set(max_rem_by_pid) | reason_busy_pids)
    busy_long_pids = frozenset(
        pid
        for pid in busy_pids
        if (max_rem_by_pid[pid] >= BUSY_DONOR_MIN_QUEUE_SECONDS if pid in max_rem_by_pid else True)
    )
    return busy_pids, max_rem_by_pid, busy_long_pids


def can_donor_lend_to_borrower(
    *,
    d_pid: int,
    dest_pid: int,
    donor_rank: int,
    dest_rank: int,
    busy_builder_pids: frozenset[int],
    busy_long_donor_pids: frozenset[int],
) -> bool:
    """Allow plan-order loans from later steps OR >=2h-busy donors toward an idle borrower."""
    if donor_rank > dest_rank:
        return True
    return dest_pid not in busy_builder_pids and d_pid in busy_long_donor_pids


def is_qualifying_hub_wait_step(hub_pid: int, act: PlannedAction) -> bool:
    """Return True when `act` is Hub's own non-manual, non-ready AI-Planner `WAIT_RESOURCES` step."""
    return (
        act.planet_id == hub_pid
        and act.priority == "P1"
        and act.kind == "WAIT_RESOURCES"
        and not act.executable_now
        and not act.missing.is_zero()
        and act.manual_queue_id is None
        and _AI_PLAN_STEP_RANK_RE.match(_safe_strategy_str(act.reason)) is not None
    )


def sync_hub_pools_for_loans(
    hub: PlanetState,
    cfg: StrategyConfig,
    pools: _DonorPools,
    *,
    lendable: Resources,
    hub_ships: Mapping[str, int],
    compute_max_with_wait_fn: Callable[[], Resources],
) -> bool:
    """Keep Hub `lend_rem` and `ships_rem` available for earlier-rank Pass-1 plan-order loans.

    Returns True only when regular `Hub loan:` dispatch should also evaluate pure `lendable` surplus.
    """
    _ = cfg
    raw_lend = pools.lend_rem.get(hub.planet_id)
    if hub_ships and raw_lend and sum(raw_lend) > 0:
        max_wait = compute_max_with_wait_fn()
        max_vals = _res_vec(max_wait)
        lend_vals = _res_vec(lendable)
        capped = [min(max(0, raw_lend[i]), max(0, max_vals[i] - lend_vals[i])) for i in range(4)]
        if sum(capped) > 0:
            pools.lend_rem[hub.planet_id] = capped
        else:
            pools.lend_rem.pop(hub.planet_id, None)
    else:
        pools.lend_rem.pop(hub.planet_id, None)

    has_surp = not lendable.is_zero()
    has_wait_lend = sum(pools.lend_rem.get(hub.planet_id, ())) > 0
    if hub_ships and (has_surp or has_wait_lend):
        pools.ships_rem[hub.planet_id] = dict(hub_ships)
        pools.surplus_rem[hub.planet_id] = [lendable.pig_iron, lendable.metal, lendable.kryptonite, lendable.spice]
        return has_surp
    pools.ships_rem.pop(hub.planet_id, None)
    pools.surplus_rem.pop(hub.planet_id, None)
    pools.lend_rem.pop(hub.planet_id, None)
    return False


def should_defer_hub_loan_to_pass1(
    hub_pid: int,
    dest_pid: int,
    rem_surp: Sequence[int],
    pools: _DonorPools,
    plan_ctx: _PlanOrderContext | None,
    *,
    prio_need_pids: frozenset[int] | set[int] | None = None,
) -> bool:
    """Defer partial `Hub loan:` to Pass 1 if Hub `lend_rem` covers additional earlier-step shortfall."""
    if plan_ctx is None or not plan_ctx.plan_order_on:
        return False
    if prio_need_pids is not None and dest_pid not in prio_need_pids:
        return False
    hub_lend = pools.lend_rem.get(hub_pid)
    wait_step = plan_ctx.waiting_step_by_pid.get(dest_pid)
    if not hub_lend or wait_step is None or sum(hub_lend) <= 0:
        return False
    hub_rank = plan_ctx.step_rank_by_pid.get(hub_pid, _PLAN_ORDER_NO_RANK)
    dest_rank = plan_ctx.step_rank_by_pid.get(dest_pid, _PLAN_ORDER_NO_RANK)
    if dest_rank >= hub_rank:
        return False
    miss_vec = _res_vec(wait_step.missing)
    return any(miss_vec[i] > max(0, rem_surp[i]) and hub_lend[i] > 0 for i in range(4))


def deduct_hub_loans_from_demands(
    demands: Sequence[_TransportDemand],
    lender_loans: Sequence[PlannedAction],
    hub_pid: int | None,
    served_pids: set[int],
) -> tuple[list[_TransportDemand], dict[int, frozenset[int]]]:
    """Deduct executed `Hub loan:` cargo from matching demands instead of dropping partial coverage."""
    loaned_by_pid: dict[int, list[int]] = {}
    for act in lender_loans:
        if not act.executable_now or act.target_id is None:
            continue
        buf = loaned_by_pid.setdefault(act.target_id, [0, 0, 0, 0])
        c_vec = _res_vec(act.cost)
        for idx in range(4):
            buf[idx] += c_vec[idx]

    rem_demands: list[_TransportDemand] = []
    exclude_donors_by_dest: dict[int, frozenset[int]] = {}
    hub_excl = frozenset({hub_pid}) if hub_pid is not None else frozenset()
    for d in demands:
        pid = d.dest.planet_id
        if pid in loaned_by_pid:
            sent_v = loaned_by_pid[pid]
            need_v = _res_vec(d.need_res)
            rem_v = [max(0, need_v[i] - sent_v[i]) for i in range(4)]
            if sum(rem_v) <= 0:
                continue
            rem_demands.append(replace(d, need_res=Resources(*rem_v), pre_covered=Resources(*sent_v)))
            if hub_excl:
                exclude_donors_by_dest[pid] = hub_excl
        elif pid in served_pids:
            continue
        else:
            rem_demands.append(d)
    return rem_demands, exclude_donors_by_dest


@dataclass
class Pass1ResourceFlow:
    """Tracks per-resource `(pid, res_idx)` lent and received within one tick to block ping-pong swaps."""

    lent: set[tuple[int, int]] = field(default_factory=set)
    received: set[tuple[int, int]] = field(default_factory=set)

    @classmethod
    def from_actions(cls, actions: Sequence[PlannedAction]) -> Pass1ResourceFlow:
        flow = cls()
        for act in actions:
            if act.executable_now and act.target_id is not None:
                flow.record(act.planet_id, act.target_id, act.cost)
        return flow

    def record(self, donor_pid: int, dest_pid: int, cargo: Resources) -> None:
        vals = (cargo.pig_iron, cargo.metal, cargo.kryptonite, cargo.spice)
        for r_idx, amt in enumerate(vals):
            if amt > 0:
                self.lent.add((donor_pid, r_idx))
                self.received.add((dest_pid, r_idx))

    def can_dest_receive(self, dest_pid: int, res_idx: int) -> bool:
        return (dest_pid, res_idx) not in self.lent

    def filter_donor_vals(
        self, d_pid: int, surp_vals: Sequence[int], lend_vals: Sequence[int] | None
    ) -> tuple[list[int], list[int] | None]:
        surp = [0 if (d_pid, i) in self.received else max(0, _safe_strategy_int(surp_vals[i], 0)) for i in range(4)]
        if lend_vals is None:
            return surp, None
        lend = [0 if (d_pid, i) in self.received else max(0, _safe_strategy_int(lend_vals[i], 0)) for i in range(4)]
        return surp, lend

    def filter_topup_surp(self, d_pid: int, dest_pid: int, surp_vals: Sequence[int]) -> list[int]:
        return [
            0
            if ((d_pid, i) in self.received or (dest_pid, i) in self.lent)
            else max(0, _safe_strategy_int(surp_vals[i], 0))
            for i in range(4)
        ]


_LOAN_BUFFER_MULT: float = 1.03


def hub_loan_dest_free_storage(dest: PlanetState, step: PlannedAction) -> Resources:
    """Compute Hub lender storage headroom for `dest` capped safely near full."""
    cap_ratio = 0.85
    sto_v = (dest.storage.pig_iron, dest.storage.metal, dest.storage.kryptonite, dest.storage.spice)
    cur_v = (dest.resources.pig_iron, dest.resources.metal, dest.resources.kryptonite, dest.resources.spice)
    cost_v = (step.cost.pig_iron, step.cost.metal, step.cost.kryptonite, step.cost.spice)
    miss_v = (step.missing.pig_iron, step.missing.metal, step.missing.kryptonite, step.missing.spice)
    for pos in range(4):
        if (cap := max(0, sto_v[pos])) > 0 and cap * 0.85 < cost_v[pos] <= cap:
            cap_ratio = max(cap_ratio, min(0.98, (cost_v[pos] / float(cap)) + 0.02))
    return Resources(
        *[
            max(0, int(sto_v[i] * cap_ratio) - max(0, cur_v[i]))
            if sto_v[i] > 0
            else max(0, math.ceil(miss_v[i] * _LOAN_BUFFER_MULT))
            for i in range(4)
        ]
    )


def hub_loan_want(missing: Resources) -> Resources:
    """Scale missing loan demand by `1.03` buffer multiplier."""
    vals = (missing.pig_iron, missing.metal, missing.kryptonite, missing.spice)
    return Resources(*(math.ceil(v * _LOAN_BUFFER_MULT) if v > 0 else 0 for v in vals))


def reserve_wave_dest_free(planned_trips: Sequence[_PlannedTrip]) -> dict[int, list[int]]:
    """Compute remaining per-destination storage headroom after reserving all Pass-1 converged cargo."""
    rem_free_by_pid: dict[int, list[int]] = {}
    for trip in planned_trips:
        rf = rem_free_by_pid.setdefault(trip.dest.planet_id, _res_vec(trip.dest_free))
        c_v = _res_vec(trip.cargo)
        for i in range(4):
            rf[i] = max(0, rf[i] - c_v[i])
    return rem_free_by_pid


def trip_with_topup_free(trip: _PlannedTrip, rem_free_by_pid: Mapping[int, list[int]]) -> _PlannedTrip:
    """Return `trip` whose `dest_free` reflects its Pass-1 cargo plus unallocated destination headroom."""
    rf = rem_free_by_pid[trip.dest.planet_id]
    c_v = _res_vec(trip.cargo)
    return replace(trip, dest_free=Resources(*(c_v[i] + rf[i] for i in range(4))))


def consume_topup_free(
    rem_free_by_pid: dict[int, list[int]], dest_pid: int, base_cargo: Resources, topped_cargo: Resources
) -> None:
    """Deduct extra Pass-2 top-up cargo from shared destination headroom."""
    rf = rem_free_by_pid[dest_pid]
    b_v, t_v = _res_vec(base_cargo), _res_vec(topped_cargo)
    for i in range(4):
        rf[i] = max(0, rf[i] - max(0, t_v[i] - b_v[i]))


__all__ = [
    "BUSY_DONOR_MIN_QUEUE_SECONDS",
    "Pass1ResourceFlow",
    "can_donor_lend_to_borrower",
    "consume_topup_free",
    "deduct_hub_loans_from_demands",
    "detect_busy_builders",
    "hub_loan_dest_free_storage",
    "hub_loan_want",
    "is_qualifying_hub_wait_step",
    "reserve_wave_dest_free",
    "should_defer_hub_loan_to_pass1",
    "sync_hub_pools_for_loans",
    "trip_with_topup_free",
]
