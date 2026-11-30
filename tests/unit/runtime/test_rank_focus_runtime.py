"""Hermetic PostgreSQL runtime & scoreboard tests for `economy_focus='rank'` (`rank-focus`)."""

from __future__ import annotations

import datetime as dt
import json

import psycopg
import pytest

from backend.core.economy_focus import (
    ECONOMY_FOCUS_BUILDOUT_COMPLETE_EVENT_KIND,
    ECONOMY_FOCUS_BUILDOUT_COMPLETE_MSG,
    ECONOMY_FOCUS_EVENT_KIND,
    ECONOMY_FOCUS_RANK,
    ECONOMY_FOCUS_STARBASES,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.planner.starbase_program import STARBASE_SHIP_ID
from backend.runtime.bridge.bridge import ModularGameApiBridge
from backend.runtime.bridge.economy_focus import apply_growth_sink_and_record_loan_waits
from scripts.mission_scoreboard import build_scoreboard, format_scoreboard
from scripts.mission_scoreboard_economy import Period

NOW_TS: float = dt.datetime(2026, 11, 30, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp()


def _hub_and_colony_state() -> GameState:
    hub = PlanetState(
        planet_id=100,
        name="Hub",
        coords="02:380:01",
        planet_type="normal",
        temperature=25,
        fields_used=120,
        fields_max=340,
        resources=Resources(pig_iron=8_000_000, metal=35_000_000, kryptonite=45_000_000, spice=15_000_000),
        storage=Resources(pig_iron=500_000_000, metal=500_000_000, kryptonite=500_000_000, spice=500_000_000),
        energy=EnergyBalance(produced=60_000, used=20_000),
        buildings={"b1": 31, "b2": 26, "b3": 28, "b4": 24, "b8": 15, "b9": 13, "b10": 15, "b17": 6},
        ships={"s3": 2000, "s11": 500, "s16": 97},
        economy_rates={"resource1": 100, "resource2": 0, "resource3": 100, "resource4": 100},
    )
    col = PlanetState(
        planet_id=201,
        name="Colony",
        coords="02:380:05",
        planet_type="normal",
        temperature=20,
        fields_used=90,
        fields_max=320,
        resources=Resources(pig_iron=40_000_000, metal=1_000_000, kryptonite=1_000_000, spice=1_000_000),
        storage=Resources(pig_iron=200_000_000, metal=200_000_000, kryptonite=200_000_000, spice=200_000_000),
        energy=EnergyBalance(produced=30_000, used=15_000),
        buildings={"b1": 28, "b2": 22, "b3": 27, "b4": 22, "b9": 6, "b10": 10},
        ships={"s3": 100},
        economy_rates={"resource1": 100, "resource2": 0, "resource3": 100, "resource4": 100},
    )
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="cmdr",
        timestamp=NOW_TS,
        active_planet_id=100,
        planets=[hub, col],
        researches={"r1": 14, "r2": 14, "r3": 12, "r4": 12, "r5": 10, "r15": 2},
        active_queues=[],
        speedup_factor=1.0,
    )


def test_bridge_update_config_rank_preserves_saved_fields_and_pauses_sink_during_merchant(pg_dsn: str) -> None:
    """Switching to `rank` preserves saved config, emits event/bell, pauses sink on Merchant, and round-trips cleanly."""
    bridge = ModularGameApiBridge(db_backend="postgres", db_url=pg_dsn)
    try:
        resp = bridge.handle_command(
            {"command": "update_config", "config": {"economy_focus": ECONOMY_FOCUS_RANK, "max_planets": 2}}
        )
        assert resp["ok"] is True
        cfg_out = resp["config"]
        assert isinstance(cfg_out, dict)
        assert cfg_out["economy_focus"] == ECONOMY_FOCUS_RANK
        assert cfg_out["payback_window_days"] == pytest.approx(14.0)
        assert cfg_out["planner_valuation"] == "starbase"
        assert cfg_out["starbase_sink_enabled"] is True

        state = _hub_and_colony_state()
        cfg = bridge.ctx.strategy_config
        plan_res: dict[str, object] = {"meta_parameters": {"economy_focus": ECONOMY_FOCUS_RANK}, "steps": []}
        col_wait = PlannedAction(
            priority="P1",
            kind="WAIT_RESOURCES",
            planet_id=201,
            planet_coords="02:380:05",
            target_id=3,
            target_name="Kryptonite mine",
            target_level=28,
            cost=Resources(pig_iron=10_000_000, metal=5_000_000, kryptonite=5_000_000),
            missing=Resources(pig_iron=0, metal=4_000_000, kryptonite=4_000_000),
            reason="AI-Planner #1: Kryptonite mine L28",
            executable_now=False,
        )

        # Active Merchant window -> leftover s16 sink MUST pause!
        acts_merch, _ = apply_growth_sink_and_record_loan_waits(
            bridge.ctx,
            state,
            plan_res,
            cfg,
            ai_actions=[col_wait],
            fleet_actions=[],
            merchant_status={"active": True, "ends_ts_estimate": NOW_TS + 3600.0},
            now_ts=NOW_TS,
            persist=False,
        )
        assert [a for a in acts_merch if a.kind == "BUILD_SHIP" and a.target_id == STARBASE_SHIP_ID] == []

        # Inactive Merchant window with surplus above colony reserve -> leftover s16 sink DOES fire!
        acts_idle, _ = apply_growth_sink_and_record_loan_waits(
            bridge.ctx,
            state,
            plan_res,
            cfg,
            ai_actions=[col_wait],
            fleet_actions=[],
            merchant_status={"active": False},
            now_ts=NOW_TS,
            persist=True,
        )
        assert any(a.kind == "BUILD_SHIP" and a.target_id == STARBASE_SHIP_ID for a in acts_idle)

        # Rank build-out completion bell labels itself "Rank", never claiming Starbases & Growth behave the same.
        with psycopg.connect(pg_dsn, autocommit=True) as conn:
            done_rows = conn.execute(
                "SELECT message FROM runtime_events WHERE kind = %s",
                (ECONOMY_FOCUS_BUILDOUT_COMPLETE_EVENT_KIND,),
            ).fetchall()
        assert len(done_rows) == 1
        assert "Rank build-out complete" in str(done_rows[0][0])
        assert ECONOMY_FOCUS_BUILDOUT_COMPLETE_MSG not in str(done_rows[0][0])

        # Switch back to Starbases -> exact saved fields intact + second economy_focus_changed event recorded.
        resp_back = bridge.handle_command(
            {"command": "update_config", "config": {"economy_focus": ECONOMY_FOCUS_STARBASES}}
        )
        assert resp_back["ok"] is True
        assert resp_back["config"]["economy_focus"] == ECONOMY_FOCUS_STARBASES
        assert resp_back["config"]["payback_window_days"] == pytest.approx(14.0)
        assert resp_back["config"]["starbase_sink_enabled"] is True

        with psycopg.connect(pg_dsn, autocommit=True) as conn:
            ev_rows = conn.execute(
                "SELECT details_json::text FROM runtime_events WHERE kind = %s ORDER BY id",
                (ECONOMY_FOCUS_EVENT_KIND,),
            ).fetchall()
        assert len(ev_rows) == 2
        assert json.loads(str(ev_rows[0][0]))["economy_focus"] == ECONOMY_FOCUS_RANK
        assert json.loads(str(ev_rows[1][0]))["economy_focus"] == ECONOMY_FOCUS_STARBASES
    finally:
        bridge.close()


def test_mission_scoreboard_pg_reports_daily_points_pig_smelted_and_pmk_sinks(pg_dsn: str) -> None:
    """`build_scoreboard` + `format_scoreboard` read `rank_snapshots`, `plan_eval_samples`, and `action_history`."""
    bridge = ModularGameApiBridge(db_backend="postgres", db_url=pg_dsn)
    bridge.close()

    day_start = dt.datetime(2026, 11, 30, 0, 0, 0, tzinfo=dt.timezone.utc).timestamp()
    day_end = day_start + 86_400.0
    day = Period("2026-11-30", day_start, day_end)

    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO rank_snapshots "
            "(ts, universe_id, nickname, server_points, server_rank, estimated_points, pts_per_hr, spice_value, planets) "
            "VALUES (%s, 31, 'cmdr', 2270000, 120, 2270000.0, 2000.0, 1e9, 14), "
            "(%s, 31, 'cmdr', 2395000, 112, 2395000.0, 5200.0, 1.1e9, 14)",
            (day_start - 300.0, day_start + 72_000.0),
        )
        conn.execute(
            "INSERT INTO plan_eval_samples "
            "(sample_bucket, ts, empire_json, colonies_json, furnaces_on, furnace_capacity_per_hour, metal_per_hour) "
            "VALUES (%s, %s, '{}'::jsonb, '[]'::jsonb, 0, 500000.0, 0.0), "
            "(%s, %s, '{}'::jsonb, '[]'::jsonb, 0, 500000.0, 0.0)",
            (
                int((day_start + 3600.0) // 300),
                day_start + 3600.0,
                int((day_start + 72_000.0) // 300),
                day_start + 72_000.0,
            ),
        )
        conn.execute(
            "INSERT INTO action_history "
            "(ts, source, command, executed, dry_run, kind, planet_id, planet_coords, target_id, target_level, target_name, reason, details_json) "
            "VALUES (%s, 'commander', 'build', 1, 0, 'BUILD', 100, '02:380:01', 1, 31, 'Pig iron mine', 'AI-Planner', %s::jsonb), "
            "(%s, 'commander', 'build_ship', 1, 0, 'BUILD_SHIP', 100, '02:380:01', 16, 1, 'Imperial starbase', 'Starbase sink', %s::jsonb)",
            (
                day_start + 10_000.0,
                json.dumps({"cost": {"pig_iron": 120_000_000, "metal": 0, "kryptonite": 60_000_000, "spice": 0}}),
                day_start + 20_000.0,
                json.dumps({"ship_id": 16, "quantity": 1}),
            ),
        )
        conn.execute("SET default_transaction_read_only = on")
        board = build_scoreboard(conn, [day], until=day_end)

    day_rec = board["days"][0]
    rm = day_rec["rank_metrics"]
    assert rm["points_source"] == "rank_snapshots"
    assert rm["points_gained"] == pytest.approx(125_000.0)
    assert rm["pig_smelted"] == pytest.approx(0.0)
    assert rm["pmk_spent"]["buildings"] == pytest.approx(180_000_000.0)
    assert rm["pmk_spent"]["starbases"] == pytest.approx(5_000_000.0)
    text = format_scoreboard(board)
    assert "points & smelting" in text
    assert "+125,000 pts" in text
    assert "Pig smelted 0.00M" in text
    assert "PMK spent by sink" in text
    assert "buildings 180.00M" in text
    assert "starbases 5.00M" in text
