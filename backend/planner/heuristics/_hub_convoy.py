"""Starbase hub surplus convoy (`P2 TRANSPORT` from non-hub colonies to the lab/hub planet)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat.flight import (
    flight_slot_value_per_hour,
    normalize_coords,
)
from backend.combat.fuel import compute_planet_escape_fuel_floor
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.colony_escape_reserve import compute_colony_escape_reserves
from backend.core.config import StrategyConfig
from backend.core.event_rules import resolve_rubblefields_event_state
from backend.core.hostile_alerts import resolve_hostile_locked_planet_ids
from backend.core.hub_convoy_policy import resolve_convoy_launch_reason
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.core.transport_hulls import RECYCLER_TRANSPORT_RESERVE
from backend.planner._late_game_policy import colony_reserve_max_wait_seconds
from backend.planner._starbase_counts import program_unlock_active, select_hub_planet
from backend.planner._starbase_gather import idle_colony_shipyard_pids
from backend.planner._starbase_prices import STARBASE_RECIPE
from backend.planner._starbase_value_state import hub_convoy_starbase_policy
from backend.planner.heuristics._common import (
    _norm_planet_type,
    _resolve_storage_warn_ratio,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._end_date import arrives_before_end, filter_plan_for_end_date
from backend.planner.heuristics._hub_convoy_helpers import (
    _RESOURCE_KEYS,
    HUB_CONVOY_PREFIX,
    HUB_CONVOY_SPICE_FULL_PCT,
    _build_convoy_reason,
    _collect_p1_transport_commitments,
    _has_open_hostile_alert,
    _planet_next_build_label,
    convoy_relieves_capped_storage,
    hub_convoy_reason_ships,
    is_hub_convoy_action,
    select_convoy_load_respecting_rubble,
)
from backend.planner.heuristics._hub_lender_pool import (
    convoy_blocked_by_hub_loan,
    hub_loan_locked_resources,
    in_flight_convoy_origins,
)
from backend.planner.heuristics._raid_cargo import _planet_next_build_reserve
from backend.planner.heuristics._rubble_fleet_avail import (
    effective_recycler_reserve,
    ready_rubble_rph_by_pid,
)


def _uncommitted_colony_ships(
    planet: PlanetState, p1_ships: Mapping[str, int], raid_ships: Mapping[str, int]
) -> dict[str, int]:
    return {
        sk: left
        for sk, raw_cnt in (planet.ships or {}).items()
        if (
            left := max(0, _safe_strategy_int(raw_cnt, 0)) - max(0, p1_ships.get(sk, 0)) - max(0, raid_ships.get(sk, 0))
        )
        > 0
    }


def _colony_surplus_and_reserve(
    planet: PlanetState,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
    p1_res_used: Sequence[int],
    spice_floor: int,
    *,
    reserve_local_starbase: bool = False,
    loan_locks: Resources | None = None,
    max_wait_seconds: float | None = None,
    state: GameState | None = None,
) -> tuple[int, int, int, int, str]:
    resv = _planet_next_build_reserve(
        planet,
        existing_plan,
        priority_resource_need,
        max_wait_seconds=max_wait_seconds,
        state=state,
    )
    label = (
        ""
        if (max_wait_seconds is not None and resv.is_zero())
        else _planet_next_build_label(planet, existing_plan, priority_resource_need)
    )
    locks = loan_locks or Resources()
    resv_m, resv_k, resv_s = (
        max(0, resv.metal) + max(0, locks.metal) + (int(STARBASE_RECIPE[1]) if reserve_local_starbase else 0),
        max(0, resv.kryptonite) + max(0, locks.kryptonite) + (int(STARBASE_RECIPE[2]) if reserve_local_starbase else 0),
        max(0, resv.spice) + max(0, locks.spice) + (int(STARBASE_RECIPE[3]) if reserve_local_starbase else 0),
    )
    if reserve_local_starbase:
        label = f"{label} + s16" if label else "Imperial starbase"
    avail_m = max(0, _safe_strategy_int(planet.resources.metal, 0)) - max(0, p1_res_used[1])
    avail_k = max(0, _safe_strategy_int(planet.resources.kryptonite, 0)) - max(0, p1_res_used[2])
    avail_s = max(0, _safe_strategy_int(planet.resources.spice, 0)) - max(0, p1_res_used[3])
    return (
        max(0, avail_m - resv_m),
        max(0, avail_k - resv_k),
        max(0, avail_s - resv_s - spice_floor),
        resv_m + resv_k + resv_s + spice_floor,
        label,
    )


def _format_convoy_action(
    planet: PlanetState,
    hub_meta: tuple[int, str, str],
    norm_orig: str,
    load_res: Resources,
    load_tot: int,
    kept_total: int,
    build_label: str,
    spice_floor: int,
    chosen_ships: Mapping[str, int],
    *,
    flight_s: float,
    storage_warn_ratio: float,
    now_ts: float | None,
    state_ts: float | None,
    quiet_hours_utc: str,
) -> PlannedAction:
    hub_id, hub_name, norm_hub = hub_meta
    reason = _build_convoy_reason(
        load_res,
        load_tot,
        norm_orig,
        kept_total,
        build_label,
        spice_floor,
        chosen_ships,
        flight_s=flight_s,
        rph=flight_slot_value_per_hour(load_tot, flight_s),
    )
    exec_now, reason = resolve_convoy_launch_reason(
        reason,
        now_ts,
        state_ts,
        flight_s,
        load_tot,
        convoy_relieves_capped_storage(planet, load_res, storage_warn_ratio),
        quiet_hours_utc=quiet_hours_utc,
    )
    return PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=planet.planet_id,
        planet_coords=norm_orig,
        target_id=hub_id,
        target_level=None,
        target_name=f"Transport -> {norm_hub} ({hub_name})",
        cost=load_res,
        missing=Resources(),
        reason=reason,
        executable_now=exec_now,
    )


def _build_colony_convoy(
    state: GameState,
    planet: PlanetState,
    hub_meta: tuple[int, str, str],
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
    p1_res_used: Sequence[int],
    p1_ships: Mapping[str, int],
    raid_ships: Mapping[str, int],
    limits: tuple[int, int, int, int],
    *,
    reserve_local_starbase: bool = False,
    loan_locks: Resources | None = None,
    policy: tuple[bool, Mapping[str, float] | None, float | None] = (False, None, None),
    rubble_week: bool = False,
    recycler_reserve: int = RECYCLER_TRANSPORT_RESERVE,
    rubble_rph: float = 0.0,
    max_wait_seconds: float | None = None,
    storage_warn_ratio: float = 0.85,
    reserved_s3: int = 0,
    quiet_hours_utc: str = "",
    now_ts: float | None = None,
) -> PlannedAction | None:
    hub_id, hub_name, norm_hub = hub_meta
    skip_spice, resource_weights, rem_end_h = policy
    spice_floor, min_load, _fuel_resv, _miner_spec = limits
    norm_orig = normalize_coords(_safe_strategy_str(planet.coords))
    if not norm_orig:
        return None
    surp_m, surp_k, surp_s, kept_total, build_label = _colony_surplus_and_reserve(
        planet,
        existing_plan,
        priority_resource_need,
        p1_res_used,
        spice_floor,
        reserve_local_starbase=reserve_local_starbase,
        loan_locks=loan_locks,
        max_wait_seconds=max_wait_seconds,
        state=state,
    )
    surp_s = 0 if skip_spice else surp_s
    surp_tot = surp_m + surp_k + surp_s
    if surp_tot <= 0 or (
        surp_tot < max(1, min_load)
        and not convoy_relieves_capped_storage(planet, Resources(0, surp_m, surp_k, surp_s), storage_warn_ratio)
    ):
        return None
    picked = select_convoy_load_respecting_rubble(
        state,
        planet,
        _uncommitted_colony_ships(planet, p1_ships, raid_ships),
        norm_orig=norm_orig,
        norm_hub=norm_hub,
        surp=(surp_m, surp_k, surp_s),
        limits=limits,
        resource_weights=resource_weights,
        reserved_s3=reserved_s3,
        allow_reserve_s3=not _has_open_hostile_alert(state, planet, hub_id=hub_id),
        rubble_week=rubble_week,
        recycler_reserve=recycler_reserve,
        rubble_rph=rubble_rph,
        storage_warn_ratio=storage_warn_ratio,
    )
    if picked is None:
        return None
    load_res, load_tot, chosen_ships, flight_s = picked
    if not arrives_before_end(flight_s, rem_end_h, round_trip=True):
        return None
    return _format_convoy_action(
        planet,
        hub_meta,
        norm_orig,
        load_res,
        load_tot,
        kept_total,
        build_label,
        spice_floor,
        chosen_ships,
        flight_s=flight_s,
        storage_warn_ratio=storage_warn_ratio,
        now_ts=now_ts,
        state_ts=getattr(state, "timestamp", None),
        quiet_hours_utc=quiet_hours_utc,
    )


def plan_hub_convoys(
    state: GameState,
    cfg: StrategyConfig,
    existing_plan: Sequence[PlannedAction] = (),
    *,
    priority_resource_need: Mapping[int, object] | None = None,
    p1_transports: Sequence[PlannedAction] = (),
    raid_ships_by_pid: Mapping[int, Mapping[str, int]] | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Plan `P2 TRANSPORT` convoys carrying excess Metal, Kryptonite, and Spice to the hub."""
    if not bool(getattr(cfg, "hub_convoy_enabled", True)) or not bool(getattr(cfg, "allow_transport", False)):
        return []
    if not bool(getattr(cfg, "allow_multi_planet", True)) or not program_unlock_active(state, cfg):
        return []
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=now_ts)
    if rem_end_h is not None and rem_end_h <= 0.0:
        return []
    hub = select_hub_planet(state)
    norm_hub = normalize_coords(_safe_strategy_str(hub.coords)) if hub is not None else ""
    if hub is None or not norm_hub:
        return []
    locked_pids = resolve_hostile_locked_planet_ids(state, now_ts=now_ts)
    if hub.planet_id in locked_pids:
        return []
    limits = (
        max(0, _safe_strategy_int(getattr(cfg, "hub_convoy_spice_floor", 100_000), 100_000)),
        max(0, _safe_strategy_int(getattr(cfg, "hub_convoy_min_load", 400_000), 400_000)),
        max(500, _safe_strategy_int(getattr(cfg, "fleet_save_fuel_reserve_spice", 500), 500)),
        _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0),
    )
    hub_meta = (hub.planet_id, _safe_strategy_str(getattr(hub, "name", "Hub")) or "Hub", norm_hub)
    inflight_origins = in_flight_convoy_origins(state, norm_hub)
    loan_blocked = convoy_blocked_by_hub_loan(state, cfg, hub=hub, p1_transports=p1_transports, now_ts=now_ts)
    p1_ships_map, p1_res_map = _collect_p1_transport_commitments(p1_transports)
    raid_map = raid_ships_by_pid or {}
    local_s16_pids = idle_colony_shipyard_pids(state, cfg, hub_pid=hub.planet_id, now_ts=now_ts)
    eff_plan = filter_plan_for_end_date(
        existing_plan, rem_end_h=rem_end_h, teleporter_auto=bool(getattr(cfg, "teleporter_pair_auto", True))
    )
    skip_spice, pack_weights = hub_convoy_starbase_policy(state, cfg, hub, existing_plan=eff_plan, now_ts=now_ts)
    policy = (skip_spice, pack_weights, rem_end_h)
    ev_state = resolve_rubblefields_event_state(state, cfg, now_ts=now_ts)
    rubble_week = bool(ev_state.get("event_active"))
    ready_rubble = ready_rubble_rph_by_pid(state, cfg, now_ts=now_ts) if rubble_week else {}
    warn_ratio = _resolve_storage_warn_ratio(cfg, None)
    reserve_max_wait_s = colony_reserve_max_wait_seconds(
        payback_window_days=getattr(cfg, "payback_window_days", 14.0),
        valuation_mode=getattr(cfg, "planner_valuation", "starbase"),
        has_end_date=(rem_end_h is not None),
    )
    reserve_plan = compute_colony_escape_reserves(state, cfg, now_ts=now_ts)
    out: list[PlannedAction] = []
    for planet in state.planets or ():
        if (
            planet.planet_id == hub.planet_id
            or planet.planet_id in locked_pids
            or _norm_planet_type(planet) == "asteroid"
        ):
            continue
        if planet.planet_id in loan_blocked or normalize_coords(_safe_strategy_str(planet.coords)) in inflight_origins:
            continue
        p_spice_floor = max(
            limits[0],
            compute_planet_escape_fuel_floor(state, planet, cfg, now_ts=now_ts).floor_spice,
        )
        p_limits = (p_spice_floor, limits[1], limits[2], limits[3])
        if (
            act := _build_colony_convoy(
                state,
                planet,
                hub_meta,
                eff_plan,
                priority_resource_need,
                p1_res_map.get(planet.planet_id, (0, 0, 0, 0)),
                p1_ships_map.get(planet.planet_id, {}),
                raid_map.get(planet.planet_id, {}),
                p_limits,
                reserve_local_starbase=planet.planet_id in local_s16_pids,
                loan_locks=hub_loan_locked_resources(state, planet, hub_id=hub.planet_id, p1_transports=p1_transports),
                policy=policy,
                rubble_week=rubble_week,
                recycler_reserve=effective_recycler_reserve(
                    state, cfg, planet.planet_id, ready_rph_by_pid=ready_rubble, now_ts=now_ts
                ),
                rubble_rph=ready_rubble.get(planet.planet_id, 0.0),
                max_wait_seconds=reserve_max_wait_s,
                storage_warn_ratio=warn_ratio,
                reserved_s3=reserve_plan.reserved_docked_on(planet.planet_id),
                quiet_hours_utc=str(getattr(cfg, "operator_quiet_hours_utc", "") or ""),
                now_ts=now_ts,
            )
        ) is not None:
            out.append(act)
    return out


def summarize_hub_convoy(
    state: GameState | None,
    config: StrategyConfig | None = None,
    *,
    actions: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> dict[str, object]:
    """Summarize 24h executed hub convoys and non-hub colonies currently waiting to ship surplus."""
    sent: dict[str, int] = dict.fromkeys(_RESOURCE_KEYS, 0)
    flights_24h = 0
    rs = getattr(state, "raid_stats", None) if state is not None else None
    raw_hc = rs.get("hub_convoy") if isinstance(rs, Mapping) else None
    if isinstance(raw_hc, Mapping):
        flights_24h = max(0, _safe_strategy_int(raw_hc.get("flights_24h"), 0))
        if isinstance(raw_sent := raw_hc.get("sent_24h"), Mapping):
            sent.update({rk: max(0, _safe_strategy_int(raw_sent.get(rk), 0)) for rk in _RESOURCE_KEYS})

    cfg = config or StrategyConfig()
    waiting_colonies = 0
    if state is not None and bool(getattr(cfg, "hub_convoy_enabled", True)) and program_unlock_active(state, cfg):
        if (hub := select_hub_planet(state)) is not None:
            spice_floor = max(0, _safe_strategy_int(getattr(cfg, "hub_convoy_spice_floor", 100_000), 100_000))
            min_load = max(0, _safe_strategy_int(getattr(cfg, "hub_convoy_min_load", 400_000), 400_000))
            convoy_by_pid = {act.planet_id: act for act in actions if is_hub_convoy_action(act)}
            p1_tr = [act for act in actions if act.kind == "TRANSPORT" and not is_hub_convoy_action(act)]
            _, p1_res_map = _collect_p1_transport_commitments(p1_tr)
            local_s16_pids = idle_colony_shipyard_pids(state, cfg, hub_pid=hub.planet_id, now_ts=now_ts)
            loan_blocked = convoy_blocked_by_hub_loan(state, cfg, hub=hub, p1_transports=p1_tr, now_ts=now_ts)
            skip_spice, _ = hub_convoy_starbase_policy(state, cfg, hub, existing_plan=actions, now_ts=now_ts)
            rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=now_ts)
            reserve_max_wait_s = colony_reserve_max_wait_seconds(
                payback_window_days=getattr(cfg, "payback_window_days", 14.0),
                valuation_mode=getattr(cfg, "planner_valuation", "starbase"),
                has_end_date=(rem_end_h is not None),
            )
            for planet in state.planets or ():
                if (
                    planet.planet_id == hub.planet_id
                    or planet.planet_id in loan_blocked
                    or _norm_planet_type(planet) == "asteroid"
                ):
                    continue
                p_spice_floor = max(
                    spice_floor,
                    compute_planet_escape_fuel_floor(state, planet, cfg, now_ts=now_ts).floor_spice,
                )
                surp_m, surp_k, surp_s, _kept, _lbl = _colony_surplus_and_reserve(
                    planet,
                    actions,
                    None,
                    p1_res_map.get(planet.planet_id, (0, 0, 0, 0)),
                    p_spice_floor,
                    reserve_local_starbase=planet.planet_id in local_s16_pids,
                    loan_locks=hub_loan_locked_resources(state, planet, hub_id=hub.planet_id, p1_transports=p1_tr),
                    max_wait_seconds=reserve_max_wait_s,
                    state=state,
                )
                surp_tot = surp_m + surp_k + (0 if skip_spice else surp_s)
                if surp_tot < min_load:
                    continue
                planned_act = convoy_by_pid.get(planet.planet_id)
                shipped = (
                    (planned_act.cost.metal + planned_act.cost.kryptonite + planned_act.cost.spice)
                    if (planned_act is not None and planned_act.executable_now)
                    else 0
                )
                if (surp_tot - shipped) >= min_load:
                    waiting_colonies += 1

    return {"flights_24h": flights_24h, "sent_24h": sent, "waiting_colonies": waiting_colonies}


__all__ = [
    "HUB_CONVOY_PREFIX",
    "HUB_CONVOY_SPICE_FULL_PCT",
    "hub_convoy_reason_ships",
    "is_hub_convoy_action",
    "plan_hub_convoys",
    "summarize_hub_convoy",
]
