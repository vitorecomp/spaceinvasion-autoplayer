"""Tests for the smallest raid a target with an attack cap gets (fleet review of 2026-11-21, follow-up).

A Spacia and an active player take three attacks in 24 hours. On 2026-11-21 seven rich Spacia allowed
21 attacks, and eleven of them were flown by two to four Large transports or a few Small ones:
798,000 of cargo room on planets that held 3 to 32 million, while the fleets that fill an attack came
home to targets with no attack left. A raid on such a target is large when it carries a twentieth of
the empire's raid cargo room, or everything there is to take. A small raid may only be the first
attack on a target in 24 hours, so two of the three attacks stay for a large fleet. An inactive player
has no cap and is raided as before.
"""

from __future__ import annotations

from backend.combat.raid_fleet import (
    CAPPED_TARGET_CARGO_DIVISOR,
    capped_target_cargo_floor,
    too_small_for_capped_target,
)
from backend.combat.simulator import CombatReport
from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
    TutorialStatus,
    TutorialTask,
)
from backend.core.raid_ships import parse_raid_fleet_note
from backend.planner.heuristics import plan_fleet_and_attack_actions
from backend.planner.plan_eval_fleet import hold_labels

HUB, COLONY = 301, 302
RESEARCH = {"r4": 8, "r5": 8, "r6": 5, "r8": 4, "r9": 4, "r10": 4}
HOME, OUTPOST, FAR = "02:380:12", "02:381:05", "02:331:07"
NOW = 200_000.0  # the time of the plan; every target was spied five seconds before
HOLD = "fleet too small for a target attacked in the last day"


def _report(total: int, *, fleet: dict[str, int] | None = None) -> CombatReport:
    each = total // 4
    return CombatReport(target_coords=FAR, resources=Resources(each, each, each, each), fleet=dict(fleet or {}))


# --- the rule ---------------------------------------------------------------------------------


def test_the_floor_is_a_twentieth_of_the_raid_cargo_room_the_empire_owns() -> None:
    assert CAPPED_TARGET_CARGO_DIVISOR == 20
    # Live empire on 2026-11-21: 54 Small and 58 Large transports and 7 Transmitters.
    assert capped_target_cargo_floor(54 * 6_000 + 58 * 30_000 + 7 * 250_000) == 190_700
    assert capped_target_cargo_floor(6_000) == 300  # one Small transport: no raid is ever held
    assert capped_target_cargo_floor(0) == 0 and capped_target_cargo_floor(-5) == 0
    assert capped_target_cargo_floor(10**400) == 10**400 // 20  # beyond what a float can hold


def test_a_raid_is_too_small_when_it_neither_reaches_the_floor_nor_takes_everything() -> None:
    rich = _report(20_225_548)  # 10.1 million to take
    assert too_small_for_capped_target({"s2": 2}, rich, 190_700)  # 60,000 of room
    assert too_small_for_capped_target({"s2": 4}, rich, 190_700)  # 120,000
    assert too_small_for_capped_target({"s1": 7}, rich, 190_700)  # 42,000
    assert not too_small_for_capped_target({"s2": 7}, rich, 190_700)  # 210,000 reaches the floor
    assert not too_small_for_capped_target({"s3": 1}, rich, 190_700)  # one Transmitter: 250,000

    # A fleet that takes everything is never too small, however little there is.
    assert not too_small_for_capped_target({"s2": 2}, _report(120_000), 190_700)  # 60,000 to take
    assert too_small_for_capped_target({"s2": 2}, _report(120_008), 190_700)  # 60,004 to take
    # An unknown stock, and an empire without a floor, hold nothing.
    assert not too_small_for_capped_target({"s1": 1}, _report(0), 190_700)
    assert not too_small_for_capped_target({"s1": 1}, rich, 0)
    assert not too_small_for_capped_target({"s1": 1}, rich, -1)
    # Combat hulls sent against a defended target count with the little room they have.
    assert too_small_for_capped_target({"s4": 50, "s2": 2}, _report(20_000_000, fleet={"s4": 5}), 190_700)


# --- the planner ------------------------------------------------------------------------------


def _planet(pid: int, coords: str, ships: dict[str, int]) -> PlanetState:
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
        buildings={"b1": 12, "b2": 10, "b3": 12, "b4": 10, "b5": 12, "b7": 6, "b9": 6, "b10": 6},
        ships=dict(ships),
    )


def _target(coords: str, total: int, *, spacia: bool) -> dict[str, object]:
    each = total // 4
    return {
        "coords": coords,
        "owner": "Spacia" if spacia else f"Idle{coords[-2:]}",
        "planet_name": "Spacia" if spacia else "Dormant",
        "is_inactive": True,
        "is_spacia": spacia,
        "status_color": "yellow",  # the galaxy view shows a Spacia in the colour of an inactive player
        "last_scanned_ts": NOW - 5.0,
        "last_spied_ts": NOW - 5.0,
        "resources": {"pig_iron": each, "metal": each, "kryptonite": each, "spice": each},
    }


def _away(origin: str, detail: str) -> QueueJob:
    return QueueJob(
        category="fleet",
        name="Transport → [02:379:05] P999",
        remaining_seconds=3600.0,
        origin_coords=origin,
        detail=f"Outbound · {detail}",
    )


# 28 Large transports and 7 Transmitters of the hub are out: 2,590,000 of raid cargo room in flight.
HUB_FLEET_AWAY = (_away(HOME, "28 Large transport"), _away(HOME, "7 Transmitter"))


def _attacked(coords: str, hours_ago: float, hulls: str = "3x s3") -> dict[str, object]:
    """Return the history row of an own raid on `coords`, launched `hours_ago` before the plan."""
    return {
        "target_coords": coords,
        "attacked_ts": NOW - hours_ago * 3600.0,
        "is_exempt": False,
        "outcome": f"Dispatched attack ({hulls}) to [{coords}] from [{HOME}].",
        "loot": {"pig_iron": 1, "metal": 0, "kryptonite": 0, "spice": 0},
    }


def _raids(
    planets: tuple[PlanetState, ...],
    targets: tuple[dict[str, object], ...],
    *,
    in_flight: tuple[QueueJob, ...] = (),
    history: tuple[dict[str, object], ...] = (),
    tutorial: TutorialStatus | None = None,
) -> dict[str, PlannedAction]:
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=NOW,
        planets=planets,
        active_planet_id=planets[0].planet_id,
        researches=dict(RESEARCH),
        raid_targets=targets,
        raid_stats={"history": list(history), "spacia_refill_rph_by_coords": {FAR: 2_000_000.0}},
        active_queues=in_flight,
        tutorial=tutorial,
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
    actions = plan_fleet_and_attack_actions(state, config=cfg, now_ts=NOW)
    return {a.target_name.split(" ")[0]: a for a in actions if a.kind == "ATTACK"}


def test_two_large_transports_do_not_spend_the_second_attack_of_a_rich_spacia() -> None:
    hub = _planet(HUB, HOME, {"s11": 40})
    outpost = _planet(COLONY, OUTPOST, {"s2": 2})
    rich = (_target(FAR, 20_225_548, spacia=True),)
    raids = _raids((hub, outpost), rich, in_flight=HUB_FLEET_AWAY, history=(_attacked(FAR, 4.0),))

    raid = raids[FAR]
    assert raid.executable_now is False and raid.planet_id == COLONY
    # A twentieth of 2,590,000 in flight and 60,000 docked.
    assert f"[Hold: {HOLD} (60,000 of 132,500 cargo room)]" in raid.reason
    assert parse_raid_fleet_note(raid.reason) == {"s2": 2}  # the fleet it would be, for the operator
    assert hold_labels(raid.reason) == [HOLD]  # counted under one name in plan_eval_samples

    # The third attack is kept for a large fleet all the same.
    twice = (_attacked(FAR, 9.0), _attacked(FAR, 4.0))
    assert _raids((hub, outpost), rich, in_flight=HUB_FLEET_AWAY, history=twice)[FAR].executable_now is False


def test_a_small_fleet_may_fly_the_first_attack_in_24_hours() -> None:
    hub = _planet(HUB, HOME, {"s11": 40})
    outpost = _planet(COLONY, OUTPOST, {"s2": 2})
    rich = (_target(FAR, 20_225_548, spacia=True),)

    # Nobody attacked the target for a day: its three attacks are unused, and two stay for a large fleet.
    fresh = _raids((hub, outpost), rich, in_flight=HUB_FLEET_AWAY)[FAR]
    assert fresh.executable_now and parse_raid_fleet_note(fresh.reason) == {"s2": 2}
    assert "[Hold:" not in fresh.reason
    # An attack of 25 hours ago is over; one of 23 hours ago still counts.
    old = _raids((hub, outpost), rich, in_flight=HUB_FLEET_AWAY, history=(_attacked(FAR, 25.0),))[FAR]
    assert old.executable_now
    recent = _raids((hub, outpost), rich, in_flight=HUB_FLEET_AWAY, history=(_attacked(FAR, 23.0),))[FAR]
    assert recent.executable_now is False and HOLD in recent.reason
    # An attack on another target does not count.
    other = _raids((hub, outpost), rich, in_flight=HUB_FLEET_AWAY, history=(_attacked("02:339:07", 1.0),))[FAR]
    assert other.executable_now


def test_the_same_fleet_raids_an_inactive_player_because_that_target_has_no_cap() -> None:
    hub = _planet(HUB, HOME, {"s11": 40})
    outpost = _planet(COLONY, OUTPOST, {"s2": 2})
    idle = (_target(FAR, 20_225_548, spacia=False),)
    earlier = tuple({**_attacked(FAR, hours), "is_exempt": True} for hours in (9.0, 4.0, 1.0))
    raids = _raids((hub, outpost), idle, in_flight=HUB_FLEET_AWAY, history=earlier)

    assert raids[FAR].executable_now and parse_raid_fleet_note(raids[FAR].reason) == {"s2": 2}
    assert "[Hold:" not in raids[FAR].reason


def test_a_small_fleet_still_raids_a_spacia_it_can_empty() -> None:
    hub = _planet(HUB, HOME, {"s11": 40})
    outpost = _planet(COLONY, OUTPOST, {"s2": 2})
    small = (_target(FAR, 120_000, spacia=True),)
    raids = _raids((hub, outpost), small, in_flight=HUB_FLEET_AWAY, history=(_attacked(FAR, 30.0),))
    assert raids[FAR].executable_now and "~60,000 res" in raids[FAR].reason

    # It may be the second or third attack of the day as well: a large fleet would bring no more.
    again = _raids((hub, outpost), small, in_flight=HUB_FLEET_AWAY, history=(_attacked(FAR, 9.0), _attacked(FAR, 4.0)))
    assert again[FAR].executable_now and parse_raid_fleet_note(again[FAR].reason) == {"s2": 2}


def test_a_fleet_that_reaches_the_floor_raids_the_rich_spacia() -> None:
    hub = _planet(HUB, HOME, {"s11": 40})
    outpost = _planet(COLONY, OUTPOST, {"s2": 5})  # 150,000 of room; the floor is 2,740,000 / 20 = 137,000
    rich = (_target(FAR, 20_225_548, spacia=True),)
    raids = _raids((hub, outpost), rich, in_flight=HUB_FLEET_AWAY, history=(_attacked(FAR, 4.0),))

    assert raids[FAR].executable_now and parse_raid_fleet_note(raids[FAR].reason) == {"s2": 5}


def test_a_small_empire_is_not_held_because_the_floor_follows_its_own_fleet() -> None:
    outpost = _planet(COLONY, OUTPOST, {"s2": 2})  # all the raid cargo room there is: the floor is 3,000
    rich = (_target(FAR, 20_225_548, spacia=True),)
    raids = _raids((outpost,), rich, history=(_attacked(FAR, 4.0, "2x s2"),))

    assert raids[FAR].executable_now and parse_raid_fleet_note(raids[FAR].reason) == {"s2": 2}


def test_hulls_left_over_after_a_raid_do_not_spend_an_attack_of_the_next_rich_spacia() -> None:
    hub = _planet(HUB, HOME, {"s11": 40})
    outpost = _planet(COLONY, OUTPOST, {"s2": 8})  # 240,000 of room; the floor is 2,830,000 / 20 = 141,500
    near = _target("02:381:09", 360_000, spacia=True)  # 180,000 to take, next door: the better raid
    rich = _target(FAR, 20_225_548, spacia=True)
    raids = _raids((hub, outpost), (near, rich), in_flight=HUB_FLEET_AWAY, history=(_attacked(FAR, 4.0),))

    assert raids["02:381:09"].executable_now and parse_raid_fleet_note(raids["02:381:09"].reason) == {"s2": 6}
    # Two Large transports are left. They stay home, and the plan shows the raid all eight would fly.
    assert raids[FAR].executable_now is False
    assert parse_raid_fleet_note(raids[FAR].reason) == {"s2": 8}
    assert "[Hold: its hulls fly a better raid this cycle]" in raids[FAR].reason


def test_a_held_raid_takes_no_hull_from_a_raid_that_can_fly() -> None:
    hub = _planet(HUB, HOME, {"s11": 40})
    outpost = _planet(COLONY, OUTPOST, {"s2": 2})
    rich = _target("02:381:09", 20_225_548, spacia=True)  # next door: the better yield per hour, but held
    idle = _target("02:345:03", 200_000, spacia=False)  # 100,000 to take from an inactive player, 36 systems away
    earlier = (_attacked("02:381:09", 4.0),)
    raids = _raids((hub, outpost), (rich, idle), in_flight=HUB_FLEET_AWAY, history=earlier)

    assert raids["02:381:09"].executable_now is False and HOLD in raids["02:381:09"].reason
    assert raids["02:345:03"].executable_now and parse_raid_fleet_note(raids["02:345:03"].reason) == {"s2": 2}
    # Without the earlier attack the Spacia next door is the first attack of its day and takes the hulls.
    first = _raids((hub, outpost), (rich, idle), in_flight=HUB_FLEET_AWAY)
    assert first["02:381:09"].executable_now and first["02:345:03"].executable_now is False


def test_the_first_fight_of_the_tutorial_is_not_held() -> None:
    hub = _planet(HUB, HOME, {"s11": 40})
    outpost = _planet(COLONY, OUTPOST, {"s1": 1})
    fight = TutorialStatus(
        step=6,
        total_steps=11,
        tasks=(TutorialTask("Have a successful fight 0 / 1", "Have a successful fight", None, 0, 1, "milestone"),),
    )
    rich = (_target(FAR, 20_225_548, spacia=True),)
    earlier = (_attacked(FAR, 4.0),)

    with_tutorial = _raids((hub, outpost), rich, in_flight=HUB_FLEET_AWAY, history=earlier, tutorial=fight)
    assert with_tutorial[FAR].executable_now
    assert _raids((hub, outpost), rich, in_flight=HUB_FLEET_AWAY, history=earlier)[FAR].executable_now is False


def test_absurd_hull_counts_do_not_overflow_the_floor() -> None:
    huge = 10**400  # beyond what a float can hold
    hub = _planet(HUB, HOME, {"s2": huge})
    outpost = _planet(COLONY, OUTPOST, {"s2": 2})
    rich = (_target(FAR, 20_225_548, spacia=True),)
    raids = _raids((hub, outpost), rich, history=(_attacked(FAR, 4.0),))

    assert FAR in raids and raids[FAR].executable_now  # the hub's fleet is large enough
