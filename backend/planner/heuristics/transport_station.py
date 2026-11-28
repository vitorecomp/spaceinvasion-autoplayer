"""Inter-planet `TRANSPORT` and one-way `STATION` deployment planners."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat.flight import estimate_fleet_flight_seconds, normalize_coords
from backend.combat.fuel import compute_planet_escape_fuel_floor
from backend.core._inflight import count_in_flight_ships_by_planet
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.colony_escape_reserve import compute_colony_escape_reserves
from backend.core.config import StrategyConfig
from backend.core.hostile_alerts import is_hostile_attack_alert, resolve_hostile_locked_planet_ids
from backend.core.model import (
    GameState,
    PlanetState,
    Resources,
    extract_in_flight_station_dest_coords,
    is_undersized_fresh_colony,
)
from backend.planner._starbase_gather import plan_starbase_gather_actions
from backend.planner.heuristics._common import _norm_planet_type, _safe_strategy_int
from backend.planner.heuristics._end_date import arrives_before_end, filter_plan_for_end_date
from backend.planner.heuristics._escape_reserve import plan_colony_escape_station_actions
from backend.planner.heuristics._hub_lender import is_hub_lender_qualified, plan_hub_lender_loans
from backend.planner.heuristics._rubble_fleet_avail import effective_recycler_reserve, ready_rubble_rph_by_pid
from backend.planner.heuristics._station_rules import (
    STATION_TARGET_S11_CAP,
    build_station_pools,
    format_station_action,
    has_recycler_work,
    owned_combat_total,
    owned_recyclers,
    planet_has_combat_garrison,
    planet_rec_count,
    station_combat_keys,
    station_received_within_6h,
)
from backend.planner.heuristics._transport_dispatch import (
    _format_transport_action,
    _plan_pass1_trips,
    _top_up_trip_cargo,
)
from backend.planner.heuristics._transport_helpers import (
    _build_donor_pools,
    _build_plan_order_context,
    _collect_inbound_transport_coords,
    _collect_p01_reserved_by_planet,
    _collect_transport_demands,
    _DonorPools,
    _normalize_priority_needs,
    _PlanOrderContext,
)
from backend.planner.heuristics._types import (
    _AI_PLAN_STEP_RANK_RE,
    AI_PLAN_ORDER_LOAN_TAG,
    FLEET_BASE,
    PLAN_ORDER_LOAN_MIN_CARGO,
    PLAN_ORDER_LOAN_MIN_SHARE,
    WEAPONS_FACTORY,
    PlannedAction,
)

__all__ = [
    "AI_PLAN_ORDER_LOAN_TAG",
    "PLAN_ORDER_LOAN_MIN_CARGO",
    "PLAN_ORDER_LOAN_MIN_SHARE",
    "_AI_PLAN_STEP_RANK_RE",
    "plan_interplanet_stationing",
    "plan_interplanet_transports",
]


def _prepare_transport_pools(
    state: GameState,
    cfg: StrategyConfig,
    normal_planets: Sequence[PlanetState],
    eff_plan: Sequence[PlannedAction],
    norm_prio_needs: Mapping[int, Resources],
    plan_ctx: _PlanOrderContext,
    fuel_reserve: int,
    hostile_locked_pids: frozenset[int],
    planned_research_rows: Sequence[Mapping[str, object]] | None,
    now_ts: float | None,
    ready_rubble: Mapping[int, float] | None = None,
) -> _DonorPools:
    from backend.planner._urplasma_co import add_lab_research_reserve_to_map

    p01_reserved = _collect_p01_reserved_by_planet(eff_plan)
    add_lab_research_reserve_to_map(
        state, cfg, p01_reserved, planned_research_rows=planned_research_rows, existing_plan=eff_plan, now_ts=now_ts
    )
    reserve_plan = compute_colony_escape_reserves(state, cfg, now_ts=now_ts)
    return _build_donor_pools(
        normal_planets,
        p01_reserved,
        norm_prio_needs,
        plan_ctx.lendable_cost_by_pid,
        fuel_reserve,
        pad_fuel_floors={
            p.planet_id: compute_planet_escape_fuel_floor(state, p, cfg, now_ts=now_ts).floor_spice
            for p in normal_planets
        },
        exclude_pids=hostile_locked_pids,
        reserved_s3_by_pid={p.planet_id: reserve_plan.reserved_docked_on(p.planet_id) for p in normal_planets},
        recycler_reserve_by_pid={
            p.planet_id: effective_recycler_reserve(
                state, cfg, p.planet_id, ready_rph_by_pid=ready_rubble, now_ts=now_ts
            )
            for p in normal_planets
        },
    )


def plan_interplanet_transports(
    state: GameState,
    cfg: StrategyConfig,
    existing_plan: Sequence[PlannedAction] = (),
    *,
    now_ts: float | None = None,
    priority_resource_need: Mapping[int, object] | None = None,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
) -> list[PlannedAction]:
    """Plan own-planet resource `TRANSPORT` shipments (Fleet Priority #2: after `SPY`, before `COLONIZE`).

    With `ai_adaptive_execution` on (Plan v4 plan-order pooling), AI-Planner needs are served in plan
    order, and a colony whose own next plan step still waits for resources lends what it holds back for
    that step to a colony whose waiting step comes earlier in the plan (`AI_PLAN_ORDER_LOAN_TAG` in the
    reason). A loan is only used when spare stock cannot cover the need, it covers only the borrower's
    own waiting building step, and it never touches what the lender keeps for a step it can already pay,
    for research, for the cushion, or for fuel. It is not flown for an amount the borrower makes itself
    before the cargo could land.
    """
    if not getattr(cfg, "allow_transport", False) or not getattr(cfg, "allow_multi_planet", True):
        return []
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=now_ts)
    if rem_end_h is not None and rem_end_h <= 0.0:
        return []
    normal_planets = [p for p in (state.planets or ()) if _norm_planet_type(p) not in ("asteroid", "raid")]
    if len(normal_planets) < 2:
        return []

    eff_plan = filter_plan_for_end_date(
        existing_plan, rem_end_h=rem_end_h, teleporter_auto=bool(getattr(cfg, "teleporter_pair_auto", True))
    )
    min_colony_fields = max(50, _safe_strategy_int(getattr(cfg, "min_colony_fields", 300), 300))
    undersized_pids = {
        p.planet_id for p in (state.planets or ()) if is_undersized_fresh_colony(p, state, min_colony_fields)
    }
    hostile_locked_pids = resolve_hostile_locked_planet_ids(state, now_ts=now_ts)
    blocked_pids = undersized_pids | hostile_locked_pids
    miner_spec = _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0)
    fuel_reserve = max(500, _safe_strategy_int(getattr(cfg, "fleet_save_fuel_reserve_spice", 500), 500))
    norm_prio_needs, norm_prio_meta = _normalize_priority_needs(priority_resource_need)
    inbound_coords = _collect_inbound_transport_coords(state)
    hub_planet, lender_active = is_hub_lender_qualified(state, cfg)
    plan_ctx = _build_plan_order_context(cfg, eff_plan, norm_prio_needs, rem_end_h=rem_end_h)
    demands = _collect_transport_demands(
        normal_planets, eff_plan, inbound_coords, norm_prio_needs, norm_prio_meta, plan_ctx, exclude_pids=blocked_pids
    )
    if not demands:
        return []

    ready_rubble = ready_rubble_rph_by_pid(state, cfg, now_ts=now_ts)
    pools = _prepare_transport_pools(
        state,
        cfg,
        normal_planets,
        eff_plan,
        norm_prio_needs,
        plan_ctx,
        fuel_reserve,
        hostile_locked_pids,
        planned_research_rows,
        now_ts,
        ready_rubble=ready_rubble,
    )
    lender_loans: list[PlannedAction] = []
    served_pids: set[int] = set()
    if lender_active and hub_planet is not None and hub_planet.planet_id not in hostile_locked_pids:
        lender_loans, served_pids = plan_hub_lender_loans(
            state,
            cfg,
            hub_planet,
            normal_planets,
            eff_plan,
            pools,
            inbound_coords=inbound_coords,
            exclude_pids=blocked_pids,
            miner_spec=miner_spec,
            planned_research_rows=planned_research_rows,
            now_ts=now_ts,
        )
    rem_demands = [d for d in demands if d.dest.planet_id not in served_pids] if served_pids else demands
    if not pools.ships_rem or not rem_demands:
        return lender_loans

    planet_by_id = {p.planet_id: p for p in normal_planets}
    planned_trips = _plan_pass1_trips(
        state, rem_demands, pools, planet_by_id, plan_ctx, miner_spec=miner_spec, ready_rubble_rph=ready_rubble
    )
    out_transports: list[PlannedAction] = list(lender_loans)
    for trip in planned_trips:
        cargo, chosen_ships, cargo_tot, extra_added = _top_up_trip_cargo(
            trip, pools, miner_spec=miner_spec, fuel_reserve=fuel_reserve, state=state, ready_rubble_rph=ready_rubble
        )
        out_transports.append(_format_transport_action(state, trip, cargo, chosen_ships, cargo_tot, extra_added))
    return out_transports


def _pick_station_donor(
    state: GameState,
    dest: PlanetState,
    norm_dest: str,
    donors: Sequence[PlanetState],
    donor_pool: Mapping[int, Mapping[str, int]],
    donor_keep_min: Mapping[int, Mapping[str, int]],
    *,
    want_rec_need: int,
    want_atk: bool,
    needy_atk_count: int,
    combat_keys: Sequence[str],
    rem_end_h: float | None = None,
) -> tuple[PlanetState, dict[str, int]] | None:
    """Pick the best donor hub with highest surplus ships (preferring shipyard hub & closest distance)."""
    best_donor: PlanetState | None = None
    best_bundle: dict[str, int] = {}
    best_key: tuple[int, int, float] = (0, 0, float("inf"))
    for d in donors:
        if d.planet_id == dest.planet_id:
            continue
        pool = donor_pool[d.planet_id]
        keep = donor_keep_min[d.planet_id]
        bundle: dict[str, int] = {}
        if want_rec_need > 0:
            surplus_rec = max(0, pool.get("s11", 0) - keep.get("s11", 2))
            rec_share = min(surplus_rec, want_rec_need)
            if rec_share >= 2:
                bundle["s11"] = rec_share
        if want_atk:
            for k in combat_keys:
                cur_k = pool.get(k, 0)
                min_k = keep.get(k, cur_k)
                surplus_k = max(0, cur_k - min_k)
                min_send_k = 2 if k in ("s1", "s2") else 3
                if surplus_k >= min_send_k:
                    share_k = min(
                        surplus_k,
                        max(min_send_k, cur_k // max(2, 1 + max(1, needy_atk_count))),
                    )
                    if share_k >= min_send_k:
                        bundle[k] = share_k
        if not bundle:
            continue
        flight_s = estimate_fleet_flight_seconds(
            d.coords, norm_dest, bundle, researches=state.researches, round_trip=False
        )
        if not arrives_before_end(flight_s, rem_end_h, round_trip=False):
            continue
        score_k = (-sum(bundle.values()), 0 if d.building_level(WEAPONS_FACTORY) >= 1 else 1, flight_s)
        if best_donor is None or score_k < best_key:
            best_donor = d
            best_bundle = bundle
            best_key = score_k
    return (best_donor, best_bundle) if (best_donor is not None and best_bundle) else None


def _select_station_recipients_and_donors(
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> tuple[list[PlanetState], list[PlanetState], dict[int, int], set[int]]:
    min_colony_fields = max(50, _safe_strategy_int(getattr(cfg, "min_colony_fields", 300), 300))
    blocked_pids = {
        p.planet_id for p in state.planets if is_undersized_fresh_colony(p, state, min_colony_fields)
    } | resolve_hostile_locked_planet_ids(state, now_ts=now_ts)
    eligible_planets = [p for p in state.planets if _norm_planet_type(p) != "raid" and p.planet_id not in blocked_pids]
    if len(eligible_planets) < 2:
        return [], [], {}, set()
    info = count_in_flight_ships_by_planet(state)
    in_flight_station_dests = extract_in_flight_station_dest_coords(state)
    combat_keys = station_combat_keys(cfg)
    atk_need_pids: set[int] = set()
    rec_need_by_pid: dict[int, int] = {}
    recipients: list[PlanetState] = []
    for p in eligible_planets:
        norm_p = normalize_coords(p.coords)
        if not norm_p or norm_p in in_flight_station_dests or p.building_level(FLEET_BASE) < 1:
            continue
        owned_s11 = owned_recyclers(state, p)
        want_rec_p = (
            owned_s11 < 2
            and not station_received_within_6h(state, p, now_ts=now_ts)
            and has_recycler_work(state, p, cfg, existing_plan=existing_plan)
        )
        rec_need = max(0, STATION_TARGET_S11_CAP - owned_s11) if want_rec_p else 0
        want_atk_p = bool(combat_keys) and not planet_has_combat_garrison(state, p, combat_keys, inflight_info=info)
        if want_atk_p:
            atk_need_pids.add(p.planet_id)
        if rec_need > 0 or want_atk_p:
            rec_need_by_pid[p.planet_id] = rec_need
            recipients.append(p)
    if not recipients:
        return [], [], {}, set()
    recipients.sort(
        key=lambda p: (
            -p.building_level(FLEET_BASE),
            owned_recyclers(state, p) + owned_combat_total(state, p, combat_keys, inflight_info=info),
            p.planet_id,
        )
    )
    donors = [
        p
        for p in eligible_planets
        if max(0, _safe_strategy_int(p.resources.spice, 0)) >= 500
        and not station_received_within_6h(state, p, now_ts=now_ts)
        and (
            planet_rec_count(p) >= 4
            or any(
                _safe_strategy_int((p.ships or {}).get(k, 0), 0) >= (4 if k in ("s1", "s2") else 6) for k in combat_keys
            )
        )
    ]
    return recipients, donors, rec_need_by_pid, atk_need_pids


def plan_interplanet_stationing(
    state: GameState,
    cfg: StrategyConfig,
    existing_plan: Sequence[PlannedAction] = (),
    *,
    priority_resource_need: Mapping[int, object] | None = None,
    p1_transports: Sequence[PlannedAction] = (),
    raid_s3_by_pid: Mapping[int, int] | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Plan bounded one-way `STATION` ship deployments without recycler ring loops."""
    if not getattr(cfg, "allow_transport", False) or not getattr(cfg, "allow_multi_planet", True):
        return []
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=now_ts)
    if rem_end_h is not None and rem_end_h <= 0.0:
        return []
    gather_actions = plan_starbase_gather_actions(state, cfg, existing_plan=existing_plan, now_ts=now_ts)
    esc_stations = plan_colony_escape_station_actions(
        state,
        cfg,
        existing_plan=existing_plan,
        priority_resource_need=priority_resource_need,
        p1_transports=p1_transports,
        raid_s3_by_pid=raid_s3_by_pid,
        now_ts=now_ts,
    )
    if len(state.planets or ()) < 2 or (state.tutorial is not None and not state.tutorial.can_complete):
        return [*gather_actions, *esc_stations]
    if any(is_hostile_attack_alert(fa) for fa in (state.fleet_alerts or ())):
        return [*gather_actions, *esc_stations]

    combat_keys = station_combat_keys(cfg)
    recipients, donors, rec_need_by_pid, atk_need_pids = _select_station_recipients_and_donors(
        state, cfg, existing_plan=existing_plan, now_ts=now_ts
    )
    gather_pids = {a.planet_id for a in gather_actions}
    donors = [d for d in donors if d.planet_id not in gather_pids]
    if not recipients or not donors:
        return [*gather_actions, *esc_stations]

    ready_rubble = ready_rubble_rph_by_pid(state, cfg, now_ts=now_ts)
    donor_pool, donor_keep_min = build_station_pools(state, donors, combat_keys, ready_rubble_rph=ready_rubble)
    needy_atk_count = len(atk_need_pids)
    out_stations: list[PlannedAction] = []
    for dest in recipients:
        if len(out_stations) >= 3:
            break
        norm_dest = normalize_coords(dest.coords)
        picked = _pick_station_donor(
            state,
            dest,
            norm_dest,
            donors,
            donor_pool,
            donor_keep_min,
            want_rec_need=rec_need_by_pid.get(dest.planet_id, 0),
            want_atk=dest.planet_id in atk_need_pids,
            needy_atk_count=needy_atk_count,
            combat_keys=combat_keys,
            rem_end_h=rem_end_h,
        )
        if picked is None:
            continue
        best_donor, best_bundle = picked
        for skey, qty in best_bundle.items():
            donor_pool[best_donor.planet_id][skey] = max(0, donor_pool[best_donor.planet_id].get(skey, 0) - qty)
        if any(k in best_bundle for k in combat_keys):
            needy_atk_count = max(0, needy_atk_count - 1)
        out_stations.append(format_station_action(state, best_donor, dest, norm_dest, best_bundle))
    return [*gather_actions, *esc_stations, *out_stations]
