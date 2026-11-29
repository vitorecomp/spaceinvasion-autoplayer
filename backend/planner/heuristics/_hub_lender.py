"""Hub-as-lender P1 supply loans: colony candidate selection, ranking, and dispatch."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import estimate_fleet_flight_seconds, normalize_coords
from backend.core._open_price_missions import gate_transport_action_open_price
from backend.core.colony_escape_reserve import compute_colony_escape_reserves
from backend.core.config import StrategyConfig
from backend.core.economy_focus import hub_lender_withholds_starbase_reserve
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.core.transport_hulls import transport_hulls_available
from backend.planner.eta import compute_action_eta
from backend.planner.heuristics._end_date import (
    arrives_before_end,
    lender_end_date_limits,
    pick_eligible_lender_step,
)
from backend.planner.heuristics._hub_lender_pool import (
    HUB_LOAN_PREFIX as HUB_LOAN_PREFIX,
)
from backend.planner.heuristics._hub_lender_pool import (
    compute_hub_horizon_reserve as compute_hub_horizon_reserve,
)
from backend.planner.heuristics._hub_lender_pool import (
    compute_hub_lendable_resources as compute_hub_lendable_resources,
)
from backend.planner.heuristics._hub_lender_pool import (
    hub_loan_cooldown_active as hub_loan_cooldown_active,
)
from backend.planner.heuristics._hub_lender_pool import (
    hub_loan_min_cargo_by_page_cost,
    resolve_now_ts,
)
from backend.planner.heuristics._hub_lender_pool import (
    in_flight_hub_loan_dests as in_flight_hub_loan_dests,
)
from backend.planner.heuristics._hub_lender_pool import (
    is_hub_lender_qualified as is_hub_lender_qualified,
)
from backend.planner.heuristics._hub_lender_pool import (
    is_hub_loan_action as is_hub_loan_action,
)
from backend.planner.heuristics._hub_lender_pool import (
    summarize_hub_lender as summarize_hub_lender,
)
from backend.planner.heuristics._hub_lender_reserve import _builder_ready_within
from backend.planner.heuristics._rubble_fleet_avail import configured_recycler_reserve
from backend.planner.heuristics._transport_format import format_loan_action, pack_and_select_loan_ships
from backend.planner.heuristics._transport_helpers import _DonorPools

_LOAN_BUFFER_MULT: float = 1.03


@dataclass(frozen=True)
class _LenderCandidate:
    dest: PlanetState
    step: PlannedAction
    is_capacity: bool
    payback_days: float | None
    step_label: str
    want: Resources
    dest_free: Resources
    wait_hours: float
    infinite_wait: bool
    saved_hours: float
    cargo_tot: int


def _dest_free_storage(dest: PlanetState, step: PlannedAction) -> Resources:
    cap_ratio = 0.85
    cost_vals = (step.cost.pig_iron, step.cost.metal, step.cost.kryptonite, step.cost.spice)
    sto_vals = (dest.storage.pig_iron, dest.storage.metal, dest.storage.kryptonite, dest.storage.spice)
    cur_vals = (dest.resources.pig_iron, dest.resources.metal, dest.resources.kryptonite, dest.resources.spice)
    for pos in range(4):
        cap = max(0, sto_vals[pos])
        if cap > 0 and cost_vals[pos] > cap * 0.85 and cost_vals[pos] <= cap:
            cap_ratio = max(cap_ratio, min(0.98, (cost_vals[pos] / float(cap)) + 0.02))
    miss_vals = (step.missing.pig_iron, step.missing.metal, step.missing.kryptonite, step.missing.spice)
    free: list[int] = []
    for pos in range(4):
        if sto_vals[pos] > 0:
            free.append(max(0, int(sto_vals[pos] * cap_ratio) - max(0, cur_vals[pos])))
        else:
            free.append(max(0, math.ceil(miss_vals[pos] * _LOAN_BUFFER_MULT)))
    return Resources(*free)


def _loan_want(missing: Resources) -> Resources:
    return Resources(
        pig_iron=math.ceil(missing.pig_iron * _LOAN_BUFFER_MULT) if missing.pig_iron > 0 else 0,
        metal=math.ceil(missing.metal * _LOAN_BUFFER_MULT) if missing.metal > 0 else 0,
        kryptonite=math.ceil(missing.kryptonite * _LOAN_BUFFER_MULT) if missing.kryptonite > 0 else 0,
        spice=math.ceil(missing.spice * _LOAN_BUFFER_MULT) if missing.spice > 0 else 0,
    )


def _evaluate_lender_candidate(
    state: GameState,
    hub: PlanetState,
    dest: PlanetState,
    lendable: Resources,
    hub_ships: Mapping[str, int],
    max_cap: int,
    found: tuple[PlannedAction, bool, float | None, str],
    *,
    miner_spec: int,
    min_page_cargo: int = 0,
    rem_end_h: float | None = None,
    prefer_fast_before_recycler: bool = False,
    raid_s3_reserve: int = 0,
) -> _LenderCandidate | None:
    step, is_cap, pb_days, step_label = found
    want = _loan_want(step.missing)
    dest_free = _dest_free_storage(dest, step)
    packed = pack_and_select_loan_ships(
        state,
        hub,
        dest,
        want=want,
        avail=lendable,
        dest_free=dest_free,
        ships=hub_ships,
        max_cap=max_cap,
        missing_total=step.missing.total(),
        miner_spec=miner_spec,
        min_page_cargo=min_page_cargo,
        prefer_fast_before_recycler=prefer_fast_before_recycler,
        raid_s3_reserve=raid_s3_reserve,
    )
    if packed is None:
        return None
    cargo_c, cargo_tot, ships_c = packed
    eta = compute_action_eta(state, step)
    raw_wait = eta.get("wait_hours")
    infinite_wait = (
        raw_wait is None
        or isinstance(raw_wait, bool)
        or not isinstance(raw_wait, (int, float))
        or not math.isfinite(float(raw_wait))
    )
    wait_h = float("inf") if infinite_wait else max(0.0, float(raw_wait))  # type: ignore[arg-type]
    if not infinite_wait and wait_h <= 0.0:
        return None
    flight_s = estimate_fleet_flight_seconds(
        hub.coords, dest.coords, ships_c, researches=state.researches, round_trip=True
    )
    if not arrives_before_end(flight_s, rem_end_h, round_trip=True):
        return None
    if not infinite_wait and (flight_s / 3600.0) >= wait_h - 1e-6:
        return None
    saved_h = 999.0 if infinite_wait else max(0.0, wait_h - (flight_s / 7200.0))
    return _LenderCandidate(
        dest=dest,
        step=step,
        is_capacity=is_cap,
        payback_days=pb_days,
        step_label=step_label,
        want=want,
        dest_free=dest_free,
        wait_hours=wait_h,
        infinite_wait=infinite_wait,
        saved_hours=saved_h,
        cargo_tot=cargo_tot,
    )


def _collect_sorted_lender_candidates(
    state: GameState,
    cfg: StrategyConfig,
    hub: PlanetState,
    normal_planets: Sequence[PlanetState],
    existing_plan: Sequence[PlannedAction],
    lendable: Resources,
    hub_ships: Mapping[str, int],
    *,
    inbound_coords: set[str],
    exclude_pids: set[int] | frozenset[int],
    miner_spec: int,
    min_page_cargo: int,
    now_ts: float | None,
    prefer_fast_before_recycler: bool = False,
    raid_s3_reserve: int = 0,
) -> list[_LenderCandidate]:
    max_cap = fleet_cargo_capacity(hub_ships, miner_spec_level=miner_spec)
    ref_now = resolve_now_ts(state, now_ts)
    rem_end_h, max_pb = lender_end_date_limits(state, cfg, ref_now)
    if rem_end_h is not None and rem_end_h <= 0.0:
        return []
    tele_auto = bool(getattr(cfg, "teleporter_pair_auto", True))
    candidates: list[_LenderCandidate] = []
    for dest in normal_planets:
        if dest.planet_id == hub.planet_id or dest.planet_id in exclude_pids:
            continue
        norm_dest = normalize_coords(dest.coords)
        if (
            not norm_dest
            or norm_dest in inbound_coords
            or not _builder_ready_within(state, dest, existing_plan, ref_now)
        ):
            continue
        found = pick_eligible_lender_step(dest, existing_plan, max_payback_days=max_pb, teleporter_auto=tele_auto)
        if found is None:
            continue
        cand = _evaluate_lender_candidate(
            state,
            hub,
            dest,
            lendable,
            hub_ships,
            max_cap,
            found,
            miner_spec=miner_spec,
            min_page_cargo=min_page_cargo,
            rem_end_h=rem_end_h,
            prefer_fast_before_recycler=prefer_fast_before_recycler,
            raid_s3_reserve=raid_s3_reserve,
        )
        if cand is not None:
            candidates.append(cand)
    rs = getattr(state, "raid_stats", None)
    raw_starved = rs.get("economy_focus_starved_pid") if isinstance(rs, Mapping) else None
    starved_pid = int(raw_starved) if isinstance(raw_starved, int) and not isinstance(raw_starved, bool) else 0
    candidates.sort(
        key=lambda c: (
            0 if (starved_pid > 0 and c.dest.planet_id == starved_pid) else 1,
            0 if c.is_capacity else 1,
            c.payback_days if c.payback_days is not None else float("inf"),
            -(c.saved_hours / max(1, c.cargo_tot)),
            -c.cargo_tot,
            c.dest.planet_id,
        )
    )
    return candidates


def _build_single_hub_loan(
    state: GameState,
    hub: PlanetState,
    cand: _LenderCandidate,
    rem_ships: dict[str, int],
    rem_surp: list[int],
    *,
    miner_spec: int,
    min_page_cargo: int,
    reserve_s16: int,
    prefer_fast_before_recycler: bool,
    raid_s3_reserve: int,
    now_ts: float | None = None,
) -> PlannedAction | None:
    rem_cap = fleet_cargo_capacity(rem_ships, miner_spec_level=miner_spec)
    if rem_cap <= 0 or sum(rem_surp) <= 0:
        return None
    packed = pack_and_select_loan_ships(
        state,
        hub,
        cand.dest,
        want=cand.want,
        avail=Resources(*rem_surp),
        dest_free=cand.dest_free,
        ships=rem_ships,
        max_cap=rem_cap,
        missing_total=cand.step.missing.total(),
        miner_spec=miner_spec,
        min_page_cargo=min_page_cargo,
        prefer_fast_before_recycler=prefer_fast_before_recycler,
        raid_s3_reserve=raid_s3_reserve,
    )
    if packed is None:
        return None
    cargo, _cargo_tot, chosen_ships = packed
    flight_s = estimate_fleet_flight_seconds(
        hub.coords, cand.dest.coords, chosen_ships, researches=state.researches, round_trip=True
    )
    if not cand.infinite_wait and (flight_s / 3600.0) >= cand.wait_hours - 1e-6:
        return None
    act = format_loan_action(
        state,
        hub,
        dest=cand.dest,
        step_label=cand.step_label,
        wait_hours=cand.wait_hours,
        infinite_wait=cand.infinite_wait,
        cargo=cargo,
        chosen_ships=chosen_ships,
        flight_s=flight_s,
        reserve_starbases=reserve_s16,
        prefix=HUB_LOAN_PREFIX,
    )
    act = gate_transport_action_open_price(state, act, cargo, now_ts=now_ts)
    if not act.executable_now:
        return act
    for sk, qty in chosen_ships.items():
        if (left := max(0, rem_ships.get(sk, 0) - qty)) > 0:
            rem_ships[sk] = left
        else:
            rem_ships.pop(sk, None)
    for idx_r, rk in enumerate(("pig_iron", "metal", "kryptonite", "spice")):
        rem_surp[idx_r] = max(0, rem_surp[idx_r] - getattr(cargo, rk))
    return act


def plan_hub_lender_loans(
    state: GameState,
    cfg: StrategyConfig,
    hub: PlanetState,
    normal_planets: Sequence[PlanetState],
    existing_plan: Sequence[PlannedAction],
    pools: _DonorPools,
    *,
    inbound_coords: set[str],
    exclude_pids: set[int] | frozenset[int],
    miner_spec: int,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    now_ts: float | None = None,
    prefer_fast_before_recycler: bool = False,
    raid_s3_reserve: int = 0,
) -> tuple[list[PlannedAction], set[int]]:
    """Plan prioritized `P1 TRANSPORT` hub loans and deduct used cargo/hulls from `pools`."""
    reserve_s16, horizon_reserve = (
        compute_hub_horizon_reserve(state, hub, cfg, existing_plan=existing_plan, now_ts=now_ts)
        if hub_lender_withholds_starbase_reserve(cfg)
        else (0, Resources())
    )
    lendable = compute_hub_lendable_resources(
        hub,
        cfg,
        existing_plan=existing_plan,
        horizon_reserve=horizon_reserve,
        state=state,
        planned_research_rows=planned_research_rows,
        now_ts=now_ts,
    )
    min_page_cargo = hub_loan_min_cargo_by_page_cost(state, cfg)
    hub_ships = transport_hulls_available(
        hub.ships,
        reserved_s3=compute_colony_escape_reserves(state, cfg, now_ts=now_ts).reserved_docked_on(hub.planet_id),
        recycler_reserve=configured_recycler_reserve(cfg),
    )
    pools.lend_rem.pop(hub.planet_id, None)
    if hub_ships and not lendable.is_zero():
        pools.ships_rem[hub.planet_id] = dict(hub_ships)
        pools.surplus_rem[hub.planet_id] = [lendable.pig_iron, lendable.metal, lendable.kryptonite, lendable.spice]
    else:
        pools.ships_rem.pop(hub.planet_id, None)
        pools.surplus_rem.pop(hub.planet_id, None)
        return [], set()

    candidates = _collect_sorted_lender_candidates(
        state,
        cfg,
        hub,
        normal_planets,
        existing_plan,
        lendable,
        hub_ships,
        inbound_coords=inbound_coords,
        exclude_pids=exclude_pids,
        miner_spec=miner_spec,
        min_page_cargo=min_page_cargo,
        now_ts=now_ts,
        prefer_fast_before_recycler=prefer_fast_before_recycler,
        raid_s3_reserve=raid_s3_reserve,
    )
    loans: list[PlannedAction] = []
    served_pids: set[int] = set()
    rem_ships = pools.ships_rem.get(hub.planet_id, {})
    rem_surp = pools.surplus_rem.get(hub.planet_id, [0, 0, 0, 0])
    for cand in candidates:
        if not rem_ships or sum(rem_surp) <= 0:
            break
        act = _build_single_hub_loan(
            state,
            hub,
            cand,
            rem_ships,
            rem_surp,
            miner_spec=miner_spec,
            min_page_cargo=min_page_cargo,
            reserve_s16=reserve_s16,
            prefer_fast_before_recycler=prefer_fast_before_recycler,
            raid_s3_reserve=raid_s3_reserve,
            now_ts=now_ts,
        )
        if act is not None:
            loans.append(act)
            if act.executable_now:
                served_pids.add(cand.dest.planet_id)
    return loans, served_pids


__all__ = [
    "HUB_LOAN_PREFIX",
    "compute_hub_horizon_reserve",
    "compute_hub_lendable_resources",
    "hub_loan_cooldown_active",
    "in_flight_hub_loan_dests",
    "is_hub_lender_qualified",
    "is_hub_loan_action",
    "plan_hub_lender_loans",
    "summarize_hub_lender",
]
