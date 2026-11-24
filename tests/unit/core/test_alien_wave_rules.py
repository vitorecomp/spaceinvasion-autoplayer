"""Unit tests for Alien Wave status schema, planner attack/Warship rules, slot priority, and Commander payloads."""

from __future__ import annotations

from dataclasses import replace

import pytest

from backend.core.alien_probe import (
    ALIEN_PROBE_MAX_PER_DAY,
    alien_setup_block_reason,
    apply_alien_class_verdict_to_status,
    apply_alien_probe_to_status,
    class_has_ok_verdict,
    classify_blackhole_verdict,
    has_all_scanned_classes_blocked,
    probes_used_last_24h,
)
from backend.core.alien_status import (
    ALIEN_HOLE_BLOCK_SECONDS,
    ALIEN_SCAN_INTERVAL_SECONDS,
    alien_status_from_scan_result,
    apply_alien_attack_failure_to_status,
    apply_alien_attack_launch_to_status,
    apply_alien_class_block_to_status,
    apply_alien_setup_to_status,
    default_alien_status,
    is_wave_window_active,
    normalize_alien_status,
    summarize_alien_for_plan_eval,
)
from backend.core.config import StrategyConfig
from backend.core.model import BuildingOffer, EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.planner.alien_wave_rules import (
    compute_alien_warship_target,
    plan_alien_attack_action,
    plan_alien_probe_action,
    plan_alien_warship_action,
)
from backend.planner.heuristics import (
    AI_ALIEN_FLEET_TAG,
    AI_RAID_CARGO_TAG,
    plan_actions,
    plan_fleet_and_attack_actions,
)
from backend.planner.heuristics._assembly_rank import plan_band_subrank
from backend.planner.provenance import PLAN_TAG_ALIEN_FLEET, classify_plan_reason
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._ledgers_fleet import apply_fleet_slot_holds
from backend.runtime.bridge._plan_helpers import hybrid_action_subrank
from backend.runtime.commander._types import FLEET_ACTION_KINDS
from backend.runtime.commander.payloads import action_to_command_payload


def _planet(
    pid: int,
    coords: str,
    *,
    b9: int = 8,
    b10: int = 2,
    b1: int = 10,
    res: Resources = Resources(500_000, 1_000_000, 500_000, 100_000),
    ships: dict[str, int] | None = None,
    planet_type: str = "normal",
    offers: tuple[BuildingOffer, ...] = (),
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type=planet_type,
        temperature=15,
        fields_used=60,
        fields_max=300,
        resources=res,
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(produced=4000, used=1500),
        buildings={"b1": b1, "b5": 10, "b8": 10, "b9": b9, "b10": b10},
        ships=dict(ships or {}),
        building_offers=offers,
    )


def _state(
    *planets: PlanetState,
    points: int = 5_000_000,
    queues: tuple[QueueJob, ...] = (),
    researches: dict[str, int] | None = None,
    raid_targets: tuple[dict[str, object], ...] = (),
    ts: float = 1_700_000_000.0,
) -> GameState:
    default_res = {
        "r1": 10,
        "r2": 10,
        "r3": 6,
        "r4": 8,
        "r5": 8,
        "r6": 6,
        "r7": 8,
        "r8": 8,
        "r9": 4,
        "r15": 2,
        "r17": 0,
    }
    if researches is not None:
        default_res.update(researches)
    return GameState(
        timestamp=ts,
        universe_id=31,
        user_id=1,
        nickname="tester",
        planets=tuple(planets),
        active_planet_id=planets[0].planet_id if planets else None,
        account_points=points,
        researches=default_res,
        active_queues=queues,
        raid_targets=raid_targets,
        speedup_factor=1.0,
    )


def _assembled_status(
    *,
    holes: list[dict[str, object]],
    remaining_ships: dict[str, int] | None = None,
    strength_start: int = 4800,
    strength_current: int = 4800,
    attacks_used: int = 0,
    attacks_max: int = 100,
    last_scan_ts: float = 1_700_000_000.0,
    time_left_seconds: int = 200_000,
    hole_blocks: dict[str, float] | None = None,
    class_verdicts: dict[str, dict[str, object]] | None = None,
) -> dict[str, object]:
    return normalize_alien_status(
        {
            "window": "2026-11-20 => 2026-11-26",
            "time_left": "02:07:33:20",
            "time_left_seconds": time_left_seconds,
            "wave_active": True,
            "fleet_assembled": True,
            "strength_start": strength_start,
            "strength_current": strength_current,
            "attacks_used": attacks_used,
            "attacks_max": attacks_max,
            "emblems_looted": 0,
            "emblems_max": 1500,
            "spice_looted": 0,
            "spice_limit": 500_000,
            "remaining_ships": dict(remaining_ships or {"1": 40, "2": 20, "13": 10}),
            "assembled_ships": [
                {"ship_id": int(sid), "name": f"Ship {sid}", "remaining": cnt, "start": cnt}
                for sid, cnt in sorted(
                    (remaining_ships or {"1": 40, "2": 20, "13": 10}).items(), key=lambda kv: int(kv[0])
                )
            ],
            "holes": holes,
            "hole_blocks": dict(hole_blocks or {}),
            "class_verdicts": dict(class_verdicts or {}),
            "last_scan_ts": last_scan_ts,
            "navi_has_alien": True,
        },
        now_ts=last_scan_ts,
    )


def test_alien_status_lifecycle_transitions_and_plan_eval_summary() -> None:
    empty = default_alien_status()
    assert empty["wave_active"] is False and empty["holes"] == [] and empty["hole_blocks"] == {}

    scan_raw = {
        "alien": {
            "fleet_assembled": True,
            "wave_window": "2026-11-20 => 2026-11-26",
            "time_left": "02:00:00:00",
            "time_left_seconds": 172_800,
            "start_fleet_strength": 5000,
            "current_fleet_strength": 4800,
            "attacks_used": 1,
            "attacks_max": 100,
            "emblems_looted": 8,
            "emblems_max": 1500,
            "spice_looted": 12_007,
            "spice_limit": 500_000,
            "assembled_ships": [
                {"ship_id": 13, "name": "Battleship", "remaining": 10, "start": 10},
                {"ship_id": 2, "name": "Large transport", "remaining": 20, "start": 20},
            ],
        },
        "holes": [
            {
                "hole_id": 9001,
                "galaxy": 2,
                "system": 380,
                "level_class": 1,
                "required_power": 72,
                "required_ships": {},
                "required_ship_ids": {},
                "reward_spice": 12_007,
                "reward_emblems": 8,
                "other_rewards": {},
            },
            {
                "hole_id": 9002,
                "galaxy": 2,
                "system": 385,
                "level_class": 1,
                "required_power": 500,
                "required_ships": {},
                "required_ship_ids": {},
                "reward_spice": 50_000,
                "reward_emblems": 25,
                "other_rewards": {},
            },
        ],
    }
    st = alien_status_from_scan_result(scan_raw, scanned_at_ts=1000.0, navi_has_alien=True)
    assert st["wave_active"] is True
    assert st["strength_start"] == 5000 and st["strength_current"] == 4800
    assert st["remaining_ships"] == {"2": 20, "13": 10}
    assert is_wave_window_active(st, now_ts=1000.0) is True
    assert is_wave_window_active(st, now_ts=1000.0 + 172_800.0) is False

    # Failure adds 6h block; launch marks attacked, increments attacks_used, deducts ships & power.
    st_blk = apply_alien_attack_failure_to_status(st, galaxy=2, system=385, now_ts=1100.0)
    assert st_blk["hole_blocks"] == {"2:385": 1100.0 + ALIEN_HOLE_BLOCK_SECONDS}
    ev_blk = summarize_alien_for_plan_eval(st_blk, now_ts=1100.0)
    assert ev_blk["best_hole"] is not None and ev_blk["best_hole"]["coords"] == "02:380"

    st_launched = apply_alien_attack_launch_to_status(
        st_blk,
        galaxy=2,
        system=380,
        planned_ships={13: 1},
        planned_power=300.0,
        now_ts=1200.0,
    )
    assert st_launched["attacks_used"] == 2
    assert st_launched["remaining_ships"] == {"2": 20, "13": 9}
    assert st_launched["strength_current"] == 4500
    assert st_launched["holes"][0]["attacked"] is True

    # Setup mutation preserves holes & unexpired blocks.
    st_setup = apply_alien_setup_to_status(st_launched, scan_raw["alien"], now_ts=1300.0)
    assert len(st_setup["holes"]) == 2 and "2:385" in st_setup["hole_blocks"]
    assert ALIEN_SCAN_INTERVAL_SECONDS == 21_600


def test_allow_alien_attacks_eligibility_tiebreakers_origin_and_reason() -> None:
    # Two normal colonies: P11 closer to [02:380] (even if active P10 is further), plus a raid planet ignored.
    p_far = _planet(10, "01:100:01")
    p_near = _planet(11, "02:375:05")
    p_raid = _planet(12, "02:380:01", planet_type="raid")
    state = _state(p_far, p_near, p_raid, points=5_000_000)

    holes = [
        # Missing required Warship -> ineligible
        {
            "hole_id": 1,
            "galaxy": 2,
            "system": 378,
            "level_class": 1,
            "required_power": 9540,
            "required_ship_ids": {"5": 106},
            "reward_spice": 500_000,
            "reward_emblems": 500,
        },
        # Highest emblems l3 at [02:381] — NOT skipped by guessed points threshold until blocked_classes records l3.
        {
            "hole_id": 2,
            "galaxy": 2,
            "system": 381,
            "level_class": 3,
            "required_power": 50,
            "required_ship_ids": {},
            "reward_spice": 900_000,
            "reward_emblems": 999,
        },
        # Second l3 hole — also skipped as soon as class 3 is AZ-blocked for this wave.
        {
            "hole_id": 6,
            "galaxy": 2,
            "system": 384,
            "level_class": 3,
            "required_power": 60,
            "required_ship_ids": {},
            "reward_spice": 400_000,
            "reward_emblems": 500,
        },
        # Blocked for 6h -> ineligible
        {
            "hole_id": 3,
            "galaxy": 2,
            "system": 382,
            "level_class": 1,
            "required_power": 60,
            "required_ship_ids": {},
            "reward_spice": 50_000,
            "reward_emblems": 8,
        },
        # Tie on emblems (8), higher power (150) -> loses tiebreak to power 72
        {
            "hole_id": 4,
            "galaxy": 2,
            "system": 383,
            "level_class": 1,
            "required_power": 150,
            "required_ship_ids": {},
            "reward_spice": 99_000,
            "reward_emblems": 8,
        },
        # Winner: l1, 8 emblems, least required_power 72; 1 Battleship covers 300 >= 72, + 2 Small transport for 12,007 Spice
        {
            "hole_id": 5,
            "galaxy": 2,
            "system": 380,
            "level_class": 1,
            "required_power": 72,
            "required_ship_ids": {},
            "reward_spice": 12_007,
            "reward_emblems": 8,
        },
    ]
    status_unprobed = _assembled_status(
        holes=holes,
        remaining_ships={"1": 10, "13": 5},
        strength_current=4800,
        hole_blocks={"2:382": 1_700_005_000.0},
    )

    # Without class verdicts yet, planner waits for ALIEN_PROBE rather than attacking blindly.
    cfg_on = StrategyConfig(allow_alien_attacks=True)
    assert plan_alien_attack_action(state, StrategyConfig(), alien_status=status_unprobed) is None
    assert plan_alien_attack_action(state, cfg_on, alien_status=status_unprobed, now_ts=1_700_000_000.0) is None

    status = apply_alien_class_verdict_to_status(status_unprobed, level_class=1, verdict="ok", now_ts=1_700_000_000.0)
    status = apply_alien_class_verdict_to_status(status, level_class=3, verdict="ok", now_ts=1_700_000_000.0)

    # Once l1 and l3 both have ok verdicts, planner picks highest-emblem l3 hole first until blocked.
    act_unblocked = plan_alien_attack_action(state, cfg_on, alien_status=status, now_ts=1_700_000_000.0)
    assert act_unblocked is not None and act_unblocked.target_name == "g=2,s=381"

    # Blocking scanner class 3 skips ALL l3 holes ([02:381] and [02:384]) for any account_points until wave ends.
    status_cls3_blocked = apply_alien_class_block_to_status(status, level_class=3, now_ts=1_700_000_000.0)
    act = plan_alien_attack_action(state, cfg_on, alien_status=status_cls3_blocked, now_ts=1_700_000_000.0)
    assert act is not None
    assert act.priority == "P1" and act.kind == "ALIEN_ATTACK"
    assert act.planet_id == 11 and act.planet_coords == "02:375:05"
    assert act.target_id == 5 and act.target_name == "g=2,s=380"
    assert (
        act.reason
        == "Alien attack [02:380]: 8 emblems + 12,007 Spice for power 72; sending 2 Small transport, 1 Battleship"
    )

    # Without transport hulls (only Battleships remaining), exact 1 Battleship reason format matches spec.
    status_bs_only = _assembled_status(
        holes=[holes[-1]],
        remaining_ships={"13": 5},
        strength_current=4800,
        class_verdicts={"1": {"verdict": "ok", "issue": True, "hole_level": 1, "ts": 1_700_000_000.0}},
    )
    act_bs = plan_alien_attack_action(state, cfg_on, alien_status=status_bs_only, now_ts=1_700_000_000.0)
    assert act_bs is not None
    assert act_bs.reason == "Alien attack [02:380]: 8 emblems + 12,007 Spice for power 72; sending 1 Battleship"

    # High account_points still respects explicit blocked_classes and skips all l3 holes.
    st_high = replace(state, account_points=30_000_000)
    act_high = plan_alien_attack_action(st_high, cfg_on, alien_status=status_cls3_blocked, now_ts=1_700_000_000.0)
    assert act_high is not None and act_high.target_name == "g=2,s=380"

    # Once block expires after 6h and [02:380] is marked attacked, next cycle picks [02:382] immediately.
    st_after = apply_alien_attack_launch_to_status(
        status_cls3_blocked, galaxy=2, system=380, planned_ships={13: 1}, planned_power=300.0, now_ts=1_700_005_000.0
    )
    act_next = plan_alien_attack_action(state, cfg_on, alien_status=st_after, now_ts=1_700_005_001.0)
    assert act_next is not None and act_next.target_name == "g=2,s=382"

    # New wave window clears blocked_classes & class_verdicts so wave re-probes freshly before attacking.
    new_wave = alien_status_from_scan_result(
        {
            "alien": {
                "wave_window": "2026-11-27 => 2026-12-03",
                "time_left": "05:00:00:00",
                "time_left_seconds": 432_000,
                "fleet_assembled": True,
                "strength_current": 4800,
                "assembled_ships": [{"ship_id": 13, "name": "Battleship", "remaining": 5, "start": 5}],
            },
            "holes": holes,
        },
        prev_status=status_cls3_blocked,
        scanned_at_ts=1_700_400_000.0,
    )
    assert new_wave["blocked_classes"] == {} and new_wave["class_verdicts"] == {}
    assert plan_alien_attack_action(state, cfg_on, alien_status=new_wave, now_ts=1_700_400_001.0) is None
    new_wave_ok = apply_alien_class_verdict_to_status(new_wave, level_class=3, verdict="ok", now_ts=1_700_400_001.0)
    act_new_wave = plan_alien_attack_action(state, cfg_on, alien_status=new_wave_ok, now_ts=1_700_400_001.0)
    assert act_new_wave is not None and act_new_wave.target_name == "g=2,s=381"

    # Both Priority mode and Hybrid/Fleet AI mode emit ALIEN_ATTACK when enabled.
    prio = plan_actions(state, config=cfg_on, alien_status=status_cls3_blocked, now_ts=1_700_000_000.0)
    assert any(a.kind == "ALIEN_ATTACK" and a.target_name == "g=2,s=380" for a in prio)
    fleet = plan_fleet_and_attack_actions(
        state, config=cfg_on, alien_status=status_cls3_blocked, now_ts=1_700_000_000.0
    )
    assert any(a.kind == "ALIEN_ATTACK" and a.target_name == "g=2,s=380" for a in fleet)


@pytest.mark.usefixtures("pg_dsn")
def test_alien_attack_slot_priority_overrides_spy_transport_station_yields_to_colonize(pg_dsn: str) -> None:
    p1 = _planet(1, "02:380:01", b10=0, ships={"s10": 5, "s2": 10, "s8": 1})
    state = _state(p1)
    ctx = BridgeContext(db_url=pg_dsn, log_dir=None)
    try:
        ctx.strategy_config = StrategyConfig(
            reserved_spy_slots=1,
            allow_transport=True,
            allow_colonize=True,
            allow_alien_attacks=True,
        )

        spy = PlannedAction(
            priority="P1",
            kind="SPY",
            planet_id=1,
            planet_coords="02:380:01",
            target_name="02:380:05",
            reason="Spy",
            executable_now=True,
        )
        tr = PlannedAction(
            priority="P1",
            kind="TRANSPORT",
            planet_id=1,
            planet_coords="02:380:01",
            target_name="02:380:06",
            reason="Tr",
            executable_now=True,
        )
        st_act = PlannedAction(
            priority="P2",
            kind="STATION",
            planet_id=1,
            planet_coords="02:380:01",
            target_name="02:380:07",
            reason="St",
            executable_now=True,
        )
        al = PlannedAction(
            priority="P1",
            kind="ALIEN_ATTACK",
            planet_id=1,
            planet_coords="02:380:01",
            target_name="g=2,s=380",
            reason="Alien attack [02:380]: 8 emblems + 1 Spice for power 72; sending 1 Battleship",
            executable_now=True,
        )

        held = apply_fleet_slot_holds(ctx, state, [al, spy, tr, st_act])
        by_kind = {a.kind: a for a in held}
        assert by_kind["ALIEN_ATTACK"].executable_now is True
        assert by_kind["SPY"].executable_now is False
        assert by_kind["TRANSPORT"].executable_now is False
        assert by_kind["STATION"].executable_now is False

        # Yields to COLONIZE when colony ship reservation fills available slot(s).
        col = PlannedAction(
            priority="P1",
            kind="COLONIZE",
            planet_id=1,
            planet_coords="02:380:01",
            target_name="02:380:09",
            reason="Col",
            executable_now=True,
        )
        held_col = apply_fleet_slot_holds(ctx, state, [col, al])
        col_by = {a.kind: a for a in held_col}
        assert col_by["COLONIZE"].executable_now is True
        assert col_by["ALIEN_ATTACK"].executable_now is False
        assert "reserved for colony" in col_by["ALIEN_ATTACK"].reason.lower()
    finally:
        if ctx.db is not None:
            ctx.db.close()


def test_alien_warship_rule_25pct_math_queues_reserves_min_10_48h_and_order() -> None:
    # Account tactical strength: 130 * 300 (Battleships) = 39_000 -> +106*90 = 48_540; 25% = 12_135 >= 9_540 (fits!)
    # +127*90 = 50_430; 25% = 12_607.5 >= 11_430 (fits!)
    # Hub has b9=12 and next P1 building offer reserving 200k M, 100k K, 0 S; stock has surplus for 40 Warships.
    next_bld = BuildingOffer(1, "Pig iron mine", 10, 11, Resources(0, 200_000, 100_000, 0), True, "Build")
    p_low_wf = _planet(10, "02:100:01", b9=6, res=Resources(0, 5_000_000, 5_000_000, 5_000_000), ships={"s13": 130})
    p_hub = _planet(
        11,
        "02:380:12",
        b9=12,
        res=Resources(0, 200_000 + 40 * 8000, 100_000 + 40 * 4000, 40 * 300),
        offers=(next_bld,),
    )
    p_raid = _planet(12, "02:380:09", b9=20, planet_type="raid", res=Resources(0, 9_000_000, 9_000_000, 9_000_000))
    state = _state(p_low_wf, p_hub, p_raid)

    holes = [
        {
            "hole_id": 1001,
            "galaxy": 2,
            "system": 378,
            "level_class": 1,
            "required_power": 9_540,
            "required_ship_ids": {"5": 106},
            "reward_emblems": 500,
        },
        {
            "hole_id": 1002,
            "galaxy": 2,
            "system": 384,
            "level_class": 1,
            "required_power": 11_430,
            "required_ship_ids": {"5": 127},
            "reward_emblems": 500,
        },
        {
            "hole_id": 1003,
            "galaxy": 2,
            "system": 385,
            "level_class": 1,
            "required_power": 30_000,  # Does NOT fit 25% of (39_000 + 150*90 = 52_500 -> 13_125 < 30_000)
            "required_ship_ids": {"5": 150},
            "reward_emblems": 900,
        },
    ]
    unprobed = _assembled_status(holes=holes)
    status = apply_alien_class_verdict_to_status(unprobed, level_class=1, verdict="ok", now_ts=1_700_000_000.0)
    p1_res = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=11,
        planet_coords="02:380:12",
        target_id=1,
        target_name="Pig iron mine",
        target_level=11,
        cost=Resources(0, 200_000, 100_000, 0),
        reason="Next mine build",
        executable_now=True,
    )

    assert (
        compute_alien_warship_target(state, StrategyConfig(), alien_status=unprobed, existing_plan=[p1_res]).target == 0
    )
    plan_res = compute_alien_warship_target(state, StrategyConfig(), alien_status=status, existing_plan=[p1_res])
    assert plan_res.target == 127
    assert plan_res.matching_holes == 2
    assert plan_res.max_emblems == 500
    assert plan_res.planet_id == 11  # highest normal b9 (ignores raid b9=20)
    assert plan_res.order_qty == 40
    assert plan_res.action is not None
    assert plan_res.action.priority == "P2" and plan_res.action.kind == "BUILD_SHIP" and plan_res.action.target_id == 5
    assert plan_res.action.reason == "[Alien fleet target] 40 Warships: 2 holes ask for up to 127, 500 emblems each"
    assert classify_plan_reason("BUILD_SHIP", plan_res.action.reason)[0] == PLAN_TAG_ALIEN_FLEET

    # Queued Warships count toward owned_s5: 120 queued leaves missing=7 (<10) -> no new order!
    q_s5 = QueueJob(
        category="fleet",
        name="120x Warship",
        detail="Shipyard",
        finish_ts=1_700_005_000.0,
        origin_coords="02:100:01",
        target_level=120,
    )
    st_q = _state(p_low_wf, p_hub, queues=(q_s5,))
    assert plan_alien_warship_action(st_q, StrategyConfig(), alien_status=status, existing_plan=[p1_res]) is None

    # Busy hub shipyard stops order cleanly.
    q_busy = QueueJob(
        category="ship",
        name="10x Transmitter",
        detail="Building",
        finish_ts=1_700_005_000.0,
        origin_coords="02:380:12",
        target_level=10,
    )
    st_busy = _state(p_low_wf, p_hub, queues=(q_busy,))
    assert plan_alien_warship_action(st_busy, StrategyConfig(), alien_status=status, existing_plan=[p1_res]) is None

    # Surplus < 10 -> minimum 10 skips order.
    p_poor = replace(p_hub, resources=Resources(0, 200_000 + 9 * 8000, 100_000 + 9 * 4000, 9 * 300))
    st_poor = _state(p_low_wf, p_poor)
    assert plan_alien_warship_action(st_poor, StrategyConfig(), alien_status=status, existing_plan=[p1_res]) is None

    # Ordering in BOTH Priority (plan_band_subrank) and Hybrid AI (hybrid_action_subrank):
    # [Raid cargo target] < [Alien fleet target] < Starbase program sink
    rc = PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=11,
        planet_coords="02:380:12",
        target_id=3,
        target_name="Transmitter",
        reason=f"{AI_RAID_CARGO_TAG} 40 Transmitters",
    )
    wf = plan_res.action
    sb = PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=11,
        planet_coords="02:380:12",
        target_id=16,
        target_name="Imperial starbase",
        reason="Starbase program: Imperial starbase sink",
    )
    assert plan_band_subrank(rc) < plan_band_subrank(wf) < plan_band_subrank(sb)
    assert hybrid_action_subrank(rc) < hybrid_action_subrank(wf) < hybrid_action_subrank(sb)

    # Integer-exact 25% tactical threshold & singular "1 hole asks" phrasing + 48h cap check:
    # Base strength 100*300 = 30,000 + 20*90 = 31,800 -> exact 25% = 7,950.
    p_single = _planet(11, "02:380:12", b9=4, res=Resources(0, 50_000_000, 50_000_000, 50_000_000), ships={"s13": 100})
    st_exact = _state(p_single)
    exact_fit = _assembled_status(
        holes=[
            {
                "hole_id": 1,
                "galaxy": 2,
                "system": 390,
                "level_class": 1,
                "required_power": 7950,
                "required_ship_ids": {"5": 20},
                "reward_emblems": 500,
            }
        ],
        class_verdicts={"1": {"verdict": "ok", "issue": True, "hole_level": 1, "ts": 1_700_000_000.0}},
    )
    exact_miss = _assembled_status(
        holes=[
            {
                "hole_id": 1,
                "galaxy": 2,
                "system": 390,
                "level_class": 1,
                "required_power": 7951,
                "required_ship_ids": {"5": 20},
                "reward_emblems": 500,
            }
        ],
        class_verdicts={"1": {"verdict": "ok", "issue": True, "hole_level": 1, "ts": 1_700_000_000.0}},
    )
    assert plan_alien_warship_action(st_exact, StrategyConfig(), alien_status=exact_miss) is None
    act_single = plan_alien_warship_action(st_exact, StrategyConfig(), alien_status=exact_fit)
    assert act_single is not None
    assert act_single.reason == "[Alien fleet target] 20 Warships: 1 hole asks for up to 20, 500 emblems each"


def test_commander_payload_and_fleet_kind_for_alien_attack() -> None:
    assert "ALIEN_ATTACK" in FLEET_ACTION_KINDS
    act = PlannedAction(
        priority="P1",
        kind="ALIEN_ATTACK",
        planet_id=11,
        planet_coords="02:375:05",
        target_id=5,
        target_name="g=2,s=380",
        reason="Alien attack [02:380]: 8 emblems + 12,007 Spice for power 72; sending 1 Battleship",
        executable_now=True,
    )
    payload = action_to_command_payload(act, dry_run=False)
    assert payload == {"command": "alien_attack", "galaxy": 2, "system": 380, "planet_id": 11, "dry_run": False}


def test_warship_buildup_skips_az_blocked_l1_class_until_wave_ends() -> None:
    p1 = _planet(11, "02:380:12", b9=4, res=Resources(0, 50_000_000, 50_000_000, 50_000_000), ships={"s13": 100})
    st = _state(p1)
    unprobed = _assembled_status(
        holes=[
            {
                "hole_id": 1,
                "galaxy": 2,
                "system": 390,
                "level_class": 1,
                "required_power": 7000,
                "required_ship_ids": {"5": 20},
                "reward_emblems": 50,
            },
            {
                "hole_id": 2,
                "galaxy": 2,
                "system": 391,
                "level_class": 2,
                "required_power": 6000,
                "required_ship_ids": {"5": 15},
                "reward_emblems": 40,
            },
        ]
    )
    assert compute_alien_warship_target(st, StrategyConfig(), alien_status=unprobed).target == 0
    base = apply_alien_class_verdict_to_status(unprobed, level_class=1, verdict="ok", now_ts=1_700_000_000.0)
    assert compute_alien_warship_target(st, StrategyConfig(), alien_status=base).target == 20
    blocked = apply_alien_class_block_to_status(base, level_class=1, now_ts=1_700_000_000.0)
    assert compute_alien_warship_target(st, StrategyConfig(), alien_status=blocked).target == 0
    # Non-l1 class with 'ok' verdict (e.g. l2) also drives Warship buildup dynamically.
    l2_ok = apply_alien_class_verdict_to_status(blocked, level_class=2, verdict="ok", now_ts=1_700_000_000.0)
    assert compute_alien_warship_target(st, StrategyConfig(), alien_status=l2_ok).target == 15


def test_alien_probe_planning_rate_limit_verdicts_and_setup_block() -> None:
    p_home = _planet(11, "02:380:12", ships={"s13": 50})
    state = _state(p_home)
    holes = [
        {"hole_id": 10, "galaxy": 2, "system": 384, "level_class": 3, "required_power": 500, "reward_emblems": 30},
        {"hole_id": 11, "galaxy": 2, "system": 378, "level_class": 1, "required_power": 500, "reward_emblems": 10},
        {"hole_id": 12, "galaxy": 2, "system": 395, "level_class": 1, "required_power": 500, "reward_emblems": 90},
    ]
    unassembled = normalize_alien_status(
        {
            "window": "2026-11-20 => 2026-11-26",
            "time_left": "02:00:00:00",
            "time_left_seconds": 172_800,
            "wave_active": True,
            "fleet_assembled": False,
            "holes": holes,
            "last_scan_ts": 1_700_000_000.0,
        },
        now_ts=1_700_000_000.0,
    )
    # Emits P2 ALIEN_PROBE for nearest un-verdicted hole even with allow_alien_attacks=False and unassembled fleet.
    cfg_off = StrategyConfig(allow_alien_attacks=False)
    probe1 = plan_alien_probe_action(state, cfg_off, alien_status=unassembled, now_ts=1_700_000_000.0)
    assert probe1 is not None and probe1.priority == "P2" and probe1.kind == "ALIEN_PROBE"
    assert probe1.target_name == "g=2,s=378"
    assert "class l1" in probe1.reason
    assert action_to_command_payload(probe1, dry_run=False) == {
        "command": "alien_attack",
        "galaxy": 2,
        "system": 378,
        "dry_run": True,
        "probe": True,
    }
    assert any(a.kind == "ALIEN_PROBE" for a in plan_actions(state, config=cfg_off, alien_status=unassembled))
    assert any(
        a.kind == "ALIEN_PROBE" for a in plan_fleet_and_attack_actions(state, config=cfg_off, alien_status=unassembled)
    )
    assert "not probed yet" in (alien_setup_block_reason(unassembled, now_ts=1_700_000_000.0) or "")
    assert has_all_scanned_classes_blocked(unassembled) is False

    # Verdict classification covers ok (True + power/fleet messages), blocked_zone, and blocked_other.
    assert classify_blackhole_verdict(True) == "ok"
    assert classify_blackhole_verdict("Not enough attackpower!") == "ok"
    assert classify_blackhole_verdict("Your fleet has not been setted up!") == "ok"
    assert classify_blackhole_verdict("incorrect attack zone!") == "blocked_zone"
    assert classify_blackhole_verdict("spectral hole", raw_t=True) == "blocked_other"
    assert classify_blackhole_verdict(True, has_hole=False) == "blocked_other"
    assert classify_blackhole_verdict(True, raw_t=False) == "blocked_other"

    # Once l1 gets blocked_zone, next probe moves to remaining un-verdicted class l3, never re-probing l1.
    after_l1 = apply_alien_probe_to_status(
        unassembled,
        level_class=1,
        verdict="blocked_zone",
        issue="incorrect attack zone!",
        hole_level=1,
        now_ts=1_700_000_100.0,
    )
    assert class_has_ok_verdict(after_l1["class_verdicts"], 1) is False
    assert probes_used_last_24h(after_l1, now_ts=1_700_000_100.0) == 1
    assert "not probed yet" in (alien_setup_block_reason(after_l1, now_ts=1_700_000_100.0) or "")
    probe2 = plan_alien_probe_action(state, cfg_off, alien_status=after_l1, now_ts=1_700_000_100.0)
    assert probe2 is not None and probe2.target_name == "g=2,s=384"

    # Once l3 also fails, all scanned classes are blocked and setup is blocked with no more probes.
    all_blk = apply_alien_probe_to_status(
        after_l1, level_class=3, verdict="blocked_other", issue="Too high", hole_level=3, now_ts=1_700_000_200.0
    )
    assert has_all_scanned_classes_blocked(all_blk, now_ts=1_700_000_200.0) is True
    assert "all scanned classes blocked" in (alien_setup_block_reason(all_blk, now_ts=1_700_000_200.0) or "")
    assert plan_alien_probe_action(state, cfg_off, alien_status=all_blk, now_ts=1_700_000_200.0) is None

    # Rate limit: 3 probes within 24h stops further probing until oldest ages past 24h.
    limited = apply_alien_probe_to_status(
        all_blk, level_class=5, verdict="blocked_other", issue="x", hole_level=5, now_ts=1_700_000_300.0
    )
    limited["holes"] = [*holes, {"hole_id": 99, "galaxy": 2, "system": 399, "level_class": 4, "required_power": 100}]
    assert ALIEN_PROBE_MAX_PER_DAY == 3
    assert probes_used_last_24h(limited, now_ts=1_700_000_300.0) == 3
    assert plan_alien_probe_action(state, cfg_off, alien_status=limited, now_ts=1_700_000_300.0) is None
    after_24h = 1_700_000_100.0 + 86_401.0
    assert probes_used_last_24h(limited, now_ts=after_24h) == 2
    assert plan_alien_probe_action(state, cfg_off, alien_status=limited, now_ts=after_24h) is not None
