"""Unit tests for Synth planner rules, PostgreSQL status persistence, API command, and commander wiring."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.planner.heuristics import plan_actions, plan_fleet_and_attack_actions
from backend.runtime.bridge import ModularGameApiBridge
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from backend.runtime.commander.payloads import action_to_command_payload, planned_action_from_dict
from backend.runtime.commander.wakeup import parse_bot_control_snapshot
from tests.unit.session.test_synth_executor import _StubSynthClient


def _sample_state() -> GameState:
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="tester",
        timestamp=1_700_000_000.0,
        speedup_factor=20.0,
        researches={"r1": 10},
        active_planet_id=101,
        planets=(
            PlanetState(
                planet_id=101,
                name="Prime",
                coords="02:380:12",
                planet_type="normal",
                temperature=10,
                fields_used=120,
                fields_max=250,
                resources=Resources(),
                storage=Resources(pig_iron=1_000_000, metal=1_000_000, kryptonite=1_000_000, spice=1_000_000),
                buildings={"b1": 25, "b2": 20, "b3": 22, "b4": 18, "b5": 25},
                energy=EnergyBalance(produced=6000, used=4000),
            ),
        ),
    )


def test_synth_planner_rule_respects_setting_and_daily_berlin_schedule(pg_dsn: str) -> None:
    db = RuntimeDatabaseGateway.from_dsn(pg_dsn)
    try:
        berlin = ZoneInfo("Europe/Berlin")
        day1_ts = datetime(2026, 11, 23, 12, 0, tzinfo=berlin).astimezone(timezone.utc).timestamp()
        day1_later_ts = datetime(2026, 11, 23, 23, 30, tzinfo=berlin).astimezone(timezone.utc).timestamp()
        day2_ts = datetime(2026, 11, 24, 0, 15, tzinfo=berlin).astimezone(timezone.utc).timestamp()
        st = _sample_state()

        # Fresh DB: due for daily check.
        status_fresh = db.get_synth_status(now_ts=day1_ts)
        assert status_fresh["due"] is True
        assert status_fresh["points"] is None

        # Setting off (default): NO action in either planner mode.
        cfg_off = StrategyConfig()
        assert cfg_off.allow_synth_nodes is False
        assert not any(
            a.kind == "SYNTH_PLACE_NODES" for a in plan_actions(st, config=cfg_off, synth_status=status_fresh)
        )
        assert not any(
            a.kind == "SYNTH_PLACE_NODES"
            for a in plan_fleet_and_attack_actions(st, config=cfg_off, synth_status=status_fresh)
        )

        # Setting on: P2 SYNTH_PLACE_NODES emitted in BOTH priority and AI-Planner (fleet layer) modes.
        cfg_on = StrategyConfig(allow_synth_nodes=True)
        prio_acts = plan_actions(st, config=cfg_on, synth_status=status_fresh)
        fleet_acts = plan_fleet_and_attack_actions(st, config=cfg_on, synth_status=status_fresh)
        prio_synth = [a for a in prio_acts if a.kind == "SYNTH_PLACE_NODES"]
        fleet_synth = [a for a in fleet_acts if a.kind == "SYNTH_PLACE_NODES"]
        assert len(prio_synth) == 1 and prio_synth[0].priority == "P2" and prio_synth[0].executable_now
        assert len(fleet_synth) == 1 and fleet_synth[0].priority == "P2" and fleet_synth[0].executable_now

        # After daily check finds 0 free points: NOT due again on the same Europe/Berlin day.
        status_zero = db.record_synth_state(
            points=8, used=8, free=0, active_ids=[1, 2, 3, 4, 5, 136, 127, 128], energy=500, deleted=False, ts=day1_ts
        )
        assert status_zero["due"] is False
        assert status_zero["free"] == 0
        assert status_zero["energy"] == 500
        assert status_zero["active_ids"] == [1, 2, 3, 4, 5, 136, 127, 128]
        status_same_day = db.get_synth_status(now_ts=day1_later_ts)
        assert status_same_day["due"] is False
        assert not any(
            a.kind == "SYNTH_PLACE_NODES" for a in plan_actions(st, config=cfg_on, synth_status=status_same_day)
        )

        # Crossing Europe/Berlin midnight makes the daily check due again.
        status_next_day = db.get_synth_status(now_ts=day2_ts)
        assert status_next_day["due"] is True
        assert any(
            a.kind == "SYNTH_PLACE_NODES" and a.priority == "P2"
            for a in plan_actions(st, config=cfg_on, synth_status=status_next_day)
        )

        # Stored state read today with free > 0 plans SYNTH_PLACE_NODES immediately.
        status_free = db.record_synth_state(
            points=10, used=8, free=2, active_ids=[1, 2, 3, 4, 5, 136, 127, 128], energy=600, deleted=False, ts=day2_ts
        )
        assert status_free["due"] is True
        free_acts = [
            a for a in plan_actions(st, config=cfg_on, synth_status=status_free) if a.kind == "SYNTH_PLACE_NODES"
        ]
        assert len(free_acts) == 1 and "2 free Synth point" in free_acts[0].reason

        # Failed real attempt suppresses retries for the rest of the day, then resets next Berlin day.
        status_failed = db.record_synth_state(
            points=10,
            used=8,
            free=2,
            active_ids=[1, 2, 3, 4, 5, 136, 127, 128],
            failed=True,
            error="mismatch",
            ts=day2_ts,
        )
        assert status_failed["due"] is False
        assert not any(
            a.kind == "SYNTH_PLACE_NODES" for a in plan_actions(st, config=cfg_on, synth_status=status_failed)
        )
        day3_ts = datetime(2026, 11, 25, 0, 5, tzinfo=berlin).astimezone(timezone.utc).timestamp()
        assert db.get_synth_status(now_ts=day3_ts)["due"] is True
    finally:
        db.close()


def test_synth_api_command_dashboard_and_action_history(pg_dsn: str, tmp_path: Path) -> None:
    stub = _StubSynthClient(points=2, free=2, energy=777)

    @contextmanager
    def _client_factory(_port: int) -> Iterator[_StubSynthClient]:
        yield stub

    bridge = ModularGameApiBridge(
        db_path=pg_dsn,
        log_dir=tmp_path / "logs",
        client_factory=_client_factory,  # type: ignore[arg-type]
        ensure_session_fn=lambda: None,
    )
    try:
        bridge.state_cache.record_state(_sample_state(), fetched_buildings=True, fetched_home=True)

        # Default dry_run is True: reads live Synth page, returns choice, records action_history, updates synth_status.
        dry_res = bridge.handle_command({"command": "synth_place"})
        assert dry_res["ok"] is True
        assert dry_res["dry_run"] is True
        assert dry_res["executed"] is False
        assert dry_res["validated"] is True
        chosen = dry_res["chosen"]
        assert isinstance(chosen, list) and [c["id"] for c in chosen] == [1, 2]
        assert chosen[1]["name"] == "prod_up"
        assert chosen[1]["description"] == "Increase total resource production by 1%."
        assert float(chosen[1]["value"]) > 0.0
        assert stub.clicked_ids == []

        # Dashboard and /bot_status expose persisted synth_status.
        bridge.get_dashboard(refresh=False)
        bridge.wait_for_snapshot_rebuild()
        dash = bridge.get_dashboard(refresh=False)
        s_status = dash["synth_status"]
        assert isinstance(s_status, dict)
        assert s_status["points"] == 2
        assert s_status["free"] == 2
        assert s_status["active_ids"] == []
        assert s_status["energy"] == 777
        assert float(s_status["last_checked_ts"]) > 0.0
        assert s_status["due"] is True

        bot_ctrl = bridge.get_bot_control()
        assert isinstance(bot_ctrl["synth_status"], dict)
        snap = parse_bot_control_snapshot(
            bot_ctrl, StrategyConfig(allow_synth_nodes=True), run_loop=True, effective_live=True
        )
        assert snap.synth_status is not None and snap.synth_status["free"] == 2

        # Fresh DB without --config boots autonomous; apply 'safe' to test the allow_synth_nodes=False guard.
        safe_res = bridge.handle_command({"command": "apply_profile", "profile": "safe"})
        assert safe_res["ok"] is True
        guarded = bridge.handle_command({"command": "synth_place", "dry_run": False})
        assert guarded["executed"] is False
        assert "allow_synth_nodes=true" in str(guarded["message"])
        assert stub.clicked_ids == []

        # Enable allow_synth_nodes and run live placement.
        upd = bridge.handle_command({"command": "update_config", "config": {"allow_synth_nodes": True}})
        assert upd["ok"] is True
        live_res = bridge.handle_command({"command": "synth_place", "dry_run": False})
        assert live_res["ok"] is True
        assert live_res["executed"] is True
        assert live_res["validated"] is True
        assert stub.clicked_ids == ["save-path-center"]
        post_status = live_res["synth_status"]
        assert isinstance(post_status, dict)
        assert post_status["free"] == 0
        assert post_status["active_ids"] == [1, 2]
        assert post_status["due"] is False

        # Verify action_history recorded synth_place executions.
        assert bridge.ctx.db is not None
        summary = bridge.ctx.db.summary()
        recent = summary["recent_actions"]
        assert isinstance(recent, list)
        synth_rows = [r for r in recent if isinstance(r, dict) and r.get("command") == "synth_place"]
        assert len(synth_rows) >= 2
        assert any(bool(r.get("dry_run")) for r in synth_rows)
        assert any(bool(r.get("executed")) and not bool(r.get("dry_run")) for r in synth_rows)
    finally:
        bridge.close()


def test_commander_payload_maps_synth_place_nodes() -> None:
    act = planned_action_from_dict(
        {
            "priority": "P2",
            "kind": "SYNTH_PLACE_NODES",
            "planet_id": 101,
            "planet_coords": "02:380:12",
            "target_name": "Synth Network",
            "reason": "Place free Synth nodes",
            "executable_now": True,
        }
    )
    assert act is not None
    assert action_to_command_payload(act, dry_run=True) == {"command": "synth_place", "dry_run": True}
    assert action_to_command_payload(act, dry_run=False) == {"command": "synth_place", "dry_run": False}


def test_navigate_internal_synth_passively_persists_synth_status(pg_dsn: str, tmp_path: Path) -> None:
    stub = _StubSynthClient(initial_skills=[[1, 1, 0]], points=4, free=3, energy=910)

    @contextmanager
    def _client_factory(_port: int) -> Iterator[_StubSynthClient]:
        yield stub

    bridge = ModularGameApiBridge(
        db_path=pg_dsn,
        log_dir=tmp_path / "logs",
        client_factory=_client_factory,  # type: ignore[arg-type]
        ensure_session_fn=lambda: None,
    )
    try:
        res = bridge.handle_command({"command": "navigate", "action": "internalSynth"})
        assert res["ok"] is True
        bridge.get_dashboard(refresh=False)
        bridge.wait_for_snapshot_rebuild()
        s_status = bridge.get_dashboard(refresh=False)["synth_status"]
        assert isinstance(s_status, dict)
        assert s_status["points"] == 4
        assert s_status["used"] == 1
        assert s_status["free"] == 3
        assert s_status["active_ids"] == [1]
        assert s_status["energy"] == 910
    finally:
        bridge.close()


def test_synth_over_budget_check_logs_quiet_info_without_action_aborted_warning(
    pg_dsn: str, tmp_path: Path, caplog: object
) -> None:
    import logging
    from typing import Any, cast

    from tests.unit.parsing.test_synth_over_budget import _FakeSynthClient, _html as over_budget_synth_html

    class _OverBudgetClient(_FakeSynthClient):
        last_snapshot_observed_active_planet = False
        last_session_refreshed = False

        def __init__(self, html_text: str) -> None:
            super().__init__(html_text)
            self.driver.current_url = "https://w1-spaceinvasion.bitmeup.com/indexInternal.es?action=internalSynth"  # type: ignore[attr-defined]

    client = _OverBudgetClient(over_budget_synth_html())

    @contextmanager
    def _client_factory(_port: int) -> Iterator[Any]:
        yield client

    bridge = ModularGameApiBridge(
        db_path=pg_dsn,
        log_dir=tmp_path / "logs",
        client_factory=_client_factory,
        ensure_session_fn=lambda: None,
    )
    try:
        bridge.state_cache.record_state(_sample_state(), fetched_buildings=True, fetched_home=True)
        assert bridge.handle_command({"command": "update_config", "config": {"allow_synth_nodes": True}})["ok"] is True

        cap = cast(Any, caplog)
        with cap.at_level(logging.INFO, logger="backend.runtime.bridge.lifecycle"):
            res = bridge.handle_command({"command": "synth_place", "dry_run": False})

        assert res["ok"] is True
        assert res["executed"] is False
        assert res["validated"] is True
        assert "over budget 6, switched off" in str(res["message"])
        assert bridge.lifecycle.get_notifications_summary_locked()["items"] == []
        assert any(rec.levelno == logging.INFO and "switched off" in rec.getMessage() for rec in cap.records)

        # Parse/abort failures still raise a persistent action_aborted warning.
        client._html = "<html><body>broken</body></html>"
        res_fail = bridge.handle_command({"command": "synth_place", "dry_run": False})
        assert res_fail["executed"] is False
        notifs = bridge.lifecycle.get_notifications_summary_locked()["items"]
        assert isinstance(notifs, list) and len(notifs) == 1
        assert notifs[0]["category"] == "action_aborted"
        assert notifs[0]["severity"] == "warning"
    finally:
        bridge.close()
