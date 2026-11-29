"""Blast furnace duty invariants (`furnace-duty`, #1378 / #1381 / #1387).

Tagged ``@pytest.mark.invariants``. Protects against empire-wide weight comparisons or unpriced
Pig-iron saves switching Blast furnaces off while Metal or furnace capacity binds. Never delete.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.starbase_hub_truth import HUB_TRUTH_META_KEY
from backend.planner.heuristics import plan_ai_blast_furnace_throttles

pytestmark = pytest.mark.invariants

BASE_TS = 1_795_918_317.0  # 2026-11-29 02:11:57 UTC

# Exact live 14-colony profiles from the 27 Nov and 28-29 Nov stops: (pid, coords, b1, b2, pig, metal)
_LIVE_14_COLONIES: tuple[tuple[int, str, int, int, int, int], ...] = (
    (12476, "02:380:12", 30, 26, 6_637_497, 14_817_951),  # Hub (#PP)
    (12471, "02:379:05", 30, 26, 3_659_935, 100_000),
    (12472, "02:380:08", 30, 26, 4_687_458, 712_536),
    (12473, "02:380:06", 31, 26, 7_099_844, 207_347),
    (12474, "02:379:04", 31, 26, 21_319_281, 4_787_233),
    (12475, "02:379:06", 31, 27, 12_411_290, 1_437_375),
    (12477, "02:381:08", 30, 26, 8_960_425, 1_354_913),
    (12478, "02:381:10", 30, 25, 1_435_841, 2_532_889),
    (12479, "02:381:04", 31, 26, 13_021_047, 2_968_851),
    (12480, "02:381:07", 31, 25, 3_352_224, 1_375),
    (12481, "02:381:05", 30, 25, 7_769_662, 2_411_689),
    (12482, "02:382:04", 25, 18, 845_483, 3_009),
    (12483, "02:378:04", 28, 18, 3_841_539, 10_000),
    (12484, "02:378:08", 27, 18, 2_093_125, 92_880),
)

# Historical weight vectors that caused the 27 Nov and 28 Nov 23:51 UTC live stops, plus extreme Metal-binding cases.
_WEIGHT_VECTORS: tuple[tuple[str, dict[str, float], dict[str, float], str], ...] = (
    (
        "2026-11-27_value_truth_unscaled_pig",
        {"pig_iron": 0.49, "metal": 0.16, "kryptonite": 1.5, "spice": 0.0001},
        {"pig_iron": 0.48994, "metal": 1.0, "kryptonite": 0.161462, "spice": 0.250381},
        "kryptonite",
    ),
    (
        "2026-11-28_2351Z_value_plan_metal_binding",
        {"pig_iron": 0.655685, "metal": 1.0, "kryptonite": 0.121162, "spice": 0.000606},
        {"pig_iron": 0.572865, "metal": 0.87369, "kryptonite": 1.0, "spice": 0.029654},
        "metal",
    ),
    (
        "metal_binding_high_pig_1p2",
        {"pig_iron": 1.2, "metal": 1.0, "kryptonite": 0.35, "spice": 0.01},
        {"pig_iron": 1.2, "metal": 1.0, "kryptonite": 0.35, "spice": 0.01},
        "metal",
    ),
    (
        "metal_binding_saturated_pig_0",
        {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 0.20, "spice": 0.02},
        {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 0.20, "spice": 0.02},
        "metal",
    ),
)


def _make_planet(
    pid: int,
    coords: str,
    *,
    b1: int = 30,
    b2: int = 26,
    b8: int = 0,
    b2_pct: int = 0,
    pig: int = 8_000_000,
    metal: int = 1_000_000,
    e_prod: int = 40_000,
    e_used: int = 30_000,
    sto_m: int = 51_200_000,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=180,
        fields_max=300,
        energy=EnergyBalance(produced=e_prod, used=e_used),
        buildings={"b1": b1, "b2": b2, "b3": 27, "b4": 24, "b5": 29, "b7": 10, "b8": b8, "b9": 12, "b10": 10},
        resources=Resources(pig_iron=pig, metal=metal, kryptonite=2_000_000, spice=2_000_000),
        storage=Resources(pig_iron=51_200_000, metal=sto_m, kryptonite=51_200_000, spice=25_600_000),
        economy_rates={"resource1": 100, "resource2": b2_pct, "resource3": 100, "resource4": 100},
    )


def _empire_14(
    *,
    b2_pct: int,
    hub_weights: dict[str, float],
    binding: str,
) -> GameState:
    planets = tuple(
        _make_planet(
            pid,
            coords,
            b1=b1,
            b2=b2,
            b8=12 if pid == 12476 else 0,
            b2_pct=b2_pct,
            pig=pig,
            metal=met,
        )
        for pid, coords, b1, b2, pig, met in _LIVE_14_COLONIES
    )
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="Cmdr",
        timestamp=BASE_TS,
        speedup_factor=20.0,
        active_planet_id=12476,
        planets=planets,
        researches={"r1": 14, "r2": 10, "r15": 2},
        raid_stats={
            HUB_TRUTH_META_KEY: {
                "weights": hub_weights,
                "binding": binding,
                "raw_binding": binding,
                "hold": {"binding": binding, "challenger": "", "challenger_since_ts": 0.0, "last_flip_ts": 0.0},
                "pig_build_value": hub_weights["pig_iron"] / max(1e-9, hub_weights["metal"]),
                "pig_headroom": 0.0,
                "evaluated_ts": BASE_TS,
            }
        },
    )


def _cfg() -> StrategyConfig:
    return StrategyConfig(
        planner_mode="ai_planner",
        planner_valuation="starbase",
        ai_adaptive_execution=True,
        allow_multi_planet=True,
        allow_transport=True,
        auto_throttle_blast_furnace=True,
        max_planets=14,
        starbase_program_enabled=True,
        starbase_value_enabled=True,
        ai_pig_build_value_enabled=True,
    )


@pytest.mark.parametrize(("case_name", "hub_w", "ai_prices", "binding"), _WEIGHT_VECTORS)
def test_invariant_14_of_14_furnaces_on_under_historical_and_metal_binding_weights(
    case_name: str,
    hub_w: dict[str, float],
    ai_prices: dict[str, float],
    binding: str,
) -> None:
    """Both historical stop vectors (27 Nov & 28 Nov 23:51Z) and any Metal-binding vector keep 14/14 furnaces ON."""
    _ = case_name
    cfg = _cfg()
    ai_plan = {
        "created_ts": BASE_TS,
        "summary": {
            "valuation": "starbase",
            "prices": ai_prices,
            "value_plan": {"prices": ai_prices, "binding": binding},
        },
        "steps": [
            {
                "seq": 1,
                "kind": "BUILD",
                "planet_id": 12475,
                "planet_coords": "02:379:06",
                "entity_key": "b5",
                "entity_name": "Fusion plant",
                "target_level": 31,
                "payback_days": 13.8,
                "cost": {"pig_iron": 18_000_000, "metal": 12_000_000, "kryptonite": 10_000_000, "spice": 0},
            },
            {
                "seq": 2,
                "kind": "BUILD",
                "planet_id": 12478,
                "planet_coords": "02:381:10",
                "entity_key": "b1",
                "entity_name": "Pig iron mine",
                "target_level": 31,
                "payback_days": 6.1,
                "cost": {"pig_iron": 12_000_000, "metal": 4_000_000, "kryptonite": 5_000_000, "spice": 0},
            },
        ],
    }
    waiting = [
        # Colony 12475: slow 13.8d payback Fusion plant -> fails 1.5x test -> furnace MUST stay/turn ON!
        PlannedAction(
            priority="P1",
            kind="WAIT_RESOURCES",
            planet_id=12475,
            planet_coords="02:379:06",
            target_id=5,
            target_name="Fusion plant",
            target_level=31,
            cost=Resources(pig_iron=18_000_000, metal=12_000_000, kryptonite=10_000_000),
            missing=Resources(pig_iron=5_588_710, metal=10_562_625, kryptonite=8_000_000),
            reason="AI-Planner #1: build Fusion plant L31 (payback 13.8d)",
            executable_now=False,
        ),
        # Colony 12478: 6.1d payback Pig iron mine -> fails 1.5x test -> furnace MUST stay/turn ON!
        PlannedAction(
            priority="P1",
            kind="WAIT_RESOURCES",
            planet_id=12478,
            planet_coords="02:381:10",
            target_id=1,
            target_name="Pig iron mine",
            target_level=31,
            cost=Resources(pig_iron=12_000_000, metal=4_000_000, kryptonite=5_000_000),
            missing=Resources(pig_iron=10_564_159, metal=1_467_111, kryptonite=3_000_000),
            reason="AI-Planner #2: build Pig iron mine L31 (payback 6.1d)",
            executable_now=False,
        ),
        # Colony 12474: covered by local 21.3M Pig -> furnace MUST stay/turn ON!
        PlannedAction(
            priority="P1",
            kind="WAIT_RESOURCES",
            planet_id=12474,
            planet_coords="02:379:04",
            target_id=5,
            target_name="Fusion plant",
            target_level=30,
            cost=Resources(pig_iron=8_000_000, metal=5_000_000, kryptonite=5_000_000),
            missing=Resources(pig_iron=0, metal=212_767, kryptonite=3_000_000),
            reason="AI-Planner #3: build Fusion plant L30 (payback 5.4d)",
            executable_now=False,
        ),
    ]

    # Starting with ALL 14 furnaces OFF -> ALL 14 must be switched ON to 100%!
    st_off = _empire_14(b2_pct=0, hub_weights=hub_w, binding=binding)
    acts_from_off = plan_ai_blast_furnace_throttles(
        st_off,
        list(waiting),
        [],
        cfg,
        enable_donor_smelting=True,
        enable_surplus_smelting=True,
        ai_plan_result=ai_plan,
        now_ts=BASE_TS,
    )
    on_pids = {a.planet_id for a in acts_from_off if a.target_level == 100}
    off_pids = {a.planet_id for a in acts_from_off if a.target_level == 0}
    assert len(on_pids) == 14 and not off_pids

    # Starting with ALL 14 furnaces ON -> ZERO furnaces may be switched OFF!
    st_on = _empire_14(b2_pct=100, hub_weights=hub_w, binding=binding)
    waiting_copy = list(waiting)
    acts_from_on = plan_ai_blast_furnace_throttles(
        st_on,
        waiting_copy,
        [],
        cfg,
        enable_donor_smelting=True,
        enable_surplus_smelting=True,
        ai_plan_result=ai_plan,
        now_ts=BASE_TS,
    )
    assert [a for a in acts_from_on if a.target_level == 0] == []
    assert "[Furnace stays on:" in waiting_copy[0].reason
    assert "[Furnace stays on:" in waiting_copy[1].reason


def test_invariant_only_allowed_off_causes_can_stop_furnace_when_metal_binds() -> None:
    """When Metal binds, only negative energy, full Metal, manual queue, P0, throttled energy step, or >=1.5x save stop b2."""
    cfg = _cfg()
    vp = {"pig_iron": 0.572865, "metal": 0.87369, "kryptonite": 1.0, "spice": 0.029654}
    hub_w = {"pig_iron": 0.655685, "metal": 1.0, "kryptonite": 0.121162, "spice": 0.000606}
    ai_plan = {
        "created_ts": BASE_TS,
        "summary": {"valuation": "starbase", "prices": vp, "value_plan": {"prices": vp, "binding": "metal"}},
        "steps": [
            {
                "seq": 1,
                "kind": "BUILD",
                "planet_id": 12475,
                "planet_coords": "02:379:06",
                "entity_key": "b3",
                "entity_name": "Kryptonite mine",
                "target_level": 28,
                "payback_days": 0.08,  # Ultra-short payback -> earns well above 1.5x forgone Metal!
                "cost": {"pig_iron": 20_000_000, "metal": 0, "kryptonite": 40_000_000, "spice": 0},
            }
        ],
    }

    st_base = _empire_14(b2_pct=100, hub_weights=hub_w, binding="metal")
    planets = list(st_base.planets)
    # 1. Negative energy on colony 12471 -> OFF
    planets[1] = replace(planets[1], energy=EnergyBalance(produced=20_000, used=25_000))
    # 2. Metal warehouse full (>=95%) on colony 12472 -> OFF
    planets[2] = replace(planets[2], resources=replace(planets[2].resources, metal=50_000_000))
    # 3. Energy-throttled mines on colony 12476 (waiting on urgent b5 Fusion plant) -> OFF
    planets[0] = replace(planets[0], energy=EnergyBalance(produced=29_000, used=30_000))
    st_cases = replace(st_base, planets=tuple(planets))

    waiting = [
        # Urgent energy step while energy-throttled (12476)
        PlannedAction(
            priority="P1",
            kind="WAIT_RESOURCES",
            planet_id=12476,
            planet_coords="02:380:12",
            target_id=5,
            target_name="Fusion plant",
            target_level=30,
            cost=Resources(pig_iron=12_000_000),
            missing=Resources(pig_iron=5_362_503),
            reason="AI-Planner: Fusion plant L30",
            executable_now=False,
        ),
        # Manual-queue item (12473)
        PlannedAction(
            priority="P1",
            kind="WAIT_RESOURCES",
            planet_id=12473,
            planet_coords="02:380:06",
            target_id=1,
            target_name="Pig iron mine",
            target_level=32,
            cost=Resources(pig_iron=15_000_000),
            missing=Resources(pig_iron=7_900_156),
            reason="Manual queue: Pig iron mine L32",
            manual_queue_id=42,
            executable_now=False,
        ),
        # P0 step (12474)
        PlannedAction(
            priority="P0",
            kind="WAIT_RESOURCES",
            planet_id=12474,
            planet_coords="02:379:04",
            target_id=8,
            target_name="Research lab",
            target_level=15,
            cost=Resources(pig_iron=30_000_000),
            missing=Resources(pig_iron=8_680_719),
            reason="P0 unlock Research lab L15",
            executable_now=False,
        ),
        # Priced save passing >= 1.5x (12475)
        PlannedAction(
            priority="P1",
            kind="WAIT_RESOURCES",
            planet_id=12475,
            planet_coords="02:379:06",
            target_id=3,
            target_name="Kryptonite mine",
            target_level=28,
            cost=Resources(pig_iron=20_000_000, kryptonite=40_000_000),
            missing=Resources(pig_iron=7_588_710, kryptonite=38_000_000),
            reason="AI-Planner #1: Kryptonite mine L28 (payback 0.1d)",
            executable_now=False,
        ),
    ]

    acts = plan_ai_blast_furnace_throttles(
        st_cases,
        waiting,
        [],
        cfg,
        enable_donor_smelting=True,
        enable_surplus_smelting=True,
        ai_plan_result=ai_plan,
        now_ts=BASE_TS,
    )
    off_pids = {a.planet_id for a in acts if a.target_level == 0}
    # Exactly the 6 allowed-cause colonies turn OFF; all remaining 8 healthy colonies stay ON!
    assert off_pids == {12476, 12471, 12472, 12473, 12474, 12475}
