"""Tests for Recyclers carrying transports between own colonies (fleet review of 2026-11-21, item 2).

Raid income is limited by cargo space, so Large transports and Transmitters are worth most on raids.
A transport between own colonies therefore loads Small transports first (too slow for a raid fleet),
then Recyclers (they never raid, carry 25,000 each and sit docked by the hundred) above a reserve each
colony keeps for recycling, and the raid haulers only when the others cannot carry the load.
"""

from __future__ import annotations

from types import SimpleNamespace

from backend.combat.cargo import select_transport_ships as plan_select
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.transport_hulls import (
    RECYCLER_TRANSPORT_RESERVE,
    TRANSPORT_HULL_ORDER,
    spare_fill_hulls,
    transport_hulls_available,
)
from backend.planner.heuristics import plan_fleet_and_attack_actions
from backend.runtime.bridge._ledgers_fleet import _compute_tier_reservations
from backend.session.executor._cargo_spec import select_transport_ships as exec_select
from backend.session.executor._missions_helpers import compute_transport_cargo_and_ships

HUB, YOUNG = 101, 102


def _hub(ships: dict[str, int]) -> PlanetState:
    return PlanetState(
        planet_id=HUB,
        name="Hub",
        coords="02:380:01",
        planet_type="normal",
        temperature=25,
        fields_used=60,
        fields_max=300,
        resources=Resources(250_000, 180_000, 140_000, 80_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(1000, 400),
        buildings={"b1": 14, "b2": 12, "b3": 12, "b4": 10, "b5": 14, "b7": 8, "b8": 8, "b9": 6, "b10": 6},
        ships=dict(ships),
    )


def _young_colony() -> PlanetState:
    return PlanetState(
        planet_id=YOUNG,
        name="YoungColony",
        coords="02:380:02",
        planet_type="planet",
        temperature=15,
        fields_used=4,
        fields_max=310,
        resources=Resources(500, 400, 200, 100),
        storage=Resources(200_000, 200_000, 200_000, 200_000),
        energy=EnergyBalance(120, 40),
        buildings={"b1": 2, "b2": 1, "b3": 1, "b4": 1, "b5": 3},
        ships={},
    )


def _state(hub_ships: dict[str, int]) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=2000.0,
        planets=(_hub(hub_ships), _young_colony()),
        active_planet_id=HUB,
        researches={"r1": 4, "r2": 6, "r3": 4, "r4": 5, "r5": 4, "r6": 4, "r7": 4},
    )


CFG = StrategyConfig(
    planner_mode="priority",
    allow_transport=True,
    allow_multi_planet=True,
    allow_raids=False,
    allow_galaxy_scan=False,
    allow_colonize=False,
    allow_shipyard=False,
    reserved_spy_slots=0,
)


def _transports(state: GameState) -> list[PlannedAction]:
    return [a for a in plan_fleet_and_attack_actions(state, config=CFG, now_ts=2000.0) if a.kind == "TRANSPORT"]


def test_a_colony_offers_its_transports_and_the_recyclers_above_its_reserve() -> None:
    assert TRANSPORT_HULL_ORDER == ("s1", "s11", "s2", "s3")
    assert transport_hulls_available({"s11": 160, "s2": 24, "s3": 2, "s4": 50}) == {
        "s11": 160 - RECYCLER_TRANSPORT_RESERVE,
        "s2": 24,
        "s3": 2,
    }
    assert list(transport_hulls_available({"s3": 1, "s11": 99, "s1": 2, "s2": 3})) == ["s1", "s11", "s2", "s3"]
    # The reserve stays for recycling runs; fighters and probes carry no transport.
    assert transport_hulls_available({"s11": RECYCLER_TRANSPORT_RESERVE, "s4": 9, "s10": 5}) == {}
    assert transport_hulls_available({"s11": 3, "s1": 2}) == {"s1": 2}
    assert transport_hulls_available({"s11": "x", "s1": None, "s2": -4}) == {}
    assert transport_hulls_available(None) == {}


def test_cargo_is_loaded_on_small_transports_and_recyclers_before_the_raid_haulers() -> None:
    for select in (plan_select, exec_select):  # the planner's and the executor's copy agree
        offered = {"s11": 10, "s1": 5, "s2": 4, "s3": 2}
        assert select(offered, 24_000) == {"s1": 4}  # 4 x 6,000
        assert select(offered, 60_000) == {"s1": 5, "s11": 2}  # 30,000 + 2 x 25,000
        assert select(offered, 280_000) == {"s1": 5, "s11": 10}
        assert select(offered, 300_000) == {"s1": 5, "s11": 10, "s2": 1}  # a Large only for what is left over
        assert select(offered, 400_000) == {"s1": 5, "s11": 10, "s2": 4}
        assert select({"s2": 4, "s3": 2}, 100_000) == {"s2": 4}  # a Transmitter only when nothing else is left
        assert select(offered, 0) == {}


def test_a_few_recyclers_do_not_slow_down_raid_haulers_that_have_to_fly_anyway() -> None:
    for select in (plan_select, exec_select):
        docked = {"s1": 60, "s11": 4, "s2": 45}
        # 4 Recyclers would carry 100,000 of 1.7M and hold 42 Large transports away for half as long again.
        assert select(docked, 1_700_000) == {"s1": 60, "s2": 45}
        # Without the Recyclers the load does not fit: then everything flies.
        assert select(docked, 1_750_000) == {"s1": 60, "s11": 4, "s2": 43}
        # Recyclers that carry the larger part stay in: they keep most raid haulers at home.
        assert select({"s11": 10, "s2": 9}, 300_000) == {"s11": 10, "s2": 2}


def test_planner_ships_on_recyclers_and_keeps_the_raid_haulers_home() -> None:
    only_recyclers = _transports(_state({"s11": 45}))
    assert only_recyclers, "a colony with Recyclers above its reserve can supply another colony"
    assert "x s11" in only_recyclers[0].reason and only_recyclers[0].planet_id == HUB

    haulers_docked = _transports(_state({"s11": 45, "s2": 30, "s3": 5}))
    assert "x s11" in haulers_docked[0].reason
    assert "x s2" not in haulers_docked[0].reason and "x s3" not in haulers_docked[0].reason

    small_docked = _transports(_state({"s11": 45, "s1": 40, "s2": 30}))
    assert "x s1)" in small_docked[0].reason  # Small transports alone: faster than Recyclers, useless on a raid

    # At or below the reserve the Recyclers stay for recycling; then the Large transports have to fly.
    assert _transports(_state({"s11": RECYCLER_TRANSPORT_RESERVE})) == []
    assert "x s2" in _transports(_state({"s11": RECYCLER_TRANSPORT_RESERVE, "s2": 30}))[0].reason


def test_spare_fill_neither_slows_a_trip_nor_takes_a_raid_hauler() -> None:
    assert spare_fill_hulls({"s1": 3}, {"s1": 7, "s11": 100, "s2": 9}) == {"s1": 10}
    assert spare_fill_hulls({"s11": 2}, {"s11": 50, "s2": 9, "s3": 1}) == {"s11": 52}
    assert spare_fill_hulls({"s1": 3, "s2": 4}, {"s1": 2, "s11": 9, "s2": 20, "s3": 1}) == {"s1": 5, "s2": 4}
    assert spare_fill_hulls({}, {"s1": 5, "s11": 30}) == {}

    def total(action: PlannedAction) -> int:
        return action.cost.pig_iron + action.cost.metal + action.cost.kryptonite + action.cost.spice

    # Ten Small transports carry the need; the surplus beyond their room stays instead of slowing the trip.
    fast = _transports(_state({"s11": 200, "s1": 10}))[0]
    assert "x s11" not in fast.reason and "spare fill" in fast.reason
    assert total(fast) <= 10 * 6_000
    # A trip that already flies on Recyclers fills more of them, never the raid haulers.
    slow = _transports(_state({"s11": 200, "s2": 30, "s3": 5}))[0]
    assert total(slow) > 10 * 6_000
    assert "x s11" in slow.reason and "x s2" not in slow.reason and "x s3" not in slow.reason
    # Large transports that have to fly carry what the trip needs and the room they have left, no more of them.
    needed_only = _transports(_state({"s11": RECYCLER_TRANSPORT_RESERVE, "s2": 30}))[0]
    assert "via 2x s2)" in needed_only.reason and total(needed_only) <= 2 * 30_000


def test_executor_loads_the_same_hulls_the_planner_counted() -> None:
    cargo = Resources(60_000, 40_000, 20_000, 0)
    action = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=HUB,
        planet_coords="02:380:01",
        target_id=YOUNG,
        target_name="Transport -> 02:380:02 (YoungColony)",
        cost=cargo,
        reason="Supply YoungColony",
        executable_now=True,
    )
    state = _state({"s11": 45, "s2": 30, "s3": 2})
    safe_cargo, ships, error = compute_transport_cargo_and_ships(state, state.planets[0], action)
    assert error is None and safe_cargo is not None
    assert set(ships) == {"s11"} and 5 <= ships["s11"] <= 25  # 120,000 plus fuel room on 25 spare Recyclers
    assert safe_cargo.pig_iron + safe_cargo.metal + safe_cargo.kryptonite <= ships["s11"] * 25_000

    four_spare = _state({"s11": RECYCLER_TRANSPORT_RESERVE + 4, "s2": 30, "s3": 2})
    _cargo, ships_mixed, error_mixed = compute_transport_cargo_and_ships(four_spare, four_spare.planets[0], action)
    assert error_mixed is None and ships_mixed == {"s11": 4, "s2": 1}  # the Recyclers carry the larger part

    two_spare = _state({"s11": RECYCLER_TRANSPORT_RESERVE + 2, "s2": 30, "s3": 2})
    _cargo, ships_fast, error_fast = compute_transport_cargo_and_ships(two_spare, two_spare.planets[0], action)
    assert error_fast is None and set(ships_fast) == {"s2"}  # two Recyclers would only slow the Large transports

    reserve_only = _state({"s11": RECYCLER_TRANSPORT_RESERVE})
    _cargo, ships_none, error_none = compute_transport_cargo_and_ships(reserve_only, reserve_only.planets[0], action)
    assert ships_none == {} and error_none is not None and "no cargo hulls" in error_none.message


def test_bridge_reserves_a_transport_slot_for_a_colony_that_ships_on_recyclers() -> None:
    cfg = StrategyConfig(allow_transport=True)
    transport = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=HUB,
        planet_coords="02:380:01",
        target_name="Transport -> 02:380:02 (YoungColony)",
        reason="Supply YoungColony",
        executable_now=True,
    )
    bridge = SimpleNamespace(observed_fleet_slots_by_pid={}, observed_fleet_slot_base_offset=None)

    def reserved(hub_ships: dict[str, int]) -> dict[int, int]:
        hub = _hub(hub_ships)
        tr_res, _col_res, _st_res = _compute_tier_reservations(bridge, [transport], {HUB: hub}, hub, cfg, {})  # type: ignore[arg-type]
        return tr_res

    assert reserved({"s11": 45}) == {HUB: 1}
    assert reserved({"s2": 3}) == {HUB: 1}
    assert reserved({"s11": RECYCLER_TRANSPORT_RESERVE}) == {}  # nothing it could load: no slot is held
