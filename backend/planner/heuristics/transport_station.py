"""Inter-planet `TRANSPORT` and one-way `STATION` deployment planners."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat.flight import normalize_coords
from backend.combat.fuel import compute_planet_escape_fuel_floor
from backend.combat.slot_yardstick import SlotYardstickSnapshot
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.colony_escape_reserve import compute_colony_escape_reserves
from backend.core.config import StrategyConfig
from backend.core.hostile_alerts import is_hostile_attack_alert, resolve_hostile_locked_planet_ids
from backend.core.hub_drain import colony_has_ready_harvest_debris
from backend.core.model import GameState, PlanetState, Resources, is_undersized_fresh_colony
from backend.core.open_price import open_price_night_pricing_scope
from backend.planner._starbase_counts import select_hub_planet
from backend.planner._starbase_gather import plan_starbase_gather_actions
from backend.planner._storage_truth_weights import resolve_hub_spice_skip_planet_id
from backend.planner.heuristics._common import _norm_planet_type, _safe_strategy_int
from backend.planner.heuristics._end_date import filter_plan_for_end_date
from backend.planner.heuristics._escape_reserve import plan_colony_escape_station_actions
from backend.planner.heuristics._hub_lender import is_hub_lender_qualified, plan_hub_lender_loans
from backend.planner.heuristics._hub_raid_s3_station import plan_hub_raid_s3_stationing
from backend.planner.heuristics._rubble_fleet_avail import configured_recycler_reserve, ready_rubble_rph_by_pid
from backend.planner.heuristics._rubble_spread import compute_spread_keep_by_pid
from backend.planner.heuristics._station_dispatch import (
    pick_station_donor,
    resolve_station_spread_context,
    select_station_recipients_and_donors,
)
from backend.planner.heuristics._station_rules import build_station_pools, planet_rec_count, station_combat_keys
from backend.planner.heuristics._transport_dispatch import _plan_pass1_trips, _top_up_trip_cargo
from backend.planner.heuristics._transport_format import format_station_action, format_transport_action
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
    PLAN_ORDER_LOAN_MIN_CARGO,
    PLAN_ORDER_LOAN_MIN_SHARE,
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
    cfg_rec = configured_recycler_reserve(cfg)
    hub_p = select_hub_planet(state)
    hub_pid = int(hub_p.planet_id) if hub_p is not None else None
    rubble_map = ready_rubble or {}
    rec_resv_by_pid = {
        p.planet_id: (
            max(cfg_rec, planet_rec_count(p))
            if hub_pid is not None
            and p.planet_id != hub_pid
            and (rubble_map.get(p.planet_id, 0.0) > 0.0 or colony_has_ready_harvest_debris(state, p))
            else cfg_rec
        )
        for p in normal_planets
    }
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
        recycler_reserve_by_pid=rec_resv_by_pid,
    )


def _dispatch_regular_transports(
    state: GameState,
    normal_planets: Sequence[PlanetState],
    rem_demands: Sequence[object],
    pools: _DonorPools,
    plan_ctx: _PlanOrderContext,
    *,
    miner_spec: int,
    fuel_reserve: int,
    ready_rubble: Mapping[int, float],
    raid_s3_map: Mapping[int, int],
    skip_spice_pid: int | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    planet_by_id = {p.planet_id: p for p in normal_planets}
    planned_trips = _plan_pass1_trips(
        state,
        rem_demands,  # type: ignore[arg-type]
        pools,
        planet_by_id,
        plan_ctx,
        miner_spec=miner_spec,
        ready_rubble_rph=ready_rubble,
        raid_s3_by_pid=raid_s3_map,
    )
    out: list[PlannedAction] = []
    for trip in planned_trips:
        skip_s = skip_spice_pid is not None and trip.dest.planet_id == skip_spice_pid
        cargo, chosen_ships, cargo_tot, extra_added = _top_up_trip_cargo(
            trip,
            pools,
            miner_spec=miner_spec,
            fuel_reserve=fuel_reserve,
            state=state,
            ready_rubble_rph=ready_rubble,
            skip_spice=skip_s,
            raid_s3_reserve=max(0, int(raid_s3_map.get(trip.donor.planet_id, 0))),
        )
        out.append(format_transport_action(state, trip, cargo, chosen_ships, cargo_tot, extra_added, now_ts=now_ts))
    return out


def plan_interplanet_transports(
    state: GameState,
    cfg: StrategyConfig,
    existing_plan: Sequence[PlannedAction] = (),
    *,
    now_ts: float | None = None,
    priority_resource_need: Mapping[int, object] | None = None,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    raid_s3_by_pid: Mapping[int, int] | None = None,
    yardstick: SlotYardstickSnapshot | None = None,
) -> list[PlannedAction]:
    """Plan own-planet `TRANSPORT` shipments (Fleet Priority #2; Plan v4 plan-order pooling)."""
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
    min_fields = max(50, _safe_strategy_int(getattr(cfg, "min_colony_fields", 300), 300))
    hostile_locked = resolve_hostile_locked_planet_ids(state, now_ts=now_ts)
    blocked_pids = hostile_locked | {
        p.planet_id for p in (state.planets or ()) if is_undersized_fresh_colony(p, state, min_fields)
    }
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
    ready_rubble = ready_rubble_rph_by_pid(state, cfg, now_ts=now_ts, yardstick=yardstick)
    pools = _prepare_transport_pools(
        state,
        cfg,
        normal_planets,
        eff_plan,
        norm_prio_needs,
        plan_ctx,
        fuel_reserve,
        hostile_locked,
        planned_research_rows,
        now_ts,
        ready_rubble=ready_rubble,
    )
    r_s3_map = raid_s3_by_pid or {}
    lender_loans: list[PlannedAction] = []
    served_pids: set[int] = set()
    with open_price_night_pricing_scope(bool(getattr(cfg, "open_price_night_pricing", False))):
        if lender_active and hub_planet is not None and hub_planet.planet_id not in hostile_locked:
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
                prefer_fast_before_recycler=bool(ready_rubble),
                raid_s3_reserve=max(0, int(r_s3_map.get(hub_planet.planet_id, 0))),
            )
        rem_demands = [d for d in demands if d.dest.planet_id not in served_pids] if served_pids else demands
        if not pools.ships_rem or not rem_demands:
            return lender_loans
        skip_hub_pid = resolve_hub_spice_skip_planet_id(state, cfg, existing_plan=eff_plan, now_ts=now_ts)
        tr_acts = _dispatch_regular_transports(
            state,
            normal_planets,
            rem_demands,
            pools,
            plan_ctx,
            miner_spec=miner_spec,
            fuel_reserve=fuel_reserve,
            ready_rubble=ready_rubble,
            raid_s3_map=r_s3_map,
            skip_spice_pid=skip_hub_pid,
            now_ts=now_ts,
        )
    return [*lender_loans, *tr_acts]


def _dispatch_station_deployments(
    state: GameState,
    cfg: StrategyConfig,
    recipients: Sequence[PlanetState],
    donors: Sequence[PlanetState],
    rec_need_by_pid: Mapping[int, int],
    atk_need_pids: set[int],
    combat_keys: Sequence[str],
    *,
    ready_rubble: Mapping[int, float],
    spread_keep: Mapping[int, int] | None,
    rem_end_h: float | None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    donor_pool, donor_keep_min = build_station_pools(
        state, donors, combat_keys, ready_rubble_rph=ready_rubble, spread_keep_by_pid=spread_keep
    )
    needy_atk_count = len(atk_need_pids)
    out_stations: list[PlannedAction] = []
    for dest in recipients:
        if len(out_stations) >= 3:
            break
        norm_dest = normalize_coords(dest.coords)
        picked = pick_station_donor(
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
        need_combat = dest.planet_id in atk_need_pids and any(k in best_bundle for k in combat_keys)
        st_act = format_station_action(
            state,
            best_donor,
            dest,
            norm_dest,
            best_bundle,
            has_combat_need=need_combat,
            horizon_hours=min(4.0, rem_end_h) if rem_end_h is not None else 4.0,
            now_ts=now_ts,
        )
        if st_act.executable_now:
            for skey, qty in best_bundle.items():
                donor_pool[best_donor.planet_id][skey] = max(0, donor_pool[best_donor.planet_id].get(skey, 0) - qty)
            if any(k in best_bundle for k in combat_keys):
                needy_atk_count = max(0, needy_atk_count - 1)
        out_stations.append(st_act)
    return out_stations


def plan_interplanet_stationing(
    state: GameState,
    cfg: StrategyConfig,
    existing_plan: Sequence[PlannedAction] = (),
    *,
    priority_resource_need: Mapping[int, object] | None = None,
    p1_transports: Sequence[PlannedAction] = (),
    raid_s3_by_pid: Mapping[int, int] | None = None,
    yardstick: SlotYardstickSnapshot | None = None,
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

    ready_rubble, eff_ys, own_debris, spread_active, hub_pid, hub, target_wave = resolve_station_spread_context(
        state, cfg, existing_plan=existing_plan, yardstick=yardstick, now_ts=now_ts
    )

    gather_pids = {a.planet_id for a in gather_actions}
    esc_dest_pids = {a.target_id for a in esc_stations if a.target_id is not None}
    raid_s3_stations = plan_hub_raid_s3_stationing(
        state,
        cfg,
        existing_plan=existing_plan,
        exclude_dest_pids=esc_dest_pids,
        gather_pids=gather_pids,
        yardstick=eff_ys,
        now_ts=now_ts,
    )
    combat_keys = station_combat_keys(cfg)
    recipients, donors, rec_need_by_pid, atk_need_pids = select_station_recipients_and_donors(
        state,
        cfg,
        existing_plan=existing_plan,
        now_ts=now_ts,
        spread_active=spread_active,
        target_wave=target_wave,
        own_debris_by_pid=own_debris,
        ready_rubble_by_pid=ready_rubble,
        yardstick=eff_ys,
        hub_pid=hub_pid,
    )
    donors = [d for d in donors if d.planet_id not in gather_pids]
    if not recipients or not donors:
        return [*gather_actions, *esc_stations, *raid_s3_stations]
    with open_price_night_pricing_scope(bool(getattr(cfg, "open_price_night_pricing", False))):
        spread_keep = (
            compute_spread_keep_by_pid(
                state,
                donors,
                cfg,
                hub=hub,
                target_wave=target_wave,
                ready_rubble=ready_rubble,
                own_debris=own_debris,
                yardstick=eff_ys,
                now_ts=now_ts,
            )
            if spread_active
            else None
        )
        out_stations = _dispatch_station_deployments(
            state,
            cfg,
            recipients,
            donors,
            rec_need_by_pid,
            atk_need_pids,
            combat_keys,
            ready_rubble=ready_rubble,
            spread_keep=spread_keep,
            rem_end_h=rem_end_h,
            now_ts=now_ts,
        )
    return [*gather_actions, *esc_stations, *raid_s3_stations, *out_stations]
