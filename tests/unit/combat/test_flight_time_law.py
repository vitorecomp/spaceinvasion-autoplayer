"""The flight-time law measured on the live server (2026-11-18 to 2026-11-21).

Every expected value below is a time the server showed for one of the bot's own fleets: the launch
time from `action_history` against the arrival time of the outbound fleet row in `state_snapshots`.
"""

from __future__ import annotations

import math

import pytest

from backend.combat.flight import (
    FLIGHT_SECONDS_SCALE,
    estimate_fleet_flight_seconds,
    fleet_effective_speed,
)
from backend.combat.target_discovery import estimate_min_outbound_flight_seconds
from backend.core.coords import (
    FLIGHT_FACTOR_SAME_PLANET,
    FLIGHT_FACTOR_SAME_SYSTEM,
    flight_distance,
    flight_time_factor,
)
from backend.planner.ai import estimate_interplanet_transport_seconds

# Rocket engine 8, Diffusion engine 8, Warp engine 5: the levels of every flight measured.
ENGINES = {"r4": 8, "r5": 8, "r6": 5}


def _one_way_minutes(origin: str, target: str, ships: dict[str, int]) -> float:
    return estimate_fleet_flight_seconds(origin, target, ships, researches=ENGINES, round_trip=False) / 60.0


@pytest.mark.parametrize(
    ("hull", "measured_minutes"),
    [("s3", 37.8), ("s2", 44.7), ("s1", 57.8), ("s11", 70.8)],
)
def test_neighbouring_systems_take_what_the_server_showed(hull: str, measured_minutes: float) -> None:
    assert _one_way_minutes("02:380:12", "02:381:08", {hull: 3}) == pytest.approx(measured_minutes, abs=0.15)


def test_time_grows_by_fifteen_per_system() -> None:
    # 20 systems with Small transports: 122.4 minutes on the server.
    assert _one_way_minutes("02:380:08", "02:400:05", {"s1": 7, "s2": 4}) == pytest.approx(122.4, abs=0.15)
    assert flight_time_factor("02:380:08", "02:400:05") == 240.0 + 15.0 * 20


def test_systems_are_counted_the_short_way_round_the_galaxy() -> None:
    # 02:380 to 02:156 is 224 systems one way and 176 the other; Recyclers took 47,998 seconds.
    assert flight_time_factor("02:380:08", "02:156:07") == 240.0 + 15.0 * 176
    seconds = estimate_fleet_flight_seconds("02:380:08", "02:156:07", {"s11": 2}, researches=ENGINES, round_trip=False)
    assert seconds == pytest.approx(47_998.0, rel=0.001)
    assert flight_time_factor("02:001:05", "02:400:05") == 240.0 + 15.0 * 1
    assert flight_distance("02:380:12", "02:008:06") == 1000.0 + 175.0 * 28
    # Wrap flight 02:380:12 -> 02:008:06 at r6=10 (Warp 10): 28 systems -> ~127s for s10, ~1.63h one way for s3.
    r6_10 = {"r4": 8, "r5": 8, "r6": 10}
    s10_wrap = estimate_fleet_flight_seconds("02:380:12", "02:008:06", {"s10": 1}, researches=r6_10, round_trip=False)
    s3_wrap = estimate_min_outbound_flight_seconds(["02:380:12"], "02:008:06", {"s3": 1}, researches=r6_10)
    assert s10_wrap == pytest.approx(127.02, abs=0.2)
    assert s3_wrap < 6000.0


@pytest.mark.parametrize(
    ("target", "measured_seconds"),
    [("01:247:14", 24_998.0), ("03:121:14", 24_996.0), ("04:263:05", 49_998.0), ("06:180:13", 99_999.0)],
)
def test_another_galaxy_costs_the_same_whatever_the_system(target: str, measured_seconds: float) -> None:
    seconds = estimate_fleet_flight_seconds("02:381:08", target, {"s11": 2}, researches=ENGINES, round_trip=False)
    assert seconds == pytest.approx(measured_seconds, rel=0.001)


def test_next_galaxy_is_nearer_than_a_far_system_of_the_own_galaxy() -> None:
    assert flight_time_factor("02:380:12", "01:382:03") < flight_time_factor("02:380:12", "02:280:10")


def test_time_falls_with_the_square_root_of_the_speed() -> None:
    recycler = _one_way_minutes("02:380:12", "02:381:08", {"s11": 1})
    large = _one_way_minutes("02:380:12", "02:381:08", {"s2": 1})
    assert recycler / large == pytest.approx(math.sqrt(9_000.0 / 3_600.0), rel=0.001)
    # A mixed fleet flies at the speed of its slowest hull.
    assert _one_way_minutes("02:380:12", "02:381:08", {"s3": 4, "s11": 1}) == pytest.approx(recycler, rel=1e-6)


def test_round_trip_is_twice_one_way() -> None:
    one_way = estimate_fleet_flight_seconds("02:380:12", "02:331:07", {"s3": 3}, researches=ENGINES, round_trip=False)
    both = estimate_fleet_flight_seconds("02:380:12", "02:331:07", {"s3": 3}, researches=ENGINES)
    assert both == pytest.approx(2.0 * one_way, abs=0.02)
    # The first raid flown with Transmitters alone, 49 systems away: 2 h 25 min one way.
    assert one_way == pytest.approx(1000.0 * (240.0 + 15.0 * 49) / math.sqrt(12_600.0), abs=0.01)


def test_same_system_uses_one_middle_value_for_every_pair() -> None:
    # The server's factors for eleven pairs lie between 107 and 201 and do not follow the positions.
    assert 107.0 < FLIGHT_FACTOR_SAME_SYSTEM < 201.0
    assert flight_time_factor("02:381:08", "02:381:07") == FLIGHT_FACTOR_SAME_SYSTEM
    assert flight_time_factor("02:381:08", "02:381:05") == FLIGHT_FACTOR_SAME_SYSTEM
    assert flight_time_factor("02:381:08", "02:381:08") == FLIGHT_FACTOR_SAME_PLANET
    assert flight_time_factor("garbage", "02:381:08") == FLIGHT_FACTOR_SAME_SYSTEM
    large = _one_way_minutes("02:380:12", "02:380:08", {"s2": 2})
    assert 18.8 < large < 35.3  # the shortest and the longest Large transport flight seen in one system


def test_speed_of_a_fleet_without_engines_falls_back() -> None:
    assert fleet_effective_speed({}, ENGINES) == 0.0
    seconds = estimate_fleet_flight_seconds("02:380:12", "02:381:08", {}, researches=ENGINES, round_trip=False)
    assert seconds == pytest.approx(FLIGHT_SECONDS_SCALE * 255.0 / math.sqrt(3_000.0), abs=0.01)


def test_the_plan_uses_the_measured_law_by_default_and_can_keep_legacy() -> None:
    """AI-Planner transport estimates use the measured law by default and restore legacy when toggled off."""
    measured, distance, hull = estimate_interplanet_transport_seconds(
        "02:380:12", "02:381:08", origin_ships={"s2": 5}, researches=ENGINES
    )
    expected_measured = estimate_fleet_flight_seconds(
        "02:380:12", "02:381:08", {"s2": 1}, researches=ENGINES, round_trip=False
    )
    assert (measured, distance, hull) == (expected_measured, 1175.0, "s2")
    assert distance == flight_distance("02:380:12", "02:381:08")
    fallback_measured = estimate_interplanet_transport_seconds("", "", origin_ships={"s2": 5}, researches=ENGINES)
    assert fallback_measured == (round(FLIGHT_SECONDS_SCALE * 255.0 / math.sqrt(9_000.0), 2), 1175.0, "s2")

    legacy = estimate_interplanet_transport_seconds(
        "02:380:12", "02:381:08", origin_ships={"s2": 5}, researches=ENGINES, use_measured_travel_law=False
    )
    assert legacy == (632.1, 1175.0, "s2")
    fallback_legacy = estimate_interplanet_transport_seconds(
        "", "", origin_ships={"s2": 5}, researches=ENGINES, use_measured_travel_law=False
    )
    assert fallback_legacy == (632.1, 1175.0, "s2")
