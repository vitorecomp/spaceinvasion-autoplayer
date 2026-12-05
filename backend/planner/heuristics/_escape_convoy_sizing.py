"""Per-colony Hub convoy waiting-cargo and extra `s3` hull shortfall sizing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import estimate_fleet_flight_seconds, format_flight_duration, format_station_ships_spec
from backend.combat.fuel import compute_planet_escape_fuel_floor
from backend.core import catalog
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.colony_escape_reserve import (
    COLONY_ESCAPE_RESERVE_TAG,
    ColonyEscapeReservePlan,
    ColonyReserveEntry,
)
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.economy_focus import effective_payback_window_days
from backend.core.event_rules import resolve_rubblefields_event_state
from backend.core.hostile_alerts import is_hostile_attack_alert
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.core.transport_hulls import hub_convoy_hulls_available
from backend.planner._late_game_policy import colony_reserve_max_wait_seconds
from backend.planner._starbase_counts import program_unlock_active, select_hub_planet
from backend.planner._starbase_gather import idle_colony_shipyard_pids
from backend.planner._starbase_value_state import hub_convoy_starbase_policy
from backend.planner.heuristics._common import _resolve_storage_warn_ratio, _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._end_date import arrives_before_end, filter_plan_for_end_date
from backend.planner.heuristics._hub_convoy import _colony_surplus_and_reserve
from backend.planner.heuristics._hub_convoy_helpers import (
    _collect_p1_transport_commitments,
    convoy_relieves_capped_storage,
    is_hub_convoy_action,
    min_raw_cap_for_usable,
)
from backend.planner.heuristics._hub_lender_pool import hub_loan_locked_resources


def compute_colony_waiting_cargo_needs(
    state: GameState,
    cfg: StrategyConfig,
    reserve_plan: ColonyEscapeReservePlan,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    priority_resource_need: Mapping[int, object] | None = None,
    p1_transports: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> tuple[dict[int, int], dict[int, int], int]:
    """Return `(waiting_mks_by_pid, extra_cargo_s3_by_pid, hub_p1_s3)` using Hub convoy surplus rules."""
    if not bool(getattr(cfg, "hub_convoy_enabled", True)) or not program_unlock_active(state, cfg):
        return {}, {}, 0
    hub = select_hub_planet(state)
    if hub is None:
        return {}, {}, 0
    spice_floor = max(0, _safe_strategy_int(getattr(cfg, "hub_convoy_spice_floor", 100_000), 100_000))
    eff_min_load = max(1, max(0, _safe_strategy_int(getattr(cfg, "hub_convoy_min_load", 400_000), 400_000)))
    fuel_resv = max(500, _safe_strategy_int(getattr(cfg, "fleet_save_fuel_reserve_spice", 500), 500))
    miner_spec = _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0)
    eff_p1 = list(p1_transports) or [a for a in existing_plan if a.kind == "TRANSPORT" and not is_hub_convoy_action(a)]
    p1_ships_map, p1_res_map = _collect_p1_transport_commitments(eff_p1)
    hub_p1_s3 = max(0, _safe_strategy_int(p1_ships_map.get(hub.planet_id, {}).get("s3", 0), 0))
    local_s16_pids = idle_colony_shipyard_pids(state, cfg, hub_pid=hub.planet_id, now_ts=now_ts)
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=now_ts)
    eff_plan = filter_plan_for_end_date(
        existing_plan, rem_end_h=rem_end_h, teleporter_auto=bool(getattr(cfg, "teleporter_pair_auto", True))
    )
    skip_spice, _ = hub_convoy_starbase_policy(state, cfg, hub, existing_plan=eff_plan, now_ts=now_ts)
    rubble_week = bool(resolve_rubblefields_event_state(state, cfg, now_ts=now_ts).get("event_active"))
    warn_ratio = _resolve_storage_warn_ratio(cfg, None)
    max_wait_s = colony_reserve_max_wait_seconds(
        payback_window_days=effective_payback_window_days(cfg, default=14.0),
        valuation_mode=getattr(cfg, "planner_valuation", "starbase"),
        has_end_date=(rem_end_h is not None),
    )
    cap_per_s3 = max(1, reserve_plan.cap_per_s3)

    def _cap_of(key: str) -> int:
        return fleet_cargo_capacity({key: 1}, miner_spec_level=miner_spec)

    by_pid = {p.planet_id: p for p in (state.planets or ())}
    waiting: dict[int, int] = {}
    extra_s3: dict[int, int] = {}
    for entry in reserve_plan.entries:
        if (planet := by_pid.get(entry.planet_id)) is None or not entry.coords:
            continue
        p1_s = p1_ships_map.get(planet.planet_id, {})
        p_spice_floor = max(
            spice_floor,
            compute_planet_escape_fuel_floor(state, planet, cfg, now_ts=now_ts).floor_spice,
        )
        surp_m, surp_k, surp_s, _kept, _lbl = _colony_surplus_and_reserve(
            planet,
            eff_plan,
            priority_resource_need,
            p1_res_map.get(planet.planet_id, (0, 0, 0, 0)),
            p_spice_floor,
            reserve_local_starbase=planet.planet_id in local_s16_pids,
            loan_locks=hub_loan_locked_resources(state, planet, hub_id=hub.planet_id, p1_transports=eff_p1),
            max_wait_seconds=max_wait_s,
            state=state,
        )
        eff_surp = Resources(0, surp_m, surp_k, 0 if skip_spice else surp_s)
        surp_tot = eff_surp.metal + eff_surp.kryptonite + eff_surp.spice
        if surp_tot <= 0 or (
            surp_tot < eff_min_load and not convoy_relieves_capped_storage(planet, eff_surp, warn_ratio)
        ):
            continue
        waiting[entry.planet_id] = surp_tot
        non_s3_uncommitted = {
            k: max(0, _safe_strategy_int(v, 0) - p1_s.get(k, 0)) for k, v in (planet.ships or {}).items() if k != "s3"
        }
        other_hulls = hub_convoy_hulls_available(
            non_s3_uncommitted, planet.ships or {}, rubble_week=rubble_week, min_primary_capacity=0, cap_of=_cap_of
        )
        other_cap = fleet_cargo_capacity(other_hulls, miner_spec_level=miner_spec)
        raw_wait_cap = min_raw_cap_for_usable(surp_tot, fuel_resv)
        if (raw_need_s3 := max(0, raw_wait_cap - other_cap)) <= 0:
            continue
        convoy_s3_need = (raw_need_s3 + cap_per_s3 - 1) // cap_per_s3
        left_mks = max(0, entry.cur_mks - surp_tot)
        rem_other_cap = max(0, other_cap - raw_wait_cap)
        staying_s3_req = (max(0, left_mks - rem_other_cap) + cap_per_s3 - 1) // cap_per_s3
        needed_total = min(entry.target + convoy_s3_need, max(entry.target, staying_s3_req + convoy_s3_need))
        avail_post_esc = max(
            0, entry.docked_s3 + entry.inbound_station_s3 + entry.escape_inflight_s3 + entry.deficit - p1_s.get("s3", 0)
        )
        if (need_extra := max(0, needed_total - avail_post_esc)) > 0:
            extra_s3[entry.planet_id] = need_extra
    return waiting, extra_s3, hub_p1_s3


def allocate_escape_and_cargo_stationing(
    eligible: Sequence[ColonyReserveEntry],
    *,
    plan: ColonyEscapeReservePlan,
    hub_docked_s3: int,
    hub_committed_s3: int,
    waiting_by_pid: Mapping[int, int],
    extra_cargo_by_pid: Mapping[int, int],
) -> tuple[list[int], dict[int, int], dict[int, int]]:
    """Allocate Hub docked `s3`: P0 escape deficits first (cargo+K prioritized), then waiting-cargo top-ups."""
    uncommitted_hub = max(0, hub_docked_s3 - max(0, hub_committed_s3))
    esc_alloc: dict[int, int] = {}
    cargo_alloc: dict[int, int] = {}
    rem_pass1 = min(hub_docked_s3, max(plan.hub_staged_s3, uncommitted_hub), plan.hub_staged_s3)
    for entry in sorted(
        (e for e in eligible if e.deficit > 0),
        key=lambda e: (-waiting_by_pid.get(e.planet_id, 0), -e.cur_kryptonite, -e.deficit, -e.target, e.planet_id),
    ):
        if rem_pass1 <= 0:
            break
        if (q1 := min(rem_pass1, entry.deficit)) > 0:
            esc_alloc[entry.planet_id] = q1
            rem_pass1 -= q1

    esc_spent = sum(esc_alloc.values())
    idle_used_p1 = max(0, esc_spent - plan.ledger_staged_s3)
    rem_cargo = max(0, min(uncommitted_hub - esc_spent, plan.hub_idle_surplus_s3 - idle_used_p1))
    for entry in sorted(
        (e for e in eligible if extra_cargo_by_pid.get(e.planet_id, 0) > 0),
        key=lambda e: (-waiting_by_pid.get(e.planet_id, 0), -extra_cargo_by_pid.get(e.planet_id, 0), e.planet_id),
    ):
        if rem_cargo <= 0:
            break
        if (q2 := min(rem_cargo, extra_cargo_by_pid[entry.planet_id])) > 0:
            cargo_alloc[entry.planet_id] = q2
            rem_cargo -= q2

    ordered_pids = list(dict.fromkeys([*esc_alloc.keys(), *cargo_alloc.keys()]))
    return ordered_pids, esc_alloc, cargo_alloc


def compute_unbacked_escape_deficits(
    state: GameState,
    cfg: StrategyConfig,
    plan: ColonyEscapeReservePlan,
    *,
    hub: PlanetState | None,
    locked_pids: AbstractSet[int],
    waiting_by_pid: Mapping[int, int],
    hub_committed_s3: int = 0,
) -> tuple[list[ColonyReserveEntry], dict[int, int]]:
    """Sort colony deficits by waiting cargo + Kryptonite and subtract Hub staged coverage."""
    deficits = sorted(
        (e for e in plan.entries if e.deficit > 0),
        key=lambda e: (-waiting_by_pid.get(e.planet_id, 0), -e.cur_kryptonite, -e.deficit, -e.target, e.planet_id),
    )
    hub_can_station = (
        bool(getattr(cfg, "allow_multi_planet", True))
        and bool(getattr(cfg, "allow_transport", False))
        and hub is not None
        and hub.planet_id not in locked_pids
        and max(0, _safe_strategy_int(hub.resources.spice, 0)) >= 200
        and not any(is_hostile_attack_alert(fa) for fa in (state.fleet_alerts or ()))
    )
    hub_docked = max(0, _safe_strategy_int(hub.ships.get("s3", 0), 0)) if hub is not None else 0
    hub_avail = max(0, hub_docked - max(0, hub_committed_s3))
    rem_hub = min(plan.hub_staged_s3, max(plan.ledger_staged_s3, hub_avail)) if hub_can_station else 0
    unbacked_by_pid: dict[int, int] = {}
    for entry in deficits:
        if rem_hub > 0 and entry.planet_id not in locked_pids and entry.coords:
            backed = min(rem_hub, entry.deficit)
            rem_hub -= backed
            unbacked_by_pid[entry.planet_id] = entry.deficit - backed
        else:
            unbacked_by_pid[entry.planet_id] = entry.deficit
    return deficits, unbacked_by_pid


def build_hub_escape_station_actions(
    state: GameState,
    plan: ColonyEscapeReservePlan,
    hub: PlanetState,
    eligible: Sequence[ColonyReserveEntry],
    *,
    waiting_by_pid: Mapping[int, int],
    extra_cargo_by_pid: Mapping[int, int],
    hub_committed_s3: int,
    rem_end_h: float | None,
) -> list[PlannedAction]:
    """Emit Hub one-way `STATION` deliveries for colony P0 escape deficits and waiting cargo top-ups."""
    hub_docked = max(0, _safe_strategy_int((hub.ships or {}).get("s3", 0), 0))
    ordered_pids, esc_alloc, cargo_alloc = allocate_escape_and_cargo_stationing(
        eligible,
        plan=plan,
        hub_docked_s3=hub_docked,
        hub_committed_s3=hub_committed_s3,
        waiting_by_pid=waiting_by_pid,
        extra_cargo_by_pid=extra_cargo_by_pid,
    )
    entry_by_pid = {e.planet_id: e for e in eligible}
    out: list[PlannedAction] = []
    for pid in ordered_pids:
        entry = entry_by_pid[pid]
        q1, q2 = esc_alloc.get(pid, 0), cargo_alloc.get(pid, 0)
        if (qty := q1 + q2) <= 0:
            continue
        flight_s = estimate_fleet_flight_seconds(
            hub.coords, entry.coords, {"s3": qty}, researches=state.researches, round_trip=False
        )
        if not arrives_before_end(flight_s, rem_end_h, round_trip=False):
            continue
        ships_spec = format_station_ships_spec({"s3": qty})
        dur_txt = format_flight_duration(flight_s) if flight_s > 0.0 else "in-system"
        w_mks = waiting_by_pid.get(pid, 0)
        w_note = f", +{q2} cargo s3 for {catalog.fmt_compact_int(w_mks)} waiting" if q2 > 0 else ""
        detail_note = (
            f"deficit {entry.deficit}/{entry.target}{w_note}"
            if q1 > 0
            else f"+{q2} cargo s3 for {catalog.fmt_compact_int(w_mks)} waiting"
        )
        under_alert = any(
            (is_hostile_attack_alert(fa) or bool(getattr(fa, "hostile", False)))
            and normalize_coords(getattr(fa, "target_coords", "")) == entry.coords
            for fa in (state.fleet_alerts or ())
        )
        escape_cap_mks = max(0, entry.docked_s3 + entry.inbound_station_s3) * max(1, plan.cap_per_s3)
        prio = "P1" if (q1 > 0 and (under_alert or entry.cur_mks > escape_cap_mks)) else "P2"
        out.append(
            PlannedAction(
                priority=prio,
                kind="STATION",
                planet_id=hub.planet_id,
                planet_coords=_safe_strategy_str(hub.coords),
                target_id=entry.planet_id,
                target_name=f"Station -> {entry.coords} {ships_spec}",
                reason=f"{COLONY_ESCAPE_RESERVE_TAG} Station {qty}x s3 -> [{entry.coords}] ({entry.name}; {detail_note}, {dur_txt} one-way)",
                executable_now=True,
            )
        )
    return out


__all__ = [
    "allocate_escape_and_cargo_stationing",
    "build_hub_escape_station_actions",
    "compute_colony_waiting_cargo_needs",
    "compute_unbacked_escape_deficits",
]
