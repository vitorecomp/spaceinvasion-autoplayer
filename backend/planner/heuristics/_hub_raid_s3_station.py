"""Daytime Hub surplus raid Transmitter (`s3`) stationing to free-slot colonies and plan telemetry."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
import logging
import math

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import estimate_fleet_flight_seconds, normalize_coords
from backend.combat.slot_yardstick import SlotYardstickSnapshot
from backend.core._colony_escape_reserve_helpers import inflight_s3_maps
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.colony_escape_reserve import ColonyEscapeReservePlan, compute_colony_escape_reserves
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text
from backend.core.hostile_alerts import is_hostile_attack_alert, resolve_hostile_locked_planet_ids
from backend.core.hub_drain import (
    HUB_RAID_S3_NIGHT_WINDOW_UTC,
    HUB_RAID_S3_SEED_MAX,
    HUB_RAID_S3_SEED_MAX_COLONIES,
    HUB_RAID_S3_SEED_MIN,
    HUB_RAID_S3_STATION_TAG,
    HUB_SPARE_RAID_S3_KEEP,
)
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    classify_queue_mission,
    count_in_flight_fleets_for_planet,
    count_in_flight_ships_by_planet,
    is_in_flight_fleet_job,
    is_undersized_fresh_colony,
)
from backend.core.open_price import open_price_night_pricing_scope
from backend.core.quiet_hours import is_quiet_hours_utc
from backend.planner._starbase_counts import select_hub_planet
from backend.planner.heuristics._common import _norm_planet_type, _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._end_date import arrives_before_end
from backend.planner.heuristics._fleet_slot_limits import fleet_slot_limit
from backend.planner.heuristics._hub_convoy_helpers import _collect_p1_transport_commitments, is_hub_convoy_action
from backend.planner.heuristics._hub_lender_reserve import resolve_now_ts
from backend.planner.heuristics._raid_cargo_helpers import _eligible_raid_target_entries
from backend.planner.heuristics._rubble_spread import colony_actual_free_slots, colony_free_slot_hours
from backend.planner.heuristics._station_rules import station_received_within_6h
from backend.planner.heuristics._transport_format import format_station_action

_LOGGER = logging.getLogger("backend.planner.heuristics.hub_raid_s3")
_MIN_SEED_COLONY_FREE_SLOTS: int = 3
_MAX_DEPLOYS_PER_TICK: int = 4


def _is_daytime_utc(cfg: StrategyConfig, ts: float) -> bool:
    if is_quiet_hours_utc(HUB_RAID_S3_NIGHT_WINDOW_UTC, now_ts=ts):
        return False
    op_q = getattr(cfg, "operator_quiet_hours_utc", "")
    return not (op_q and is_quiet_hours_utc(op_q, now_ts=ts))


def _inflight_s3_by_pid(state: GameState) -> dict[int, int]:
    raw_flight = count_in_flight_ships_by_planet(state)
    raw_by_p = raw_flight.get("by_planet") if isinstance(raw_flight, Mapping) else None
    if not isinstance(raw_by_p, Mapping):
        return {}
    out: dict[int, int] = {}
    for pid, ships in raw_by_p.items():
        if isinstance(pid, int) and isinstance(ships, Mapping):
            out[pid] = max(0, _safe_strategy_int(ships.get("s3", 0), 0))
    return out


def _colony_s3_above_reserve(
    colony: PlanetState,
    resv_plan: ColonyEscapeReservePlan,
    in_flight_s3: Mapping[int, int],
    inbound_st_s3: Mapping[str, int],
) -> tuple[int, int]:
    norm_c = normalize_coords(_safe_strategy_str(colony.coords))
    docked = max(0, _safe_strategy_int((colony.ships or {}).get("s3", 0), 0))
    rt_out = max(0, int(in_flight_s3.get(colony.planet_id, 0)))
    inbound = max(0, int(inbound_st_s3.get(norm_c, 0)))
    reserve = max(
        0,
        int(resv_plan.target_by_pid.get(colony.planet_id, 0)),
        min(docked, max(0, int(resv_plan.cap_per_planet))),
    )
    return max(0, (docked + rt_out + inbound) - reserve), inbound


def _collect_raid_s3_candidates(
    state: GameState,
    cfg: StrategyConfig,
    hub: PlanetState,
    resv_plan: ColonyEscapeReservePlan,
    *,
    locked_pids: AbstractSet[int],
    exclude_dest_pids: AbstractSet[int],
    existing_plan: Sequence[PlannedAction],
    desired_above: int,
    rem_end_h: float | None,
    yardstick: SlotYardstickSnapshot | None,
    ref_now: float,
) -> tuple[int, list[tuple[float, int, float, PlanetState, int]]]:
    hub_c = normalize_coords(_safe_strategy_str(hub.coords))
    inbound_st_s3, _esc_out, _cnv_out = inflight_s3_maps(state, hub_coords=hub_c)
    in_flight_s3 = _inflight_s3_by_pid(state)
    min_fields = max(0, _safe_strategy_int(getattr(cfg, "min_colony_fields", 0), 0))
    already_seeded = 0
    candidates: list[tuple[float, int, float, PlanetState, int]] = []
    for p in state.planets or ():
        if p.planet_id == hub.planet_id or p.planet_id in locked_pids:
            continue
        if (
            _norm_planet_type(p) in ("raid", "asteroid")
            or "[rk]" in _safe_strategy_str(p.name).lower()
            or is_undersized_fresh_colony(p, state, min_fields)
        ):
            continue
        above, inbound = _colony_s3_above_reserve(p, resv_plan, in_flight_s3, inbound_st_s3)
        if above >= HUB_RAID_S3_SEED_MIN:
            already_seeded += 1
            continue
        if (
            inbound > 0
            or p.planet_id in exclude_dest_pids
            or station_received_within_6h(state, p, now_ts=ref_now)
            or any(
                a.kind == "STATION" and a.target_id == p.planet_id and "s3" in _safe_strategy_str(a.target_name).lower()
                for a in existing_plan
            )
        ):
            continue
        actual_free = colony_actual_free_slots(state, p, cfg, yardstick=yardstick)
        if actual_free < _MIN_SEED_COLONY_FREE_SLOTS:
            continue
        norm_p = normalize_coords(_safe_strategy_str(p.coords))
        flight_s = estimate_fleet_flight_seconds(
            hub.coords, norm_p, {"s3": desired_above}, researches=state.researches, round_trip=False
        )
        if not arrives_before_end(flight_s, rem_end_h, round_trip=False) or not _is_daytime_utc(
            cfg, ref_now + flight_s
        ):
            continue
        fsh = colony_free_slot_hours(state, p, cfg, yardstick=yardstick)
        candidates.append((-fsh, -actual_free, flight_s, p, desired_above - above))
    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3].planet_id))
    return already_seeded, candidates


def _hub_protected_raid_s3(
    hub: PlanetState,
    resv_plan: ColonyEscapeReservePlan,
    *,
    per_s3_cap: int,
    p1_transports: Sequence[PlannedAction],
    existing_plan: Sequence[PlannedAction],
    raid_s3_by_pid: Mapping[int, int] | None,
) -> int:
    hub_res = max(0, hub.resources.total())
    cap_s3 = max(1, int(per_s3_cap))
    hub_own_escape_s3 = (int(hub_res) + cap_s3 - 1) // cap_s3 if hub_res > 0 else 0
    hub_staged_s3 = max(0, int(resv_plan.hub_staged_s3))
    eff_p1 = list(p1_transports) or [
        a for a in existing_plan if a.kind == "TRANSPORT" and a.priority == "P1" and not is_hub_convoy_action(a)
    ]
    p1_ships_map, _ = _collect_p1_transport_commitments(eff_p1)
    hub_p1_transport_s3 = max(0, _safe_strategy_int(p1_ships_map.get(hub.planet_id, {}).get("s3", 0), 0))
    hub_raid_s3 = max(0, _safe_strategy_int((raid_s3_by_pid or {}).get(hub.planet_id, 0), 0))
    return max(HUB_SPARE_RAID_S3_KEEP, hub_own_escape_s3) + hub_staged_s3 + hub_p1_transport_s3 + hub_raid_s3


def _compute_s3_seed_sizing(
    raid_entries: Sequence[tuple[str, int]],
    *,
    per_s3_cap: int,
) -> tuple[int, int, int]:
    max_target_loot = max((amt for _c, amt in raid_entries), default=0)
    cap_s3 = max(1, int(per_s3_cap))
    desired_above = max(
        HUB_RAID_S3_SEED_MIN,
        min(HUB_RAID_S3_SEED_MAX, (max(1, int(max_target_loot)) + cap_s3 - 1) // cap_s3),
    )
    total_wanted_s3 = sum(min(80, (max(1, int(amt)) + cap_s3 - 1) // cap_s3) for _c, amt in raid_entries)
    eff_max_colonies = (
        HUB_RAID_S3_SEED_MAX_COLONIES
        if len(raid_entries) <= HUB_RAID_S3_SEED_MAX_COLONIES
        else min(8, len(raid_entries))
    )
    qty_cap = HUB_RAID_S3_SEED_MAX
    if total_wanted_s3 > HUB_RAID_S3_SEED_MAX_COLONIES * HUB_RAID_S3_SEED_MAX:
        desired_above = max(
            desired_above,
            min(150, math.ceil(total_wanted_s3 / max(1, min(eff_max_colonies, len(raid_entries))))),
        )
        qty_cap = desired_above
    return desired_above, eff_max_colonies, qty_cap


def plan_hub_raid_s3_stationing(
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    exclude_dest_pids: AbstractSet[int] = frozenset(),
    gather_pids: AbstractSet[int] = frozenset(),
    p1_transports: Sequence[PlannedAction] = (),
    raid_s3_by_pid: Mapping[int, int] | None = None,
    yardstick: SlotYardstickSnapshot | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Station 15-25 spare Hub `s3` to <=4 free-slot colonies during daytime while keeping >=100 on Hub."""
    if (
        not getattr(cfg, "allow_transport", False)
        or not getattr(cfg, "allow_multi_planet", True)
        or not getattr(cfg, "allow_raids", False)
    ):
        return []
    if len(state.planets or ()) < 2 or (state.tutorial is not None and not state.tutorial.can_complete):
        return []
    if any(is_hostile_attack_alert(fa) for fa in (state.fleet_alerts or ())):
        return []
    ref_now = resolve_now_ts(state, now_ts)
    if not _is_daytime_utc(cfg, ref_now):
        return []
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=ref_now)
    if rem_end_h is not None and rem_end_h <= 0.0:
        return []
    with open_price_night_pricing_scope(bool(cfg.open_price_night_pricing), full_boost=bool(cfg.full_boost_enabled)):
        return _plan_hub_raid_s3_inner(
            state,
            cfg,
            ref_now=ref_now,
            rem_end_h=rem_end_h,
            existing_plan=existing_plan,
            exclude_dest_pids=exclude_dest_pids,
            gather_pids=gather_pids,
            p1_transports=p1_transports,
            raid_s3_by_pid=raid_s3_by_pid,
            yardstick=yardstick,
        )


def _plan_hub_raid_s3_inner(
    state: GameState,
    cfg: StrategyConfig,
    *,
    ref_now: float,
    rem_end_h: float | None,
    existing_plan: Sequence[PlannedAction],
    exclude_dest_pids: AbstractSet[int],
    gather_pids: AbstractSet[int],
    p1_transports: Sequence[PlannedAction],
    raid_s3_by_pid: Mapping[int, int] | None,
    yardstick: SlotYardstickSnapshot | None,
) -> list[PlannedAction]:

    locked_pids = resolve_hostile_locked_planet_ids(state, now_ts=ref_now)
    hub_proto = select_hub_planet(state)
    hub = next((p for p in (state.planets or ()) if hub_proto is not None and p.planet_id == hub_proto.planet_id), None)
    if hub is None or hub.planet_id in locked_pids or hub.planet_id in gather_pids:
        return []
    raid_entries = _eligible_raid_target_entries(state, cfg, now_ts=ref_now)
    if not raid_entries:
        return []

    resv_plan = compute_colony_escape_reserves(state, cfg, now_ts=ref_now)
    miner_spec = max(0, _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0))
    per_s3_cap = max(1, fleet_cargo_capacity({"s3": 1}, miner_spec_level=miner_spec))
    hub_docked = max(0, _safe_strategy_int((hub.ships or {}).get("s3", 0), 0))
    protected_s3 = _hub_protected_raid_s3(
        hub,
        resv_plan,
        per_s3_cap=per_s3_cap,
        p1_transports=p1_transports,
        existing_plan=existing_plan,
        raid_s3_by_pid=raid_s3_by_pid,
    )
    hub_spare_avail = max(0, hub_docked - protected_s3)
    if hub_spare_avail < HUB_RAID_S3_SEED_MIN:
        return []
    desired_above, eff_max_colonies, qty_cap = _compute_s3_seed_sizing(raid_entries, per_s3_cap=per_s3_cap)
    already_seeded, candidates = _collect_raid_s3_candidates(
        state,
        cfg,
        hub,
        resv_plan,
        locked_pids=locked_pids,
        exclude_dest_pids=exclude_dest_pids,
        existing_plan=existing_plan,
        desired_above=desired_above,
        rem_end_h=rem_end_h,
        yardstick=yardstick,
        ref_now=ref_now,
    )
    remaining_colonies = max(0, eff_max_colonies - already_seeded)
    if remaining_colonies <= 0 or not candidates:
        return []

    out: list[PlannedAction] = []
    rem_spare = hub_spare_avail
    for _nfsh, _nfree, _fs, dest, need_qty in candidates[: min(remaining_colonies, _MAX_DEPLOYS_PER_TICK)]:
        qty = min(need_qty, qty_cap, rem_spare)
        if qty < HUB_RAID_S3_SEED_MIN:
            break
        norm_dest = normalize_coords(_safe_strategy_str(dest.coords))
        out.append(
            format_station_action(
                state,
                hub,
                dest,
                norm_dest,
                {"s3": qty},
                force_hub_surplus=True,
                station_tag=HUB_RAID_S3_STATION_TAG,
                now_ts=ref_now,
            )
        )
        rem_spare -= qty
    return out


def build_raid_origin_telemetry_line(
    state: GameState,
    actions: Sequence[PlannedAction],
    cfg: StrategyConfig | None = None,
    *,
    now_ts: float | None = None,
) -> str:
    """Format one telemetry line contrasting Hub vs colony raid origin counts and Hub slot load."""
    ref_now = resolve_now_ts(state, now_ts)
    eff_cfg = cfg or StrategyConfig()
    hub_proto = select_hub_planet(state)
    hub_pid = int(hub_proto.planet_id) if hub_proto is not None else 0
    hub_planet = next((p for p in (state.planets or ()) if p.planet_id == hub_pid), None)
    hub_c = normalize_coords(_safe_strategy_str(hub_planet.coords)) if hub_planet is not None else ""
    active_p = state.active_planet() if hasattr(state, "active_planet") else None
    active_c = normalize_coords(_safe_strategy_str(active_p.coords)) if active_p is not None else ""

    inflight_hub = 0
    inflight_col = 0
    for q in state.active_queues or ():
        if not is_in_flight_fleet_job(q) or bool(getattr(q, "hostile", False)):
            continue
        if classify_queue_mission(q) != "ATTACK":
            continue
        orig = normalize_coords(_safe_strategy_str(getattr(q, "origin_coords", ""))) or active_c
        if not orig:
            orig = extract_coords_from_text(_safe_strategy_str(getattr(q, "name", "")))
        if hub_c and orig == hub_c:
            inflight_hub += 1
        elif orig:
            inflight_col += 1

    planned_hub = sum(1 for a in actions if a.kind == "ATTACK" and a.executable_now and a.planet_id == hub_pid)
    planned_col = sum(1 for a in actions if a.kind == "ATTACK" and a.executable_now and a.planet_id != hub_pid)
    hub_used = count_in_flight_fleets_for_planet(state, hub_planet) if hub_planet is not None else 0
    hub_max = fleet_slot_limit(state, hub_planet) if hub_planet is not None else 0
    resv_plan = compute_colony_escape_reserves(state, eff_cfg, now_ts=ref_now)
    miner_spec = max(0, _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0))
    per_s3_cap = max(1, fleet_cargo_capacity({"s3": 1}, miner_spec_level=miner_spec))
    hub_docked = max(0, _safe_strategy_int((hub_planet.ships or {}).get("s3", 0), 0)) if hub_planet is not None else 0
    protected_s3 = (
        _hub_protected_raid_s3(
            hub_planet, resv_plan, per_s3_cap=per_s3_cap, p1_transports=(), existing_plan=actions, raid_s3_by_pid=None
        )
        if hub_planet is not None
        else HUB_SPARE_RAID_S3_KEEP
    )
    hub_spare_s3 = max(0, hub_docked - protected_s3)

    inbound_st_s3, _esc_out, _cnv_out = inflight_s3_maps(state, hub_coords=hub_c)
    in_flight_s3 = _inflight_s3_by_pid(state)
    seeded = 0
    for p in state.planets or ():
        if p.planet_id == hub_pid or _norm_planet_type(p) in ("raid", "asteroid"):
            continue
        above, _inb = _colony_s3_above_reserve(p, resv_plan, in_flight_s3, inbound_st_s3)
        if above >= HUB_RAID_S3_SEED_MIN:
            seeded += 1
    return (
        f"Hub-drain raid telemetry: in_flight(hub={inflight_hub} colony={inflight_col}) "
        f"planned_ready(hub={planned_hub} colony={planned_col}) "
        f"hub_slots={hub_used}/{hub_max} hub_spare_s3={hub_spare_s3} seeded_colonies={seeded}"
    )


def log_raid_origin_telemetry(
    state: GameState,
    actions: Sequence[PlannedAction],
    cfg: StrategyConfig | None = None,
    *,
    now_ts: float | None = None,
) -> None:
    """Emit the single per-plan Hub vs colony raid telemetry log line."""
    _LOGGER.info("%s", build_raid_origin_telemetry_line(state, actions, cfg, now_ts=now_ts))


__all__ = ["build_raid_origin_telemetry_line", "log_raid_origin_telemetry", "plan_hub_raid_s3_stationing"]
