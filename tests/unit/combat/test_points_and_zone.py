"""Unit tests for the (Pig iron + Metal + Kryptonite)/2,000 points law and server-points AZ source."""

from __future__ import annotations

from backend.combat._points_helpers import POINTS_PER_RESOURCE_DIVISOR, points_for_resources
from backend.combat.points import (
    attack_zone_for_points,
    build_combat_overview,
    build_ranking_evolution,
    estimate_account_points,
    estimate_hourly_economy,
)
from backend.core.catalog import SHIPS, resolve_unit
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources


def _state_with_high_estimate(*, account_points: int | None) -> GameState:
    # 10,000 Battleships (s13) -> resource investment whose 1/2,000 estimated_points exceeds 250,000 (AZ 7).
    planet = PlanetState(
        planet_id=101,
        name="Prime",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=250,
        resources=Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(5_000, 1_000),
        buildings={"b1": 10, "b2": 8, "b3": 8, "b4": 6, "b5": 10},
        ships={"s13": 10_000},
    )
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="cmdr",
        timestamp=1_795_400_000.0,
        planets=(planet,),
        active_planet_id=101,
        speedup_factor=20.0,
        account_points=account_points,
        account_rank=150 if account_points is not None else None,
    )


def test_points_estimate_uses_one_point_per_2000_non_spice_resources() -> None:
    assert POINTS_PER_RESOURCE_DIVISOR == 2_000.0
    s1_cost = SHIPS["small-transport"]["base_cost"]
    res_per_ship = sum(int(s1_cost[k]) for k in ("pig_iron", "metal", "kryptonite"))
    planet = PlanetState(
        planet_id=101,
        name="Prime",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=0,
        fields_max=250,
        resources=Resources(),
        storage=Resources(100_000, 100_000, 100_000, 100_000),
        energy=EnergyBalance(100, 0),
        ships={"s1": 100},
    )
    state = GameState(31, 1, "cmdr", 1_795_400_000.0, (planet,), active_planet_id=101, speedup_factor=1.0)
    est = estimate_account_points(state)
    expected = round((res_per_ship * 100) / 2_000.0, 1)
    assert est["fleet_defense_points"] == expected
    assert est["estimated_points"] == expected

    # Hourly point rate excludes Spice production while net_resources_per_hr still sums all four.
    rich = _state_with_high_estimate(account_points=190_724)
    econ = estimate_hourly_economy(rich)
    assert econ["spice_per_hr"] > 0.0
    non_spice_hr = (
        max(0.0, econ["pig_iron_per_hr"]) + max(0.0, econ["metal_per_hr"]) + max(0.0, econ["kryptonite_per_hr"])
    )
    assert econ["pts_per_hr_steady"] == round(non_spice_hr / 2_000.0, 2)
    assert econ["pts_per_hr_steady"] < round(econ["net_resources_per_hr"] / 2_000.0, 2)


def test_points_exclude_spice_against_server_statistics_cases() -> None:
    # Engine research 9: 204,800 Metal + 64,000 Spice -> 102 points (Spice excluded; spice_value keeps Spice).
    r3_l9_cost = resolve_unit("research", "r3")["levels"][9]["cost"]
    assert round(points_for_resources(r3_l9_cost)) == 102
    assert round(points_for_resources(resolve_unit("research", "r4")["levels"][9]["cost"])) == 96
    assert round(points_for_resources(resolve_unit("research", "r5")["levels"][9]["cost"])) == 77

    empty_planet = PlanetState(
        planet_id=101,
        name="Prime",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=0,
        fields_max=250,
        resources=Resources(),
        storage=Resources(100_000, 100_000, 100_000, 100_000),
        energy=EnergyBalance(100, 0),
    )
    st_r3_8 = GameState(31, 1, "cmdr", 1_795_400_000.0, (empty_planet,), active_planet_id=101, researches={"r3": 8})
    st_r3_9 = GameState(31, 1, "cmdr", 1_795_400_000.0, (empty_planet,), active_planet_id=101, researches={"r3": 9})
    est_8 = estimate_account_points(st_r3_8)
    est_9 = estimate_account_points(st_r3_9)
    assert round(est_9["research_points"] - est_8["research_points"]) == 102
    # spice_value includes both 204,800 Metal (/2.5 = 81,920) and 64,000 Spice (= 145,920).
    assert round(est_9["spice_value"] - est_8["spice_value"]) == 145_920

    # Account statistics totals: fleet (exact 16,470) and research (7,626).
    fleet_totals = {"pig_iron": 3_118_000, "metal": 19_408_000, "kryptonite": 10_414_000, "spice": 250_100}
    assert points_for_resources(fleet_totals) == 16_470.0
    research_totals = {"pig_iron": 8_191_000, "metal": 1_315_450, "kryptonite": 5_745_650, "spice": 688_950}
    assert round(points_for_resources(research_totals)) == 7_626


def test_attack_zone_uses_server_points_from_state_when_known() -> None:
    # Estimate is in AZ 7 (> 250k), but server points (190,724) are in AZ 6 (100k - 250k).
    state = _state_with_high_estimate(account_points=190_724)
    est = estimate_account_points(state)
    assert est["estimated_points"] > 250_000.0
    assert attack_zone_for_points(est["estimated_points"])["zone"] >= 7

    evo = build_ranking_evolution(state)
    assert evo["current"]["server_points"] == 190_724
    assert evo["current"]["baseline_points"] == 190_724.0
    assert evo["current"]["attack_zone"]["zone"] == 6
    assert evo["current"]["attack_zone"]["label"] == "AZ 6"

    cmb = build_combat_overview(state)
    assert cmb["attack_zone"]["zone"] == 6
    assert cmb["attack_zone"]["label"] == "AZ 6"


def test_attack_zone_uses_rank_snapshot_server_points_when_state_account_points_missing() -> None:
    state = _state_with_high_estimate(account_points=None)
    history = [
        {"ts": 1_795_390_000.0, "server_points": 180_000, "estimated_points": 310_000.0},
        {"ts": 1_795_399_000.0, "server_points": 190_724, "estimated_points": 315_000.0},
        {"ts": 1_795_400_000.0, "server_points": None, "estimated_points": 320_000.0},
    ]
    evo = build_ranking_evolution(state, history)
    assert evo["current"]["server_points"] == 190_724
    assert evo["current"]["baseline_points"] == 190_724.0
    assert evo["current"]["attack_zone"]["zone"] == 6

    cmb = build_combat_overview(state, history=history)
    assert cmb["attack_zone"]["zone"] == 6


def test_attack_zone_falls_back_to_estimate_when_server_points_unknown() -> None:
    state = _state_with_high_estimate(account_points=None)
    est_pts = estimate_account_points(state)["estimated_points"]
    expected_zone = attack_zone_for_points(est_pts)["zone"]
    assert expected_zone >= 7

    evo = build_ranking_evolution(
        state, history=[{"ts": 1_795_399_000.0, "server_points": None, "estimated_points": est_pts}]
    )
    assert evo["current"]["server_points"] is None
    assert evo["current"]["baseline_points"] == est_pts
    assert evo["current"]["attack_zone"]["zone"] == expected_zone

    cmb = build_combat_overview(state, history=[])
    assert cmb["attack_zone"]["zone"] == expected_zone
