"""Unit tests for raid cargo sizing (`compute_raid_cargo_target`) and Transmitter auto-growth."""

from __future__ import annotations

import pytest

from backend.core import catalog
from backend.core.config import StrategyConfig
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
)
from backend.planner.heuristics import (
    AI_RAID_CARGO_TAG,
    compute_raid_cargo_target,
    filter_shipyard_actions_by_spare_budget,
    plan_actions,
    plan_fleet_and_attack_actions,
    plan_interplanet_stationing,
    plan_interplanet_transports,
)
from backend.planner.plan_eval import build_plan_eval_sample
from backend.planner.provenance import PLAN_TAG_RAID_CARGO, PLAN_TAGS, classify_plan_reason


def _planet(
    pid: int,
    coords: str,
    *,
    wf: int = 8,
    ships: dict[str, int] | None = None,
    resources: Resources | None = None,
    ptype: str = "normal",
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Colony-{pid}",
        coords=coords,
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(500, 400),
        planet_type=ptype,
        buildings={"b1": 15, "b2": 10, "b3": 15, "b4": 15, "b9": wf, "b10": 8},
        building_offers=(
            BuildingOffer(1, "Pig iron mine", 15, 16, Resources(200_000, 100_000, 50_000, 0), True, "Build"),
        ),
        resources=resources or Resources(0, 5_000_000, 5_000_000, 0),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=ships or {},
    )


def _spacia_target(
    coords: str,
    *,
    pig: int = 0,
    metal: int = 0,
    kryp: int = 0,
    spice: int = 0,
    fleet: dict[str, int] | None = None,
    defense: dict[str, int] | None = None,
    blocked_until_ts: float = 0.0,
    last_spied_ts: float = 1_700_000_000.0,
) -> dict[str, object]:
    return {
        "coords": coords,
        "owner": "Spacia",
        "planet_name": "Spacia",
        "is_spacia": True,
        "status_color": "purple",
        "has_spy_intel": True,
        "last_spied_ts": last_spied_ts,
        "blocked_until_ts": blocked_until_ts,
        "resources": {"pig_iron": pig, "metal": metal, "kryptonite": kryp, "spice": spice},
        "fleet": fleet or {},
        "defense": defense or {},
    }


def _state(
    *planets: PlanetState,
    targets: tuple[dict[str, object], ...] = (),
    queues: tuple[QueueJob, ...] = (),
    specs: dict[str, int] | None = None,
    raid_stats: dict[str, object] | None = None,
    speedup: float = 20.0,
    r5: int = 8,
) -> GameState:
    return GameState(
        universe_id=1,
        user_id=1,
        nickname="Commander",
        timestamp=1_700_001_000.0,
        speedup_factor=speedup,
        active_planet_id=planets[0].planet_id if planets else None,
        planets=planets,
        researches={"r4": 8, "r5": r5},
        specs=specs if specs is not None else {"fleeter": 2},
        active_queues=queues,
        raid_targets=targets,
        raid_stats=raid_stats or {},
    )


def test_no_lootable_and_filters_return_empty_target() -> None:
    p1 = _planet(101, "02:380:12", ships={"s3": 7})
    now = 1_700_001_000.0
    # Defended, blocked by raid risk, bash-capped, and below floor are all excluded from lootable_now.
    blocked = _spacia_target("02:380:01", metal=100_000_000, blocked_until_ts=now + 3600.0)
    defended = _spacia_target("02:380:02", metal=100_000_000, fleet={"s4": 10})
    bash_capped = _spacia_target("02:380:03", metal=100_000_000)
    tiny = _spacia_target("02:380:04", pig=100)
    history = [{"target_coords": "02:380:03", "attacked_ts": now - 600.0 - i * 60.0} for i in range(4)]
    st = _state(p1, targets=(blocked, defended, bash_capped, tiny), raid_stats={"history": history})

    plan = compute_raid_cargo_target(st, StrategyConfig(raid_min_loot_spice_eq=1500.0), now_ts=now)
    assert plan.lootable_now == 0
    assert plan.want == 0
    assert plan.block == 0
    assert plan.action is None


def test_live_scale_example_picks_highest_wf_and_sizes_40_block() -> None:
    # 7 s3 + 108 s2 + 25 s1 = 1,750,000 + 3,240,000 + 150,000 -> adjust to 3,170,000 with 7 s3 + 47 s2 + 1 s1?
    # Wait: 7*250k + 47*30k + 1*6k -> use exact fleet from issue: 7 s3 + 47 s2 + 2 s1 or check 235M @ 57% = 133.95M!
    # With 7 s3 + 108 s2 + 25 s1 -> 1.75M + 3.24M + 0.15M = 5.14M cargo; use 7 s3 + 47 s2 + 2 s1 = 3.172M -> 3.2M.
    p_low = _planet(101, "02:380:10", wf=8, ships={"s3": 4, "s2": 30, "s4": 50})
    p_high = _planet(102, "02:380:12", wf=10, ships={"s3": 3, "s2": 17, "s1": 2})
    # 235,087,720 total stock * 57% -> 134,000,000 lootable.
    tgt = _spacia_target("02:382:07", pig=22_000_000, metal=77_000_000, kryp=90_000_000, spice=46_087_720)
    st = _state(p_low, p_high, targets=(tgt,), specs={"fleeter": 2})

    res = compute_raid_cargo_target(st, StrategyConfig(), now_ts=1_700_001_000.0)
    assert res.lootable_now == 134_000_000
    assert res.cargo_have == 3_172_000
    assert res.want == 67_000_000
    assert res.s3_owned == 7
    assert res.s3_queued == 0
    assert res.block == 40
    assert res.planet_id == 102
    assert res.order_qty == 40
    assert res.loot_per_cargo_per_hour == pytest.approx(0.25)
    assert res.payback_hours == pytest.approx(0.8)
    assert res.action is not None
    assert res.action.priority == "P1"
    assert res.action.target_id == 3
    assert res.action.target_level == 40
    assert res.action.reason == (
        "[Raid cargo target] 40 Transmitters: lootable 134.0M, cargo 3.2M, want 67.0M, rate 0.25/h, pays back in 0.8 h"
    )
    assert classify_plan_reason("BUILD_SHIP", res.action.reason) == (PLAN_TAG_RAID_CARGO, None)
    assert PLAN_TAG_RAID_CARGO in PLAN_TAGS


def test_tie_break_60_owned_cap_reached_and_own_raids_subtraction() -> None:
    # WF ties at 9: 202 has more docked raid hulls (15 vs 5) -> 202 wins.
    p_a = _planet(201, "02:380:10", wf=9, ships={"s3": 5, "s2": 5})
    p_b = _planet(202, "02:380:12", wf=9, ships={"s3": 55, "s4": 20})
    tgt = _spacia_target("02:382:07", metal=200_000_000, kryp=100_000_000, last_spied_ts=1_700_000_000.0)
    # 60 owned -> block 20.
    st_60 = _state(p_a, p_b, targets=(tgt,))
    res_60 = compute_raid_cargo_target(st_60, StrategyConfig(), now_ts=1_700_001_000.0)
    assert res_60.s3_owned == 60
    assert res_60.block == 20
    assert res_60.planet_id == 202

    # Cap reached at 600 -> block 0, action None.
    p_cap = _planet(202, "02:380:12", wf=9, ships={"s3": 600})
    res_cap = compute_raid_cargo_target(_state(p_cap, targets=(tgt,)), StrategyConfig(), now_ts=1_700_001_000.0)
    assert res_cap.block == 0
    assert res_cap.action is None

    # Own raid since report subtracted from lootable_now.
    stats = {
        "history": [
            {
                "target_coords": "02:382:07",
                "attacked_ts": 1_700_000_500.0,
                "loot": {"metal": 199_000_000, "kryptonite": 99_000_000},
            }
        ]
    }
    res_after = compute_raid_cargo_target(
        _state(p_a, p_b, targets=(tgt,), raid_stats=stats), StrategyConfig(), now_ts=1_700_001_000.0
    )
    assert res_after.lootable_now == (1_000_000 * 57) // 100 * 2


def test_queued_counted_and_busy_factory_holds_new_order() -> None:
    p_high = _planet(102, "02:380:12", wf=10, ships={"s3": 7})
    p_other = _planet(101, "02:380:10", wf=8)
    tgt = _spacia_target("02:382:07", metal=200_000_000, kryp=100_000_000)

    # 10 queued on the other colony count toward the 40 block -> 30 remaining on p_high.
    q_other = (QueueJob("fleet", "Transmitter", detail="Shipyard: 10 queued", origin_coords="02:380:10"),)
    res_other = compute_raid_cargo_target(
        _state(p_other, p_high, targets=(tgt,), queues=q_other), StrategyConfig(), now_ts=1_700_001_000.0
    )
    assert res_other.s3_queued == 10
    assert res_other.factory_busy is False
    assert res_other.block == 30
    assert res_other.order_qty == 30

    # Live busy queue box on chosen planet without count -> s3_queued is None, factory_busy=True, no duplicate order.
    q_busy = (QueueJob("fleet", "Transmitter", detail="Shipyard (14%)", origin_coords="02:380:12"),)
    res_busy = compute_raid_cargo_target(
        _state(p_high, targets=(tgt,), queues=q_busy), StrategyConfig(), now_ts=1_700_001_000.0
    )
    assert res_busy.s3_queued is None
    assert res_busy.factory_busy is True
    assert res_busy.action is None


def _band2_raid_stats(now: float, cargo_have: int, *, payback_h: float = 24.0) -> dict[str, object]:
    """Build 24h won battle_reports producing exact `payback_h` for s3 (50k cost / 250k cargo)."""
    # rate = (50_000 / 250_000) / payback_h = 0.2 / payback_h; won_loot = rate * 24 * cargo_have.
    won_loot = int(round((0.2 / payback_h) * 24.0 * max(1, cargo_have)))
    return {"battle_reports": [{"ts": now - 3600.0, "won": True, "loot": {"metal": won_loot}}]}


def test_reserve_partial_order_floor_and_48h_package_clamp(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_700_001_000.0
    tgt = _spacia_target("02:382:07", metal=200_000_000, kryp=100_000_000)
    next_build = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="Metal mine",
        target_level=20,
        cost=Resources(metal=500_000, kryptonite=400_000),
        reason="AI-Planner #1: Metal mine",
        executable_now=True,
    )
    band2_stats = _band2_raid_stats(now, 250_000, payback_h=24.0)

    # In Band 2 (24h payback -> P2 from surplus): stock 580k M / 480k K -> surplus 3 ships < 5 -> no order.
    p_tight = _planet(101, "02:380:12", wf=10, ships={"s3": 1}, resources=Resources(0, 580_000, 480_000, 0))
    res_tight = compute_raid_cargo_target(
        _state(p_tight, targets=(tgt,), raid_stats=band2_stats),
        StrategyConfig(),
        existing_plan=(next_build,),
        now_ts=now,
    )
    assert res_tight.action is None

    # In Band 2: stock 750k M / 650k K -> surplus 250k M / 250k K = 10 ships >= 5 -> P2 partial order 10.
    p_part = _planet(101, "02:380:12", wf=10, ships={"s3": 1}, resources=Resources(0, 750_000, 650_000, 0))
    res_part = compute_raid_cargo_target(
        _state(p_part, targets=(tgt,), raid_stats=band2_stats),
        StrategyConfig(),
        existing_plan=(next_build,),
        now_ts=now,
    )
    assert res_part.action is not None
    assert res_part.action.priority == "P2"
    assert res_part.action.target_level == 10
    assert res_part.action.missing.is_zero()

    # 48h package clamp: with base_build_time_s=160_000s at wf=8, speedup=1 -> 20_000s/ship -> 48h fits 8.
    monkeypatch.setitem(catalog.SHIPS["transmitter"], "base_build_time_s", 160_000.0)
    p_slow = _planet(101, "02:380:12", wf=8, resources=Resources(0, 5_000_000, 5_000_000, 0))
    res_48h = compute_raid_cargo_target(_state(p_slow, targets=(tgt,), speedup=1.0), StrategyConfig(), now_ts=now)
    assert res_48h.action is not None
    assert res_48h.action.target_level == 8


def test_both_modes_budget_exemption_no_transport_and_plan_eval_key() -> None:
    p1 = _planet(101, "02:380:12", wf=10, ships={"s3": 7}, resources=Resources(0, 5_000_000, 5_000_000, 0))
    p2 = _planet(102, "02:381:12", wf=1, resources=Resources(0, 10_000_000, 10_000_000, 0))
    tgt = _spacia_target("02:382:07", metal=200_000_000, kryp=100_000_000)
    st = _state(p1, p2, targets=(tgt,))

    # Hybrid mode + spare-budget filter exemption (even with 0 spare budget).
    cfg_hybrid = StrategyConfig(planner_mode="ai_planner", allow_shipyard=True, allow_transport=True)
    zero_budget = {
        "available_budget": {"pig_iron": 0.0, "metal": 0.0, "kryptonite": 0.0, "spice": 0.0},
        "urgent_replacements": {},
    }
    fleet_acts = plan_fleet_and_attack_actions(st, config=cfg_hybrid, spare_budget=zero_budget, now_ts=1_700_001_000.0)
    raid_ships = [a for a in fleet_acts if a.kind == "BUILD_SHIP" and AI_RAID_CARGO_TAG in a.reason]
    assert len(raid_ships) == 1
    assert raid_ships[0].executable_now is True
    assert raid_ships[0].target_level == 40
    # Regular fighter order should be filtered out by zero_budget if tested directly.
    held = filter_shipyard_actions_by_spare_budget(
        st,
        [
            raid_ships[0],
            PlannedAction(
                "P2",
                "BUILD_SHIP",
                101,
                "02:380:12",
                "Small fighter",
                "quota",
                target_id=4,
                target_level=1,
                cost=Resources(metal=1000),
                executable_now=True,
            ),
        ],
        zero_budget,
    )
    assert held[0].executable_now is True
    assert held[1].executable_now is False

    # Priority mode also emits it, and no transport request or stationing of s3 is created.
    prio_acts = plan_actions(
        st, config=StrategyConfig(planner_mode="priority", allow_transport=True), now_ts=1_700_001_000.0
    )
    prio_raid_ships = [a for a in prio_acts if a.kind == "BUILD_SHIP" and AI_RAID_CARGO_TAG in a.reason]
    assert len(prio_raid_ships) == 1
    assert prio_raid_ships[0].target_level == 40
    assert plan_interplanet_transports(st, cfg_hybrid, existing_plan=prio_raid_ships) == []
    assert plan_interplanet_stationing(st, cfg_hybrid) == []

    # plan_eval key populated with all required fields.
    sample = build_plan_eval_sample(st, fleet_acts, config=cfg_hybrid, now_ts=1_700_001_000.0)
    rc = sample["empire"]["raid_cargo"]
    assert set(rc.keys()) == {
        "lootable_now",
        "cargo_have",
        "want",
        "s3_owned",
        "s3_queued",
        "block",
        "factory_busy",
        "loot_per_cargo_per_hour",
        "payback_hours",
    }
    assert rc["block"] == 40
    assert rc["s3_owned"] == 7
    assert rc["payback_hours"] == pytest.approx(0.8)


def test_p01_research_build_ship_sum_reserved_and_p2_not_reserved() -> None:
    now = 1_700_001_000.0
    tgt = _spacia_target("02:382:07", metal=200_000_000, kryp=100_000_000)
    band2_stats = _band2_raid_stats(now, 250_000, payback_h=24.0)

    # In Band 2: P1 RESEARCH costing more Metal than stock prevents Transmitter order even with huge Kryptonite spare.
    p_res = _planet(101, "02:380:12", wf=10, ships={"s3": 1}, resources=Resources(0, 600_000, 10_000_000, 0))
    p1_research = PlannedAction(
        priority="P1",
        kind="RESEARCH",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=6,
        target_name="Warp engine",
        target_level=8,
        cost=Resources(metal=1_200_000, kryptonite=200_000),
        reason="Research program: Warp engine L8/10",
        executable_now=False,
    )
    res_blocked = compute_raid_cargo_target(
        _state(p_res, targets=(tgt,), raid_stats=band2_stats),
        StrategyConfig(),
        existing_plan=(p1_research,),
        now_ts=now,
    )
    assert res_blocked.action is None

    # RESEARCH + BUILD + P1 BUILD_SHIP sums are reserved, while P2 actions are NOT reserved.
    p_mix = _planet(101, "02:380:12", wf=10, ships={"s3": 1}, resources=Resources(0, 1_500_000, 1_500_000, 0))
    p1_build = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="Development center",
        target_level=12,
        cost=Resources(metal=300_000, kryptonite=300_000),
        reason="AI-Planner #2: Development center",
        executable_now=True,
    )
    p1_ship = PlannedAction(
        priority="P1",
        kind="BUILD_SHIP",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=8,
        target_name="Colony ship",
        target_level=2,
        cost=Resources(metal=50_000, kryptonite=50_000),
        reason="Starbase/Colony P1 ship",
        executable_now=True,
    )
    p2_ignored = PlannedAction(
        priority="P2",
        kind="BUILD",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="Pig iron mine",
        target_level=20,
        cost=Resources(metal=10_000_000, kryptonite=10_000_000),
        reason="Best mine ROI",
        executable_now=False,
    )
    # P1 reserve sum: 800k + 300k + 2*50k = 1.2M Metal -> 300k surplus = 12 ships (P2 10M ignored).
    p1_research_fit = PlannedAction(
        priority="P1",
        kind="RESEARCH",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=6,
        target_name="Warp engine",
        target_level=8,
        cost=Resources(metal=800_000, kryptonite=200_000),
        reason="Research program: Warp engine L8/10",
        executable_now=True,
    )
    res_mix = compute_raid_cargo_target(
        _state(p_mix, targets=(tgt,), raid_stats=band2_stats),
        StrategyConfig(),
        existing_plan=(p1_research_fit, p1_build, p1_ship, p2_ignored),
        now_ts=now,
    )
    assert res_mix.action is not None
    assert res_mix.action.priority == "P2"
    assert res_mix.action.target_level == 12

    # priority_resource_need fallback still holds when no P0/P1 action in existing_plan matches.
    res_fallback = compute_raid_cargo_target(
        _state(p_mix, targets=(tgt,), raid_stats=band2_stats),
        StrategyConfig(),
        existing_plan=(p2_ignored,),
        priority_resource_need={101: Resources(metal=500_000)},
        now_ts=now,
    )
    assert res_fallback.action is None


def test_payback_three_bands_24h_filter_and_no_history_fallback() -> None:
    now = 1_700_001_000.0
    # Home has 10 s3 = 2.5M cargo, 377k Metal + 200k Kryptonite (below 40 * 25k = 1M needed for block 40).
    p1 = _planet(101, "02:380:12", wf=10, ships={"s3": 10}, resources=Resources(0, 377_000, 200_000, 0))
    tgt = _spacia_target("02:382:07", metal=200_000_000, kryp=100_000_000)
    next_res = PlannedAction(
        priority="P1",
        kind="RESEARCH",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=6,
        target_name="Warp engine",
        target_level=8,
        cost=Resources(metal=640_000),
        reason="Research program: Warp engine L8/10",
        executable_now=False,
    )

    # 1) Band 1 (measured <= 6h): 24h won raids across all 4 resources = 60M (ignores older than 24h & lost).
    # rate = 60M / (24 * 2.5M) = 1.0/h -> 40*50k / (1.0 * 10M) = 0.2 h <= 6h -> P1, ignores reserve, sets missing!
    reports_fast = [
        {
            "ts": now - 3600.0,
            "outcome": "win",
            "loot": {"pig_iron": 20_000_000, "metal": 15_000_000, "kryptonite": 15_000_000, "spice": 10_000_000},
        },
        {"ts": now - 1800.0, "outcome": "loss", "loot": {"metal": 999_999_999}},
        {"ts": now - 90_000.0, "outcome": "win", "loot": {"metal": 999_999_999}},
    ]
    res_fast = compute_raid_cargo_target(
        _state(p1, targets=(tgt,), raid_stats={"battle_reports": reports_fast}),
        StrategyConfig(raid_cargo_fast_payback_hours=6.0),
        existing_plan=(next_res,),
        now_ts=now,
    )
    assert res_fast.loot_per_cargo_per_hour == pytest.approx(1.0)
    assert res_fast.payback_hours == pytest.approx(0.2)
    assert res_fast.action is not None
    assert res_fast.action.priority == "P1"
    assert res_fast.action.target_level == 40
    assert res_fast.action.missing == Resources(metal=623_000, kryptonite=800_000)
    assert res_fast.action.executable_now is False
    assert "pays back in 0.2 h" in res_fast.action.reason

    # 2) Band 2 (6h < payback <= 336h): 24h won loot = 600k -> rate = 0.01/h -> payback = 20.0 h -> P2-from-surplus.
    res_mid_tight = compute_raid_cargo_target(
        _state(p1, targets=(tgt,), raid_stats=_band2_raid_stats(now, 2_500_000, payback_h=20.0)),
        StrategyConfig(raid_cargo_fast_payback_hours=6.0),
        existing_plan=(next_res,),
        now_ts=now,
    )
    assert res_mid_tight.payback_hours == pytest.approx(20.0)
    assert res_mid_tight.action is None  # reserved by Research program & insufficient surplus

    p1_rich = _planet(101, "02:380:12", wf=10, ships={"s3": 10}, resources=Resources(0, 2_000_000, 2_000_000, 0))
    res_mid_rich = compute_raid_cargo_target(
        _state(p1_rich, targets=(tgt,), raid_stats=_band2_raid_stats(now, 2_500_000, payback_h=20.0)),
        StrategyConfig(raid_cargo_fast_payback_hours=6.0),
        existing_plan=(next_res,),
        now_ts=now,
    )
    assert res_mid_rich.action is not None
    assert res_mid_rich.action.priority == "P2"
    assert "pays back in 20.0 h" in res_mid_rich.action.reason

    # 3) Band 3 (> 336h): payback = 400h -> no order even with plenty of stock!
    res_slow = compute_raid_cargo_target(
        _state(p1_rich, targets=(tgt,), raid_stats=_band2_raid_stats(now, 2_500_000, payback_h=400.0)),
        StrategyConfig(raid_cargo_fast_payback_hours=6.0),
        now_ts=now,
    )
    assert res_slow.payback_hours == pytest.approx(400.0)
    assert res_slow.action is None

    # No-history fallback with smaller excess: excess = 3.0M (< block 40 = 10M, fill_share=1.0 -> needed=12 -> 3M cargo).
    p_small = _planet(101, "02:380:12", wf=10, ships={"s3": 2})  # cargo_have = 500k
    # 6.140351M stock @ 57% -> 3.5M lootable_now -> excess = 3.0M; fill_share=1.0 -> block=12 (3.0M cargo).
    tgt_small = _spacia_target("02:382:08", metal=6_140_351)
    res_fb = compute_raid_cargo_target(
        _state(p_small, targets=(tgt_small,)),
        StrategyConfig(raid_cargo_fill_share=1.0),
        now_ts=now,
    )
    assert res_fb.block == 12
    assert res_fb.loot_per_cargo_per_hour == pytest.approx(0.25)
    assert res_fb.payback_hours == pytest.approx(0.8)


def test_p1_raid_cargo_transports_missing_and_ranks_before_research_and_starbase() -> None:
    now = 1_700_001_000.0
    # 11 normal planets so Research program is active (`max_planets=11`), all prereqs met on Home (101).
    # Home has 700k M (enough for Warp engine L8 640k M / 256k K / 128k S, short of 1M M + 1M K for 40 Transmitters).
    home_base = _planet(101, "02:380:12", wf=10, ships={"s3": 7}, resources=Resources(0, 700_000, 400_000, 500_000))
    home = PlanetState(
        planet_id=home_base.planet_id,
        name=home_base.name,
        coords=home_base.coords,
        temperature=home_base.temperature,
        fields_used=home_base.fields_used,
        fields_max=home_base.fields_max,
        energy=home_base.energy,
        planet_type=home_base.planet_type,
        buildings={**home_base.buildings, "b8": 8},
        building_offers=home_base.building_offers,
        resources=home_base.resources,
        storage=home_base.storage,
        ships=home_base.ships,
    )
    donor = _planet(102, "02:380:13", wf=1, ships={"s2": 100}, resources=Resources(0, 5_000_000, 5_000_000, 0))
    extras = tuple(_planet(103 + i, f"02:381:{1 + i:02d}", wf=1) for i in range(9))
    tgt = _spacia_target("02:382:07", metal=200_000_000, kryp=100_000_000)
    res_map = {"r1": 10, "r2": 10, "r3": 10, "r4": 8, "r5": 8, "r6": 7}

    # Priority mode: P1 Raid cargo visible to transport planner with missing & holds Research program so it won't starve.
    st_prio = GameState(
        universe_id=1,
        user_id=1,
        nickname="Commander",
        timestamp=now,
        speedup_factor=20.0,
        active_planet_id=101,
        planets=(home, donor, *extras),
        researches=res_map,
        specs={"fleeter": 2},
        raid_targets=(tgt,),
    )
    cfg = StrategyConfig(planner_mode="priority", allow_shipyard=True, allow_transport=True, allow_research=True)
    acts_prio = plan_actions(st_prio, config=cfg, now_ts=now)
    idx_rc = next(i for i, a in enumerate(acts_prio) if a.kind == "BUILD_SHIP" and AI_RAID_CARGO_TAG in a.reason)
    idx_res = next(i for i, a in enumerate(acts_prio) if a.kind == "RESEARCH" and "Warp engine" in a.target_name)
    transports = [a for a in acts_prio if a.kind == "TRANSPORT" and a.planet_id == 102]
    assert acts_prio[idx_rc].priority == "P1"
    assert acts_prio[idx_rc].missing == Resources(metal=300_000, kryptonite=600_000)
    assert idx_rc < idx_res
    assert acts_prio[idx_res].executable_now is False  # held so Research does not spend Home's 640k Metal mid-transit
    assert len(transports) == 1
    assert transports[0].cost.metal >= 300_000 and transports[0].cost.kryptonite >= 600_000

    # Both executable now + hybrid `plan_fleet_and_attack_actions` transport + subrank before Research & Starbase s16.
    home_rich = PlanetState(
        planet_id=home.planet_id,
        name=home.name,
        coords=home.coords,
        temperature=home.temperature,
        fields_used=home.fields_used,
        fields_max=home.fields_max,
        energy=home.energy,
        planet_type=home.planet_type,
        buildings=home.buildings,
        building_offers=home.building_offers,
        resources=Resources(0, 5_000_000, 5_000_000, 500_000),
        storage=home.storage,
        ships=home.ships,
    )
    st_rich = GameState(
        universe_id=1,
        user_id=1,
        nickname="Commander",
        timestamp=now,
        speedup_factor=20.0,
        active_planet_id=101,
        planets=(home_rich, donor, *extras),
        researches=res_map,
        specs={"fleeter": 2},
        raid_targets=(tgt,),
    )
    acts_rich = plan_actions(st_rich, config=cfg, now_ts=now)
    idx_rc_r = next(i for i, a in enumerate(acts_rich) if a.kind == "BUILD_SHIP" and AI_RAID_CARGO_TAG in a.reason)
    idx_res_r = next(i for i, a in enumerate(acts_rich) if a.kind == "RESEARCH" and "Warp engine" in a.target_name)
    assert acts_rich[idx_rc_r].executable_now is True
    assert acts_rich[idx_res_r].executable_now is True
    assert idx_rc_r < idx_res_r

    # Also verify hybrid `plan_fleet_and_attack_actions` emits P1 Raid cargo + transport when short.
    fleet_acts = plan_fleet_and_attack_actions(
        st_prio,
        config=StrategyConfig(planner_mode="ai_planner", allow_shipyard=True, allow_transport=True),
        now_ts=now,
    )
    assert any(a.kind == "BUILD_SHIP" and a.priority == "P1" and AI_RAID_CARGO_TAG in a.reason for a in fleet_acts)
    assert any(a.kind == "TRANSPORT" and a.cost.metal >= 300_000 for a in fleet_acts)


def test_shipyard_ledger_prevents_double_transmitter_and_prices_queue_wait() -> None:
    now = 1_700_001_000.0
    p1 = _planet(101, "02:380:12", wf=10, ships={"s3": 45}, resources=Resources(0, 5_000_000, 5_000_000, 0))
    tgt = _spacia_target("02:382:07", metal=200_000_000, kryp=100_000_000)

    # 1. Transmitter block (20x s3) ordered 55s ago with no visible job -> ledger s3_queued prevents doubling.
    rs_55s = {
        **_band2_raid_stats(now, 45 * 250_000, payback_h=0.8),
        "shipyard_orders": {101: [{"ts": now - 55.0, "ship_id": 3, "quantity": 20}]},
    }
    res_55s = compute_raid_cargo_target(_state(p1, targets=(tgt,), raid_stats=rs_55s), StrategyConfig(), now_ts=now)
    assert res_55s.s3_queued in (19, 20)
    assert res_55s.action is None

    # 2. Busy factory with s16 wait (2.0h) keeps Band-1 payback inside 6h (0.8 + 2.0 + build <= 6h) -> appends P1 + names wait!
    rs_wait_ok = {
        **_band2_raid_stats(now, 45 * 250_000, payback_h=0.8),
        "shipyard_orders": {101: [{"ts": now - 100.0, "ship_id": 16, "quantity": 1}]},
    }
    res_wait_ok = compute_raid_cargo_target(
        _state(p1, targets=(tgt,), raid_stats=rs_wait_ok), StrategyConfig(), now_ts=now
    )
    assert res_wait_ok.factory_busy is True and res_wait_ok.s3_queued == 0
    assert res_wait_ok.action is not None and res_wait_ok.action.priority == "P1"
    assert "(wait " in res_wait_ok.action.reason

    # 3. Longer wait (10h) exceeds 6h fast band -> drops to Band-2 P2 (still <= 336h); huge wait (340h) -> blocked.
    p1_with_resv = _planet(101, "02:380:12", wf=10, ships={"s3": 45}, resources=Resources(0, 800_000, 800_000, 0))
    rs_wait_10h = {
        **_band2_raid_stats(now, 45 * 250_000, payback_h=0.8),
        "shipyard_orders": {101: [{"ts": now - 60.0, "ship_id": 16, "quantity": 5}]},
    }
    res_wait_10h = compute_raid_cargo_target(
        _state(p1_with_resv, targets=(tgt,), raid_stats=rs_wait_10h), StrategyConfig(), now_ts=now
    )
    assert res_wait_10h.action is not None and res_wait_10h.action.priority == "P2"
    assert "(wait " in res_wait_10h.action.reason

    rs_wait_340h = {
        **_band2_raid_stats(now, 45 * 250_000, payback_h=0.8),
        "shipyard_orders": {101: [{"ts": now - 60.0, "ship_id": 16, "quantity": 160}]},
    }
    assert (
        compute_raid_cargo_target(
            _state(p1, targets=(tgt,), raid_stats=rs_wait_340h), StrategyConfig(), now_ts=now
        ).action
        is None
    )
