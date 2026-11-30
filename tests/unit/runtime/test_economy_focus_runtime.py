"""Hermetic PostgreSQL runtime & scoreboard tests for `economy_focus` events, bell, replan, and hybrid flow."""

from __future__ import annotations

from dataclasses import replace
import datetime as dt
import json

import psycopg
import pytest

from backend.core.economy_focus import (
    ECONOMY_FOCUS_BUILDOUT_90PCT_EVENT_KIND,
    ECONOMY_FOCUS_BUILDOUT_COMPLETE_EVENT_KIND,
    ECONOMY_FOCUS_BUILDOUT_COMPLETE_MSG,
    ECONOMY_FOCUS_EVENT_KIND,
    ECONOMY_FOCUS_SAMPLE_EVENT_KIND,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.runtime.bridge.bridge import ModularGameApiBridge
from backend.runtime.bridge.economy_focus import (
    apply_growth_sink_and_record_loan_waits,
    attach_economy_focus_state,
)
from scripts.mission_scoreboard import build_scoreboard, format_scoreboard
from scripts.mission_scoreboard_economy import (
    Period,
    economy_focus_for_day,
    format_economy_focus_day_line,
)

NOW_TS: float = dt.datetime(2026, 11, 29, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp()


def _build_hub_and_colony_state() -> GameState:
    hub = PlanetState(
        planet_id=100,
        name="Hub",
        coords="02:380:01",
        planet_type="normal",
        temperature=25,
        fields_used=120,
        fields_max=340,
        resources=Resources(pig_iron=5_000_000, metal=45_000_000, kryptonite=92_000_000, spice=25_000_000),
        storage=Resources(
            pig_iron=500_000_000,
            metal=500_000_000,
            kryptonite=500_000_000,
            spice=500_000_000,
        ),
        energy=EnergyBalance(produced=50_000, used=20_000),
        buildings={"b1": 35, "b2": 32, "b3": 33, "b4": 32, "b8": 15, "b9": 13, "b10": 15, "b17": 6},
        ships={"s3": 2000, "s11": 500, "s16": 97},
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
    )
    col = PlanetState(
        planet_id=201,
        name="Colony",
        coords="02:380:05",
        planet_type="normal",
        temperature=20,
        fields_used=90,
        fields_max=320,
        resources=Resources(pig_iron=40_000_000, metal=2_000_000, kryptonite=2_000_000, spice=1_000_000),
        storage=Resources(
            pig_iron=200_000_000,
            metal=200_000_000,
            kryptonite=200_000_000,
            spice=200_000_000,
        ),
        energy=EnergyBalance(produced=25_000, used=15_000),
        buildings={"b1": 28, "b2": 26, "b3": 27, "b4": 25, "b9": 6, "b10": 10},
        ships={"s3": 100},
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
    )
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="cmdr",
        timestamp=NOW_TS,
        active_planet_id=hub.planet_id,
        planets=[hub, col],
        researches={"r1": 14, "r2": 14, "r3": 12, "r4": 12, "r5": 10, "r15": 2},
        active_queues=[],
        speedup_factor=1.0,
    )


def test_update_config_emits_runtime_event_and_non_action_bell_without_mutating_saved_fields(
    pg_dsn: str,
) -> None:
    """Switching `economy_focus` writes 1 `runtime_events` row and 1 non-action bell (`requires_action=False`)."""
    bridge = ModularGameApiBridge(db_backend="postgres", db_url=pg_dsn)
    try:
        resp = bridge.handle_command(
            {"command": "update_config", "config": {"economy_focus": "growth"}},
        )
        assert resp["ok"] is True
        cfg_out = resp["config"]
        assert isinstance(cfg_out, dict)
        assert cfg_out["economy_focus"] == "growth"
        # Saved payback_window_days and starbase_sink_enabled remain untouched.
        assert cfg_out["payback_window_days"] == pytest.approx(14.0)
        assert cfg_out["starbase_sink_enabled"] is True

        # Non-focus update must NOT emit a duplicate economy_focus_changed event/bell.
        resp2 = bridge.handle_command({"command": "update_config", "config": {"max_actions_per_hour": 55}})
        assert resp2["ok"] is True

        assert bridge.ctx.db is not None
        notifs = [
            n
            for n in bridge.ctx.db.get_notifications(limit=50)
            if str(n.get("category") or "") == ECONOMY_FOCUS_EVENT_KIND
        ]
        assert len(notifs) == 1
        assert notifs[0]["severity"] == "info"
        assert notifs[0]["requires_action"] is False
        det = notifs[0].get("details")
        assert isinstance(det, dict)
        assert det.get("requires_action") is False
        assert det.get("previous_mode") == "starbases"
        assert det.get("economy_focus") == "growth"

        with psycopg.connect(pg_dsn, autocommit=True) as conn:
            ev_rows = conn.execute(
                "SELECT kind, source, details_json::text FROM runtime_events WHERE kind = %s",
                (ECONOMY_FOCUS_EVENT_KIND,),
            ).fetchall()
        assert len(ev_rows) == 1
        assert ev_rows[0][0] == ECONOMY_FOCUS_EVENT_KIND
        ev_det = json.loads(str(ev_rows[0][2]))
        assert ev_det["previous_mode"] == "starbases"
        assert ev_det["economy_focus"] == "growth"
        assert ev_det["saved_payback_window_days"] == pytest.approx(14.0)
    finally:
        bridge.close()


def test_economy_focus_switch_triggers_immediate_ai_drift_replan_ignoring_cooldown(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flipping `economy_focus` triggers `economy_focus_changed` replan immediately even inside cooldown."""
    bridge = ModularGameApiBridge(db_backend="postgres", db_url=pg_dsn)
    try:
        state = _build_hub_and_colony_state()
        assert bridge.ctx.db is not None
        bridge.ctx.last_state = state
        # Seed active Config Optimizer + fresh AI-Planner run (only 60s old -> inside normal cooldown!).
        co_run_id = bridge.ctx.db.record_config_optimizer_run(
            {
                "generated_at": "2026-11-29T11:58:00Z",
                "planets": [
                    {"planet_id": 100, "coords": "02:380:01"},
                    {"planet_id": 201, "coords": "02:380:05"},
                ],
            },
            params={},
            set_active=True,
            ts=NOW_TS - 120.0,
        )
        bridge.ctx.db.record_ai_planner_run(
            {
                "generated_at": "2026-11-29T11:59:00Z",
                "config_generated_at": "2026-11-29T11:58:00Z",
                "steps": [],
                "meta_parameters": {
                    "planner_valuation": "starbase",
                    "payback_window_days": 14.0,
                    "economy_focus": "starbases",
                    "economy_focus_growth_payback_days": 30.0,
                    "speedup_factor": 1.0,
                },
            },
            config_run_id=co_run_id,
            params={"economy_focus": "starbases", "payback_window_days": 14.0},
            set_active=True,
            ts=NOW_TS - 60.0,
        )
        bridge.handle_command(
            {
                "command": "update_config",
                "config": {"planner_mode": "ai_planner", "ai_adaptive_execution": True, "max_planets": 2},
            },
        )
        # Simulate a very recent auto replan (60s ago).
        bridge.ctx.last_auto_ai_replan_ts = NOW_TS - 60.0

        launched: list[str] = []

        def _fake_start_ai(**kwargs: object) -> dict[str, object]:
            launched.append(str(kwargs.get("trigger_source") or ""))
            return {"ok": True}

        monkeypatch.setattr(bridge.planner_jobs, "start_ai_planner_job", _fake_start_ai)

        # Before flipping focus, cooldown blocks any drift replan.
        assert bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=NOW_TS) is None
        assert launched == []

        # Flip to `growth` via `update_config` -> immediate replan with reason `economy_focus_changed`!
        bridge.handle_command({"command": "update_config", "config": {"economy_focus": "growth"}})
        reason = bridge.planner_jobs.maybe_trigger_ai_drift_replan(now_ts=NOW_TS)
        assert reason == "economy_focus_changed"
        assert launched == ["auto_drift:economy_focus_changed"]
    finally:
        bridge.close()


def test_growth_hybrid_plan_orders_hub_loan_before_leftover_starbase_sink_and_samples_telemetry(
    pg_dsn: str,
) -> None:
    """In `growth` mode, hybrid planning funds P1 Hub loans first, puts leftovers into P2 SB sink, and emits samples."""
    bridge = ModularGameApiBridge(db_backend="postgres", db_url=pg_dsn)
    try:
        state = _build_hub_and_colony_state()
        assert bridge.ctx.db is not None
        bridge.ctx.last_state = state
        bridge.handle_command(
            {
                "command": "update_config",
                "config": {
                    "planner_mode": "ai_planner",
                    "economy_focus": "growth",
                    "max_planets": 2,
                    "allow_transport": True,
                    "allow_multi_planet": True,
                    "allow_shipyard": True,
                    "hub_lender_enabled": True,
                    "starbase_program_enabled": True,
                    "starbase_sink_enabled": True,
                    "flight_page_cost_enabled": False,
                },
            },
        )
        plan_result: dict[str, object] = {
            "generated_at": "2026-11-29T11:59:00Z",
            "steps": [
                {
                    "seq": 1,
                    "kind": "BUILD",
                    "planet_id": 201,
                    "planet_coords": "02:380:05",
                    "entity_key": "b3",
                    "entity_name": "Kryptonite mine",
                    "target_level": 27,
                },
                {
                    "seq": 2,
                    "kind": "BUILD",
                    "planet_id": 201,
                    "planet_coords": "02:380:05",
                    "entity_key": "b3",
                    "entity_name": "Kryptonite mine",
                    "target_level": 28,
                    "payback_days": 18.0,
                },
            ],
            "meta_parameters": {
                "planner_valuation": "starbase",
                "payback_window_days": 30.0,
                "economy_focus": "growth",
                "economy_focus_growth_payback_days": 30.0,
            },
        }
        bridge.ctx.db.record_ai_planner_run(
            plan_result,
            config_run_id=None,
            params={"economy_focus": "growth"},
            set_active=True,
            ts=NOW_TS - 30.0,
        )

        # Verify full `bridge.plan_with_summary` end-to-end hybrid pipeline in `growth` mode:
        # P1 Hub loan runs FIRST, leftover stock builds P2 Starbase sink, never overspending Hub stock.
        tight_hub = PlanetState(
            planet_id=100,
            name="Hub",
            coords="02:380:01",
            planet_type="normal",
            temperature=25,
            fields_used=120,
            fields_max=340,
            resources=Resources(pig_iron=5_000_000, metal=7_000_000, kryptonite=6_000_000, spice=2_000_000),
            storage=Resources(
                pig_iron=500_000_000,
                metal=500_000_000,
                kryptonite=500_000_000,
                spice=500_000_000,
            ),
            energy=EnergyBalance(produced=50_000, used=20_000),
            buildings={"b1": 35, "b2": 32, "b3": 33, "b4": 32, "b8": 15, "b9": 13, "b10": 15, "b17": 6},
            ships={"s3": 2000, "s11": 500, "s16": 97},
            economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
        )
        tight_col = PlanetState(
            planet_id=201,
            name="Colony",
            coords="02:380:05",
            planet_type="normal",
            temperature=20,
            fields_used=90,
            fields_max=320,
            resources=Resources(pig_iron=50_000_000, metal=0, kryptonite=1_200_000, spice=1_000_000),
            storage=Resources(
                pig_iron=200_000_000,
                metal=200_000_000,
                kryptonite=200_000_000,
                spice=200_000_000,
            ),
            energy=EnergyBalance(produced=25_000, used=15_000),
            buildings={"b1": 28, "b2": 26, "b3": 27, "b4": 25, "b9": 6, "b10": 10},
            ships={"s3": 100},
            economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
        )
        tight_state = GameState(
            universe_id=31,
            user_id=103603,
            nickname="cmdr",
            timestamp=NOW_TS,
            active_planet_id=tight_hub.planet_id,
            planets=[tight_hub, tight_col],
            researches={"r1": 14, "r2": 14, "r3": 12, "r4": 12, "r5": 10, "r15": 2},
            active_queues=[],
            speedup_factor=1.0,
        )
        bridge.ctx.last_state = tight_state
        hybrid_acts = bridge.plan_assembly.plan_hybrid_ai_actions_locked(
            tight_state, plan_result, bridge.ctx.strategy_config, record_conflicts=True
        )
        loan_idxs = [
            i
            for i, a in enumerate(hybrid_acts)
            if a.kind == "TRANSPORT" and a.priority == "P1" and str(a.reason).startswith("Hub loan:")
        ]
        sink_idxs = [
            i for i, a in enumerate(hybrid_acts) if a.kind == "BUILD_SHIP" and a.target_id == 16 and a.priority == "P2"
        ]
        assert loan_idxs, f"Expected P1 Hub loan in growth hybrid plan, got: {[a.reason for a in hybrid_acts]}"
        assert sink_idxs, f"Expected P2 Starbase sink in growth hybrid plan, got: {[a.reason for a in hybrid_acts]}"
        assert loan_idxs[0] < sink_idxs[0], [
            (i, a.priority, a.executable_now, a.kind, a.target_id, a.reason) for i, a in enumerate(hybrid_acts)
        ]
        loan_act = hybrid_acts[loan_idxs[0]]
        sink_act = hybrid_acts[sink_idxs[0]]
        s16_qty = max(1, int(sink_act.target_level or 1))
        assert loan_act.cost.metal + sink_act.cost.metal * s16_qty <= tight_hub.resources.metal
        assert loan_act.cost.kryptonite + sink_act.cost.kryptonite * s16_qty <= tight_hub.resources.kryptonite

        # Also test direct helper `attach_economy_focus_state` + `apply_growth_sink_and_record_loan_waits`.
        enriched, prev_w = attach_economy_focus_state(bridge.ctx, state, bridge.ctx.strategy_config, now_ts=NOW_TS)
        assert prev_w == {}
        out_acts, snap = apply_growth_sink_and_record_loan_waits(
            bridge.ctx,
            enriched,
            plan_result,
            bridge.ctx.strategy_config,
            ai_actions=[],
            fleet_actions=[],
            now_ts=NOW_TS,
            persist=True,
        )
        assert snap.short_gt24h_count == 0
        # Hub has 45M M / 92M K / 25M S with no loans in `fleet_actions` -> leftovers sink emits Starbase order.
        assert any(a.kind == "BUILD_SHIP" and a.target_id == 16 and a.priority == "P2" for a in out_acts)

        # Sample event recorded with steps progress 1/2.
        with psycopg.connect(pg_dsn, autocommit=True) as conn:
            sample_rows = conn.execute(
                "SELECT details_json::text FROM runtime_events WHERE kind = %s",
                (ECONOMY_FOCUS_SAMPLE_EVENT_KIND,),
            ).fetchall()
        assert len(sample_rows) >= 1
        sdet = json.loads(str(sample_rows[-1][0]))
        assert sdet["economy_focus"] == "growth"
        assert sdet["plan_steps_completed"] == 1
        assert sdet["plan_steps_total"] == 2
    finally:
        bridge.close()


def test_mission_scoreboard_prints_economy_focus_mode_loan_waits_and_plan_steps(pg_dsn: str) -> None:
    """`scripts/mission_scoreboard.py` reports daily `economy_focus`, `loan-short >24h`, and `plan steps`."""
    day_start = dt.datetime(2026, 11, 24, 0, 0, 0, tzinfo=dt.timezone.utc).timestamp()
    day_end = day_start + 86_400.0
    bridge = ModularGameApiBridge(db_backend="postgres", db_url=pg_dsn)
    try:
        assert bridge.ctx.db is not None
        with psycopg.connect(pg_dsn, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO config_history (ts, config_json) VALUES (%s, %s::jsonb)",
                (day_start - 3600.0, json.dumps({"economy_focus": "starbases"})),
            )
            conn.execute(
                "INSERT INTO config_history (ts, config_json) VALUES (%s, %s::jsonb)",
                (day_start + 7200.0, json.dumps({"economy_focus": "growth"})),
            )
        bridge.ctx.db.record_runtime_event(
            ECONOMY_FOCUS_SAMPLE_EVENT_KIND,
            source="economy_focus",
            message="sample",
            details={
                "economy_focus": "growth",
                "short_gt24h_count": 2,
                "oldest_short_hours": 37.5,
                "starved_planet_id": None,
                "plan_steps_completed": 504,
                "plan_steps_total": 604,
                "growth_steps_done": 504,
                "growth_steps_total": 604,
                "buildout_complete": False,
                "optimizer_goals_reached_count": 1,
                "optimizer_goals_total_planets": 2,
                "planets": [
                    {
                        "planet_id": 100,
                        "coords": "02:380:01",
                        "name": "Hub",
                        "reached": True,
                        "has_goals": True,
                        "rem": 0,
                    },
                    {
                        "planet_id": 201,
                        "coords": "02:380:05",
                        "name": "Colony",
                        "reached": False,
                        "has_goals": True,
                        "rem": 12,
                    },
                ],
            },
            ts=day_start + 14_400.0,
        )

        # Exercise pure helper and full PostgreSQL `build_scoreboard` + `format_scoreboard`.
        day_p = Period("2026-11-24", day_start, day_end)
        with psycopg.connect(pg_dsn, autocommit=True) as conn:
            sb = build_scoreboard(conn, [day_p], until=day_end)
        days_list = sb["days"]
        assert isinstance(days_list, list) and len(days_list) == 1
        ef = days_list[0]["economy_focus"]
        assert ef["mode"] == "growth"
        assert ef["mode_display"] == "starbases->growth"
        assert ef["loan_short_gt24h_max"] == 2
        assert ef["oldest_short_hours_max"] == pytest.approx(37.5)
        assert ef["growth_steps_done"] == 504
        assert ef["growth_steps_total"] == 604
        assert ef["plan_steps_completed"] == 504
        assert ef["plan_steps_total"] == 604
        assert ef["optimizer_goals_reached_count"] == 1
        assert ef["optimizer_goals_total_planets"] == 2

        rendered = format_scoreboard(sb)
        assert "economy focus" in rendered
        assert "starbases->growth" in rendered
        assert "loan-short >24h: 2 (oldest 37.5 h)" in rendered
        assert "growth steps 504 / 604 (83.4%)" in rendered
        assert "optimizer goals reached 1 / 2" in rendered
        assert "02:380:01=reached" in rendered
        assert "02:380:05=-12lv" in rendered

        # Also verify empty/no-sample day renders cleanly with `-`.
        empty_day = economy_focus_for_day([], [], day_p)
        empty_line = format_economy_focus_day_line(empty_day)
        assert "starbases; loan-short >24h: - (oldest -); growth steps -; optimizer goals reached -" in empty_line
    finally:
        bridge.close()


def test_growth_buildout_payload_and_90pct_and_complete_non_action_bells_without_auto_switch(pg_dsn: str) -> None:
    """`ai_planner_get` exposes `growth_buildout`; 90% and 100% bells fire once each and never auto-switch."""
    bridge = ModularGameApiBridge(db_backend="postgres", db_url=pg_dsn)
    try:
        state = _build_hub_and_colony_state()
        assert bridge.ctx.db is not None
        bridge.ctx.last_state = state
        co_run_id = bridge.ctx.db.record_config_optimizer_run(
            {
                "generated_at": "2026-11-29T11:50:00Z",
                "planets": [
                    {
                        "planet_id": 100,
                        "coords": "02:380:01",
                        "buildings": [{"key": "b1", "target_level": 35}, {"key": "b3", "target_level": 33}],
                    },
                    {
                        "planet_id": 201,
                        "coords": "02:380:05",
                        "buildings": [{"key": "b3", "target_level": 37}],
                    },
                ],
            },
            params={},
            set_active=True,
            ts=NOW_TS - 300.0,
        )
        # Switch into growth; while active plan is still `starbases`, NO build-out bell may fire!
        bridge.handle_command({"command": "update_config", "config": {"economy_focus": "growth", "max_planets": 2}})
        stale_starbases_plan: dict[str, object] = {
            "generated_at": "2026-11-29T11:55:00Z",
            "meta_parameters": {"economy_focus": "starbases", "payback_window_days": 14.0},
            "steps": [],
        }
        apply_growth_sink_and_record_loan_waits(
            bridge.ctx,
            state,
            stale_starbases_plan,
            bridge.ctx.strategy_config,
            ai_actions=[],
            fleet_actions=[],
            now_ts=NOW_TS,
            persist=True,
        )
        all_notifs = bridge.ctx.db.get_notifications(limit=50)
        assert not any(
            str(n.get("category") or "")
            in (ECONOMY_FOCUS_BUILDOUT_90PCT_EVENT_KIND, ECONOMY_FOCUS_BUILDOUT_COMPLETE_EVENT_KIND)
            for n in all_notifs
        )

        # Now activate a 10-step growth plan (b3 L28..37 on colony 201).
        growth_steps = [
            {
                "seq": idx,
                "kind": "BUILD",
                "planet_id": 201,
                "planet_coords": "02:380:05",
                "entity_key": "b3",
                "entity_name": "Kryptonite mine",
                "target_level": 27 + idx,
            }
            for idx in range(1, 11)
        ]
        growth_plan: dict[str, object] = {
            "generated_at": "2026-11-29T12:00:00Z",
            "config_generated_at": "2026-11-29T11:50:00Z",
            "meta_parameters": {"economy_focus": "growth", "economy_focus_growth_payback_days": 30.0},
            "steps": growth_steps,
        }
        bridge.ctx.db.record_ai_planner_run(
            growth_plan,
            config_run_id=co_run_id,
            params={"economy_focus": "growth"},
            set_active=True,
            ts=NOW_TS,
        )

        # At 8/10 (80%): no 90% bell yet, and `ai_planner_get` shows 8/10 and per-planet CO goals (1/2 reached).
        col_35 = replace(state.planets[1], buildings={**state.planets[1].buildings, "b3": 35})
        state_80 = replace(state, planets=[state.planets[0], col_35])
        bridge.ctx.last_state = state_80
        apply_growth_sink_and_record_loan_waits(
            bridge.ctx,
            state_80,
            growth_plan,
            bridge.ctx.strategy_config,
            ai_actions=[],
            fleet_actions=[],
            now_ts=NOW_TS + 10.0,
            persist=True,
        )
        ai_resp = bridge.handle_command({"command": "ai_planner_get"})
        assert ai_resp["ok"] is True
        gb = ai_resp["growth_buildout"]
        assert isinstance(gb, dict)
        assert gb["growth_steps_done"] == 8
        assert gb["growth_steps_total"] == 10
        assert gb["buildout_complete"] is False
        assert gb["optimizer_goals_reached_count"] == 1
        assert gb["optimizer_goals_total_planets"] == 2
        by_pid = {int(p["planet_id"]): p for p in gb["planets"]}
        assert by_pid[100]["optimizer_goals_reached"] is True
        assert by_pid[201]["optimizer_goals_reached"] is False
        assert by_pid[201]["optimizer_levels_remaining"] == 2

        # At 9/10 (90%): emits 1 non-action 90% bell; repeat tick does NOT duplicate.
        col_36 = replace(state.planets[1], buildings={**state.planets[1].buildings, "b3": 36})
        state_90 = replace(state, planets=[state.planets[0], col_36])
        bridge.ctx.last_state = state_90
        for dt_s in (20.0, 30.0):
            apply_growth_sink_and_record_loan_waits(
                bridge.ctx,
                state_90,
                growth_plan,
                bridge.ctx.strategy_config,
                ai_actions=[],
                fleet_actions=[],
                now_ts=NOW_TS + dt_s,
                persist=True,
            )
        n90 = [
            n
            for n in bridge.ctx.db.get_notifications(limit=50)
            if str(n.get("category") or "") == ECONOMY_FOCUS_BUILDOUT_90PCT_EVENT_KIND
        ]
        assert len(n90) == 1
        assert n90[0]["requires_action"] is False
        assert n90[0]["severity"] == "info"

        # At 10/10 (100%): emits 1 non-action completion bell with exact wording; NEVER auto-switches config!
        col_37 = replace(state.planets[1], buildings={**state.planets[1].buildings, "b3": 37})
        state_100 = replace(state, planets=[state.planets[0], col_37])
        bridge.ctx.last_state = state_100
        for dt_s in (40.0, 50.0):
            apply_growth_sink_and_record_loan_waits(
                bridge.ctx,
                state_100,
                growth_plan,
                bridge.ctx.strategy_config,
                ai_actions=[],
                fleet_actions=[],
                now_ts=NOW_TS + dt_s,
                persist=True,
            )
        n100 = [
            n
            for n in bridge.ctx.db.get_notifications(limit=50)
            if str(n.get("category") or "") == ECONOMY_FOCUS_BUILDOUT_COMPLETE_EVENT_KIND
        ]
        assert len(n100) == 1
        assert n100[0]["requires_action"] is False
        assert n100[0]["severity"] == "info"
        assert ECONOMY_FOCUS_BUILDOUT_COMPLETE_MSG in str(n100[0]["message"])
        assert bridge.ctx.strategy_config.economy_focus == "growth"

        ai_resp_done = bridge.handle_command({"command": "ai_planner_get"})
        gb_done = ai_resp_done["growth_buildout"]
        assert isinstance(gb_done, dict)
        assert gb_done["growth_steps_done"] == 10
        assert gb_done["growth_steps_total"] == 10
        assert gb_done["buildout_complete"] is True
        assert gb_done["optimizer_goals_reached_count"] == 2
    finally:
        bridge.close()
