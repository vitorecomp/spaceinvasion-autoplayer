"""Non-Hub colony surplus Transmitter (`s3`) rebalancing for overflowing convoys, Hub loans, and cargo pools."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass

from backend.combat.flight import estimate_fleet_flight_seconds, format_flight_duration, format_station_ships_spec
from backend.core import catalog
from backend.core._colony_escape_reserve_helpers import inflight_s3_maps
from backend.core.colony_escape_reserve import ColonyEscapeReservePlan, ColonyReserveEntry
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import is_hostile_attack_alert
from backend.core.hub_drain import HUB_SPARE_RAID_S3_KEEP
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    count_in_flight_fleets_for_planet,
    extract_in_flight_station_dest_coords,
    is_undersized_fresh_colony,
)
from backend.planner.heuristics._common import (
    _norm_planet_type,
    _resolve_storage_warn_ratio,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._end_date import arrives_before_end
from backend.planner.heuristics._fleet_slot_limits import fleet_slot_limit
from backend.planner.heuristics._hub_convoy_helpers import _collect_p1_transport_commitments, is_hub_convoy_action
from backend.planner.heuristics._station_rules import station_received_within_6h
from backend.planner.heuristics._transport_helpers import _normalize_priority_needs

CARGO_S3_REBALANCE_TAG: str = "[Cargo s3 rebalance]"
DONOR_KEEP_ABOVE_RESERVE: int = 50
DONOR_MIN_BATCH_S3: int = 5
HUB_MIN_OPERATIONAL_S3: int = 40
PER_COLONY_WAVE_CAP_S3: int = 60
LENDABLE_PIG_MIN_STOCK: int = 5_000_000
LENDABLE_PIG_POOL_S3: int = 25
_HUB_LENDABLE_MIN_STOCK: int = 1_000_000


@dataclass
class _DonorState:
    planet: PlanetState
    coords: str
    surplus_rem: int
    slots_rem: int


@dataclass(frozen=True)
class _RebalanceTarget:
    dest: PlanetState
    coords: str
    want_qty: int
    min_batch: int
    reason_detail: str


@dataclass(frozen=True)
class _TargetInputs:
    state: GameState
    cfg: StrategyConfig
    plan: ColonyEscapeReservePlan
    hub: PlanetState
    donor_pids: AbstractSet[int]
    blocked_dest_pids: AbstractSet[int]
    waiting_by_pid: Mapping[int, int]
    extra_cargo_by_pid: Mapping[int, int]
    hub_p1_s3: int
    existing_plan: Sequence[PlannedAction]
    priority_resource_need: Mapping[int, object] | None
    min_fields: int
    ref_now: float


def _is_excluded_colony(state: GameState, planet: PlanetState, *, min_fields: int) -> bool:
    return (
        _norm_planet_type(planet) in ("raid", "asteroid")
        or "[rk]" in _safe_strategy_str(planet.name).lower()
        or is_undersized_fresh_colony(planet, state, min_fields)
    )


def _max_mk_fill_ratio(planet: PlanetState) -> float:
    pairs = ((planet.resources.metal, planet.storage.metal), (planet.resources.kryptonite, planet.storage.kryptonite))
    return max(
        (max(0, _safe_strategy_int(res, 0)) / float(cap)) if (cap := max(0, _safe_strategy_int(stor, 0))) > 0 else 0.0
        for res, stor in pairs
    )


def _collect_eligible_donors(
    state: GameState,
    plan: ColonyEscapeReservePlan,
    *,
    hub_pid: int,
    locked_pids: AbstractSet[int],
    waiting_by_pid: Mapping[int, int],
    p1_ships_map: Mapping[int, Mapping[str, int]],
    raid_s3_by_pid: Mapping[int, int],
    min_fields: int,
    ref_now: float,
) -> list[_DonorState]:
    cap_per_s3 = max(1, int(plan.cap_per_s3))
    donors: list[_DonorState] = []
    for planet in state.planets or ():
        pid = int(planet.planet_id)
        if pid == hub_pid or pid in locked_pids or _is_excluded_colony(state, planet, min_fields=min_fields):
            continue
        coords = normalize_coords(_safe_strategy_str(planet.coords))
        if (
            not coords
            or max(0, _safe_strategy_int(planet.resources.spice, 0)) < 200
            or station_received_within_6h(state, planet, now_ts=ref_now)
        ):
            continue
        docked_s3 = max(0, _safe_strategy_int((planet.ships or {}).get("s3", 0), 0))
        reserved = max(0, int(plan.reserved_docked_on(pid)))
        own_wait = max(0, int(waiting_by_pid.get(pid, 0)))
        own_wait_s3 = (own_wait + cap_per_s3 - 1) // cap_per_s3 if own_wait > 0 else 0
        p1_s3 = max(0, _safe_strategy_int(p1_ships_map.get(pid, {}).get("s3", 0), 0))
        raid_s3 = max(0, _safe_strategy_int(raid_s3_by_pid.get(pid, 0), 0))
        surplus = max(0, docked_s3 - reserved - own_wait_s3 - p1_s3 - raid_s3 - DONOR_KEEP_ABOVE_RESERVE)
        if surplus <= 0:
            continue
        free_slots = max(
            0, max(1, fleet_slot_limit(state, planet)) - max(0, count_in_flight_fleets_for_planet(state, planet)) - 1
        )
        donors.append(_DonorState(planet=planet, coords=coords, surplus_rem=surplus, slots_rem=free_slots))
    donors.sort(key=lambda d: (-d.surplus_rem, -d.slots_rem, d.planet.planet_id))
    return donors


def _collect_waiting_pk_pids(
    existing_plan: Sequence[PlannedAction], norm_prio_needs: Mapping[int, Resources]
) -> set[int]:
    out = {pid for pid, res in norm_prio_needs.items() if res.pig_iron > 0 or res.kryptonite > 0}
    for act in existing_plan:
        if (
            not act.executable_now
            and act.priority in ("P0", "P1")
            and act.kind in ("WAIT_RESOURCES", "BUILD", "RESEARCH", "BUILD_SHIP")
            and (act.missing.pig_iron > 0 or act.missing.kryptonite > 0)
        ):
            out.add(int(act.planet_id))
    return out


def _collect_lendable_pig_targets(
    inp: _TargetInputs,
    *,
    by_pid: Mapping[int, PlanetState],
    seen_pids: AbstractSet[int],
    eligible_fn: Callable[[PlanetState, str], bool],
) -> list[_RebalanceTarget]:
    norm_prio, _ = _normalize_priority_needs(inp.priority_resource_need)
    waiting_pk_pids = _collect_waiting_pk_pids(inp.existing_plan, norm_prio)
    if not waiting_pk_pids:
        return []
    tier4: list[tuple[int, ColonyReserveEntry, PlanetState]] = []
    for entry in inp.plan.entries:
        if entry.planet_id in seen_pids or not (waiting_pk_pids - {entry.planet_id}):
            continue
        col = by_pid.get(entry.planet_id)
        if col is None or not eligible_fn(col, entry.coords):
            continue
        if max(0, int(entry.docked_s3) - int(entry.reserved_docked_s3)) > 0:
            continue
        own_pig_need = norm_prio.get(entry.planet_id, Resources()).pig_iron
        if (
            lendable_pig := max(0, _safe_strategy_int(col.resources.pig_iron, 0) - own_pig_need)
        ) >= LENDABLE_PIG_MIN_STOCK:
            tier4.append((lendable_pig, entry, col))
    tier4.sort(key=lambda item: (-item[0], item[1].planet_id))
    return [
        _RebalanceTarget(
            col,
            entry.coords,
            LENDABLE_PIG_POOL_S3,
            DONOR_MIN_BATCH_S3,
            f"lendable {catalog.fmt_compact_int(lendable_pig)} Pig iron loan pool",
        )
        for lendable_pig, entry, col in tier4
    ]


def _build_rebalance_targets(inp: _TargetInputs) -> list[_RebalanceTarget]:
    hub = inp.hub
    hub_coords = normalize_coords(_safe_strategy_str(hub.coords))
    inbound_st_s3, _esc_out, _cnv_out = inflight_s3_maps(inp.state, hub_coords=hub_coords)
    inflight_dests = extract_in_flight_station_dest_coords(inp.state)
    by_pid = {int(p.planet_id): p for p in (inp.state.planets or ())}

    def _eligible_dest(dest: PlanetState, coords: str, *, allow_hub: bool = False) -> bool:
        pid = int(dest.planet_id)
        if not coords or pid in inp.blocked_dest_pids or pid in inp.donor_pids:
            return False
        if not allow_hub and _is_excluded_colony(inp.state, dest, min_fields=inp.min_fields):
            return False
        if coords in inflight_dests or inbound_st_s3.get(coords, 0) > 0:
            return False
        return not station_received_within_6h(inp.state, dest, now_ts=inp.ref_now)

    warn_ratio = _resolve_storage_warn_ratio(inp.cfg, None)
    tier1: list[tuple[float, int, int, ColonyReserveEntry, PlanetState]] = []
    tier3: list[tuple[int, int, ColonyReserveEntry, PlanetState]] = []
    for entry in inp.plan.entries:
        col = by_pid.get(entry.planet_id)
        if col is None or not _eligible_dest(col, entry.coords):
            continue
        extra_s3 = max(0, int(inp.extra_cargo_by_pid.get(entry.planet_id, 0)))
        if extra_s3 <= 0:
            continue
        fill = _max_mk_fill_ratio(col)
        wait_mks = max(0, int(inp.waiting_by_pid.get(entry.planet_id, 0)))
        if fill >= warn_ratio:
            tier1.append((fill, wait_mks, extra_s3, entry, col))
        else:
            tier3.append((wait_mks, extra_s3, entry, col))

    tier1.sort(key=lambda item: (-item[0], -item[1], -item[2], item[3].planet_id))
    tier3.sort(key=lambda item: (-item[0], -item[1], item[2].planet_id))
    targets: list[_RebalanceTarget] = []
    seen_pids: set[int] = set()

    for fill, wait_mks, extra_s3, entry, col in tier1:
        want = min(PER_COLONY_WAVE_CAP_S3, extra_s3 + max(0, int(entry.deficit)))
        detail = f"capped {int(round(fill * 100.0))}% storage, {catalog.fmt_compact_int(wait_mks)} waiting"
        targets.append(_RebalanceTarget(col, entry.coords, want, 1, detail))
        seen_pids.add(entry.planet_id)

    if _eligible_dest(hub, hub_coords, allow_hub=True):
        hub_docked = max(0, _safe_strategy_int((hub.ships or {}).get("s3", 0), 0))
        hub_has_lendable = (
            max(0, _safe_strategy_int(hub.resources.pig_iron, 0)) >= _HUB_LENDABLE_MIN_STOCK
            or max(0, _safe_strategy_int(hub.resources.kryptonite, 0)) >= _HUB_LENDABLE_MIN_STOCK
        )
        hub_target = (
            min(HUB_SPARE_RAID_S3_KEEP, max(HUB_MIN_OPERATIONAL_S3, max(0, int(inp.hub_p1_s3))))
            if (hub_has_lendable or inp.hub_p1_s3 > 0)
            else HUB_MIN_OPERATIONAL_S3
        )
        if (hub_need := max(0, hub_target - hub_docked)) >= DONOR_MIN_BATCH_S3:
            detail = f"Hub operational pool ({hub_docked}/{hub_target} s3)"
            targets.append(_RebalanceTarget(hub, hub_coords, hub_need, DONOR_MIN_BATCH_S3, detail))
            seen_pids.add(int(hub.planet_id))

    for wait_mks, extra_s3, entry, col in tier3:
        want = min(PER_COLONY_WAVE_CAP_S3, extra_s3 + max(0, int(entry.deficit)))
        detail = f"waiting cargo {catalog.fmt_compact_int(wait_mks)}"
        targets.append(_RebalanceTarget(col, entry.coords, want, DONOR_MIN_BATCH_S3, detail))
        seen_pids.add(entry.planet_id)

    targets.extend(_collect_lendable_pig_targets(inp, by_pid=by_pid, seen_pids=seen_pids, eligible_fn=_eligible_dest))
    return targets


def _pick_best_donor(
    state: GameState, donors: Sequence[_DonorState], target: _RebalanceTarget, *, rem_end_h: float | None
) -> tuple[_DonorState, int, float] | None:
    best: tuple[int, float, int, int, _DonorState, int] | None = None
    for donor in donors:
        if donor.surplus_rem < target.min_batch or donor.planet.planet_id == target.dest.planet_id:
            continue
        if (send_qty := min(donor.surplus_rem, target.want_qty)) < target.min_batch:
            continue
        flight_s = estimate_fleet_flight_seconds(
            donor.coords, target.coords, {"s3": send_qty}, researches=state.researches, round_trip=False
        )
        if not arrives_before_end(flight_s, rem_end_h, round_trip=False):
            continue
        key = (0 if donor.slots_rem > 0 else 1, flight_s, -donor.surplus_rem, donor.planet.planet_id)
        if best is None or key < best[:4]:
            best = (*key, donor, send_qty)
    return None if best is None else (best[4], best[5], best[1])


def plan_colony_s3_rebalance_actions(
    state: GameState,
    cfg: StrategyConfig,
    plan: ColonyEscapeReservePlan,
    *,
    hub: PlanetState | None,
    waiting_by_pid: Mapping[int, int],
    extra_cargo_by_pid: Mapping[int, int],
    hub_p1_s3: int = 0,
    existing_plan: Sequence[PlannedAction] = (),
    priority_resource_need: Mapping[int, object] | None = None,
    p1_transports: Sequence[PlannedAction] = (),
    raid_s3_by_pid: Mapping[int, int] | None = None,
    locked_pids: AbstractSet[int] = frozenset(),
    exclude_dest_pids: AbstractSet[int] = frozenset(),
    rem_end_h: float | None = None,
    ref_now: float,
) -> list[PlannedAction]:
    """Rebalance non-Hub surplus `s3` (> reserve + keep) to capped colonies, Hub, and waiting convoys."""
    if (
        not getattr(cfg, "allow_transport", False)
        or not getattr(cfg, "allow_multi_planet", True)
        or not plan.enabled
        or hub is None
        or (state.tutorial is not None and not state.tutorial.can_complete)
        or (rem_end_h is not None and rem_end_h <= 0.0)
        or any(is_hostile_attack_alert(fa) for fa in (state.fleet_alerts or ()))
    ):
        return []

    min_fields = max(50, _safe_strategy_int(getattr(cfg, "min_colony_fields", 300), 300))
    eff_p1 = list(p1_transports) or [a for a in existing_plan if a.kind == "TRANSPORT" and not is_hub_convoy_action(a)]
    p1_ships_map, _ = _collect_p1_transport_commitments(eff_p1)
    donors = _collect_eligible_donors(
        state,
        plan,
        hub_pid=int(hub.planet_id),
        locked_pids=locked_pids,
        waiting_by_pid=waiting_by_pid,
        p1_ships_map=p1_ships_map,
        raid_s3_by_pid=raid_s3_by_pid or {},
        min_fields=min_fields,
        ref_now=ref_now,
    )
    if not donors:
        return []

    existing_dest_pids = {int(a.target_id) for a in existing_plan if a.kind == "STATION" and a.target_id is not None}
    blocked_dest_pids = set(locked_pids) | set(exclude_dest_pids) | existing_dest_pids
    targets = _build_rebalance_targets(
        _TargetInputs(
            state=state,
            cfg=cfg,
            plan=plan,
            hub=hub,
            donor_pids={int(d.planet.planet_id) for d in donors},
            blocked_dest_pids=blocked_dest_pids,
            waiting_by_pid=waiting_by_pid,
            extra_cargo_by_pid=extra_cargo_by_pid,
            hub_p1_s3=hub_p1_s3,
            existing_plan=existing_plan,
            priority_resource_need=priority_resource_need,
            min_fields=min_fields,
            ref_now=ref_now,
        )
    )
    out: list[PlannedAction] = []
    for target in targets:
        picked = _pick_best_donor(state, donors, target, rem_end_h=rem_end_h)
        if picked is None:
            continue
        donor, send_qty, flight_s = picked
        donor.surplus_rem -= send_qty
        donor.slots_rem = max(0, donor.slots_rem - 1)
        ships_spec = format_station_ships_spec({"s3": send_qty})
        dur_txt = format_flight_duration(flight_s) if flight_s > 0.0 else "in-system"
        out.append(
            PlannedAction(
                priority="P2",
                kind="STATION",
                planet_id=donor.planet.planet_id,
                planet_coords=donor.coords,
                target_id=target.dest.planet_id,
                target_level=int(send_qty),
                target_name=f"Station -> {target.coords} [{ships_spec}]",
                reason=(
                    f"{CARGO_S3_REBALANCE_TAG} Station {ships_spec} -> [{target.coords}] "
                    f"({target.dest.name}; {target.reason_detail}, {dur_txt} one-way)"
                ),
                executable_now=True,
            )
        )
    return out


__all__ = [
    "CARGO_S3_REBALANCE_TAG",
    "DONOR_KEEP_ABOVE_RESERVE",
    "DONOR_MIN_BATCH_S3",
    "HUB_MIN_OPERATIONAL_S3",
    "LENDABLE_PIG_MIN_STOCK",
    "LENDABLE_PIG_POOL_S3",
    "PER_COLONY_WAVE_CAP_S3",
    "plan_colony_s3_rebalance_actions",
]
