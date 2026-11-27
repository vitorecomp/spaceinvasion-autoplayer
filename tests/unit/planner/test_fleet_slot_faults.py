"""Tests for the four fleet faults found by the fleet review of 2026-11-21.

1. The planner counted one fleet slot too many per colony (Fleet base level + 1; the game gives the
   level on this universe). It now uses the number the bridge read from the game's fleet page.
2. A raid went from whichever colony seemed to have a free slot, not from the one with the cargo.
3. A slot stayed reserved for Spy probes that the config did not let fly.
4. Only 12 harvest flights were kept, so a raid waiting for a slot vanished from the plan.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
    game_state_from_dict,
    game_state_to_dict,
)
from backend.planner.heuristics import FLEET_SLOT_LIMITS_KEY, plan_fleet_and_attack_actions
from backend.planner.heuristics._fleet_slot_limits import fleet_slot_limit, fleet_slot_limits
from backend.planner.heuristics._fleet_slots import _spy_demand_planet_ids
from backend.planner.heuristics.fleet_missions import _KEPT_RAIDS_BEYOND_CAP, _keep_harvest_actions
from backend.runtime.bridge._ledgers_fleet import apply_fleet_slot_holds, observed_fleet_slot_limits

HUB, COLONY = 301, 302
RESEARCH = {"r1": 5, "r2": 6, "r3": 4, "r4": 5, "r5": 4, "r8": 4, "r9": 4, "r10": 4}


def _planet(pid: int, coords: str, *, fleet_base: int, ships: dict[str, int]) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=60,
        fields_max=320,
        resources=Resources(50_000, 50_000, 30_000, 40_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(1000, 400),
        buildings={"b1": 12, "b2": 10, "b3": 12, "b4": 10, "b5": 12, "b7": 6, "b9": 6, "b10": fleet_base},
        ships=dict(ships),
    )


def _flight(origin: str, name: str = "Recycle → 02:370:03") -> QueueJob:
    return QueueJob(category="fleet", name=name, remaining_seconds=600.0, detail="Outbound", origin_coords=origin)


def _inactive(coords: str, total: int, *, spied: bool = True) -> dict[str, object]:
    each = total // 4
    return {
        "coords": coords,
        "owner": f"Idle{coords[-2:]}",
        "planet_name": "Dormant",
        "is_inactive": True,
        "status_color": "yellow",
        "last_scanned_ts": 1995.0,
        "last_spied_ts": 1995.0 if spied else 0.0,
        "resources": {"pig_iron": each, "metal": each, "kryptonite": each, "spice": each} if spied else {},
    }


def _state(
    planets: tuple[PlanetState, ...],
    targets: tuple[dict[str, object], ...],
    *,
    flights: tuple[QueueJob, ...] = (),
    slot_limits: dict[int, int] | None = None,
) -> GameState:
    raid_stats = {FLEET_SLOT_LIMITS_KEY: {str(pid): n for pid, n in slot_limits.items()}} if slot_limits else {}
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=2000.0,
        planets=planets,
        active_planet_id=planets[0].planet_id,
        researches=dict(RESEARCH),
        raid_targets=targets,
        active_queues=flights,
        raid_stats=raid_stats,
    )


CFG = StrategyConfig(
    planner_mode="priority",
    allow_multi_planet=True,
    allow_raids=True,
    allow_galaxy_scan=False,
    allow_colonize=False,
    allow_transport=False,
    allow_shipyard=False,
    reserved_spy_slots=0,
    colony_escape_reserved_slots=0,
)


def _raids(actions: list[PlannedAction]) -> list[PlannedAction]:
    return [a for a in actions if a.kind == "ATTACK"]


# --- 1. slots ---------------------------------------------------------------------------------


def test_slot_limits_travel_in_the_raid_stats_and_fall_back_to_level_plus_one() -> None:
    hub = _planet(HUB, "02:380:12", fleet_base=5, ships={})
    colony = _planet(COLONY, "02:390:08", fleet_base=3, ships={})
    reported = _state((hub, colony), (), slot_limits={HUB: 5})

    assert fleet_slot_limits(reported) == {HUB: 5}
    assert fleet_slot_limit(reported, hub) == 5  # what the game reported
    assert fleet_slot_limit(reported, colony) == 4  # not reported yet: Fleet base level + 1
    assert fleet_slot_limits(_state((hub,), ())) == {}
    # A mapping given by the caller wins over the one on the state; junk entries are ignored.
    assert fleet_slot_limits(reported, {FLEET_SLOT_LIMITS_KEY: {"301": 6, "x": 2, "302": -1}}) == {HUB: 6}
    # The state travels as JSON between the API and the commander; the limits survive the trip.
    assert fleet_slot_limits(game_state_from_dict(game_state_to_dict(reported))) == {HUB: 5}


def test_planner_holds_a_raid_when_the_slots_the_game_reports_are_all_in_flight() -> None:
    hub = _planet(HUB, "02:380:12", fleet_base=2, ships={"s2": 20})
    targets = (_inactive("02:380:15", 4_000_000),)
    two_in_flight = (_flight("02:380:12"), _flight("02:380:12", "Recycle → 02:371:04"))

    reported = _state((hub,), targets, flights=two_in_flight, slot_limits={HUB: 2})
    raid = _raids(plan_fleet_and_attack_actions(reported, config=CFG, now_ts=2000.0))[0]
    assert raid.executable_now is False
    assert "[Hold: Fleet slots full (2/2 in flight)]" in raid.reason

    # Before any fleet page was read the planner assumes level + 1, as the bridge does.
    unknown = _state((hub,), targets, flights=two_in_flight)
    assert _raids(plan_fleet_and_attack_actions(unknown, config=CFG, now_ts=2000.0))[0].executable_now is True


def test_bridge_hands_the_planner_the_slots_it_observed() -> None:
    hub = _planet(HUB, "02:380:12", fleet_base=5, ships={})
    colony = _planet(COLONY, "02:390:08", fleet_base=3, ships={})
    state = _state((hub, colony), ())

    nothing_read = SimpleNamespace(observed_fleet_slots_by_pid={}, observed_fleet_slot_base_offset=None)
    assert observed_fleet_slot_limits(nothing_read, state) == {}  # type: ignore[arg-type]
    # One fleet page read on the hub (level 5, 5 slots) teaches the offset for every colony.
    one_read = SimpleNamespace(observed_fleet_slots_by_pid={HUB: (5, 5)}, observed_fleet_slot_base_offset=0)
    assert observed_fleet_slot_limits(one_read, state) == {"301": 5, "302": 3}  # type: ignore[arg-type]


# --- 2. origin of a raid ----------------------------------------------------------------------


def test_raid_goes_from_the_colony_with_free_slots_and_hulls_or_holds_when_no_origin_has_slots() -> None:
    hub = _planet(HUB, "02:380:12", fleet_base=2, ships={"s2": 20})  # 600,000 cargo, both slots in flight
    colony = _planet(COLONY, "02:390:08", fleet_base=2, ships={"s2": 1})  # 30,000 cargo, slots free
    state = _state(
        (hub, colony),
        (_inactive("02:380:15", 4_000_000),),
        flights=(_flight("02:380:12"), _flight("02:380:12", "Recycle → 02:371:04")),
        slot_limits={HUB: 2, COLONY: 2},
    )
    raids = _raids(plan_fleet_and_attack_actions(state, config=CFG, now_ts=2000.0))

    assert [a.planet_id for a in raids] == [COLONY]
    assert raids[0].executable_now is True

    # When only the slot-full hub has raid hulls, it stays shown on hold instead of picking empty colony 302.
    colony_empty = _planet(COLONY, "02:390:08", fleet_base=2, ships={})
    state_no_alt = _state(
        (hub, colony_empty),
        (_inactive("02:380:15", 4_000_000),),
        flights=(_flight("02:380:12"), _flight("02:380:12", "Recycle → 02:371:04")),
        slot_limits={HUB: 2, COLONY: 2},
    )
    raids_held = _raids(plan_fleet_and_attack_actions(state_no_alt, config=CFG, now_ts=2000.0))
    assert [a.planet_id for a in raids_held] == [HUB]
    assert raids_held[0].executable_now is False
    assert "Fleet slots full" in raids_held[0].reason


def test_each_colony_raids_the_target_it_serves_best_and_a_leftover_target_waits() -> None:
    hub = _planet(HUB, "02:380:12", fleet_base=2, ships={"s2": 20})
    colony = _planet(COLONY, "02:390:08", fleet_base=2, ships={"s2": 2})
    targets = (
        _inactive("02:380:15", 4_000_000),  # rich, next to the hub
        _inactive("02:390:11", 200_000),  # modest, next to the colony
        _inactive("02:385:06", 150_000),  # between them
    )
    state = _state((hub, colony), targets, slot_limits={HUB: 2, COLONY: 2})
    raids = _raids(plan_fleet_and_attack_actions(state, config=CFG, now_ts=2000.0))

    origin_of = {a.target_name.split(" ")[0]: a.planet_id for a in raids}
    assert len(raids) == 3 and len(origin_of) == 3  # every target is listed once
    assert origin_of["02:380:15"] == HUB
    assert origin_of["02:390:11"] == COLONY  # the colony keeps the target it reaches best
    assert origin_of["02:385:06"] == HUB  # left over: shown with the colony that could carry more of it
    ready = {a.target_name.split(" ")[0] for a in raids if a.executable_now}
    assert ready == {"02:380:15", "02:390:11"}  # the hub's twenty Large transports all fly its rich target
    held = next(a for a in raids if not a.executable_now)
    assert "[Hold: its hulls fly a better raid this cycle]" in held.reason


# --- 3. slot reserved for Spy probes ----------------------------------------------------------


def _spy_action(pid: int, target: str, reason: str, *, ready: bool = False) -> PlannedAction:
    return PlannedAction(
        priority="P1",
        kind="SPY",
        planet_id=pid,
        planet_coords="02:380:12",
        target_name=target,
        reason=reason,
        executable_now=ready,
    )


RAID_SCOUT = _spy_action(HUB, "02:382:07 (Spacia)", "Send Spy probe (s10) to scout Spacia 02:382:07 before raiding")
COLONY_PROBE = _spy_action(COLONY, "02:383:09 (Free slot)", "Probe free slot 02:383:09 (pos 9, temperate)")


def test_a_grounded_probe_flight_does_not_claim_the_reserved_slot() -> None:
    raid_spy = [((1, 0, 0, 0.0), RAID_SCOUT)]
    colony_spy = [((1, 0, 0, 0), COLONY_PROBE)]

    scan_off = replace(CFG, allow_galaxy_scan=False, allow_colonize=True)
    assert _spy_demand_planet_ids(scan_off, raid_spy, colony_spy) == {COLONY}  # only the colonizing probe may fly
    assert _spy_demand_planet_ids(replace(scan_off, allow_colonize=False), raid_spy, colony_spy) == set()
    assert _spy_demand_planet_ids(replace(CFG, allow_galaxy_scan=True), raid_spy, colony_spy) == {HUB, COLONY}
    # A flight that is ready always counts.
    ready_scout = [((0, 0, 0, 0.0), replace(RAID_SCOUT, executable_now=True))]
    assert _spy_demand_planet_ids(scan_off, ready_scout, []) == {HUB}


def test_planner_gives_the_last_slot_to_a_raid_while_scouting_is_switched_off() -> None:
    # Three Large transports: a small raid. A large one is first in line for a slot since 2026-11-22
    # and does not wait for the probe at all (tests/unit/planner/test_large_raid_slots.py).
    hub = _planet(HUB, "02:380:12", fleet_base=3, ships={"s2": 3, "s10": 5})
    targets = (_inactive("02:380:15", 4_000_000), _inactive("02:380:05", 0, spied=False))
    state = _state(
        (hub,),
        targets,
        flights=(_flight("02:380:12"), _flight("02:380:12", "Recycle → 02:371:04")),
        slot_limits={HUB: 3},
    )
    reserve_one = replace(CFG, reserved_spy_slots=1, allow_colonize=True)

    scan_off = plan_fleet_and_attack_actions(state, config=reserve_one, now_ts=2000.0)
    assert any(a.kind == "SPY" and "allow_galaxy_scan=false" in a.reason for a in scan_off)
    assert _raids(scan_off)[0].executable_now is True  # 2 of 3 in flight and no probe may fly: the raid goes

    scan_on = plan_fleet_and_attack_actions(state, config=replace(reserve_one, allow_galaxy_scan=True), now_ts=2000.0)
    raid = _raids(scan_on)[0]
    assert raid.executable_now is False and "reserved for Spy probes" in raid.reason


def test_bridge_keeps_the_reserved_slot_only_for_probe_flights_that_may_fly() -> None:
    hub = _planet(HUB, "02:380:12", fleet_base=3, ships={"s2": 20, "s10": 5})
    state = _state((hub,), (), flights=(_flight("02:380:12"), _flight("02:380:12", "Recycle → 02:371:04")))
    raid = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=HUB,
        planet_coords="02:380:12",
        target_name="02:380:15 (Idle15)",
        reason="Inactive raid ~600,000 res (20m RT · 1,800,000 res/h) (ratio 999.0x) [Safe >=1.4x]",
        executable_now=True,
    )
    bridge = SimpleNamespace(observed_fleet_slots_by_pid={HUB: (3, 3)}, observed_fleet_slot_base_offset=0)

    def held(cfg: StrategyConfig, spy: PlannedAction) -> PlannedAction:
        out = apply_fleet_slot_holds(bridge, state, [spy, raid], cfg=cfg)  # type: ignore[arg-type]
        return next(a for a in out if a.kind == "ATTACK")

    reserve_one = replace(CFG, reserved_spy_slots=1, allow_colonize=True)
    assert held(reserve_one, RAID_SCOUT).executable_now is True  # scouting is off: nothing to reserve for
    with_scan = held(replace(reserve_one, allow_galaxy_scan=True), RAID_SCOUT)
    assert with_scan.executable_now is False
    assert "[Hold: Fleet slot reserved for Spy probes (2/3 in flight, 1 reserved)]" in with_scan.reason
    # A free-slot probe for colonizing still flies with `allow_colonize`, so it keeps its slot.
    colony_probe_here = replace(COLONY_PROBE, planet_id=HUB)
    assert held(reserve_one, colony_probe_here).executable_now is False
    assert held(replace(reserve_one, allow_colonize=False), colony_probe_here).executable_now is True


# --- 4. the kept list -------------------------------------------------------------------------


def _harvest(kind: str, res_per_hour: int, *, ready: bool) -> tuple[tuple[int, float, int, float], PlannedAction]:
    action = PlannedAction(
        priority="P2",
        kind=kind,
        planet_id=HUB,
        planet_coords="02:380:12",
        target_name=f"{kind} {res_per_hour}",
        reason=f"{res_per_hour} res/h",
        executable_now=ready,
    )
    return (0 if ready else 1, -float(res_per_hour), 0, 0.0), action


def test_the_best_raids_stay_in_the_plan_when_the_cap_would_cut_them() -> None:
    ready_runs = [_harvest("RECYCLE", 20_000 - i, ready=True) for i in range(14)]
    waiting_raids = [_harvest("ATTACK", rph, ready=False) for rph in (90_000, 230_000, 40_000, 150_000, 5_000)]
    ordered = sorted([*ready_runs, *waiting_raids], key=lambda item: item[0])  # ready first, as the planner sorts

    kept = _keep_harvest_actions(ordered, 12)
    assert [a.kind for a in kept[:12]] == ["RECYCLE"] * 12
    assert [a.target_name for a in kept[12:]] == ["ATTACK 230000", "ATTACK 150000", "ATTACK 90000"]
    assert len(kept) == 12 + _KEPT_RAIDS_BEYOND_CAP
    # Nothing is added when the cap cuts no raid.
    assert len(_keep_harvest_actions(ordered[:10], 12)) == 10
