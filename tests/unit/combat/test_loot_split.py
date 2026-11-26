"""Unit tests for `loot-split`: exact quarter-pass plunder law, cargo sizing, ranking, A2 floor, and s3 payback."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from backend.combat._loot_split import (
    available_loot_tuple,
    compute_quarter_pass_loot,
    marginal_loot_steps,
    weighted_resource_value,
)
from backend.combat.raid_fleet import select_raid_fleet
from backend.combat.simulator import CombatReport, score_raid_target, simulate_raid_outcome
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.core.page_cost import should_hold_attack_by_page_cost, should_hold_attack_candidate
from backend.core.raid_ships import parse_raid_fleet_note
from backend.parsing.models import GalaxySlot, SpyReport
from backend.planner.heuristics import compute_raid_cargo_target, plan_fleet_and_attack_actions

_BERLIN = ZoneInfo("Europe/Berlin")
_RESEARCH = {"r4": 8, "r5": 8, "r6": 8, "r8": 4, "r9": 4, "r10": 4}
_W_STARBASE = {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 0.093, "spice": 0.02}
_W_METAL_ONLY = {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 0.0, "spice": 0.0}

# Integer-exact battles from `battle_reports` joined against their prior `spy_reports` (`(spy_tuple, pct, cap, loot_tuple)`),
# covering #597's multi-pass cases and 50/53/57/65/70% plunder rates down to 0..3 remainder units.
_DB_EXACT_FIXTURES: tuple[tuple[int, str, tuple[int, int, int, int], int, int, tuple[int, int, int, int]], ...] = (
    (
        15872,
        "02:329:07",
        (1_966_861, 6_930_042, 8_084_091, 3_566_727),
        65,
        11_500_000,
        (449_218, 4_402_343, 4_761_718, 1_886_718),
    ),
    (
        15598,
        "02:339:07",
        (1_923_982, 6_684_397, 7_842_171, 3_888_831),
        65,
        11_750_000,
        (917_968, 3_855_468, 4_589_843, 2_386_718),
    ),
    (15041, "02:368:15", (176_589, 615_494, 718_453, 374_412), 70, 960_000, (75_000, 315_000, 315_000, 255_000)),
    (
        14783,
        "02:339:07",
        (1_355_414, 4_727_466, 5_513_387, 2_787_648),
        57,
        5_960_000,
        (465_625, 1_955_625, 1_955_625, 1_583_125),
    ),
    (
        13759,
        "02:283:02",
        (2_644_473, 9_239_945, 10_790_585, 5_874_954),
        57,
        11_000_000,
        (859_375, 3_609_375, 3_609_375, 2_921_875),
    ),
    (
        13753,
        "02:283:02",
        (2_644_473, 9_239_945, 10_790_585, 5_874_954),
        57,
        9_500_000,
        (593_750, 2_968_750, 2_968_750, 2_968_750),
    ),
    (
        13507,
        "02:303:03",
        (2_864_437, 10_018_097, 11_691_159, 5_871_951),
        70,
        17_250_000,
        (539_062, 7_007_812, 7_007_812, 2_695_312),
    ),
    (
        13264,
        "02:303:03",
        (2_844_114, 9_946_982, 11_608_190, 5_830_214),
        65,
        12_000_000,
        (750_000, 3_750_000, 3_750_000, 3_750_000),
    ),
    (13022, "02:373:05", (126_862, 439_865, 514_098, 250_382), 50, 450_000, (35_156, 147_656, 147_656, 119_531)),
    (11356, "02:382:12", (18_512, 62_408, 73_146, 34_758), 70, 120_000, (9_843, 39_843, 47_343, 22_968)),
    (
        11347,
        "02:329:07",
        (1_781_025, 6_230_609, 7_269_471, 3_196_899),
        57,
        5_000_000,
        (312_500, 1_562_500, 1_562_500, 1_562_500),
    ),
    (
        11345,
        "02:303:03",
        (4_636_199, 16_230_578, 18_936_564, 9_524_663),
        65,
        18_250_000,
        (1_140_625, 5_703_125, 5_703_125, 5_703_125),
    ),
    (10087, "02:373:05", (167_030, 604_553, 707_230, 339_293), 70, 990_000, (30_937, 402_187, 402_187, 154_687)),
    (7437, "02:387:05", (18_687, 63_010, 73_840, 35_022), 70, 90_000, (7_031, 29_531, 29_531, 23_906)),
    (7433, "02:349:09", (153_228, 534_109, 623_865, 264_320), 57, 480_000, (30_000, 150_000, 150_000, 150_000)),
    (6130, "02:357:08", (255_640, 893_582, 1_042_677, 512_740), 65, 1_000_000, (62_500, 312_500, 312_500, 312_500)),
    (3243, "02:357:08", (255_640, 893_582, 1_042_677, 512_740), 57, 630_000, (39_375, 196_875, 196_875, 196_875)),
    (
        3229,
        "02:339:07",
        (767_038, 2_691_148, 3_140_376, 1_587_740),
        57,
        1_750_000,
        (109_375, 546_875, 546_875, 546_875),
    ),
    (3226, "01:382:03", (268_548, 938_699, 1_095_321, 620_205), 57, 660_000, (41_250, 206_250, 206_250, 206_250)),
    (2530, "02:400:05", (339_188, 78_541, 148_058, 48_738), 57, 120_000, (37_500, 37_500, 37_500, 7_500)),
    (2430, "02:373:05", (126_196, 427_640, 505_920, 225_408), 57, 390_000, (24_375, 121_875, 121_875, 121_875)),
    (2429, "02:400:05", (91_609, 32_314, 56_537, 15_605), 65, 60_000, (18_750, 18_750, 18_750, 3_750)),
    (2426, "02:373:05", (313_162, 1_091_512, 1_274_098, 619_807), 57, 840_000, (52_500, 262_500, 262_500, 262_500)),
    (2424, "02:400:05", (89_061, 31_415, 54_964, 15_171), 65, 60_000, (18_750, 18_750, 18_750, 3_750)),
    (1749, "02:366:15", (60_824, 16_485, 52_884, 0), 53, 32_220, (11_746, 8_726, 11_746, 0)),
    (1748, "02:400:05", (222_284, 65_165, 107_423, 41_038), 53, 180_500, (78_968, 33_843, 56_406, 11_281)),
    (1746, "02:378:15", (238_709, 86_680, 177_681, 13_864), 50, 30_480, (9_525, 9_525, 9_525, 1_905)),
    (1693, "02:378:15", (238_709, 86_680, 177_681, 13_864), 57, 180_000, (63_281, 46_406, 63_281, 7_031)),
    (1553, "02:400:05", (86_701, 30_583, 53_509, 14_771), 50, 30_360, (9_487, 9_487, 9_487, 1_897)),
    (1551, "02:400:05", (86_701, 30_583, 53_509, 14_771), 50, 60_000, (19_921, 15_234, 19_921, 4_921)),
)


@pytest.mark.parametrize(("battle_id", "coords", "spy", "pct", "cap", "expected"), _DB_EXACT_FIXTURES)
def test_exact_quarter_pass_law_matches_30_db_battle_reports(
    battle_id: int,
    coords: str,
    spy: tuple[int, int, int, int],
    pct: int,
    cap: int,
    expected: tuple[int, int, int, int],
) -> None:
    avail = available_loot_tuple(Resources(*spy), plunder_percent=pct)
    assert compute_quarter_pass_loot(avail, cap) == expected, f"battle {battle_id} ({coords})"

    # Verify via `simulate_raid_outcome` with real `SpyReport` and an integer-cargo hull.
    # For non-divisible test caps (e.g. 32,220 or 990,000), test exact `fleet_cargo_capacity` on exact-s1/s2 caps too.
    if cap % 6_000 == 0:
        report = SpyReport(target_coords=coords, resources=Resources(*spy), is_spacia=True)
        est = simulate_raid_outcome({"s1": cap // 6_000}, report, plunder_percent=pct)
        assert est.expected_loot == Resources(*expected), f"sim mismatch battle {battle_id}"


def test_597_named_six_pass_and_uniform_battles() -> None:
    # Battle #15054 (`02:368:15`): 6-pass convergence with remainder 3 dropped (`sum=899,997` out of 900,000 cap).
    avail_15054 = (74_926, 400_000, 400_000, 225_219)
    assert compute_quarter_pass_loot(avail_15054, 900_000) == (74_926, 299_926, 299_926, 225_219)
    # Battle #15874 (`02:283:02`): all 4 above 2,750,000 -> uniform 25/25/25/25.
    assert compute_quarter_pass_loot((3_000_000, 5_000_000, 6_000_000, 3_100_000), 11_000_000) == (
        2_750_000,
        2_750_000,
        2_750_000,
        2_750_000,
    )
    # Battle #13507 (`02:303:03`): multi-pass residual `rem = 2` dropped (`sum=17,249,998` out of 17,250,000 cap).
    avail_13507 = (1_000_000, 10_000_000, 10_000_000, 3_000_000)
    assert compute_quarter_pass_loot(avail_13507, 17_250_000) == (539_062, 7_007_812, 7_007_812, 2_695_312)
    # Battle #13264 (`02:303:03`): exact two-pass 6.25/31.25/31.25/31.25 split for 12M cap.
    assert compute_quarter_pass_loot((1_600_000, 5_600_000, 6_600_000, 3_800_000), 12_000_000) == (
        750_000,
        3_750_000,
        3_750_000,
        3_750_000,
    )


def test_select_raid_fleet_crosses_into_31_40pct_metal_zone_and_avoids_overfill_resonance() -> None:
    # 1) Adding slow s2 hulls (30k each) jumps cap from 250k -> 520k (`1x s3 + 9x s2`), raising Metal yield
    # from 25% (`62.5k`) -> 37.5% (`195k`) while trimming past `10x s2` (`550k` resonance cliff -> `163k` Metal).
    rep_jump = CombatReport(
        target_coords="02:283:02",
        resources=Resources(pig_iron=160_000, metal=400_000, kryptonite=400_000, spice=240_000),
    )
    chosen_jump = select_raid_fleet(
        {"s3": 1, "s2": 10},
        rep_jump,
        "02:380:12",
        "02:283:02",
        researches=_RESEARCH,
        plunder_percent=50,
        resource_weights=_W_STARBASE,
    )
    assert chosen_jump == {"s3": 1, "s2": 9}

    # 2) Non-monotonic resonance guard: when avail Metal = 200k and P/K/S = 500k (at 50%: raw 1000k/400k/1000k/1000k),
    # 800k cargo (2x s3 + 10x s2) gets 100% of Metal (200k), whereas 1,400k (2x s3 + 30x s2) skips M in Pass 1 and
    # only gets 87.5k Metal! Weighted selection picks exactly 2x s3 + 10x s2, leaving 20x s2 free and +112.5k more Metal.
    rep_res = CombatReport(
        target_coords="02:303:03",
        resources=Resources(pig_iron=1_000_000, metal=400_000, kryptonite=1_000_000, spice=1_000_000),
    )
    chosen_trim = select_raid_fleet(
        {"s3": 2, "s2": 30},
        rep_res,
        "02:380:12",
        "02:303:03",
        researches=_RESEARCH,
        plunder_percent=50,
        resource_weights=_W_STARBASE,
    )
    assert chosen_trim == {"s3": 2, "s2": 10}

    # 3) Non-monotonic resonance ALSO trims excess fast s3 hulls without adding slow s2 hulls:
    # `4x s3` (1,000k) skips Metal (200k < 250k) in Pass 1 and only gets 125k Metal;
    # `3x s3` (750k <= 4*200k) gets 187.5k Metal (`+62.5k` more!) and leaves `1x s3` + `10x s2` idle.
    rep_sat = CombatReport(
        target_coords="02:303:03",
        resources=Resources(pig_iron=1_000_000, metal=400_000, kryptonite=1_000_000, spice=400_000),
    )
    assert select_raid_fleet(
        {"s3": 4, "s2": 10},
        rep_sat,
        "02:380:12",
        "02:303:03",
        researches=_RESEARCH,
        plunder_percent=50,
        resource_weights=_W_STARBASE,
    ) == {"s3": 3}

    # 4) Pig-only scouted target yields 0 under Metal-only weights -> {}; unscouted still sends all raid hulls.
    rep_pig = CombatReport(target_coords="02:303:03", resources=Resources(pig_iron=2_000_000))
    assert (
        select_raid_fleet(
            {"s3": 2, "s2": 5}, rep_pig, "02:380:12", "02:303:03", researches=_RESEARCH, resource_weights=_W_METAL_ONLY
        )
        == {}
    )
    rep_unscouted = CombatReport(target_coords="02:303:03", resources=Resources())
    assert select_raid_fleet(
        {"s3": 2, "s4": 10},
        rep_unscouted,
        "02:380:12",
        "02:303:03",
        researches=_RESEARCH,
        resource_weights=_W_METAL_ONLY,
    ) == {"s4": 10, "s3": 2}


def test_weighted_ranking_and_a2_page_cost_floor() -> None:
    # A2 floor: 40k Pig + 5k Metal survives neutral 13k gate, but is held under Starbase Metal-eq (5,000 < 13,000).
    loot = Resources(pig_iron=40_000, metal=5_000)
    assert should_hold_attack_by_page_cost(expected_loot=45_000, threshold_res=13_000.0) is False
    assert (
        should_hold_attack_by_page_cost(
            expected_loot=45_000,
            threshold_res=13_000.0,
            loot_resources=loot,
            resource_weights=_W_STARBASE,
        )
        is True
    )
    # Unified view_price + page_threshold gate (`should_hold_attack_candidate` from 8f8fa47f):
    assert (
        should_hold_attack_candidate(
            expected_loot=weighted_resource_value(loot, _W_STARBASE),
            page_threshold=13_000.0,
            view_price_res=8_000,
            is_spacia=True,
            status_color="yellow",
        )
        == 13_000.0
    )
    assert (
        should_hold_attack_candidate(
            expected_loot=weighted_resource_value(loot, _W_STARBASE),
            page_threshold=0.0,
            view_price_res=8_000,
            is_spacia=False,
            status_color="yellow",
        )
        == 8_000.0
    )

    # Planner ranking & A2 hold with real GameState / PlanetState / GalaxySlot / StrategyConfig dataclasses.
    now = datetime(2026, 11, 25, 19, 0, tzinfo=_BERLIN).timestamp()
    hub = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=25,
        fields_used=60,
        fields_max=320,
        resources=Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(1000, 500),
        buildings={
            "b1": 15,
            "b2": 15,
            "b3": 15,
            "b4": 10,
            "b9": 10,
            "b10": 1,
        },  # only 2 fleet slots (1 base+b10? b10=1 -> 2 slots)
        ships={"s3": 2},
    )
    # 1 slot + 1 probe/hold -> 2 targets equidistant at 02:381:01 (Pig-rich) vs 02:381:02 (Metal-rich)
    t_pig = {
        "coords": "02:381:01",
        "owner": "Spacia",
        "planet_name": "Spacia Pig",
        "is_spacia": True,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": now - 60.0,
        "resources": {"pig_iron": 2_000_000, "metal": 100_000, "kryptonite": 100_000, "spice": 100_000},
    }
    t_met = {
        "coords": "02:381:02",
        "owner": "Spacia",
        "planet_name": "Spacia Metal",
        "is_spacia": True,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": now - 60.0,
        "resources": {"pig_iron": 100_000, "metal": 1_000_000, "kryptonite": 100_000, "spice": 100_000},
    }
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now,
        planets=(hub,),
        active_planet_id=101,
        researches=dict(_RESEARCH),
        specs={"fleeter": 2},
        raid_targets=(t_pig, t_met),
    )
    cfg = StrategyConfig(
        planner_mode="priority",
        allow_multi_planet=False,
        allow_raids=True,
        allow_galaxy_scan=False,
        allow_colonize=False,
        allow_transport=False,
        allow_shipyard=False,
        reserved_spy_slots=0,
    )
    # Neutral 1:1:1:1 picks Pig-rich target (higher raw stock 2.3M > 1.3M)
    acts_neutral = [
        a for a in plan_fleet_and_attack_actions(st, config=cfg, now_ts=now) if a.kind == "ATTACK" and a.executable_now
    ]
    assert acts_neutral[0].target_name.startswith("02:381:01")
    # Starbase Metal-eq picks Metal-rich target first (`1.0M M` beats `2.0M Pig + 0.1M M`)
    acts_sb = [
        a
        for a in plan_fleet_and_attack_actions(st, config=cfg, now_ts=now, resource_weights=_W_STARBASE)
        if a.kind == "ATTACK" and a.executable_now
    ]
    assert acts_sb[0].target_name.startswith("02:381:02")
    assert parse_raid_fleet_note(acts_sb[0].reason) == {"s3": 2}

    # Check score_raid_target exposes weighted metrics when weights supplied
    slot = GalaxySlot(coords="02:381:02", position=2, owner="Spacia", status_color="yellow", is_spacia=True)
    rep = SpyReport(
        target_coords="02:381:02", owner="Spacia", resources=Resources(100_000, 1_000_000, 100_000, 100_000)
    )
    rec = score_raid_target(
        "02:380:12",
        slot,
        rep,
        {"s3": 2},
        attacker_researches=_RESEARCH,
        plunder_percent=57,
        resource_weights=_W_STARBASE,
    )
    assert rec is not None
    assert rec.combat.expected_loot == Resources(52_734, 341_796, 52_734, 52_734)
    assert abs(rec.weighted_loot - 347_754.942) < 1e-3


def test_s3_marginal_payback_with_resource_weights_drops_zero_metal_and_weights_cost() -> None:
    now = datetime(2026, 11, 25, 19, 0, tzinfo=_BERLIN).timestamp()
    p1 = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 10, "b8": 5, "b9": 10, "b10": 6},
        resources=Resources(0, 1_000_000, 1_000_000, 0),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s3": 10},
    )
    cfg = StrategyConfig(planner_mode="priority", raid_cargo_auto=True, allow_shipyard=True, allow_multi_planet=True)

    # Shortfall with huge Pig iron ONLY and ZERO Metal left after cargo_sent -> 0 payback under Metal-only weights!
    sf_pig_left = [
        {
            "ts": now - 3600.0,
            "rt_s": 4.0 * 3600.0,
            "ships": {"s3": 4},
            "remaining_stock": {"pig_iron": 10_000_000, "metal": 100_000, "kryptonite": 0, "spice": 0},
            "won_total": 1_000_000,
        }
    ]
    st_pig = GameState(
        timestamp=now,
        universe_id=1,
        user_id=1,
        nickname="Cmdr",
        planets=(p1,),
        researches=dict(_RESEARCH),
        specs={"fleeter": 2},
        raid_stats={"raid_shortfalls": sf_pig_left},
    )
    plan_neutral = compute_raid_cargo_target(st_pig, cfg, now_ts=now)
    plan_metal = compute_raid_cargo_target(st_pig, cfg, now_ts=now, resource_weights=_W_METAL_ONLY)
    assert plan_neutral.want > plan_neutral.cargo_have
    assert plan_metal.want == 0 and plan_metal.block == 0

    # Absurd huge integer overflow guard with weights enabled
    huge = 10**400
    assert weighted_resource_value(Resources(huge, huge, 0, 0), _W_STARBASE) > 0.0
    assert compute_quarter_pass_loot((huge, huge, huge, huge), 4 * huge) == (huge, huge, huge, huge)
    assert compute_quarter_pass_loot((huge, huge, huge, huge), huge) == (huge // 4, huge // 4, huge // 4, huge // 4)
    assert marginal_loot_steps(
        (100_000, 500_000, 500_000, 100_000), base_cap=0, step_cap=250_000, max_steps=4, resource_weights=_W_STARBASE
    )
