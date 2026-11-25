"""Unit tests for Commander intra-tick build streak fairness (`tick_build_streak_max`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
)
from backend.parsing.trade import encode_merchant_target_id
from backend.runtime.bridge._helpers_validation import validate_config_patch
from backend.runtime.commander import (
    action_dedup_key,
    execute_tick_batch,
    format_tick_summary_lines,
    hold_busy_fleet_slots,
    pick_next_ready_action,
    run_commander_tick,
)


def _state_with_planets(n_planets: int = 4) -> GameState:
    planets = tuple(
        PlanetState(
            planet_id=101 + idx,
            name=f"Colony-{idx + 1}",
            coords=f"01:10{idx}:04",
            planet_type="normal",
            temperature=20,
            fields_used=40,
            fields_max=300,
            resources=Resources(pig_iron=500_000, metal=500_000, kryptonite=500_000, spice=500_000),
            storage=Resources(pig_iron=5_000_000, metal=5_000_000, kryptonite=5_000_000, spice=5_000_000),
            energy=EnergyBalance(500, 300),
            buildings={"b1": 10, "b2": 8, "b3": 10, "b4": 10, "b5": 8},
        )
        for idx in range(n_planets)
    )
    return GameState(
        universe_id=1,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_000_000.0,
        active_planet_id=101,
        planets=planets,
    )


def _build_act(pid: int, level: int, *, prio: str = "P1", bid: int = 3) -> PlannedAction:
    idx = pid - 101
    return PlannedAction(
        priority=prio,
        kind="BUILD",
        planet_id=pid,
        planet_coords=f"01:10{idx}:04",
        target_id=bid,
        target_name=f"Kryptonite mine L{level}",
        target_level=level,
        cost=Resources(10_000, 10_000, 5_000, 0),
        reason=f"Payback mine L{level}",
        executable_now=True,
    )


def _twelve_builds_and_three_other() -> list[PlannedAction]:
    # 12 ready builds distributed across 4 planets (101..104) + 3 ready non-builds.
    builds = [_build_act(101 + (i % 4), 11 + (i // 4)) for i in range(12)]
    non_builds = [
        PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="01:100:04",
            target_name="01:105:08",
            reason="Recycle debris",
            executable_now=True,
        ),
        PlannedAction(
            priority="P1",
            kind="TRANSPORT",
            planet_id=101,
            planet_coords="01:100:04",
            target_id=104,
            target_name="Transport -> 01:103:04",
            reason="Supply Colony-4",
            executable_now=True,
        ),
        PlannedAction(
            priority="P1",
            kind="MERCHANT_TRADE",
            planet_id=101,
            planet_coords="01:100:04",
            target_id=encode_merchant_target_id(1, 2),
            target_level=3_000_000,
            target_name="Merchant Pig iron -> Metal",
            reason="Bulk trade",
            executable_now=True,
        ),
    ]
    # Deliberately place non-builds at mixed list positions; AI mode uses _ai_tick_rank, heuristic uses list order.
    return [*builds, *non_builds]


class _FakeBatchApi:
    """Fake CommanderApiLike recording dispatched command kinds/targets."""

    def __init__(
        self,
        state: GameState,
        *,
        fail_kinds: set[str] | None = None,
        fail_targets: set[str] | None = None,
        plan_actions_seq: Sequence[PlannedAction] = (),
    ) -> None:
        self.state = state
        self.fail_kinds = set(fail_kinds or ())
        self.fail_targets = set(fail_targets or ())
        self.plan_actions_seq = list(plan_actions_seq)
        self.dispatched: list[tuple[str, str]] = []

    def health(self) -> Mapping[str, object]:
        return {"ok": True}

    def get_bot_control(self) -> Mapping[str, object]:
        return {"paused": False, "captcha_blocked": False}

    def get_state(self, *, include_buildings: bool = True) -> GameState:
        _ = include_buildings
        return self.state

    def send_command(self, payload: dict[str, object]) -> Mapping[str, object]:
        cmd = str(payload.get("command") or "")
        if cmd == "plan":
            return {
                "ok": True,
                "effective_planner_mode": "ai_planner",
                "actions": [
                    {
                        "priority": a.priority,
                        "kind": a.kind,
                        "planet_id": a.planet_id,
                        "planet_coords": a.planet_coords,
                        "target_id": a.target_id,
                        "target_name": a.target_name,
                        "target_level": a.target_level,
                        "reason": a.reason,
                        "executable_now": a.executable_now,
                    }
                    for a in self.plan_actions_seq
                ],
            }
        kind_map = {
            "build": "BUILD",
            "merchant_trade": "MERCHANT_TRADE",
            "transport": "TRANSPORT",
            "recycle": "RECYCLE",
            "escape_flight": "ESCAPE_FLIGHT",
        }
        kind = kind_map.get(cmd, cmd.upper())
        target = str(
            payload.get("target_coords")
            or payload.get("to")
            or payload.get("target_id")
            or payload.get("building_id")
            or ""
        )
        self.dispatched.append((kind, target))
        should_fail = kind in self.fail_kinds or target in self.fail_targets
        return {
            "ok": True,
            "command": cmd,
            "executed": not should_fail,
            "message": "failed" if should_fail else "ok",
            "action": {"kind": kind},
        }

    def close(self) -> None:
        return None


def _run_batch(
    actions: list[PlannedAction],
    *,
    is_ai_planner: bool,
    streak_max: int = 2,
    max_actions: int = 10,
    fail_kinds: set[str] | None = None,
    fail_targets: set[str] | None = None,
) -> tuple[list[str], list[dict[str, object]]]:
    st = _state_with_planets(4)
    api = _FakeBatchApi(st, fail_kinds=fail_kinds, fail_targets=fail_targets)
    cfg = StrategyConfig(allow_multi_planet=True, tick_build_streak_max=streak_max)

    def _recompute(_st: object, _mq: object) -> list[PlannedAction]:
        return list(actions)

    _s, _a, _act, _res, outcomes, _live = execute_tick_batch(
        api,
        st,
        list(actions),
        None,
        live=True,
        max_actions=max_actions,
        cfg=cfg,
        is_ai_planner=is_ai_planner,
        active_fsc={},
        recompute=_recompute,
    )
    return [kind for kind, _t in api.dispatched], outcomes


def test_fairness_breaks_build_streak_with_ai_tick_rank_and_summary_split() -> None:
    acts = _twelve_builds_and_three_other()
    kinds, outcomes = _run_batch(acts, is_ai_planner=True, streak_max=2, max_actions=10)
    assert kinds == [
        "BUILD",
        "BUILD",
        "MERCHANT_TRADE",
        "BUILD",
        "BUILD",
        "TRANSPORT",
        "BUILD",
        "BUILD",
        "RECYCLE",
        "BUILD",
    ]
    headline, _a, _n = format_tick_summary_lines(
        tick=1,
        mode_label="LIVE",
        state=_state_with_planets(4),
        actual_action=acts[0],
        actual_result=outcomes[-1],
        next_action=None,
        outcomes=outcomes,
    )
    assert "BatchExec=10 (builds 7, other 3)" in headline


def test_streak_max_zero_preserves_old_ten_build_order() -> None:
    acts = _twelve_builds_and_three_other()
    kinds, outcomes = _run_batch(acts, is_ai_planner=True, streak_max=0, max_actions=10)
    assert kinds == ["BUILD"] * 10
    headline, _a, _n = format_tick_summary_lines(
        tick=2,
        mode_label="LIVE",
        state=_state_with_planets(4),
        actual_action=acts[0],
        actual_result=outcomes[-1],
        next_action=None,
        outcomes=outcomes,
    )
    assert "BatchExec=10 (builds 10, other 0)" in headline


def test_no_ready_non_builds_executes_builds_only() -> None:
    builds_only = [_build_act(101 + (i % 4), 11 + (i // 4)) for i in range(12)]
    kinds, _outcomes = _run_batch(builds_only, is_ai_planner=True, streak_max=2, max_actions=10)
    assert kinds == ["BUILD"] * 10


def test_p0_action_takes_precedence_and_does_not_count_in_streak() -> None:
    acts = _twelve_builds_and_three_other()
    p0_escape = PlannedAction(
        priority="P0",
        kind="ESCAPE_FLIGHT",
        planet_id=101,
        planet_coords="01:100:04",
        target_name="Save -> 01:100:05",
        reason="Hostile incoming",
        executable_now=True,
    )
    kinds, _outcomes = _run_batch([*acts, p0_escape], is_ai_planner=True, streak_max=2, max_actions=10)
    assert kinds == [
        "ESCAPE_FLIGHT",
        "BUILD",
        "BUILD",
        "MERCHANT_TRADE",
        "BUILD",
        "BUILD",
        "TRANSPORT",
        "BUILD",
        "BUILD",
        "RECYCLE",
    ]
    # Even when streak limit is already reached, pick_next_ready_action prioritizes P0.
    p0_picked = pick_next_ready_action(
        [*acts, p0_escape],
        set(),
        set(),
        is_ai_planner=True,
        build_streak=2,
        build_streak_max=2,
    )
    assert p0_picked is not None and p0_picked.kind == "ESCAPE_FLIGHT"


def test_failed_non_build_does_not_loop_and_resets_streak() -> None:
    acts = _twelve_builds_and_three_other()
    second_trade = PlannedAction(
        priority="P1",
        kind="MERCHANT_TRADE",
        planet_id=102,
        planet_coords="01:101:04",
        target_id=encode_merchant_target_id(1, 3),
        target_level=3_000_000,
        target_name="Merchant Pig iron -> Kryptonite",
        reason="Second trade",
        executable_now=True,
    )
    kinds, _outcomes = _run_batch(
        [*acts, second_trade],
        is_ai_planner=True,
        streak_max=2,
        max_actions=10,
        fail_targets={"2"},
    )
    # After first MERCHANT_TRADE fails, attempted_keys blocks retry AND streak resets to 0 -> 2 builds before second trade.
    assert kinds == [
        "BUILD",
        "BUILD",
        "MERCHANT_TRADE",
        "BUILD",
        "BUILD",
        "MERCHANT_TRADE",
        "BUILD",
        "BUILD",
        "TRANSPORT",
        "BUILD",
    ]
    # Failed BUILD still counts as an attempted parallel build toward the streak inside execute_tick_batch.
    failed_build_acts = [_build_act(101, 20), _build_act(102, 20), acts[-1]]
    b_fail_kinds, _ = _run_batch(
        failed_build_acts, is_ai_planner=True, streak_max=2, max_actions=5, fail_kinds={"BUILD"}
    )
    assert b_fail_kinds == ["BUILD", "BUILD", "MERCHANT_TRADE"]
    picked = pick_next_ready_action(
        failed_build_acts,
        {action_dedup_key(failed_build_acts[0]), action_dedup_key(failed_build_acts[1])},
        set(),
        is_ai_planner=True,
        build_streak=2,
        build_streak_max=2,
    )
    assert picked is not None and picked.kind == "MERCHANT_TRADE"


def test_heuristic_mode_honours_fairness_in_plan_order_and_run_tick_and_validation() -> None:
    acts = _twelve_builds_and_three_other()
    # Direct pick_next_ready_action in heuristic mode picks first non-build in plan order (RECYCLE).
    non_b = pick_next_ready_action(acts, set(), set(), is_ai_planner=False, build_streak=2, build_streak_max=2)
    assert non_b is not None and non_b.kind == "RECYCLE"

    kinds, _outcomes = _run_batch(acts, is_ai_planner=False, streak_max=2, max_actions=10)
    assert kinds == [
        "BUILD",
        "BUILD",
        "RECYCLE",
        "BUILD",
        "BUILD",
        "TRANSPORT",
        "BUILD",
        "BUILD",
        "MERCHANT_TRADE",
        "BUILD",
    ]

    # Public run_commander_tick in AI mode propagates cfg.tick_build_streak_max through to execute_tick_batch.
    st = _state_with_planets(4)
    api = _FakeBatchApi(st, plan_actions_seq=acts)
    cfg = StrategyConfig(planner_mode="ai_planner", allow_multi_planet=True, tick_build_streak_max=2)
    _out_st, _act, _res, _nxt, outcomes = run_commander_tick(
        api, live=True, max_actions=10, config=cfg, include_buildings=False
    )
    assert [k for k, _t in api.dispatched] == [
        "BUILD",
        "BUILD",
        "MERCHANT_TRADE",
        "BUILD",
        "BUILD",
        "TRANSPORT",
        "BUILD",
        "BUILD",
        "RECYCLE",
        "BUILD",
    ]
    assert len(outcomes) == 10

    # Summary helper also respects command fallback when 'action' dict is absent, and validation enforces 0..10.
    cmd_only = [{"executed": True, "command": "build"}, {"executed": True, "command": "recycle"}]
    line_cmd, _a, _n = format_tick_summary_lines(
        tick=3,
        mode_label="LIVE",
        state=st,
        actual_action=acts[0],
        actual_result=cmd_only[-1],
        next_action=None,
        outcomes=cmd_only,
    )
    assert "BatchExec=2 (builds 1, other 1)" in line_cmd
    validate_config_patch({"tick_build_streak_max": 0})
    validate_config_patch({"tick_build_streak_max": 10})
    for bad in (-1, 11, True):
        try:
            validate_config_patch({"tick_build_streak_max": bad})
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected validation rejection for {bad!r}")
    assert replace(cfg, tick_build_streak_max=2).tick_build_streak_max == 2


def _six_p2_fleet_and_two_bulk_actions() -> tuple[list[PlannedAction], list[PlannedAction], list[PlannedAction]]:
    builds = [_build_act(101 + (i % 4), 11 + (i // 4)) for i in range(8)]
    p2_fleets = [
        PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=101,
            planet_coords="01:100:04",
            target_name="Raid 01:105:01",
            reason="Raid inactive 1",
            executable_now=True,
        ),
        PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="01:100:04",
            target_name="01:105:02",
            reason="Recycle debris 1",
            executable_now=True,
        ),
        PlannedAction(
            priority="P2",
            kind="TRANSPORT",
            planet_id=102,
            planet_coords="01:101:04",
            target_id=104,
            target_name="Transport -> 01:103:04",
            cost=Resources(metal=100_000),
            reason="Hub convoy: [10x s3]",
            executable_now=True,
        ),
        PlannedAction(
            priority="P2",
            kind="STATION",
            planet_id=102,
            planet_coords="01:101:04",
            target_id=103,
            target_name="Station [5x s4] -> 01:102:04",
            reason="Rebalance cargo",
            executable_now=True,
        ),
        PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=103,
            planet_coords="01:102:04",
            target_name="Raid 01:105:05",
            reason="Raid inactive 2",
            executable_now=True,
        ),
        PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=103,
            planet_coords="01:102:04",
            target_name="01:105:06",
            reason="Recycle debris 2",
            executable_now=True,
        ),
    ]
    p2_bulk_trades = [
        PlannedAction(
            priority="P2",
            kind="MERCHANT_TRADE",
            planet_id=101,
            planet_coords="01:100:04",
            target_id=encode_merchant_target_id(1, 2),
            target_level=15_600_000,
            target_name="Pig iron -> Metal (bulk)",
            reason="Merchant: 15,600,000 Pig iron -> 6,500,000 Metal at [01:100:04] (bulk 71.0%)",
            executable_now=True,
        ),
        PlannedAction(
            priority="P2",
            kind="MERCHANT_TRADE",
            planet_id=102,
            planet_coords="01:101:04",
            target_id=encode_merchant_target_id(1, 2),
            target_level=9_200_000,
            target_name="Pig iron -> Metal (bulk)",
            reason="Merchant: 9,200,000 Pig iron -> 3,833,333 Metal at [01:101:04] (bulk 71.0%)",
            executable_now=True,
        ),
    ]
    return builds, p2_fleets, p2_bulk_trades


def test_p2_bulk_merchant_trades_run_first_tick_ahead_of_six_p2_fleet_actions() -> None:
    builds, p2_fleets, p2_bulk_trades = _six_p2_fleet_and_two_bulk_actions()
    # Deliberately place all 6 P2 fleet actions BEFORE the 2 P2 bulk trades in the input plan.
    # Ready P2 ATTACK raids launch first (reserved raid slot + Tier 2), while P2 bulk MERCHANT_TRADE
    # still outranks all non-raid P2 fleet fillers (RECYCLE / TRANSPORT / STATION).
    ai_plan = [*builds, *p2_fleets, *p2_bulk_trades]
    kinds_ai, _outcomes = _run_batch(ai_plan, is_ai_planner=True, streak_max=2, max_actions=10)
    assert kinds_ai == [
        "BUILD",
        "BUILD",
        "ATTACK",
        "BUILD",
        "BUILD",
        "ATTACK",
        "BUILD",
        "BUILD",
        "MERCHANT_TRADE",
        "BUILD",
    ]
    assert all(k not in kinds_ai for k in ("RECYCLE", "TRANSPORT", "STATION"))

    # Without ready ATTACK raids, both P2 bulk trades run in the first tick ahead of non-raid P2 fleets.
    non_raid_fleets = [a for a in p2_fleets if a.kind != "ATTACK"]
    kinds_no_raid, _ = _run_batch(
        [*builds, *non_raid_fleets, *p2_bulk_trades], is_ai_planner=True, streak_max=2, max_actions=10
    )
    assert kinds_no_raid.count("MERCHANT_TRADE") == 2

    # Heuristic mode after busy-slot re-sort (`hold_busy_fleet_slots(..., re_sort_priority=True)`) reserves
    # slot 2 for the ready ATTACK raid and still puts both P2 bulk trades ahead of non-raid P2 fleets.
    busy_fleet_other_planet = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=104,
        planet_coords="01:103:04",
        target_name="Raid 01:105:09",
        reason="Raid on busy planet",
        executable_now=True,
    )
    resorted = hold_busy_fleet_slots(
        [*builds, *p2_fleets, busy_fleet_other_planet, *p2_bulk_trades],
        {104: 30.0},
        re_sort_priority=True,
    )
    kinds_heur, _ = _run_batch(resorted, is_ai_planner=False, streak_max=2, max_actions=10)
    assert kinds_heur.count("MERCHANT_TRADE") == 2
    assert kinds_heur[2] == "ATTACK"
    assert all(k not in kinds_heur for k in ("RECYCLE", "TRANSPORT", "STATION"))

    # Final-sweep bulk trades promoted to P1 rank in the P1 tier ahead of P1 TRANSPORT/SPY as well.
    p1_sweep = replace(
        p2_bulk_trades[0],
        priority="P1",
        reason="Merchant: 15,600,000 Pig iron -> Metal (bulk, final sweep)",
    )
    p1_transport = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=102,
        planet_coords="01:101:04",
        target_id=104,
        target_name="Transport -> 01:103:04",
        cost=Resources(metal=100_000),
        reason="Supply Colony-4",
        executable_now=True,
    )
    picked_p1 = pick_next_ready_action(
        [builds[0], builds[1], p1_transport, p1_sweep],
        {action_dedup_key(builds[0]), action_dedup_key(builds[1])},
        set(),
        is_ai_planner=True,
        build_streak=2,
        build_streak_max=2,
    )
    assert picked_p1 is not None and picked_p1.kind == "MERCHANT_TRADE" and picked_p1.priority == "P1"
