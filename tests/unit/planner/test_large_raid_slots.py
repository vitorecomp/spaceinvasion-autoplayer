"""Tests for the fleet slot a large raid gets (reading of 2026-11-22).

Until then a raid was last in line for a fleet slot: one slot was kept for Spy probes and one for every
transport, colony ship and stationing flight waiting at the colony. In the 24 hours to 2026-11-22 08:06
UTC a quarter of the raid cargo room was docked, 73% of it on a colony with no free slot, and four
Transmitters with a raid of one million planned waited three hours on the homeworld while the slots that
recycling runs freed went to transports. A large raid that is ready is now first in line; a small raid
keeps its old place.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from backend.combat.raid_fleet import LARGE_RAID_MIN_LOOT, is_large_raid_loot
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.core.raid_slots import (
    EVENT_RUBBLE_HOLD_MARKER,
    LARGE_RAID_HOLD_MARKER,
    LARGE_RAID_NOTE,
    is_large_raid,
    keep_slots_for_large_raids,
)
from backend.planner.heuristics import FLEET_SLOT_LIMITS_KEY, plan_fleet_and_attack_actions
from backend.planner.heuristics._fleet_context import _build_fleet_context
from backend.planner.heuristics._fleet_slots import _SlotReservations
from backend.planner.plan_eval_fleet import hold_labels
from backend.runtime.bridge._ledgers_fleet import apply_fleet_slot_holds

HUB, COLONY = 301, 302
HOME = "02:380:12"
RESEARCH = {"r4": 8, "r5": 8, "r6": 5, "r8": 4, "r9": 4, "r10": 4}
NOW = 200_000.0


def _action(kind: str, *, pid: int = HUB, reason: str = "", ready: bool = True, target: str = "x") -> PlannedAction:
    return PlannedAction(
        priority="P2",
        kind=kind,
        planet_id=pid,
        planet_coords=HOME,
        target_name=target,
        reason=reason or kind.lower(),
        executable_now=ready,
    )


LARGE = _action("ATTACK", reason=f"Spacia raid ~1,000,000 res [Safe >=1.4x] [Fleet: 4x s3] {LARGE_RAID_NOTE}")
SMALL = _action("ATTACK", reason="Spacia raid ~60,000 res [Safe >=1.4x] [Fleet: 2x s2]")


# --- what a large raid is ---------------------------------------------------------------------


def test_a_raid_is_large_when_it_brings_the_floor_and_never_under_100_000() -> None:
    assert LARGE_RAID_MIN_LOOT == 100_000
    floor = 190_700  # a twentieth of the live empire's raid cargo room on 2026-11-21
    assert is_large_raid_loot(1_000_000, floor)  # four Transmitters on a rich Spacia
    assert is_large_raid_loot(190_700, floor) and not is_large_raid_loot(190_699, floor)
    assert not is_large_raid_loot(156_931, floor)  # one Transmitter on a target with less to give
    # A small empire has a small floor, and its raids keep their old place in line.
    assert not is_large_raid_loot(63_000, 9_600) and not is_large_raid_loot(99_999, 9_600)
    assert is_large_raid_loot(100_000, 9_600)
    assert not is_large_raid_loot(0, 0)  # a target with unknown stock: nothing is expected
    assert is_large_raid_loot(10**400, 10**399)  # beyond what a float can hold

    assert is_large_raid(LARGE) and not is_large_raid(SMALL)
    assert not is_large_raid(replace(LARGE, kind="RECYCLE"))  # the note counts on a raid only


# --- the other fleet actions of the colony wait -------------------------------------------------


def test_the_other_fleet_actions_wait_when_the_large_raid_needs_the_last_free_slot() -> None:
    others = [_action(kind) for kind in ("SPY", "TRANSPORT", "STATION", "RECYCLE")] + [SMALL]
    elsewhere = _action("TRANSPORT", pid=COLONY)
    colony_ship, build = _action("COLONIZE"), _action("BUILD")
    plan = [*others, LARGE, elsewhere, colony_ship, build]
    out = keep_slots_for_large_raids(plan, {HUB: 9, COLONY: 5}, {HUB: 10, COLONY: 5})

    assert out[len(others)] == LARGE  # the raid is untouched and still ready
    for held in out[: len(others)]:
        assert held.executable_now is False
        assert f"[Hold: {LARGE_RAID_HOLD_MARKER} (9/10 fleets in flight)]" in held.reason
        assert hold_labels(held.reason) == [LARGE_RAID_HOLD_MARKER]  # one name in plan_eval_samples
    # Another colony, a colony ship, and what is not a fleet, go on.
    assert out[-3:] == [elsewhere, colony_ship, build]


def test_with_a_second_free_slot_only_the_stationing_flight_waits() -> None:
    others = [_action(kind) for kind in ("SPY", "TRANSPORT", "COLONIZE", "RECYCLE")] + [SMALL]
    station = _action("STATION")
    out = keep_slots_for_large_raids([*others, station, LARGE], {HUB: 8}, {HUB: 10})

    assert out[: len(others)] == others  # a slot is left for each of them after the raid took one
    assert out[len(others)].executable_now is False  # it could take the hulls of the raid
    assert LARGE_RAID_HOLD_MARKER in out[len(others)].reason
    # Two large raids ready need both free slots: everything waits but the colony ship.
    second = replace(LARGE, target_name="y")
    both = keep_slots_for_large_raids([*others, LARGE, second], {HUB: 8}, {HUB: 10})
    assert [a.kind for a in both[: len(others)] if a.executable_now] == ["COLONIZE"]
    assert both[-2:] == [LARGE, second]


def test_nothing_waits_for_a_raid_that_is_not_ready_or_not_large() -> None:
    others = [_action(kind) for kind in ("SPY", "TRANSPORT", "STATION", "RECYCLE")]
    waiting_raid = replace(LARGE, executable_now=False)
    assert keep_slots_for_large_raids([*others, waiting_raid], {HUB: 9}, {HUB: 10}) == [*others, waiting_raid]
    assert keep_slots_for_large_raids([*others, SMALL], {HUB: 9}, {HUB: 10}) == [*others, SMALL]
    assert keep_slots_for_large_raids([], {}, {}) == []
    # An action that already waits for something else keeps its own reason.
    held = _action("TRANSPORT", ready=False, reason="transport [Hold: Fleet slots full (10/10 in flight)]")
    assert keep_slots_for_large_raids([held, LARGE], {HUB: 9}, {HUB: 10}) == [held, LARGE]


# --- the planner ------------------------------------------------------------------------------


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


def _flight(name: str = "Recycle → 02:370:03") -> QueueJob:
    return QueueJob(
        category="fleet", name=name, remaining_seconds=600.0, detail="Outbound · 3 Recycler", origin_coords=HOME
    )


def _target(coords: str, total: int, *, spied: bool = True) -> dict[str, object]:
    each = total // 4
    return {
        "coords": coords,
        "owner": f"Idle{coords[-2:]}",
        "planet_name": "Dormant",
        "is_inactive": True,
        "status_color": "yellow",
        "last_scanned_ts": NOW - 5.0,
        "last_spied_ts": NOW - 5.0 if spied else 0.0,
        "resources": {"pig_iron": each, "metal": each, "kryptonite": each, "spice": each} if spied else {},
    }


CFG = StrategyConfig(
    planner_mode="priority",
    allow_multi_planet=True,
    allow_raids=True,
    allow_galaxy_scan=True,
    allow_colonize=False,
    allow_transport=False,
    allow_shipyard=False,
    reserved_spy_slots=1,
    colony_escape_reserved_slots=0,
)
# A rich target with a fresh spy report, and one that still needs a probe: the colony has a probe to send.
TARGETS = (_target("02:380:15", 40_000_000), _target("02:380:05", 0, spied=False))


def _state(ships: dict[str, int], flights: int) -> GameState:
    hub = _planet(HUB, HOME, fleet_base=3, ships=ships)
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=NOW,
        planets=(hub,),
        active_planet_id=HUB,
        researches=dict(RESEARCH),
        raid_targets=TARGETS,
        active_queues=tuple(_flight() for _ in range(flights)),
        raid_stats={FLEET_SLOT_LIMITS_KEY: {str(HUB): 3}},
    )


def _plan(ships: dict[str, int], flights: int) -> tuple[PlannedAction, list[PlannedAction]]:
    actions = plan_fleet_and_attack_actions(_state(ships, flights), config=CFG, now_ts=NOW)
    raid = next(a for a in actions if a.kind == "ATTACK")
    return raid, [a for a in actions if a.kind == "SPY"]


def test_four_transmitters_take_the_last_slot_and_the_probe_waits() -> None:
    raid, probes = _plan({"s3": 4, "s10": 5}, flights=2)  # 2 of 3 slots in flight

    assert raid.executable_now and LARGE_RAID_NOTE in raid.reason
    assert "reserved for Spy probes" not in raid.reason
    assert probes and all(p.executable_now is False for p in probes)
    assert any(f"[Hold: {LARGE_RAID_HOLD_MARKER} (2/3 fleets in flight)]" in p.reason for p in probes)


def test_two_large_transports_keep_their_old_place_behind_the_probe() -> None:
    raid, probes = _plan({"s2": 2, "s10": 5}, flights=2)  # 60,000 of cargo room

    assert raid.executable_now is False and LARGE_RAID_NOTE not in raid.reason
    assert "[Hold: Fleet slot reserved for Spy probes (2/3 in flight, 1 reserved)]" in raid.reason
    assert any(p.executable_now for p in probes)


def test_a_large_raid_still_waits_when_every_slot_is_in_flight() -> None:
    raid, probes = _plan({"s3": 4, "s10": 5}, flights=3)

    assert raid.executable_now is False and "[Hold: Fleet slots full (3/3 in flight)]" in raid.reason
    assert all(LARGE_RAID_HOLD_MARKER not in p.reason for p in probes)  # nothing waits for a raid that cannot leave


def test_with_two_free_slots_the_raid_and_the_probe_both_leave() -> None:
    raid, probes = _plan({"s3": 4, "s10": 5}, flights=1)

    assert raid.executable_now and LARGE_RAID_NOTE in raid.reason
    assert any(p.executable_now for p in probes)


def test_the_planner_keeps_no_slot_from_a_large_raid_for_transports_or_stationing() -> None:
    state = _state({"s3": 4}, flights=1)
    ctx = _build_fleet_context(state, state.planets[0], CFG, scanned_systems=None, now_ts=NOW, raid_stats=None)
    assert ctx is not None
    # Two transports and a stationing flight wait at the colony: until 2026-11-22 they kept all three slots.
    slots = _SlotReservations(0, False, set(), {HUB: 2}, {}, {HUB: 1})

    assert slots.gate_non_spy_slot(ctx, LARGE) == LARGE
    held = slots.gate_non_spy_slot(ctx, SMALL)
    assert held.executable_now is False and "reserved for Transport" in held.reason

    # A colony ship still comes first: with 1 of 3 slots in flight, two colony ships keep both free slots.
    colonizing = _SlotReservations(0, False, set(), {}, {HUB: 2}, {})
    behind_colony_ships = colonizing.gate_non_spy_slot(ctx, LARGE)
    assert behind_colony_ships.executable_now is False
    assert "[Hold: Fleet slot reserved for Colony ship (1/3 in flight, 2 reserved)]" in behind_colony_ships.reason
    assert _SlotReservations(0, False, set(), {}, {HUB: 1}, {}).gate_non_spy_slot(ctx, LARGE) == LARGE  # one is left


# --- the bridge -------------------------------------------------------------------------------


def _bridge_holds(actions: list[PlannedAction], *, flights: int, spy_slots: int) -> dict[str, PlannedAction]:
    state = _state({"s3": 4, "s1": 6, "s10": 5, "s11": 40}, flights)
    bridge = SimpleNamespace(observed_fleet_slots_by_pid={HUB: (3, 3)}, observed_fleet_slot_base_offset=0)
    cfg = replace(CFG, reserved_spy_slots=spy_slots, allow_transport=True)
    out = apply_fleet_slot_holds(bridge, state, actions, cfg=cfg)  # type: ignore[arg-type]
    return {a.kind if a.kind != "ATTACK" else ("LARGE" if is_large_raid(a) else "SMALL"): a for a in out}


def test_the_bridge_lets_a_large_raid_take_the_slot_kept_for_probes() -> None:
    spy = replace(_action("SPY", reason="Send Spy probe (s10) to scout Spacia 02:382:07 before raiding"), priority="P1")
    out = _bridge_holds([spy, _action("RECYCLE"), SMALL, LARGE], flights=2, spy_slots=1)

    assert out["LARGE"] == LARGE
    assert out["SPY"].executable_now is False and LARGE_RAID_HOLD_MARKER in out["SPY"].reason
    # A small raid and a recycling run stay behind the probe, as before.
    assert "reserved for Spy probes" in out["SMALL"].reason and "reserved for Spy probes" in out["RECYCLE"].reason


def test_the_bridge_lets_a_large_raid_leave_before_a_waiting_transport() -> None:
    transport = _action("TRANSPORT", reason="Transport 90,000 Metal to P302")
    out = _bridge_holds([transport, _action("RECYCLE"), LARGE], flights=2, spy_slots=0)

    assert (
        out["LARGE"] == LARGE
    )  # until 2026-11-22: [Hold: Fleet slot reserved for Transport (2/3 in flight, 1 reserved)]
    assert out["TRANSPORT"].executable_now is False
    assert f"[Hold: {LARGE_RAID_HOLD_MARKER} (2/3 fleets in flight)]" in out["TRANSPORT"].reason
    assert out["RECYCLE"].executable_now is False

    # With two slots free the transport leaves as well; a stationing flight waits for the raid.
    roomy = _bridge_holds([transport, _action("STATION"), LARGE], flights=1, spy_slots=0)
    assert roomy["LARGE"] == LARGE and roomy["TRANSPORT"] == transport
    assert roomy["STATION"].executable_now is False and LARGE_RAID_HOLD_MARKER in roomy["STATION"].reason


def test_the_bridge_holds_a_large_raid_when_every_slot_is_in_flight() -> None:
    transport = _action("TRANSPORT", reason="Transport 90,000 Metal to P302")
    out = _bridge_holds([transport, LARGE], flights=3, spy_slots=0)

    assert out["LARGE"].executable_now is False and "[Hold: Fleet slots full (3/3 in flight)]" in out["LARGE"].reason
    assert LARGE_RAID_HOLD_MARKER not in out["TRANSPORT"].reason


def test_the_bridge_keeps_the_slot_of_a_colony_ship_from_a_large_raid() -> None:
    colony_ship = replace(_action("COLONIZE", reason="Colonize 02:383:09"), priority="P1")
    state = _state({"s3": 4, "s8": 1}, flights=2)
    bridge = SimpleNamespace(observed_fleet_slots_by_pid={HUB: (3, 3)}, observed_fleet_slot_base_offset=0)
    cfg = replace(CFG, reserved_spy_slots=0, allow_colonize=True)
    out = apply_fleet_slot_holds(bridge, state, [colony_ship, LARGE], cfg=cfg)  # type: ignore[arg-type]

    assert out[0] == colony_ship  # it leaves, and does not wait for the raid
    assert out[1].executable_now is False
    assert "[Hold: Fleet slot reserved for Colony ship (2/3 in flight, 1 reserved)]" in out[1].reason


def test_the_bridge_does_not_hold_colony_escape_reserve_station_for_large_raid() -> None:
    reserve_st = replace(
        _action("STATION", reason="Station 25x s3 to 02:379:04 [Colony escape reserve]"), priority="P1"
    )
    regular_st = _action("STATION", reason="Station 5x s3 to 02:381:04")
    # 1/3 in flight (2 free): regular STATION waits for [Large raid], while reserve STATION stays ready.
    out_two_free = apply_fleet_slot_holds(
        SimpleNamespace(observed_fleet_slots_by_pid={HUB: (3, 3)}, observed_fleet_slot_base_offset=0),  # type: ignore[arg-type]
        _state({"s3": 30}, flights=1),
        [reserve_st, regular_st, LARGE],
        cfg=replace(CFG, reserved_spy_slots=0),
    )
    assert out_two_free[0].executable_now is True
    assert out_two_free[1].executable_now is False and LARGE_RAID_HOLD_MARKER in out_two_free[1].reason
    assert out_two_free[2] == LARGE

    # 2/3 in flight (1 free): reserve STATION still stays ready alongside [Large raid], unlike regular stationing.
    out_one_free = apply_fleet_slot_holds(
        SimpleNamespace(observed_fleet_slots_by_pid={HUB: (3, 3)}, observed_fleet_slot_base_offset=0),  # type: ignore[arg-type]
        _state({"s3": 30}, flights=2),
        [reserve_st, LARGE],
        cfg=replace(CFG, reserved_spy_slots=0),
    )
    assert out_one_free[0].executable_now is True

    # Emergency ALIEN_ATTACK intercept still claims the last slot ahead of reserve STATION.
    alien = replace(_action("ALIEN_ATTACK", reason="Intercept alien wave"), priority="P0")
    out_alien = apply_fleet_slot_holds(
        SimpleNamespace(observed_fleet_slots_by_pid={HUB: (3, 3)}, observed_fleet_slot_base_offset=0),  # type: ignore[arg-type]
        _state({"s3": 30}, flights=2),
        [reserve_st, alien],
        cfg=replace(CFG, reserved_spy_slots=0),
    )
    assert out_alien[0].executable_now is False and LARGE_RAID_HOLD_MARKER in out_alien[0].reason
    assert out_alien[1].executable_now is True

    # Ready high-value RECYCLE at an own-planet field holds reserve STATION at 1 free slot; non-own >=R_hi does not.
    st_own = _state({"s3": 30, "s11": 80}, flights=2)
    own_hi_rec = _action(
        "RECYCLE",
        target=f"Rubble -> {HOME}",
        reason=f"Harvest ~2,000,000 rubble at {HOME} with 80 Recycler(s) (1h 0m RT · 2,000,000 res/h)",
    )
    off_hi_rec = _action(
        "RECYCLE",
        target="Rubble -> 02:385:09",
        reason="Harvest ~2,000,000 rubble at 02:385:09 with 80 Recycler(s) (1h 0m RT · 2,000,000 res/h)",
    )
    out_own = keep_slots_for_large_raids(
        [reserve_st, own_hi_rec], {HUB: 2}, {HUB: 3}, state=st_own, recycle_floor_rph=200_000.0
    )
    assert out_own[0].executable_now is False and EVENT_RUBBLE_HOLD_MARKER in out_own[0].reason
    assert out_own[1].executable_now is True
    out_own_two = keep_slots_for_large_raids(
        [reserve_st, own_hi_rec], {HUB: 1}, {HUB: 3}, state=st_own, recycle_floor_rph=200_000.0
    )
    assert out_own_two[0].executable_now is True and out_own_two[1].executable_now is True
    out_off = keep_slots_for_large_raids(
        [reserve_st, off_hi_rec], {HUB: 2}, {HUB: 3}, state=st_own, recycle_floor_rph=200_000.0
    )
    assert out_off[0].executable_now is True and out_off[1].executable_now is True

    # P2 pure-cargo helper `[Colony escape reserve]` STATION still yields to [Large raid].
    p2_cargo_st = replace(
        _action("STATION", reason="Station 53x s3 (+53 cargo s3) [Colony escape reserve]"), priority="P2"
    )
    out_p2 = keep_slots_for_large_raids([p2_cargo_st, LARGE], {HUB: 1}, {HUB: 3}, state=st_own)
    assert out_p2[0].executable_now is False and LARGE_RAID_HOLD_MARKER in out_p2[0].reason
