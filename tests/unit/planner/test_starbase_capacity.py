"""Tests for hub b17 vs colony b9 starbase capacity planning, multi-shipyard sink, and s16 gathering."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import time

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    QueueJob,
    Resources,
)
from backend.core.settings import validate_config_patch
from backend.db.config_store import save_strategy_config
from backend.db.store import DatabaseStore
from backend.planner import research_program, starbase_program
from backend.planner.ai import build_path_problem, reconcile_live_ai_actions, run_ai_planner
from backend.planner.heuristics import (
    plan_actions,
    plan_interplanet_stationing,
)
from backend.planner.plan_eval import build_plan_eval_sample
from backend.planner.provenance import PLAN_TAG_STARBASE_PROGRAM, classify_plan_reason
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.execution import ActionExecutionService
from backend.runtime.commander.payloads import action_to_command_payload
from backend.session.executor import ExecutionResult


def _mk_planet(
    pid: int,
    coords: str,
    *,
    b7: int = 3,
    b8: int = 0,
    b9: int = 1,
    b17: int = 0,
    mines: int = 15,
    fields_used: int = 80,
    fields_max: int = 320,
    res: Resources = Resources(0, 0, 0, 0),
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=-20,
        fields_used=fields_used,
        fields_max=fields_max,
        resources=res,
        storage=Resources(200_000_000, 200_000_000, 200_000_000, 100_000_000),
        energy=EnergyBalance(500_000, 1000),
        buildings={
            "b1": mines,
            "b2": mines,
            "b3": mines,
            "b4": mines,
            "b5": 10,
            "b7": b7,
            "b8": b8,
            "b9": b9,
            "b10": 5,
            "b11": 10,
            "b12": 10,
            "b13": 10,
            "b14": 10,
            "b17": b17,
        },
        ships=ships or {},
    )


def _mk_state(
    planets: tuple[PlanetState, ...],
    researches: dict[str, int] | None = None,
    *,
    active_planet_id: int | None = None,
    queues: tuple[QueueJob, ...] = (),
    raid_stats: dict[str, object] | None = None,
    speedup: float = 20.0,
) -> GameState:
    return GameState(
        universe_id=1,
        user_id=1,
        nickname="tester",
        timestamp=1_700_000_000.0,
        speedup_factor=speedup,
        active_planet_id=planets[0].planet_id if active_planet_id is None else active_planet_id,
        planets=planets,
        researches=researches or {},
        research_offers=(),
        active_queues=queues,
        raid_stats=raid_stats,
    )


def test_demand_formula_and_shipyard_rate_scaling() -> None:
    r0 = starbase_program.starbase_shipyard_rate_per_day(13, 0, 20.0)
    r1 = starbase_program.starbase_shipyard_rate_per_day(13, 1, 20.0)
    assert abs(r0 - 13.75) < 0.05
    assert abs(r1 - 27.50) < 0.05
    assert starbase_program.starbase_shipyard_rate_per_day(12, 0, 20.0) == 0.0

    hub = _mk_planet(1, "1:1:1", b8=12, b9=13, res=Resources(0, 60_000_000, 40_000_000, 10_000_000))
    col = _mk_planet(2, "1:2:1", b9=1, res=Resources(0, 9_000_000, 6_000_000, 1_500_000))
    st = _mk_state((hub, col), {"r1": 10, "r6": 10, "r13": 10, "r15": 2})
    snap = starbase_program.evaluate_starbase_capacity(st, StrategyConfig(max_planets=2), potential_s16_per_day=10.0)
    assert snap.unlock_in_reach
    assert abs(snap.stock_starbases - 23.0) < 0.01
    assert abs(snap.demand_per_day - (10.0 + 23.0 / 3.0)) < 0.05
    assert snap.demand_per_day > snap.planned_cap_per_day


def test_reachability_gate_blocks_premature_capacity_but_builds_before_r15_finishes() -> None:
    hub = _mk_planet(1, "1:1:1", b7=12, b8=12, b9=13, res=Resources(0, 120_000_000, 80_000_000, 20_000_000))
    col = _mk_planet(2, "1:2:1", b7=3, b9=1, res=Resources(0, 20_000_000, 20_000_000, 10_000_000))
    cfg = StrategyConfig(max_planets=2, planner_valuation="starbase", payback_window_days=14.0)

    st_early = _mk_state((hub, col), {"r1": 10, "r2": 10, "r6": 10, "r13": 7, "r15": 0})
    assert not starbase_program.capacity_unlock_in_reach(st_early.researches)
    assert starbase_program.select_starbase_capacity_upgrade(st_early, cfg, potential_s16_per_day=20.0) is None
    assert starbase_program.plan_starbase_program_actions(st_early, cfg) == []

    st_reach = _mk_state((hub, col), {"r1": 10, "r2": 10, "r6": 10, "r13": 8, "r15": 0})
    assert starbase_program.capacity_unlock_in_reach(st_reach.researches)
    acts = starbase_program.plan_starbase_program_actions(st_reach, cfg)
    assert len(acts) == 1
    assert acts[0].priority == "P1" and acts[0].kind == "BUILD"
    assert acts[0].reason.startswith("Starbase capacity:")
    assert "/day" in acts[0].reason and "demand" in acts[0].reason
    assert classify_plan_reason(acts[0].kind, acts[0].reason) == (PLAN_TAG_STARBASE_PROGRAM, None)


def test_hub_b17_vs_colony_b9_selection_and_respects_payback_and_limits() -> None:
    hub = _mk_planet(1, "1:1:1", b7=10, b8=12, b9=13, res=Resources(0, 150_000_000, 150_000_000, 50_000_000))
    col = _mk_planet(2, "1:2:1", b7=3, b9=1, res=Resources(0, 50_000_000, 50_000_000, 50_000_000))
    cfg = StrategyConfig(max_planets=2, planner_valuation="starbase", payback_window_days=14.0)
    st = _mk_state((hub, col), {"r2": 10, "r6": 10, "r13": 10, "r15": 2})

    hub_ready = replace(hub, buildings={**hub.buildings, "b7": 12})
    ch_hub = starbase_program.select_starbase_capacity_upgrade(
        _mk_state((hub_ready, col), {"r2": 10, "r6": 10, "r13": 10, "r15": 2}),
        cfg,
        potential_s16_per_day=20.0,
    )
    assert ch_hub is not None and ch_hub.kind == "hub_b17"
    assert "Microsystem accelerator 1 at hub" in ch_hub.reason

    # When demand exceeds hub by ~2/d (total ~15.7/d) & hub still needs b7 3->12 + r2 6->10 vs warm colony b9=11,
    # colony_b9 wins clearly (far lower weighted cost per extra s16/d)
    hub_cold = replace(hub, buildings={**hub.buildings, "b7": 3}, resources=Resources(0, 3_000_000, 2_000_000, 500_000))
    col_warm = replace(
        col, buildings={**col.buildings, "b9": 11}, resources=Resources(0, 3_000_000, 2_000_000, 500_000)
    )
    ch_col = starbase_program.select_starbase_capacity_upgrade(
        _mk_state((hub_cold, col_warm), {"r2": 6, "r6": 10, "r13": 10, "r15": 2}),
        cfg,
        potential_s16_per_day=15.0,
        price_weights=(1.0, 1.0, 4.0, 2.0),
    )
    assert ch_col is not None and ch_col.kind == "colony_b9" and ch_col.planet_id == 2
    assert "Weapons factory 13 at [1:2:1]" in ch_col.reason

    capped = starbase_program.select_starbase_capacity_upgrade(
        _mk_state((hub_cold, col_warm), {"r2": 10, "r6": 10, "r13": 10, "r15": 2}),
        replace(cfg, starbase_shipyard_max_planets=1),
        potential_s16_per_day=15.0,
        price_weights=(1.0, 1.0, 4.0, 2.0),
    )
    assert capped is not None and capped.kind == "hub_b17"

    st_tight = _mk_state(
        (replace(hub, resources=Resources(0, 0, 0, 0)), replace(col, resources=Resources(0, 0, 0, 0))),
        {"r2": 10, "r6": 10, "r13": 10, "r15": 2},
    )
    assert (
        starbase_program.select_starbase_capacity_upgrade(
            st_tight,
            replace(cfg, payback_window_days=14.0),
            potential_s16_per_day=13.76,
        )
        is None
    )


def test_hub_b17_triggers_b7_and_defers_r2_unless_lab_idle() -> None:
    hub = _mk_planet(
        1,
        "1:1:1",
        b7=10,
        b8=12,
        b9=13,
        mines=1,
        res=Resources(0, 180_000_000, 120_000_000, 30_000_000),
        ships={"s16": 5},
    )
    col = _mk_planet(2, "1:2:1", b9=1, mines=1)
    cfg = StrategyConfig(max_planets=2, starbase_shipyard_max_planets=1)

    st = _mk_state((hub, col), {"r2": 8, "r6": 10, "r13": 10, "r15": 1})
    sb_acts = starbase_program.plan_starbase_program_actions(st, cfg)
    assert len(sb_acts) == 1
    assert (sb_acts[0].priority, sb_acts[0].kind, sb_acts[0].target_id, sb_acts[0].target_level) == (
        "P1",
        "BUILD",
        7,
        11,
    )
    assert sb_acts[0].reason.startswith("Starbase capacity:")

    res_ready = research_program.plan_program_research_action(st, cfg, research_queue_busy=False)
    assert res_ready is not None and (res_ready.target_id, res_ready.target_level) == (15, 2)

    hub_low_spice = replace(hub, resources=Resources(0, 180_000_000, 120_000_000, 120_000))
    col_stock = replace(col, resources=Resources(0, 150_000_000, 100_000_000, 30_000_000))
    st_idle_lab = _mk_state((hub_low_spice, col_stock), {"r2": 8, "r6": 10, "r13": 10, "r15": 1})
    res_idle = research_program.plan_program_research_action(st_idle_lab, cfg, research_queue_busy=False)
    assert res_idle is not None and (res_idle.target_id, res_idle.target_level) == (2, 9)

    st_after = _mk_state((hub, col), {"r2": 8, "r6": 10, "r13": 10, "r15": 2, "r14": 6})
    res_after = research_program.plan_program_research_action(st_after, cfg, research_queue_busy=False)
    assert res_after is not None and (res_after.target_id, res_after.target_level) == (2, 9)
    assert research_program.program_blocks_other_research(st_after, cfg)


def test_multis_shipyard_p2_sink_and_hub_convoy_reserve_cooperation() -> None:
    hub = _mk_planet(1, "1:1:1", b8=12, b9=13, mines=1, res=Resources(0, 4_000_000, 3_000_000, 1_000_000))
    col1 = _mk_planet(2, "1:2:1", b9=13, mines=1, res=Resources(0, 3_100_000, 2_100_000, 650_000), ships={"s2": 300})
    cfg = StrategyConfig(
        max_planets=2,
        allow_transport=True,
        allow_multi_planet=True,
        allow_shipyard=True,
        allow_galaxy_scan=False,
        allow_raids=False,
        starbase_first_squadron=3,
        hub_convoy_min_load=400_000,
    )

    st_sq = _mk_state((hub, col1), {"r6": 10, "r13": 10, "r15": 2, "r14": 6})
    sq_acts = starbase_program.plan_starbase_program_actions(st_sq, cfg)
    assert len(sq_acts) == 1 and sq_acts[0].planet_id == 1 and sq_acts[0].priority == "P1"
    full_sq = plan_actions(st_sq, config=cfg)
    assert any(a.kind == "TRANSPORT" and a.planet_id == 2 and "Hub convoy:" in a.reason for a in full_sq)

    hub_s = replace(hub, ships={"s16": 3})
    st_sink = _mk_state(
        (hub_s, col1),
        {"r6": 10, "r13": 10, "r15": 2, "r14": 6},
        queues=(
            QueueJob(
                category="shipyard",
                name="Weapons factory",
                detail="1x s16",
                origin_coords="1:1:1",
                target_level=1,
            ),
        ),
    )
    sink_acts = starbase_program.plan_starbase_program_actions(st_sink, cfg)
    col_sinks = [a for a in sink_acts if a.planet_id == 2]
    assert len(col_sinks) == 1 and col_sinks[0].priority == "P2"
    assert "horizon, stock pays 1" in col_sinks[0].reason
    legacy_sinks = starbase_program.plan_starbase_program_actions(
        st_sink, replace(cfg, starbase_queue_horizon_hours=0.0)
    )
    assert len(legacy_sinks) == 1 and legacy_sinks[0].planet_id == 2 and "colony stock" in legacy_sinks[0].reason

    # Idle col1 preserves 3M/2M/500k (+100k floor) -> remaining 250k < min_load 400k, so convoy holds off!
    full_sink = plan_actions(st_sink, config=cfg)
    assert not any(a.kind == "TRANSPORT" and "Hub convoy:" in a.reason for a in full_sink)
    assert any(a.kind == "BUILD_SHIP" and a.planet_id == 2 and a.target_id == 16 for a in full_sink)

    # With extra surplus beyond 1x s16 reserve (e.g. +1.5M), convoy ships only excess and STILL lets col1 build s16!
    col1_extra = replace(col1, resources=Resources(0, 4_500_000, 3_000_000, 1_100_000))
    full_extra = plan_actions(
        _mk_state((hub_s, col1_extra), st_sink.researches, queues=st_sink.active_queues), config=cfg
    )
    convoy_ex = [a for a in full_extra if a.kind == "TRANSPORT" and "Hub convoy:" in a.reason and a.planet_id == 2]
    assert len(convoy_ex) == 1 and convoy_ex[0].cost.metal <= 1_500_000 and "res/h)" in convoy_ex[0].reason
    assert any(a.kind == "BUILD_SHIP" and a.planet_id == 2 and a.target_id == 16 for a in full_extra)

    # Once col1's shipyard queue becomes busy, convoy releases the 1x s16 reserve to hub!
    st_col_busy = replace(
        st_sink,
        active_queues=(
            *st_sink.active_queues,
            QueueJob(
                category="shipyard",
                name="Weapons factory",
                detail="1x s16",
                origin_coords="1:2:1",
                target_level=1,
            ),
        ),
    )
    full_busy = plan_actions(st_col_busy, config=cfg)
    assert any(a.kind == "TRANSPORT" and "Hub convoy:" in a.reason and a.planet_id == 2 for a in full_busy)


def test_gather_station_2h_cooldown_queue_gate_and_db_persistence(tmp_path: Path) -> None:
    hub = _mk_planet(1, "1:1:1", b8=12, b9=13, mines=1, res=Resources(0, 0, 0, 0), ships={"s16": 2})
    col1 = _mk_planet(2, "1:2:1", b9=13, mines=1, res=Resources(0, 0, 0, 5_000), ships={"s16": 3, "s11": 2})
    col2 = _mk_planet(3, "1:3:1", b9=13, mines=1, res=Resources(0, 0, 0, 5_000), ships={"s16": 2})
    cfg = StrategyConfig(
        max_planets=3,
        allow_transport=True,
        allow_multi_planet=True,
        starbases_fly_missions=False,
        starbase_standing_save_enabled=False,
    )
    res_done = {"r6": 10, "r13": 10, "r15": 2, "r14": 6}

    st = _mk_state(
        (hub, col1, col2),
        res_done,
        queues=(
            QueueJob(
                category="shipyard",
                name="Weapons factory",
                detail="1x s16",
                origin_coords="1:3:1",
                target_level=1,
            ),
        ),
    )
    now = time.time()
    gathers = plan_interplanet_stationing(st, cfg, now_ts=now)
    assert len(gathers) == 1
    g = gathers[0]
    assert (g.priority, g.kind, g.planet_id, g.target_id, g.target_level) == ("P2", "STATION", 2, 1, 3)
    assert "3x s16" in g.target_name and "01:001:01" in g.target_name
    cmd_payload = action_to_command_payload(g, dry_run=False)
    assert cmd_payload is not None and cmd_payload["command"] == "station" and cmd_payload["ships"] == {"s16": 3}

    st_cd = replace(st, raid_stats={"starbase_station_cooldowns": {2: now - 7199.0}})
    assert plan_interplanet_stationing(st_cd, cfg, now_ts=now) == []
    st_ok = replace(st, raid_stats={"starbase_station_cooldowns": {2: now - 7200.0}})
    assert len(plan_interplanet_stationing(st_ok, cfg, now_ts=now)) == 1

    cfg_path = tmp_path / "config.json"
    save_strategy_config(cfg, cfg_path)
    bridge = GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "sb_gather.db",
    )
    try:
        assert bridge.ctx.db is not None
        bridge.state_cache.record_state(st, fetched_home=True)

        exec_res = ExecutionResult(
            executed=True,
            dry_run=False,
            action=g,
            message="Dispatched station (3x s16) to [01:001:01] from [01:002:01].",
        )

        class _GatherExec:
            last_observed_active_planet_id = None
            last_observed_active_planet_confirmed = None

            def execute_action(
                self, client: object, state: GameState, action: object, **_kw: object
            ) -> ExecutionResult:
                del client, state, action
                return exec_res

        bridge.ctx.live_executor = _GatherExec()
        svc = ActionExecutionService(bridge.ctx, bridge.state_cache, bridge.intel_sync, bridge.lifecycle)
        svc.execute_and_summarize("station", None, st, g, dry_run=False)

        with DatabaseStore.from_dsn(bridge.ctx.db.postgres_url) as store:
            with store.repositories() as repos:
                rows = repos.telemetry.list_recent_actions(limit=5)
        st_rows = [r for r in rows if r.kind == "STATION"]
        assert len(st_rows) == 1 and st_rows[0].details_json
        st_det = json.loads(st_rows[0].details_json)
        assert st_det["origin_planet_id"] == 2
        assert float(st_det["flight_seconds_round_trip"]) > 0.0
        assert st_det["value_total"] == 0
        assert st_det["value_per_slot_hour"] == 0.0
        assert st_det["slot_class"] == "high"

        bridge.ctx.raid_stats_cache = None
        enriched = bridge.ledgers.attach_raid_stats(replace(st, timestamp=now))
        assert isinstance(enriched.raid_stats, dict) and 2 in enriched.raid_stats["starbase_station_cooldowns"]
        sy_hist = enriched.raid_stats["slot_yardstick_history"]
        assert sy_hist["by_planet"]["2"]["hi_count_24h"] == 1
        assert float(sy_hist["by_planet"]["2"]["hi_mean_rt_h"]) > 0.0
        assert sy_hist["recent_classes"][0]["kind"] == "STATION"
        assert sy_hist["recent_classes"][0]["slot_class"] == "high"
        assert plan_interplanet_stationing(enriched, cfg, now_ts=now) == []
    finally:
        if bridge.ctx.db is not None:
            bridge.ctx.db.close()


def test_ai_planner_and_telemetry_shipyards_and_config_validation() -> None:
    hub = _mk_planet(1, "1:1:1", b7=12, b8=12, b9=13, mines=25, res=Resources(0, 150_000_000, 100_000_000, 30_000_000))
    col = _mk_planet(2, "1:2:1", b7=3, b9=1, mines=25, res=Resources(0, 30_000_000, 20_000_000, 10_000_000))
    st = _mk_state((hub, col), {"r1": 12, "r2": 10, "r6": 10, "r13": 10, "r15": 2, "r14": 6})
    cfg = StrategyConfig(max_planets=2, planner_mode="ai_planner", planner_valuation="starbase")

    tc = {
        "schema_version": 1,
        "planned_research_levels": {"r1": 12, "r2": 10, "r6": 10, "r13": 10, "r15": 2, "r14": 6},
        "planets": [
            {"planet_id": 1, "coords": "1:1:1", "name": "Hub", "fields_max": 320, "target_levels": {"b1": 25}},
            {"planet_id": 2, "coords": "1:2:1", "name": "Col", "fields_max": 320, "target_levels": {"b1": 25}},
        ],
    }
    prob = build_path_problem(st, tc, expand_economy_beyond_targets=True)
    cap_steps = [s for s in prob["steps"] if isinstance(s, dict) and s.get("is_starbase_capacity")]
    assert len(cap_steps) == 1 and cap_steps[0]["key"] in ("b17", "b9")

    ai_res = run_ai_planner(
        st,
        tc,
        params={
            "planner_valuation": "starbase",
            "payback_window_days": 14.0,
            "reward_weeks": 4,
            "ga_generations": 0,
            "population_size": 0,
        },
    )
    assert "starbase_shipyards" in ai_res["summary"]
    assert any(s.get("entity_key") in ("b17", "b9") for s in ai_res["steps"])

    acts = plan_actions(st, config=cfg)
    ev = build_plan_eval_sample(st, acts, config=cfg)
    assert set(ev["empire"]["starbases"]) == {
        "docked",
        "in_flight",
        "owned",
        "queued",
        "hub_planet_id",
        "hub_b9",
        "phase",
        "horizon_hours",
        "queued_hours",
        "shipyards",
        "account_end_utc",
        "end_hours_left",
        "expected_starbases_at_end",
    }
    sy = ev["empire"]["starbase_shipyards"]
    assert sy["eligible_planets"] == 1
    assert sy["bottleneck"] in ("shipyard", "income")
    reconciled, _ = reconcile_live_ai_actions(st, ai_res, cfg)
    assert any("Starbase" in a.reason for a in reconciled)

    ok_patch = validate_config_patch(
        {
            "starbase_colony_shipyards_enabled": False,
            "starbase_station_to_hub_enabled": False,
            "starbase_shipyard_max_planets": 3,
        }
    )
    assert ok_patch["starbase_shipyard_max_planets"] == 3
    with pytest.raises(ValueError):
        validate_config_patch({"starbase_shipyard_max_planets": -1})

    # Verify colony_b9 path inside AI-Planner when hub needs b7+r2+b17 and col is at b9=11
    st_col = _mk_state(
        (
            replace(
                hub,
                buildings={**hub.buildings, "b7": 3, "b5": 25, "b6": 25},
                resources=Resources(0, 10_000_000, 10_000_000, 5_000_000),
            ),
            replace(
                col,
                buildings={**col.buildings, "b9": 11, "b5": 25, "b6": 25},
                resources=Resources(0, 180_000_000, 120_000_000, 40_000_000),
            ),
        ),
        {"r1": 12, "r2": 6, "r6": 10, "r13": 10, "r15": 2, "r14": 6},
    )
    ai_col = run_ai_planner(
        st_col,
        tc,
        params={
            "planner_valuation": "starbase",
            "payback_window_days": 14.0,
            "reward_weeks": 4,
            "ga_generations": 0,
            "population_size": 0,
        },
        starbase_config=StrategyConfig(max_planets=2, starbase_shipyard_max_planets=2),
    )
    assert any(
        s.get("planet_id") == 2 and s.get("entity_key") == "b9" and s.get("target_level") == 13 for s in ai_col["steps"]
    )


def test_queue_horizon_batching_and_capacity_step_guard() -> None:
    hub_rich = _mk_planet(
        1, "1:1:1", b7=12, b8=12, b9=13, mines=10, res=Resources(0, 42_000_000, 28_000_000, 7_000_000), ships={"s16": 3}
    )
    col = _mk_planet(2, "1:2:1", b9=1, mines=10, res=Resources(0, 0, 0, 0))
    res_done = {"r2": 10, "r6": 10, "r13": 10, "r15": 2, "r14": 6}
    cfg = StrategyConfig(max_planets=2, allow_shipyard=True, starbase_queue_horizon_hours=12.0)

    # 1. Exact stock for 13 starbases (39M Pig iron, 26M Kryptonite, 6.5M Spice) -> batch of 7 fills 12.2 h horizon.
    hub_13 = replace(hub_rich, resources=Resources(0, 39_000_000, 26_000_000, 6_500_000))
    st_empty = _mk_state((hub_13, col), res_done)
    acts_empty = starbase_program.plan_starbase_program_actions(st_empty, cfg, include_factory=False)
    assert len(acts_empty) == 1
    assert acts_empty[0].priority == "P2" and acts_empty[0].kind == "BUILD_SHIP" and acts_empty[0].target_level == 7
    assert acts_empty[0].reason == (
        "Starbase sink: 7 × Imperial starbase at hub, queue 0.0 h -> 12.2 h of 12 h horizon, stock pays 13"
    )

    # 2. Queue at 7 h (>= horizon/2 = 6 h) -> no order.
    q_7h = QueueJob(category="fleet", name="Imperial starbase", detail="Shipyard (10%)", remaining_seconds=7.0 * 3600.0)
    st_7h = _mk_state((hub_13, col), res_done, queues=(q_7h,))
    assert starbase_program.plan_starbase_program_actions(st_7h, cfg, include_factory=False) == []

    # 3. Queue below horizon/2: 5.5 h -> order of 4 (and exact 5.0 h -> ceil(7 * 0.57306) = 5).
    q_55h = QueueJob(
        category="fleet", name="Imperial starbase", detail="Shipyard (20%)", remaining_seconds=5.5 * 3600.0
    )
    acts_55h = starbase_program.plan_starbase_program_actions(
        _mk_state((hub_13, col), res_done, queues=(q_55h,)), cfg, include_factory=False
    )
    assert len(acts_55h) == 1 and acts_55h[0].target_level == 4
    q_50h = QueueJob(
        category="fleet", name="Imperial starbase", detail="Shipyard (20%)", remaining_seconds=5.0 * 3600.0
    )
    acts_50h = starbase_program.plan_starbase_program_actions(
        _mk_state((hub_13, col), res_done, queues=(q_50h,)), cfg, include_factory=False
    )
    assert len(acts_50h) == 1 and acts_50h[0].target_level == 5

    # 4. Payable = 2 -> order of 2.
    hub_2 = replace(hub_rich, resources=Resources(0, 6_000_000, 4_000_000, 1_000_000))
    acts_2 = starbase_program.plan_starbase_program_actions(
        _mk_state((hub_2, col), res_done), cfg, include_factory=False
    )
    assert len(acts_2) == 1 and acts_2[0].target_level == 2 and "stock pays 2" in acts_2[0].reason

    # 5. Horizon = 0 -> legacy single order when idle, suppressed when busy.
    cfg_0 = replace(cfg, starbase_queue_horizon_hours=0.0)
    acts_0 = starbase_program.plan_starbase_program_actions(st_empty, cfg_0, include_factory=False)
    assert len(acts_0) == 1 and acts_0[0].target_level == 1 and acts_0[0].reason.startswith("Starbase program:")
    assert (
        starbase_program.plan_starbase_program_actions(
            _mk_state((hub_13, col), res_done, queues=(q_55h,)), cfg_0, include_factory=False
        )
        == []
    )

    # 6. 48 h horizon respects the existing 48 h package clamp (max 27 units at b9=13, b17=0, 20x).
    hub_40 = replace(hub_rich, resources=Resources(0, 120_000_000, 80_000_000, 20_000_000))
    acts_48 = starbase_program.plan_starbase_program_actions(
        _mk_state((hub_40, col), res_done), replace(cfg, starbase_queue_horizon_hours=48.0), include_factory=False
    )
    assert len(acts_48) == 1 and acts_48[0].target_level == 27

    # 7. Capacity step guard: due in 3 h (active construction OR planned WAIT) -> order of 1 (floor(3*0.573)=1); ready now -> no order.
    q_b17_3h = QueueJob(
        category="building",
        name="Microsystem accelerator (Level 1)",
        building_id=17,
        target_level=1,
        origin_coords="1:1:1",
        remaining_seconds=3.0 * 3600.0,
    )
    acts_cap_3h = starbase_program.plan_starbase_program_actions(
        _mk_state((hub_13, col), res_done, queues=(q_b17_3h,)), cfg, include_factory=False
    )
    assert len(acts_cap_3h) == 1 and acts_cap_3h[0].target_level == 1

    from backend.core.model import PlannedAction

    p1_b17_ready = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=1,
        planet_coords="1:1:1",
        target_id=17,
        target_name="Microsystem accelerator",
        target_level=1,
        cost=Resources(0, 500_000, 1_000_000, 250_000),
        reason="Starbase capacity: Microsystem accelerator 1",
        executable_now=True,
    )
    assert (
        starbase_program.plan_starbase_program_actions(
            st_empty, cfg, existing_plan=(p1_b17_ready,), include_factory=False
        )
        == []
    )
    p1_b9_wait_3h = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=1,
        planet_coords="1:1:1",
        target_id=9,
        target_name="Weapons factory",
        target_level=14,
        cost=Resources(1_000_000, 1_000_000, 0, 1_000_000),
        missing=Resources(300_000, 0, 0, 0),
        reason="Starbase capacity: Weapons factory 14",
        executable_now=False,
        wait_hours=3.0,
    )
    acts_wait_3h = starbase_program.plan_starbase_program_actions(
        st_empty, cfg, existing_plan=(p1_b9_wait_3h,), include_factory=False
    )
    assert len(acts_wait_3h) == 1 and acts_wait_3h[0].target_level == 1

    # 8. Reserves respected (P1 research cost at hub stays reserved).
    hub_tight = replace(hub_rich, resources=Resources(0, 7_000_000, 5_000_000, 1_200_000))
    p1_res = PlannedAction(
        priority="P1",
        kind="RESEARCH",
        planet_id=1,
        planet_coords="1:1:1",
        target_id=2,
        target_name="Energy technology",
        target_level=10,
        cost=Resources(0, 1_500_000, 1_500_000, 300_000),
        reason="Research program: Energy technology 10/10",
        executable_now=True,
    )
    acts_resv = starbase_program.plan_starbase_program_actions(
        _mk_state((hub_tight, col), res_done), cfg, existing_plan=(p1_res,), include_factory=False
    )
    # 7M-1.5M=5.5M (<6M) -> stock pays only 1 above P1 research reserve!
    assert len(acts_resv) == 1 and acts_resv[0].target_level == 1 and "stock pays 1" in acts_resv[0].reason

    # 9. Dashboard starbases summary & config patch validation.
    sb_sum = starbase_program.summarize_starbases(_mk_state((hub_13, col), res_done, queues=(q_7h,)), cfg)
    assert sb_sum["horizon_hours"] == 12.0 and sb_sum["queued_hours"] == 7.0
    assert len(sb_sum["shipyards"]) == 1 and sb_sum["shipyards"][0]["queued_hours"] == 7.0
    assert sb_sum["shipyards"][0]["horizon_hours"] == 12.0
    assert validate_config_patch({"starbase_queue_horizon_hours": 24.0})["starbase_queue_horizon_hours"] == 24.0
    with pytest.raises(ValueError):
        validate_config_patch({"starbase_queue_horizon_hours": 49.0})
    with pytest.raises(ValueError):
        validate_config_patch({"starbase_queue_horizon_hours": -0.5})


def test_shipyard_ledger_horizon_squadron_legacy_reanchor_and_empty_visible() -> None:
    t0 = 1_700_000_000.0
    hub = _mk_planet(
        1, "1:1:1", b7=12, b8=12, b9=13, mines=10, res=Resources(0, 42_000_000, 28_000_000, 7_000_000), ships={"s16": 3}
    )
    col = _mk_planet(2, "1:2:1", b9=13, mines=10, res=Resources(0, 0, 0, 0), ships={"s16": 1})
    res_done = {"r2": 10, "r6": 10, "r13": 10, "r15": 2, "r14": 6}
    cfg = StrategyConfig(
        max_planets=2,
        allow_shipyard=True,
        allow_transport=True,
        allow_multi_planet=True,
        starbase_queue_horizon_hours=12.0,
        starbase_standing_save_enabled=False,
    )

    # 1. 7 starbases ordered at hub -> later ticks with colony active & NO active_queues job suppress until < horizon/2.
    ledger_7 = {"shipyard_orders": {1: [{"ts": t0, "ship_id": 16, "quantity": 7}]}}
    st_off_1h = replace(_mk_state((hub, col), res_done), timestamp=t0 + 3600.0, active_planet_id=2, raid_stats=ledger_7)
    assert starbase_program.plan_starbase_program_actions(st_off_1h, cfg, include_factory=False) == []
    sb_dash = starbase_program.summarize_starbases(st_off_1h, cfg)
    assert sb_dash["queued"] == 7 and 11.1 <= float(sb_dash["queued_hours"]) <= 11.3
    # Colony gather gated while hub/col has unfinished starbase in ledger; once finished, colony gathers.
    st_col_busy = replace(st_off_1h, raid_stats={"shipyard_orders": {2: [{"ts": t0, "ship_id": 16, "quantity": 1}]}})
    assert plan_interplanet_stationing(st_col_busy, cfg, now_ts=t0 + 1800.0) == []
    assert len(plan_interplanet_stationing(st_col_busy, cfg, now_ts=t0 + 3 * 3600.0)) == 1

    st_off_7h = replace(st_off_1h, timestamp=t0 + 7.0 * 3600.0)
    repl = starbase_program.plan_starbase_program_actions(st_off_7h, cfg, include_factory=False)
    assert len(repl) == 1 and repl[0].priority == "P2" and repl[0].target_id == 16 and repl[0].target_level >= 1

    # 2. First squadron: 3 ordered in ledger, finished hours later with docked still 0 -> never re-orders P1 squadron.
    hub_zero = replace(hub, ships={})
    sq_ledger = {"shipyard_orders": {1: [{"ts": t0 - i * 3600.0, "ship_id": 16, "quantity": 1} for i in (8, 6, 4)]}}
    st_sq_done = replace(
        _mk_state((hub_zero, col), res_done), timestamp=t0 + 3600.0, active_planet_id=2, raid_stats=sq_ledger
    )
    assert (
        starbase_program.plan_starbase_program_actions(st_sq_done, cfg, include_factory=False, include_sink=False) == []
    )
    assert starbase_program.summarize_starbases(st_sq_done, cfg)["phase"] == "sink"

    # 3. Legacy horizon=0: one order when idle, none while ledger model says busy, even with colony active.
    cfg_0 = replace(cfg, starbase_queue_horizon_hours=0.0)
    st_1h = replace(
        _mk_state((hub, col), res_done),
        timestamp=t0 + 60.0,
        active_planet_id=2,
        raid_stats={"shipyard_orders": {1: [{"ts": t0, "ship_id": 16, "quantity": 1}]}},
    )
    assert starbase_program.plan_starbase_program_actions(st_1h, cfg_0, include_factory=False) == []
    st_done_0 = replace(st_1h, timestamp=t0 + 2.0 * 3600.0)
    acts_0 = starbase_program.plan_starbase_program_actions(st_done_0, cfg_0, include_factory=False)
    assert len(acts_0) == 1 and acts_0[0].target_level == 1

    # 4. Visible job on active hub re-anchors end from ~10.2h down to 4.5h (< horizon/2) -> triggers replenishment.
    vis_reanchor = QueueJob(
        category="fleet", name="Imperial starbase", detail="Shipyard (70%)", remaining_seconds=4.5 * 3600.0
    )
    st_reanchor = replace(
        _mk_state((hub, col), res_done, queues=(vis_reanchor,)),
        timestamp=t0 + 2.0 * 3600.0,
        active_planet_id=1,
        raid_stats=ledger_7,
    )
    acts_re = starbase_program.plan_starbase_program_actions(st_reanchor, cfg, include_factory=False)
    assert len(acts_re) == 1 and "queue 4.5 h ->" in acts_re[0].reason
    # Same origin-less job with colony active does NOT re-anchor hub!
    assert (
        starbase_program.plan_starbase_program_actions(
            replace(st_reanchor, active_planet_id=2), cfg, include_factory=False
        )
        == []
    )

    # 5. Empty ledger + visible active job -> busy; origin-less shipyard job with active_planet_id=None -> not hub.
    from backend.core.shipyard_ledger import shipyard_job_belongs_to_planet

    vis_manual = QueueJob(category="fleet", name="Small fighter", detail="Shipyard (25%)")
    st_manual_busy = _mk_state((hub, col), res_done, queues=(vis_manual,))
    assert starbase_program.plan_starbase_program_actions(st_manual_busy, cfg_0, include_factory=False) == []
    assert shipyard_job_belongs_to_planet(replace(st_manual_busy, active_planet_id=None), hub, vis_manual) is False

    # 6. Non-starbase ships queued on hub (s3) count as wait toward horizon queued_h.
    s3_heavy = {"shipyard_orders": {1: [{"ts": t0, "ship_id": 3, "quantity": 500}]}}  # > 7.5 h at b9=13, 20x
    st_s3_wait = replace(_mk_state((hub, col), res_done), timestamp=t0 + 60.0, active_planet_id=2, raid_stats=s3_heavy)
    assert starbase_program.plan_starbase_program_actions(st_s3_wait, cfg, include_factory=False) == []


def test_shipyard_ledger_db_legacy_parsing_execution_and_attribution(tmp_path: Path) -> None:
    from backend.core.model import count_in_flight_fleets_for_planet, is_in_flight_fleet_job
    from backend.parsing.overview import home_origin_coords, parse_home_metadata
    from backend.planner import starbase_program as sb_mod

    now = time.time()
    hub = _mk_planet(
        1, "1:1:1", b7=12, b8=12, b9=13, mines=10, res=Resources(0, 42_000_000, 28_000_000, 7_000_000), ships={"s16": 3}
    )
    col = _mk_planet(2, "1:2:1", b9=1, mines=10)
    st = replace(
        _mk_state((hub, col), {"r2": 10, "r6": 10, "r13": 10, "r15": 2, "r14": 6}), timestamp=now, active_planet_id=1
    )
    cfg = StrategyConfig(max_planets=2, allow_shipyard=True, starbase_queue_horizon_hours=12.0)
    cfg_path = tmp_path / "cfg_sb_ledger.json"
    save_strategy_config(cfg, cfg_path)

    bridge = GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "sb_ledger.db",
    )
    try:
        assert bridge.ctx.db is not None
        # Legacy BUILD_SHIP row without details_json or target_id/target_level parses from "Ordered 20x Transmitter ...".
        with DatabaseStore.from_dsn(bridge.ctx.db.postgres_url) as store:
            with store.repositories() as repos:
                repos.telemetry.record_action(
                    source="commander",
                    command="build_ship",
                    kind="BUILD_SHIP",
                    planet_id=1,
                    planet_coords="01:001:01",
                    target_id=None,
                    target_name="",
                    target_level=None,
                    executed=True,
                    dry_run=False,
                    message="Ordered 20x Transmitter on [01:001:01].",
                    details=None,
                    ts=now - 120.0,
                )

        batch = sb_mod.plan_starbase_program_actions(st, cfg, include_factory=False)[0]
        assert batch.target_level == 7

        class _ShipExec:
            last_observed_active_planet_id = None
            last_observed_active_planet_confirmed = None

            def execute_action(self, client: object, s: GameState, a: object, **_kw: object) -> ExecutionResult:
                del client, s
                return ExecutionResult(
                    executed=True,
                    dry_run=False,
                    action=a,  # type: ignore[arg-type]
                    message="Ordered 7x Imperial starbase on [01:001:01].",
                )

        bridge.ctx.live_executor = _ShipExec()
        svc = ActionExecutionService(bridge.ctx, bridge.state_cache, bridge.intel_sync, bridge.lifecycle)
        svc.execute_and_summarize("build_ship", None, st, batch, dry_run=False)

        with DatabaseStore.from_dsn(bridge.ctx.db.postgres_url) as store:
            with store.repositories() as repos:
                recent = [
                    r
                    for r in repos.telemetry.list_recent_actions(limit=5)
                    if r.kind == "BUILD_SHIP" and r.target_id == 16
                ]
        assert len(recent) == 1 and recent[0].details_json
        det = json.loads(recent[0].details_json)
        assert det["ship_id"] == 16 and det["quantity"] == 7

        bridge.ctx.raid_stats_cache = None
        enriched = bridge.ledgers.attach_raid_stats(replace(st, timestamp=now, active_planet_id=2, active_queues=()))
        assert isinstance(enriched.raid_stats, dict) and len(enriched.raid_stats["shipyard_orders"]["1"]) == 2
        assert sb_mod.plan_starbase_program_actions(enriched, cfg, include_factory=False) == []

        # Home parser stamps origin_coords onto #sp-own-fleet and fleet-slot checks ignore shipyard jobs.
        html = '<script>SI_TPL.headerLoad={planetID:1};</script><div id="sp-own-fleet">Colonization ship</div><div id="sp-own-fleet-left" data-left="120" data-total="300"></div>'
        orig = home_origin_coords(html, (hub, col))
        _pid, _sp, _nb, h_q, _al = parse_home_metadata(html, now_ts=now, origin_coords=orig)
        assert len(h_q) == 1 and h_q[0].origin_coords == "01:001:01"
        assert not is_in_flight_fleet_job(h_q[0])
        assert count_in_flight_fleets_for_planet(replace(st, active_queues=h_q), hub) == 0
    finally:
        if bridge.ctx.db is not None:
            bridge.ctx.db.close()
