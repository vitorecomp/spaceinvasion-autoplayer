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
    assert res.action is not None
    assert res.action.target_id == 3
    assert res.action.target_level == 40
    assert res.action.reason == "[Raid cargo target] 40 Transmitters: lootable 134.0M, cargo 3.2M, want 67.0M"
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


def test_reserve_partial_order_floor_and_48h_package_clamp(monkeypatch: pytest.MonkeyPatch) -> None:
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

    # Stock 580k M / 480k K -> surplus 80k M / 80k K = 3 ships < 5 -> no order.
    p_tight = _planet(101, "02:380:12", wf=10, resources=Resources(0, 580_000, 480_000, 0))
    res_tight = compute_raid_cargo_target(
        _state(p_tight, targets=(tgt,)), StrategyConfig(), existing_plan=(next_build,), now_ts=1_700_001_000.0
    )
    assert res_tight.action is None

    # Stock 750k M / 650k K -> surplus 250k M / 250k K = 10 ships >= 5 -> partial order 10.
    p_part = _planet(101, "02:380:12", wf=10, resources=Resources(0, 750_000, 650_000, 0))
    res_part = compute_raid_cargo_target(
        _state(p_part, targets=(tgt,)), StrategyConfig(), existing_plan=(next_build,), now_ts=1_700_001_000.0
    )
    assert res_part.action is not None
    assert res_part.action.target_level == 10
    assert res_part.action.missing.is_zero()

    # 48h package clamp: with base_build_time_s=160_000s at wf=8, speedup=1 -> 20_000s/ship -> 48h fits 8.
    monkeypatch.setitem(catalog.SHIPS["transmitter"], "base_build_time_s", 160_000.0)
    p_slow = _planet(101, "02:380:12", wf=8, resources=Resources(0, 5_000_000, 5_000_000, 0))
    res_48h = compute_raid_cargo_target(
        _state(p_slow, targets=(tgt,), speedup=1.0), StrategyConfig(), now_ts=1_700_001_000.0
    )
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
    assert set(rc.keys()) == {"lootable_now", "cargo_have", "want", "s3_owned", "s3_queued", "block", "factory_busy"}
    assert rc["block"] == 40
    assert rc["s3_owned"] == 7


def test_p01_research_build_ship_sum_reserved_and_p2_not_reserved() -> None:
    tgt = _spacia_target("02:382:07", metal=200_000_000, kryp=100_000_000)

    # P1 RESEARCH costing more Metal than stock prevents Transmitter order even with huge Kryptonite spare.
    p_res = _planet(101, "02:380:12", wf=10, resources=Resources(0, 600_000, 10_000_000, 0))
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
        _state(p_res, targets=(tgt,)), StrategyConfig(), existing_plan=(p1_research,), now_ts=1_700_001_000.0
    )
    assert res_blocked.action is None

    # RESEARCH + BUILD + P1 BUILD_SHIP sums are reserved, while P2 actions are NOT reserved.
    p_mix = _planet(101, "02:380:12", wf=10, resources=Resources(0, 1_500_000, 1_500_000, 0))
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
        _state(p_mix, targets=(tgt,)),
        StrategyConfig(),
        existing_plan=(p1_research_fit, p1_build, p1_ship, p2_ignored),
        now_ts=1_700_001_000.0,
    )
    assert res_mix.action is not None
    assert res_mix.action.target_level == 12

    # priority_resource_need fallback still holds when no P0/P1 action in existing_plan matches.
    res_fallback = compute_raid_cargo_target(
        _state(p_mix, targets=(tgt,)),
        StrategyConfig(),
        existing_plan=(p2_ignored,),
        priority_resource_need={101: Resources(metal=500_000)},
        now_ts=1_700_001_000.0,
    )
    assert res_fallback.action is None
