"""Helper functions for selecting `STATION` recipients, donors, and bundles."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat.flight import estimate_fleet_flight_seconds, normalize_coords
from backend.combat.slot_yardstick import SlotYardstickSnapshot, summarize_slot_yardstick
from backend.core._inflight import count_in_flight_ships_by_planet
from backend.core.config import StrategyConfig
from backend.core.hostile_alerts import resolve_hostile_locked_planet_ids
from backend.core.hub_drain import HUB_SURPLUS_DRAIN_MIN_S11
from backend.core.model import (
    GameState,
    PlanetState,
    extract_in_flight_station_dest_coords,
    is_undersized_fresh_colony,
)
from backend.core.open_price import open_price_night_pricing_scope
from backend.planner._starbase_counts import select_hub_planet
from backend.planner.heuristics._common import _norm_planet_type, _safe_strategy_int
from backend.planner.heuristics._end_date import arrives_before_end
from backend.planner.heuristics._rubble_fleet_avail import ready_rubble_rph_by_pid
from backend.planner.heuristics._rubble_spread import (
    OWN_DEBRIS_PRIORITY_MIN,
    RUBBLE_SPREAD_COOLDOWN_SECONDS,
    colony_free_slot_hours,
    colony_station_s11_goal,
    compute_spread_keep_by_pid,
    is_rubble_spread_active,
    own_planet_debris_by_pid,
    resolve_rubble_spread_target_s11,
)
from backend.planner.heuristics._station_rules import (
    STATION_COOLDOWN_SECONDS,
    STATION_TARGET_S11_CAP,
    build_station_pools,
    has_debris_in_reach,
    has_recycler_work,
    owned_combat_total,
    owned_recyclers,
    planet_has_combat_garrison,
    planet_rec_count,
    station_combat_keys,
    station_received_within,
    station_received_within_6h,
)
from backend.planner.heuristics._transport_format import format_station_action
from backend.planner.heuristics._types import FLEET_BASE, WEAPONS_FACTORY, PlannedAction


def pick_station_donor(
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


def _eligible_station_donors(
    state: GameState,
    eligible_planets: Sequence[PlanetState],
    *,
    now_ts: float | None,
    spread_active: bool,
    hub_pid: int | None,
    own_deb_map: Mapping[int, int],
    combat_keys: Sequence[str],
) -> list[PlanetState]:
    return [
        p
        for p in eligible_planets
        if max(0, _safe_strategy_int(p.resources.spice, 0)) >= 500
        and not station_received_within_6h(state, p, now_ts=now_ts)
        and not (
            spread_active
            and hub_pid is not None
            and p.planet_id != hub_pid
            and own_deb_map.get(p.planet_id, 0) >= OWN_DEBRIS_PRIORITY_MIN
        )
        and (
            planet_rec_count(p) >= 4
            or any(
                _safe_strategy_int((p.ships or {}).get(k, 0), 0) >= (4 if k in ("s1", "s2") else 6) for k in combat_keys
            )
        )
    ]


def select_station_recipients_and_donors(
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
    spread_active: bool = False,
    target_wave: int = 0,
    own_debris_by_pid: Mapping[int, int] | None = None,
    ready_rubble_by_pid: Mapping[int, float] | None = None,
    yardstick: SlotYardstickSnapshot | None = None,
    hub_pid: int | None = None,
) -> tuple[list[PlanetState], list[PlanetState], dict[int, int], set[int]]:
    """Select eligible `STATION` recipients, donors, recycler needs, and combat-need planet IDs."""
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
    own_deb_map = own_debris_by_pid or {}
    rubble_map = ready_rubble_by_pid or {}
    cd_window = RUBBLE_SPREAD_COOLDOWN_SECONDS if spread_active else STATION_COOLDOWN_SECONDS
    atk_need_pids: set[int] = set()
    rec_need_by_pid: dict[int, int] = {}
    recipients: list[PlanetState] = []
    for p in eligible_planets:
        norm_p = normalize_coords(p.coords)
        if not norm_p or norm_p in in_flight_station_dests or p.building_level(FLEET_BASE) < 1:
            continue
        owned_s11 = owned_recyclers(state, p)
        own_deb = max(0, int(own_deb_map.get(p.planet_id, 0)))
        if spread_active:
            raw_goal = colony_station_s11_goal(state, p, cfg, target_wave=target_wave, yardstick=yardstick)
            rec_goal = max(STATION_TARGET_S11_CAP, raw_goal) if raw_goal > 0 else 0
            want_rec_p = (
                (hub_pid is None or p.planet_id != hub_pid)
                and rec_goal > 0
                and owned_s11 < rec_goal
                and not station_received_within(state, p, window_s=cd_window, now_ts=now_ts)
                and (
                    own_deb >= OWN_DEBRIS_PRIORITY_MIN
                    or rubble_map.get(p.planet_id, 0.0) > 0.0
                    or has_recycler_work(state, p, cfg, existing_plan=existing_plan)
                )
            )
            rec_need = max(0, rec_goal - owned_s11) if want_rec_p else 0
        else:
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
    if spread_active:
        recipients.sort(
            key=lambda p: (
                0 if own_deb_map.get(p.planet_id, 0) >= OWN_DEBRIS_PRIORITY_MIN else 1,
                0 if (rubble_map.get(p.planet_id, 0.0) > 0.0 or has_debris_in_reach(state, p, cfg)) else 1,
                0 if rec_need_by_pid.get(p.planet_id, 0) > 0 else 1,
                -round(colony_free_slot_hours(state, p, cfg, yardstick=yardstick), 2),
                -rec_need_by_pid.get(p.planet_id, 0),
                -own_deb_map.get(p.planet_id, 0),
                p.planet_id,
            )
        )
    else:
        recipients.sort(
            key=lambda p: (
                -p.building_level(FLEET_BASE),
                owned_recyclers(state, p) + owned_combat_total(state, p, combat_keys, inflight_info=info),
                p.planet_id,
            )
        )
    donors = _eligible_station_donors(
        state,
        eligible_planets,
        now_ts=now_ts,
        spread_active=spread_active,
        hub_pid=hub_pid,
        own_deb_map=own_deb_map,
        combat_keys=combat_keys,
    )
    return recipients, donors, rec_need_by_pid, atk_need_pids


def resolve_station_spread_context(
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction],
    yardstick: SlotYardstickSnapshot | None,
    now_ts: float | None,
) -> tuple[dict[int, float], SlotYardstickSnapshot | None, dict[int, int], bool, int | None, PlanetState | None, int]:
    ready_rubble = ready_rubble_rph_by_pid(state, cfg, now_ts=now_ts)
    eff_ys = yardstick or (
        summarize_slot_yardstick(state, cfg) if getattr(cfg, "slot_yardstick_enabled", True) else None
    )
    own_debris = own_planet_debris_by_pid(state)
    spread_active = is_rubble_spread_active(
        state, cfg, ready_rubble=ready_rubble, yardstick=eff_ys, own_debris=own_debris, now_ts=now_ts
    )
    hub_proto = select_hub_planet(state)
    hub_pid = int(hub_proto.planet_id) if hub_proto is not None else None
    hub = next((p for p in (state.planets or ()) if hub_pid is not None and int(p.planet_id) == hub_pid), None)
    if not spread_active and hub is not None and planet_rec_count(hub) >= HUB_SURPLUS_DRAIN_MIN_S11:
        spread_active = any(
            p.planet_id != hub_pid
            and (
                own_debris.get(p.planet_id, 0) >= OWN_DEBRIS_PRIORITY_MIN
                or ready_rubble.get(p.planet_id, 0.0) > 0.0
                or has_debris_in_reach(state, p, cfg)
                or any(a.kind == "RECYCLE" and a.planet_id == p.planet_id for a in existing_plan)
            )
            for p in (state.planets or ())
        )
    target_wave = resolve_rubble_spread_target_s11(state, hub_planet=hub) if spread_active else 0
    return ready_rubble, eff_ys, own_debris, spread_active, hub_pid, hub, target_wave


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


def plan_spread_station_deployments(
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction],
    now_ts: float | None,
    spread_active: bool,
    target_wave: int,
    own_debris: Mapping[int, int],
    ready_rubble: Mapping[int, float],
    eff_ys: SlotYardstickSnapshot | None,
    hub_pid: int | None,
    hub: PlanetState | None,
    gather_pids: set[int],
    rem_end_h: float | None,
) -> list[PlannedAction]:
    """Select free-slot colonies and donor hubs and format spread/combat `STATION` deployments."""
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
        return []
    with open_price_night_pricing_scope(bool(cfg.open_price_night_pricing), full_boost=bool(cfg.full_boost_enabled)):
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
        return _dispatch_station_deployments(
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


__all__ = [
    "pick_station_donor",
    "plan_spread_station_deployments",
    "resolve_station_spread_context",
    "select_station_recipients_and_donors",
]
