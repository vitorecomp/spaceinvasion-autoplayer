"""Unit tests for pure Alien Attack ship planner and origin-planet selector."""

from __future__ import annotations

from types import SimpleNamespace

from backend.core.alien_attack import choose_alien_attack_ships, pick_alien_origin_planet

_SHIPDATA = {
    "1": {"damage": 2, "capacity": 6_000},
    "2": {"damage": 5, "capacity": 30_000},
    "3": {"damage": 130, "capacity": 250_000},
    "4": {"damage": 50, "capacity": 60},
    "13": {"damage": 300, "capacity": 1_000},
}


def test_choose_alien_attack_ships_required_then_power_then_cargo_preference() -> None:
    plan = choose_alien_attack_ships(
        remaining_ships={"1": 10, "2": 20, "3": 5, "4": 10, "13": 4},
        shipdata=_SHIPDATA,
        required_power=400,
        required_ships={"4": 2},  # 100 power, 120 cargo
        reward_spice=100_000,
    )
    assert plan.error is None
    assert plan.meets_required_ships is True
    assert plan.meets_required_power is True
    assert plan.meets_reward_cargo is True
    assert plan.ships[4] == 2
    assert plan.ships[13] == 1  # single 300-power Battleship covers remaining 300 deficit cleanly
    assert plan.ships[2] == 4  # Large transport preferred before Small transport / Transmitter
    assert plan.total_power >= 400
    assert plan.total_capacity >= 100_000


def test_choose_alien_attack_ships_falls_back_through_cargo_hulls_capped_by_remaining() -> None:
    plan = choose_alien_attack_ships(
        remaining_ships={"1": 5, "2": 1, "3": 2, "13": 2},
        shipdata=_SHIPDATA,
        required_power=300,
        required_ships={},
        reward_spice=300_000,
    )
    assert plan.error is None
    assert plan.ships[13] == 1
    assert plan.ships[2] == 1  # 30_000
    assert plan.ships[1] == 5  # 30_000
    assert plan.ships[3] == 1  # 250_000 covers remainder
    assert plan.total_capacity >= 300_000


def test_choose_alien_attack_ships_rejects_shortfalls_and_excess_explicit_ships() -> None:
    short = choose_alien_attack_ships(
        remaining_ships={"4": 1},
        shipdata=_SHIPDATA,
        required_power=500,
        required_ships={"4": 3},
        reward_spice=0,
    )
    assert short.error is not None
    assert short.meets_required_ships is False
    assert short.missing_ships == {4: 2}
    assert short.meets_required_power is False

    excess = choose_alien_attack_ships(
        remaining_ships={"4": 5},
        shipdata=_SHIPDATA,
        required_power=100,
        required_ships={},
        reward_spice=0,
        explicit_ships={4: 6},
    )
    assert excess.error is not None and "exceeds" in excess.error


def test_pick_alien_origin_planet_selects_nearest_with_free_slot() -> None:
    planets = [
        SimpleNamespace(planet_id=10, coords="02:380:12"),  # distance 0, busy
        SimpleNamespace(planet_id=20, coords="02:395:05"),  # distance 15, free
        SimpleNamespace(planet_id=30, coords="04:010:01"),  # different galaxy, free
    ]
    chosen = pick_alien_origin_planet(
        planets,
        target_galaxy=2,
        target_system=380,
        free_slots_by_pid={10: 0, 20: 1, 30: 2},
        active_planet_id=30,
    )
    assert chosen == 20

    assert (
        pick_alien_origin_planet(
            planets,
            target_galaxy=2,
            target_system=380,
            free_slots_by_pid={10: 0, 20: 0, 30: 0},
        )
        is None
    )
