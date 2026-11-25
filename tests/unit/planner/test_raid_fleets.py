"""Tests for the hulls a raid takes (fleet review of 2026-11-21, item 3).

Until then a raid took every raid hull docked at its origin. Slow hulls slowed the whole fleet, one raid
on a small target emptied the colony of the cargo ships the next raid needed, and the planner counted
the same docked hulls for every target. Recyclers never fly a raid (operator's rule).
"""

from __future__ import annotations

from backend.combat.raid_fleet import lootable_resources, select_raid_fleet
from backend.combat.simulator import CombatReport
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.raid_ships import (
    RAID_HULL_KEYS,
    format_raid_fleet_note,
    parse_raid_fleet_note,
    raid_hulls_docked,
    raid_hulls_to_send,
)
from backend.planner.heuristics import plan_fleet_and_attack_actions
from backend.planner.heuristics._fleet_target_stock import own_raids_by_target, stock_after_own_raids
from backend.session.executor._missions_helpers import select_attack_ships

HUB, COLONY = 301, 302
# Engine levels of the live empire on 2026-11-21: Small transport 5,400, Large 9,000, Transmitter 12,600.
RESEARCH = {"r4": 8, "r5": 8, "r6": 5, "r8": 4, "r9": 4, "r10": 4}
HOME, FAR = "02:380:12", "02:286:15"


def _report(total: int, *, fleet: dict[str, int] | None = None) -> CombatReport:
    each = total // 4
    return CombatReport(target_coords=FAR, resources=Resources(each, each, each, each), fleet=dict(fleet or {}))


def _pick(docked: dict[str, int], report: CombatReport) -> dict[str, int]:
    return select_raid_fleet(docked, report, HOME, FAR, researches=RESEARCH)


# --- raid hulls and the fleet note ------------------------------------------------------------


def test_recyclers_are_not_raid_hulls_and_no_note_can_send_one() -> None:
    assert "s11" not in RAID_HULL_KEYS
    assert raid_hulls_docked({"s11": 500, "s2": 3, "s10": 9, "s8": 1}) == {"s2": 3}
    assert raid_hulls_docked(None) == {} and raid_hulls_docked({"s2": "x", "s3": -1}) == {}

    note = format_raid_fleet_note({"s3": 2, "s2": 24, "s11": 400})
    assert note == "[Fleet: 24x s2, 2x s3]"
    assert format_raid_fleet_note({"s11": 400}) == ""
    assert parse_raid_fleet_note(f"Spacia raid ~1,220,000 res [Safe >=1.4x] {note}") == {"s2": 24, "s3": 2}
    assert parse_raid_fleet_note("raid [Fleet: 400x s11, 2x s3]") == {"s3": 2}
    assert parse_raid_fleet_note("API attack command") == {} and parse_raid_fleet_note(None) == {}

    docked = {"s2": 5, "s3": 1, "s4": 9, "s11": 300}
    assert raid_hulls_to_send(docked, None) == {"s4": 9, "s2": 5, "s3": 1}  # no note: every raid hull, as before
    assert raid_hulls_to_send(docked, {"s2": 8, "s3": 1}) == {"s2": 5, "s3": 1}  # never more than is docked
    assert raid_hulls_to_send(docked, {"s1": 4}) == {}  # the planned hulls left: nothing else is sent instead


def test_executor_sends_the_fleet_of_the_note_or_every_raid_hull() -> None:
    planet = _planet(HUB, HOME, {"s2": 24, "s3": 2, "s4": 50, "s11": 400})
    assert select_attack_ships(planet) == {"s4": 50, "s2": 24, "s3": 2}
    assert select_attack_ships(planet, parse_raid_fleet_note("raid [Fleet: 24x s2, 2x s3]")) == {"s2": 24, "s3": 2}
    assert select_attack_ships(planet, parse_raid_fleet_note("raid [Fleet: 30x s2, 9x s11]")) == {"s2": 24}
    assert select_attack_ships(None) == {}


# --- the fleet of one raid --------------------------------------------------------------------


def test_a_rich_undefended_target_gets_the_cargo_hulls_that_raise_the_yield() -> None:
    docked = {"s1": 12, "s2": 24, "s3": 2, "s4": 50, "s6": 12, "s11": 400}
    rich = _report(40_000_000)
    assert lootable_resources(rich) == 20_000_000
    # Small transports would add 72,000 of room (6%) and make the trip 29% longer; combat hulls carry
    # next to nothing; Recyclers never raid.
    assert _pick(docked, rich) == {"s2": 24, "s3": 2}
    # Small transports alone are still a raid fleet.
    assert _pick({"s1": 12, "s4": 50}, rich) == {"s1": 12}
    # No cargo hull docked: the combat hulls stay home.
    assert _pick({"s4": 50, "s6": 12, "s11": 400}, rich) == {}


def test_a_small_target_takes_only_the_hulls_its_loot_needs() -> None:
    docked = {"s2": 24, "s3": 1}
    assert _pick(docked, _report(200_000)) == {"s3": 1}  # 100,000 of loot: one Transmitter, the fastest hull
    assert _pick(docked, _report(300_000)) == {"s3": 1}  # 150,000 of loot still fits
    # Large transports make the trip 18% longer (the time falls with the square root of the speed).
    # 280,000 of loot: the Transmitter leaves 30,000 behind, which is not worth it.
    assert _pick(docked, _report(560_000)) == {"s3": 1}
    # 300,000 of loot: two Large transports bring the 50,000 the Transmitter would leave, 20% more.
    assert _pick(docked, _report(600_000)) == {"s2": 2, "s3": 1}
    # 600,000 of loot: twelve Large transports more than double the haul.
    assert _pick(docked, _report(1_200_000)) == {"s2": 12, "s3": 1}
    assert _pick({"s2": 24}, _report(200_000)) == {"s2": 4}  # 4 x 30,000 for 100,000


def test_absurd_stock_and_hull_counts_do_not_overflow() -> None:
    huge = 10**400  # beyond what a float can hold
    report = CombatReport(target_coords=FAR, resources=Resources(huge, huge, huge, huge))
    assert lootable_resources(report) == 2 * huge
    assert _pick({"s2": 24, "s3": 2}, report) == {"s2": 24, "s3": 2}
    assert _pick({"s2": huge, "s3": huge}, report)  # the hull count is capped and a fleet is still chosen


def test_a_defended_or_unscouted_target_gets_every_raid_hull_as_before() -> None:
    docked = {"s1": 12, "s2": 24, "s3": 2, "s4": 50, "s11": 400}
    every_raid_hull = {"s4": 50, "s1": 12, "s2": 24, "s3": 2}
    assert _pick(docked, _report(40_000_000, fleet={"s4": 10})) == every_raid_hull
    assert _pick(docked, _report(0)) == every_raid_hull


# --- the planner: every docked hull is counted once -------------------------------------------


def _planet(pid: int, coords: str, ships: dict[str, int], *, fleet_base: int = 6) -> PlanetState:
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


def _inactive(coords: str, total: int) -> dict[str, object]:
    each = total // 4
    return {
        "coords": coords,
        "owner": f"Idle{coords[-2:]}",
        "planet_name": "Dormant",
        "is_inactive": True,
        "status_color": "yellow",
        "last_scanned_ts": 1995.0,
        "last_spied_ts": 1995.0,
        "resources": {"pig_iron": each, "metal": each, "kryptonite": each, "spice": each},
    }


def _raids(
    planets: tuple[PlanetState, ...],
    targets: tuple[dict[str, object], ...],
    *,
    history: tuple[dict[str, object], ...] = (),
) -> dict[str, PlannedAction]:
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=2000.0,
        planets=planets,
        active_planet_id=planets[0].planet_id,
        researches=dict(RESEARCH),
        raid_targets=targets,
        raid_stats={"history": list(history)},
    )
    cfg = StrategyConfig(
        planner_mode="priority",
        allow_multi_planet=True,
        allow_raids=True,
        allow_galaxy_scan=False,
        allow_colonize=False,
        allow_transport=False,
        allow_shipyard=False,
        reserved_spy_slots=0,
    )
    actions = plan_fleet_and_attack_actions(state, config=cfg, now_ts=2000.0)
    return {a.target_name.split(" ")[0]: a for a in actions if a.kind == "ATTACK"}


def test_one_colony_raids_several_small_targets_with_different_hulls() -> None:
    hub = _planet(HUB, HOME, {"s2": 20, "s4": 30, "s11": 200})
    raids = _raids((hub,), (_inactive("02:380:15", 240_000), _inactive("02:381:03", 180_000)))

    near, next_door = raids["02:380:15"], raids["02:381:03"]
    assert near.executable_now and next_door.executable_now
    assert parse_raid_fleet_note(near.reason) == {"s2": 4}  # 120,000 of loot
    assert parse_raid_fleet_note(next_door.reason) == {"s2": 3}  # 90,000 of loot
    assert "s4" not in near.reason and "s11" not in near.reason


def test_a_raid_is_never_planned_on_hulls_a_better_raid_already_took() -> None:
    hub = _planet(HUB, HOME, {"s2": 20, "s4": 30})  # 600,000 of cargo room
    raids = _raids((hub,), (_inactive("02:380:15", 40_000_000), _inactive("02:381:03", 20_000_000)))

    first, second = raids["02:380:15"], raids["02:381:03"]
    assert first.executable_now and parse_raid_fleet_note(first.reason) == {"s2": 20}
    assert "~600,000 res" in first.reason
    # The second target stays in the plan, on hold: its fleet is shown, but those hulls fly the first raid.
    assert second.executable_now is False
    assert "[Hold: its hulls fly a better raid this cycle]" in second.reason


def test_two_colonies_share_the_targets_by_yield() -> None:
    hub = _planet(HUB, HOME, {"s2": 20})
    colony = _planet(COLONY, "02:390:08", {"s2": 2})
    raids = _raids((hub, colony), (_inactive("02:380:15", 40_000_000), _inactive("02:390:11", 20_000_000)))

    assert raids["02:380:15"].planet_id == HUB and raids["02:380:15"].executable_now
    assert raids["02:390:11"].planet_id == COLONY and raids["02:390:11"].executable_now
    assert parse_raid_fleet_note(raids["02:390:11"].reason) == {"s2": 2}


# --- the stock a target has left, and the three attacks a Spacia allows -------------------------


def _raid_row(coords: str, ts: float, hulls: str, *, exempt: bool = False, **loot: int) -> dict[str, object]:
    return {
        "target_coords": coords,
        "attacked_ts": ts,
        "is_exempt": exempt,
        "outcome": f"Dispatched attack ({hulls}) to [{coords}] from [{HOME}].",
        "loot": {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0, **loot},
    }


def test_a_target_is_priced_on_the_stock_left_after_own_raids_since_its_spy_report() -> None:
    stock = Resources(400_000, 400_000, 400_000, 400_000)
    rows = (
        _raid_row("02:380:15", 900.0, "4x s2", metal=50_000),  # before the spy report: already in it
        _raid_row("2:380:15", 1500.0, "10x s2", metal=100_000, spice=200_000),  # battle report matched: its loot
        _raid_row("02:380:15", 1800.0, "2x s2"),  # still in flight: 60,000 of room, quarter-split (15k each)
        _raid_row("02:381:03", 1900.0, "9x s2", metal=1),  # another target
    )
    raids = own_raids_by_target([{"history": list(rows)}])
    assert [r.launched_ts for r in raids["02:380:15"]] == [900.0, 1500.0, 1800.0]

    left = stock_after_own_raids(stock, "02:380:15", 1000.0, raids["02:380:15"])
    assert left == Resources(385_000, 285_000, 385_000, 185_000)
    assert stock_after_own_raids(stock, "02:380:15", 0.0, raids["02:380:15"]) == stock  # never spied: no estimate
    assert stock_after_own_raids(stock, "02:399:01", 1000.0, ()) == stock


def test_the_second_raid_of_a_day_is_sized_for_what_the_first_left() -> None:
    hub = _planet(HUB, HOME, {"s2": 20})
    target = _inactive("02:380:15", 480_000)  # spied at 1995: 240,000 of loot
    fresh = _raids((hub,), (target,))["02:380:15"]
    assert parse_raid_fleet_note(fresh.reason) == {"s2": 8} and "~240,000 res" in fresh.reason

    in_flight = (_raid_row("02:380:15", 1998.0, "8x s2", exempt=True),)  # launched after the spy report
    again = _raids((hub,), (target,), history=in_flight)["02:380:15"]
    assert parse_raid_fleet_note(again.reason) == {"s2": 4} and "~120,000 res" in again.reason


def test_a_target_emptied_by_own_raids_is_not_mistaken_for_an_unscouted_one() -> None:
    hub = _planet(HUB, HOME, {"s2": 20, "s4": 30})
    target = _inactive("02:380:15", 480_000)
    # The battle report brought more than the spy report showed (the stock had grown): nothing known is left.
    emptied = (
        _raid_row("02:380:15", 1998.0, "20x s2", pig_iron=200_000, metal=200_000, kryptonite=200_000, spice=200_000),
    )
    assert _raids((hub,), (target,), history=emptied) == {}
    # A target that was never scouted still gets every raid hull, as before.
    unscouted = {**target, "resources": {}, "last_spied_ts": 0.0, "has_spy_intel": True}
    blind = _raids((hub,), (unscouted,))["02:380:15"]
    assert parse_raid_fleet_note(blind.reason) == {"s4": 30, "s2": 20}


def test_a_spacia_is_planned_for_three_attacks_in_24_hours_and_no_more() -> None:
    hub = _planet(HUB, HOME, {"s2": 20})
    spacia = {**_inactive("02:380:15", 40_000_000), "owner": "Spacia", "is_spacia": True}
    two = tuple(_raid_row("02:380:15", 1000.0 + i, "1x s2", metal=30_000) for i in range(2))
    assert "02:380:15" in _raids((hub,), (spacia,), history=two)

    three = (*two, _raid_row("02:380:15", 1500.0, "1x s2", metal=30_000))
    assert "02:380:15" not in _raids((hub,), (spacia,), history=three)
    # Rows written before 2026-11-21 marked Spacia raids exempt: they count all the same.
    old_rows = tuple({**row, "is_exempt": True} for row in three)
    assert "02:380:15" not in _raids((hub,), (spacia,), history=old_rows)

    # An inactive player with the same history stays a target: the limit does not apply to it.
    idle = _inactive("02:380:15", 40_000_000)
    exempt_rows = tuple({**row, "is_exempt": True} for row in three)
    assert "02:380:15" in _raids((hub,), (idle,), history=exempt_rows)
