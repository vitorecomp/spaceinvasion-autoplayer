"""Unit and integration tests for `late-game-plan` (dynamic horizon weights, net-SB GA, 2h colony reserve guard)."""

from __future__ import annotations

from dataclasses import replace
import math

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
)
from backend.planner import ai as ap
from backend.planner._late_game_policy import (
    LATE_GAME_COLONY_RESERVE_MAX_WAIT_SECONDS,
    colony_reserve_max_wait_seconds,
    is_late_game_horizon_hours,
    is_late_game_payback_window,
    resolve_late_game_horizon_defaults,
)
from backend.planner.ai._late_game_horizon import (
    compute_discounted_net_starbases,
    compute_dynamic_horizon_weights,
)
from backend.planner.ai.tuning import path_fitness_key
from backend.planner.heuristics._hub_convoy import plan_hub_convoys, summarize_hub_convoy
from backend.planner.heuristics._raid_cargo import plan_raid_cargo_actions
from backend.runtime.bridge._planner_jobs_ai_runner import resolve_ai_job_params

_BASE_TS: float = 1_795_691_888.0
_DAY_S: float = 86_400.0


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    temperature: int = 20,
    fields_max: int = 300,
    buildings: dict[str, int] | None = None,
    resources: Resources | None = None,
    storage: Resources | None = None,
    energy: EnergyBalance | None = None,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    bmap = dict(
        buildings
        or {
            "b1": 24,
            "b2": 18,
            "b3": 22,
            "b4": 20,
            "b5": 24,
            "b7": 10,
            "b8": 0,
            "b9": 1,
            "b10": 6,
            "b11": 16,
            "b12": 16,
            "b13": 16,
            "b14": 16,
        }
    )
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=temperature,
        fields_used=sum(bmap.values()),
        fields_max=fields_max,
        resources=resources or Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        storage=storage or Resources(300_000_000, 300_000_000, 300_000_000, 300_000_000),
        energy=energy or EnergyBalance(produced=25_000, used=12_000),
        buildings=bmap,
        ships=dict(ships or {}),
    )


def _state(
    planets: tuple[PlanetState, ...],
    *,
    researches: dict[str, int] | None = None,
    active_queues: tuple[QueueJob, ...] = (),
    speedup_factor: float = 20.0,
    timestamp: float = _BASE_TS,
    raid_stats: dict[str, object] | None = None,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="Tester",
        timestamp=timestamp,
        planets=planets,
        active_planet_id=planets[0].planet_id,
        researches=dict(researches or {"r1": 13, "r2": 12, "r4": 8, "r5": 8, "r6": 10, "r13": 10, "r15": 2}),
        active_queues=active_queues,
        speedup_factor=speedup_factor,
        raid_stats=dict(raid_stats or {}),
    )


def _target_cfg(state: GameState, *, extra_targets: dict[int, dict[str, int]] | None = None) -> dict[str, object]:
    extras = extra_targets or {}
    res = {f"r{i}": int(state.researches.get(f"r{i}", 0)) for i in range(1, 16)}
    planets_list: list[dict[str, object]] = []
    for slot, p in enumerate(state.planets, start=1):
        tgts = dict(p.buildings)
        tgts.update(extras.get(p.planet_id, {}))
        planets_list.append(
            {
                "slot": slot,
                "slot_index": slot,
                "planet_id": p.planet_id,
                "coords": p.coords,
                "name": p.name,
                "is_placeholder": False,
                "planet_status": "colonized",
                "is_central_planet": slot == 1,
                "pays_for_research": p.building_level(8) > 0,
                "temperature": p.temperature,
                "temperature_c": p.temperature,
                "fields_max": p.fields_max,
                "specialization": "Miner",
                "manual_pinned": False,
                "buildings": [{"key": k, "target_level": v} for k, v in tgts.items()],
            }
        )
    return {
        "schema_version": 1,
        "generated_at": "2026-11-27T01:00:00+00:00",
        "meta_parameters": {"min_fleet_per_planet": {"s2": 10, "s10": 10, "s11": 10}},
        "inputs": {"universe_speedup_factor": state.speedup_factor},
        "planned_research_levels": res,
        "summary": {"target_ship": "Imperial starbase", "ships_per_month": 30.0},
        "planets": planets_list,
    }


def test_late_game_policy_gate_and_stage_defaults() -> None:
    # Default 14d and tighter windows stay 100% inert.
    for pb in (7.0, 14.0):
        assert not is_late_game_payback_window(pb, valuation_mode="starbase", has_end_date=False)
        assert not is_late_game_horizon_hours(pb * 24.0, valuation_mode="starbase", has_end_date=False)
        assert colony_reserve_max_wait_seconds(payback_window_days=pb, valuation_mode="starbase") is None
        assert resolve_late_game_horizon_defaults(
            pb,
            valuation_mode="starbase",
            has_end_date=False,
            current_weeks=26,
            current_discount=0.90,
            explicit_weeks=False,
            explicit_discount=False,
        ) == (26, 0.90)

    # Merchant mode and active account_end_utc stay 100% inert even when pb is widened or 0.
    for pb in (90.0, 180.0, 0.0):
        assert not is_late_game_payback_window(pb, valuation_mode="merchant", has_end_date=False)
        assert not is_late_game_payback_window(pb, valuation_mode="starbase", has_end_date=True)
        assert colony_reserve_max_wait_seconds(payback_window_days=pb, valuation_mode="merchant") is None
        assert (
            colony_reserve_max_wait_seconds(payback_window_days=pb, valuation_mode="starbase", has_end_date=True)
            is None
        )

    # Stage 2 (pb=90): 52w / 0.97; Stage 3 (pb=180) & Stage 4 (pb=0): 52w / 0.99.
    assert is_late_game_payback_window(90.0)
    assert is_late_game_horizon_hours(90.0 * 24.0)
    assert colony_reserve_max_wait_seconds(payback_window_days=90.0) == LATE_GAME_COLONY_RESERVE_MAX_WAIT_SECONDS
    assert resolve_late_game_horizon_defaults(
        90.0,
        valuation_mode="starbase",
        has_end_date=False,
        current_weeks=26,
        current_discount=0.90,
        explicit_weeks=False,
        explicit_discount=False,
    ) == (52, 0.97)
    for pb in (180.0, 0.0):
        assert is_late_game_payback_window(pb)
        assert is_late_game_horizon_hours(pb * 24.0)
        assert colony_reserve_max_wait_seconds(payback_window_days=pb) == LATE_GAME_COLONY_RESERVE_MAX_WAIT_SECONDS
        assert resolve_late_game_horizon_defaults(
            pb,
            valuation_mode="starbase",
            has_end_date=False,
            current_weeks=26,
            current_discount=0.90,
            explicit_weeks=False,
            explicit_discount=False,
        ) == (52, 0.99)

    # Explicit caller overrides are always respected.
    assert resolve_late_game_horizon_defaults(
        90.0,
        valuation_mode="starbase",
        has_end_date=False,
        current_weeks=12,
        current_discount=0.92,
        explicit_weeks=True,
        explicit_discount=True,
    ) == (12, 0.92)


def test_default_14d_is_inert_on_simulator_and_runner_params() -> None:
    hub = _planet(
        1,
        "02:200:01",
        "Hub",
        buildings={
            "b1": 24,
            "b2": 18,
            "b3": 22,
            "b4": 20,
            "b5": 24,
            "b8": 10,
            "b11": 16,
            "b12": 16,
            "b13": 16,
            "b14": 16,
        },
    )
    col = _planet(2, "02:200:02", "Col1")
    st = _state((hub, col))
    tc = _target_cfg(st)
    prob = ap.build_path_problem(st, tc, expand_economy_beyond_targets=True)
    t0_w = (0.25, 1.0, 0.45, 0.30)

    sim14 = ap.EmpirePathSimulator(
        prob,
        {"pig_iron": 0.0, "metal": 0.0, "kryptonite": 0.0, "spice": 0.0},
        valuation_mode="starbase",
        payback_window_hours=14.0 * 24.0,
        starbase_prices=t0_w,
    )
    assert sim14.late_game_horizon is False
    run14 = sim14.run(ap.PathStrategy("pb", rule="payback", values="scarcity"))
    assert "discounted_net_starbases" not in run14
    assert sim14.price_weights == t0_w
    assert len(path_fitness_key(run14)) == 2

    plan14 = ap.run_ai_planner(
        st,
        tc,
        params={"planner_valuation": "starbase", "payback_window_days": 14.0, "ga_generations": 0},
    )
    assert plan14["meta_parameters"]["reward_weeks"] == 26
    assert plan14["meta_parameters"]["weekly_discount"] == pytest.approx(0.90)


def test_dynamic_horizon_weights_collapse_pig_surplus_and_restore_t0_prices() -> None:
    # Massive Pig mine + 80M Pig stock vs modest Blast furnace -> Pig surplus collapses w_0.
    hub = _planet(
        1,
        "02:200:01",
        "Hub",
        buildings={
            "b1": 29,
            "b2": 16,
            "b3": 24,
            "b4": 22,
            "b5": 28,
            "b7": 10,
            "b8": 10,
            "b11": 18,
            "b12": 18,
            "b13": 18,
            "b14": 18,
        },
        resources=Resources(80_000_000, 10_000_000, 10_000_000, 10_000_000),
    )
    col = _planet(
        2,
        "02:200:02",
        "Col1",
        buildings={
            "b1": 29,
            "b2": 16,
            "b3": 24,
            "b4": 22,
            "b5": 28,
            "b7": 8,
            "b11": 18,
            "b12": 18,
            "b13": 18,
            "b14": 18,
        },
        resources=Resources(40_000_000, 10_000_000, 10_000_000, 10_000_000),
    )
    st = _state((hub, col))
    tc = _target_cfg(st)
    prob = ap.build_path_problem(st, tc, expand_economy_beyond_targets=True)
    # High t0 build-unblock w_0=0.48 would normally leave b2 with almost zero (w1 - 2*w0 = 0.04) payback.
    t0_w = (0.48, 1.0, 0.25, 0.20)
    sim = ap.EmpirePathSimulator(
        prob,
        {"pig_iron": 0.0, "metal": 0.0, "kryptonite": 0.0, "spice": 0.0},
        reward_weeks=52,
        weekly_discount=0.97,
        valuation_mode="starbase",
        payback_window_hours=90.0 * 24.0,
        starbase_prices=t0_w,
    )
    assert sim.late_game_horizon is True

    w_t0 = compute_dynamic_horizon_weights(sim, t0_w)
    assert w_t0[0] <= 0.45 * w_t0[1]
    assert w_t0[1] - 2.0 * w_t0[0] > 0.5, f"Expected honest furnace margin under Pig surplus, got {w_t0}"
    assert max(w_t0[1], w_t0[2], w_t0[3]) == pytest.approx(1.0, abs=1e-5)

    sim.clock = 1000.0
    w_late = compute_dynamic_horizon_weights(sim, t0_w)
    assert all(math.isfinite(x) and x >= 0.0 for x in w_late)
    assert w_late[0] < 0.25 * w_late[1]

    # Full rollout must restore sim.price_weights back to t0_w so summary["prices"] never leaks year-end weights.
    run = sim.run(ap.PathStrategy("dyn", rule="payback", values="scarcity"))
    assert sim.price_weights == t0_w
    assert "discounted_net_starbases" in run and float(run["discounted_net_starbases"]) > 0.0
    assert len(path_fitness_key(run)) == 3


def test_net_starbases_objective_rejects_unsmelted_pig_farming_and_builds_b2() -> None:
    week_w = tuple(0.97**w for w in range(12))
    init_stock = (50_000_000.0, 10_000_000.0, 10_000_000.0, 5_000_000.0)
    # Schedule A spams Pig mines (huge Pig inflow, small b2_cap, spends Metal/Kry on b1).
    flows_pig_spam = [[200_000_000.0, 10_000_000.0, 0.0, 40_000_000.0, 15_000_000.0] for _ in range(12)]
    costs_pig_spam = [[0.0, 4_000_000.0, 3_000_000.0, 0.0] for _ in range(12)]
    # Schedule B invests the same Metal/Kry into Blast furnaces (higher b2_cap converting idle Pig into Metal).
    flows_balanced = [[80_000_000.0, 35_000_000.0, 0.0, 40_000_000.0, 15_000_000.0] for _ in range(12)]
    costs_balanced = [[2_000_000.0, 4_000_000.0, 3_000_000.0, 0.0] for _ in range(12)]

    disc_spam, _ = compute_discounted_net_starbases(
        weekly_flows=flows_pig_spam, weekly_build_cost=costs_pig_spam, initial_stock=init_stock, week_weights=week_w
    )
    disc_bal, _ = compute_discounted_net_starbases(
        weekly_flows=flows_balanced, weekly_build_cost=costs_balanced, initial_stock=init_stock, week_weights=week_w
    )
    assert disc_bal > disc_spam * 2.0

    # Zero b2_cap and zero Metal stock/loot -> unsmelted Pig alone produces 0 Starbases.
    zero_sb, total_zero = compute_discounted_net_starbases(
        weekly_flows=[[999_000_000.0, 0.0, 0.0, 100_000_000.0, 50_000_000.0] for _ in range(4)],
        weekly_build_cost=[[0.0, 0.0, 0.0, 0.0] for _ in range(4)],
        initial_stock=(500_000_000.0, 0.0, 50_000_000.0, 20_000_000.0),
        week_weights=week_w[:4],
    )
    assert zero_sb == 0.0 and total_zero == 0.0

    # End-to-end Stage 2 GA rollout on a Pig-surplus empire builds b2 and auto-derives 52w / 0.97.
    hub = _planet(
        1,
        "02:200:01",
        "Hub",
        buildings={
            "b1": 28,
            "b2": 16,
            "b3": 23,
            "b4": 21,
            "b5": 27,
            "b7": 10,
            "b8": 10,
            "b11": 18,
            "b12": 18,
            "b13": 18,
            "b14": 18,
        },
        resources=Resources(60_000_000, 20_000_000, 15_000_000, 10_000_000),
    )
    col = _planet(
        2,
        "02:200:02",
        "Col1",
        buildings={
            "b1": 28,
            "b2": 16,
            "b3": 23,
            "b4": 21,
            "b5": 27,
            "b7": 8,
            "b11": 18,
            "b12": 18,
            "b13": 18,
            "b14": 18,
        },
        resources=Resources(40_000_000, 15_000_000, 10_000_000, 8_000_000),
    )
    st = _state((hub, col))
    tc = _target_cfg(st)
    plan = ap.run_ai_planner(
        st,
        tc,
        params={
            "planner_valuation": "starbase",
            "payback_window_days": 90.0,
            "ga_generations": 2,
            "ga_population_size": 4,
            "pad_generic_colonies": False,
        },
    )
    assert plan["meta_parameters"]["reward_weeks"] == 52
    assert plan["meta_parameters"]["weekly_discount"] == pytest.approx(0.97)
    assert plan["summary"]["status"] in ("reached", "horizon")
    b2_steps = [s for s in plan["steps"] if s.get("entity_key") == "b2"]
    assert len(b2_steps) >= 4, f"Expected substantial Blast furnace expansion, got {len(b2_steps)}"
    ga_hist = plan["search"]["ga_history"]
    if ga_hist:
        best_series = [float(row["best_so_far_net_starbases"]) for row in ga_hist]
        assert all(best_series[i] <= best_series[i + 1] + 1e-9 for i in range(len(best_series) - 1))


@pytest.mark.parametrize("ts_offset_days", [-365.0, 0.0, 365.0])
def test_colony_reserve_2h_guard_sweeps_long_wait_protects_short_wait_loans_and_default(
    ts_offset_days: float,
) -> None:
    now_ts = _BASE_TS + ts_offset_days * _DAY_S
    hub = _planet(
        101,
        "02:200:01",
        "Hub",
        buildings={
            "b1": 24,
            "b2": 20,
            "b3": 22,
            "b4": 20,
            "b5": 24,
            "b7": 12,
            "b8": 12,
            "b9": 14,
            "b10": 10,
            "b17": 2,
        },
        resources=Resources(10_000_000, 15_000_000, 10_000_000, 5_000_000),
        ships={"s16": 5, "s3": 40},
    )
    col = _planet(
        102,
        "02:200:02",
        "Col1",
        buildings={"b1": 24, "b2": 18, "b3": 20, "b4": 18, "b5": 22, "b7": 8, "b9": 1},
        resources=Resources(15_000_000, 25_000_000, 15_000_000, 4_000_000),
        ships={"s3": 30},
    )
    st = _state((hub, col), timestamp=now_ts)
    base_cfg = StrategyConfig(
        max_planets=2,
        planet_limit_from_universe=False,
        allow_transport=True,
        allow_multi_planet=True,
        hub_convoy_enabled=True,
        hub_convoy_min_load=400_000,
        hub_convoy_spice_floor=100_000,
        colony_escape_reserve_max_per_planet=0,
        starbase_program_enabled=True,
        starbase_first_squadron=3,
        planner_valuation="starbase",
        payback_window_days=14.0,
    )

    long_wait_act = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=102,
        planet_coords="02:200:02",
        target_id=1,
        target_name="Pig Iron Mine",
        target_level=32,
        cost=Resources(0, 35_000_000, 20_000_000, 5_000_000),
        missing=Resources(0, 10_000_000, 5_000_000, 1_000_000),
        reason="AI-Planner #1: Pig Iron Mine L32",
        executable_now=False,
        wait_hours=24.0,
        wait_seconds=24.0 * 3600.0,
        wait_eta="1d 0h",
    )
    rule_a_need: dict[int, object] = {
        102: {"pig_iron": 0, "metal": 10_000_000, "kryptonite": 5_000_000, "spice": 1_000_000, "need_by_sec": 0.0}
    }

    # Case A: Default payback_window_days=14.0 is 100% inert (holds full reserve -> zero convoy).
    convoys_14 = plan_hub_convoys(
        st, base_cfg, existing_plan=[long_wait_act], priority_resource_need=rule_a_need, now_ts=now_ts
    )
    assert convoys_14 == []

    # Case B: Widened Stage 2 (pb=90) and Stage 4 (pb=0) sweep exposed M/K/S for >2h wait (including wait_seconds=None).
    for pb in (90.0, 0.0):
        cfg_lg = replace(base_cfg, payback_window_days=pb)
        convoys_lg = plan_hub_convoys(
            st, cfg_lg, existing_plan=[long_wait_act], priority_resource_need=rule_a_need, now_ts=now_ts
        )
        assert len(convoys_lg) == 1
        assert convoys_lg[0].planet_id == 102
        assert convoys_lg[0].cost.metal + convoys_lg[0].cost.kryptonite > 5_000_000
        assert "Pig Iron Mine 32" not in convoys_lg[0].reason
        summary_lg = summarize_hub_convoy(st, cfg_lg, actions=[long_wait_act], now_ts=now_ts)
        assert summary_lg["waiting_colonies"] == 1

        # Infinite wait (wait_seconds=None) is also swept.
        inf_wait_act = replace(long_wait_act, wait_hours=None, wait_seconds=None, wait_eta="—")
        convoys_inf = plan_hub_convoys(
            st,
            cfg_lg,
            existing_plan=[inf_wait_act],
            priority_resource_need={102: Resources(0, 10_000_000, 0, 0)},
            now_ts=now_ts,
        )
        assert len(convoys_inf) == 1

        # Heuristic WAIT_RESOURCES without attached ETA (wait_seconds=0.0, wait_eta="Ready", huge missing >2h) is swept.
        unatt_wait = replace(
            long_wait_act,
            wait_hours=0.0,
            wait_seconds=0.0,
            wait_eta="Ready",
            missing=Resources(0, 50_000_000, 50_000_000, 10_000_000),
        )
        convoys_unatt = plan_hub_convoys(
            st, cfg_lg, existing_plan=[unatt_wait], priority_resource_need=rule_a_need, now_ts=now_ts
        )
        assert len(convoys_unatt) == 1

    # Case C: Short wait (<= 2h), ready BUILD, and Rule C early pre-ship (<= 2h) KEEP their reserve.
    cfg_90 = replace(base_cfg, payback_window_days=90.0)
    short_wait_act = replace(long_wait_act, wait_hours=1.0, wait_seconds=3600.0, wait_eta="1h 0m")
    assert (
        plan_hub_convoys(st, cfg_90, existing_plan=[short_wait_act], priority_resource_need=rule_a_need, now_ts=now_ts)
        == []
    )

    ready_build_act = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=102,
        planet_coords="02:200:02",
        target_id=3,
        target_name="Kryptonite Mine",
        target_level=21,
        cost=Resources(0, 25_000_000, 15_000_000, 4_000_000),
        missing=Resources(),
        reason="AI-Planner #1: ready",
        executable_now=True,
    )
    assert plan_hub_convoys(st, cfg_90, existing_plan=[ready_build_act], now_ts=now_ts) == []

    preship_need: dict[int, object] = {
        102: {
            "pig_iron": 0,
            "metal": 20_000_000,
            "kryptonite": 10_000_000,
            "spice": 2_000_000,
            "need_by_sec": 1800.0,
            "label": "early pre-ship #2",
        }
    }
    assert plan_hub_convoys(st, cfg_90, existing_plan=[], priority_resource_need=preship_need, now_ts=now_ts) == []

    # Case D: Hub lender loan locks and cooldown still protect JIT-delivered resources (zero ping-pong).
    p1_hub_loan = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=101,
        planet_coords="02:200:01",
        target_id=102,
        target_name="Transport -> 02:200:02 (Col1)",
        cost=Resources(0, 25_000_000, 15_000_000, 4_000_000),
        reason="Hub loan: JIT metal/kry for Col1",
        executable_now=True,
    )
    assert (
        plan_hub_convoys(
            st,
            cfg_90,
            existing_plan=[long_wait_act],
            priority_resource_need=rule_a_need,
            p1_transports=[p1_hub_loan],
            now_ts=now_ts,
        )
        == []
    )
    st_locks = replace(
        st,
        raid_stats={
            "hub_lender_resource_locks": {
                "102": {"pig_iron": 0, "metal": 25_000_000, "kryptonite": 15_000_000, "spice": 4_000_000}
            }
        },
    )
    assert (
        plan_hub_convoys(
            st_locks, cfg_90, existing_plan=[long_wait_act], priority_resource_need=rule_a_need, now_ts=now_ts
        )
        == []
    )
    st_cd = replace(st, raid_stats={"hub_lender_cooldowns": {"102": now_ts - 600.0}})
    assert (
        plan_hub_convoys(
            st_cd, cfg_90, existing_plan=[long_wait_act], priority_resource_need=rule_a_need, now_ts=now_ts
        )
        == []
    )

    # Case E: Active account_end_utc disables the 2h wait cap (legacy reserve holds).
    cfg_end = replace(cfg_90, account_end_utc="2030-01-01T00:00:00Z")
    assert (
        plan_hub_convoys(st, cfg_end, existing_plan=[long_wait_act], priority_resource_need=rule_a_need, now_ts=now_ts)
        == []
    )

    # Case F: _raid_cargo still reserves full next-build cost even when pb=90 (only _hub_convoy caps at 2h).
    col_yard = replace(
        col, buildings={**col.buildings, "b9": 8}, resources=Resources(0, 20_000_000, 12_000_000, 1_000_000)
    )
    st_rc = _state((hub, col_yard), timestamp=now_ts)
    cfg_rc = replace(cfg_90, allow_shipyard=True, raid_cargo_auto=True)
    rc_acts = plan_raid_cargo_actions(
        st_rc, cfg_rc, existing_plan=[long_wait_act], priority_resource_need=rule_a_need, now_ts=now_ts
    )
    assert all(a.planet_id != 102 for a in rc_acts)


def test_bridge_resolve_ai_job_params_auto_stages_rolls_back_and_preserves_overrides() -> None:
    active_co: dict[str, object] = {"run_id": 31, "result": {"planets": [], "planned_research_levels": {}}}
    active_ai: dict[str, object] | None = None

    # 14 -> 90 -> 180 -> 0 -> 14: each transition auto-stages and rolls back cleanly across persisted active_ai.
    expected_chain: tuple[tuple[float, int, float], ...] = (
        (14.0, 26, 0.90),
        (90.0, 52, 0.97),
        (180.0, 52, 0.99),
        (0.0, 52, 0.99),
        (14.0, 26, 0.90),
    )
    for pb_days, exp_w, exp_d in expected_chain:
        cfg = StrategyConfig(planner_valuation="starbase", payback_window_days=pb_days)
        _, _, base_p, persisted_p = resolve_ai_job_params(
            active_co,
            active_ai,
            params=None,
            auto_run_config_if_missing=False,
            override_config_run_id=None,
            override_config_result=None,
            cfg=cfg,
        )
        assert base_p["payback_window_days"] == pytest.approx(pb_days)
        assert base_p["reward_weeks"] == exp_w
        assert base_p["weekly_discount"] == pytest.approx(exp_d)
        assert persisted_p["reward_weeks"] == exp_w
        assert persisted_p["weekly_discount"] == pytest.approx(exp_d)
        active_ai = {"params": persisted_p}

    # Setting account_end_utc or switching to merchant resets a persisted 52w / 0.97 back to 26w / 0.90.
    persisted_stage2 = {
        "params": {
            "planner_valuation": "starbase",
            "payback_window_days": 90.0,
            "reward_weeks": 52,
            "weekly_discount": 0.97,
        }
    }
    for cfg_reset in (
        StrategyConfig(planner_valuation="starbase", payback_window_days=90.0, account_end_utc="2027-06-01T00:00:00Z"),
        StrategyConfig(planner_valuation="merchant", payback_window_days=90.0),
    ):
        _, _, base_r, _ = resolve_ai_job_params(
            active_co,
            persisted_stage2,
            params=None,
            auto_run_config_if_missing=False,
            override_config_run_id=None,
            override_config_result=None,
            cfg=cfg_reset,
        )
        assert base_r["reward_weeks"] == 26
        assert base_r["weekly_discount"] == pytest.approx(0.90)

    # Explicit per-call override wins, and custom non-staged persisted overrides are preserved across transitions.
    cfg_90 = StrategyConfig(planner_valuation="starbase", payback_window_days=90.0)
    _, _, base_ovr, persisted_ovr = resolve_ai_job_params(
        active_co,
        {"params": {"reward_weeks": 26, "weekly_discount": 0.90}},
        params={"reward_weeks": 16, "weekly_discount": 0.93},
        auto_run_config_if_missing=False,
        override_config_run_id=None,
        override_config_result=None,
        cfg=cfg_90,
    )
    assert base_ovr["reward_weeks"] == 16
    assert base_ovr["weekly_discount"] == pytest.approx(0.93)

    _, _, base_kept, _ = resolve_ai_job_params(
        active_co,
        {"params": persisted_ovr},
        params=None,
        auto_run_config_if_missing=False,
        override_config_run_id=None,
        override_config_result=None,
        cfg=StrategyConfig(planner_valuation="starbase", payback_window_days=180.0),
    )
    assert base_kept["reward_weeks"] == 16
    assert base_kept["weekly_discount"] == pytest.approx(0.93)
