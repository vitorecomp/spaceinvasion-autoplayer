"""Hermetic unit and PostgreSQL tests for the `operator_alerts_enabled` master toggle."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import psycopg

from backend.core.config import StrategyConfig, load_strategy_config, save_strategy_config
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    Resources,
    SpeedBonusStatus,
    SpeedBonusTier,
)
from backend.core.settings import SETTING_SPEC_BY_KEY
from backend.parsing import InboxMessage
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.operator_alerts import (
    bind_operator_alert_hooks,
    evaluate_operator_alerts,
    get_operator_alerts_status,
    notify_action_executed,
    notify_defense_battle_report,
    notify_hostile_fleet_alerts,
    notify_special_event_alerts,
    notify_speed_bonus_state,
    send_operator_alert_test,
    wait_for_operator_alerts,
)
from backend.session.auth import AntiBotChallengeError
from tests.pg_harness import run_pg_query

_BERLIN = ZoneInfo("Europe/Berlin")
_FAKE_NTFY_URL = "https://ntfy.sh/si-operator-alerts-toggle-test"


class _FakeClock:
    def __init__(self, start: float) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


def _planet(pid: int, name: str, coords: str) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=250,
        resources=Resources(800_000, 600_000, 400_000, 200_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b1": 5, "b5": 5, "b8": 4, "b9": 4, "b10": 2},
        ships={},
        defense={},
    )


def _state(now_ts: float, *, fleet_alerts: tuple[FleetAlert, ...] = ()) -> GameState:
    hub = _planet(101, "StarHub", "02:380:12")
    col = _planet(102, "Outpost", "02:380:13")
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        active_planet_id=101,
        planets=(hub, col),
        researches={},
        fleet_alerts=fleet_alerts,
        timestamp=now_ts,
        speed_bonus=SpeedBonusStatus(
            active=True,
            active_factor=10.0,
            active_until_text="until 2026-12-03",
            active_until_ts=now_ts + 86_400.0,
            spice_first=100_000,
            spice_own=100,
            current_factor=10.0,
            points_goal=1_000,
            points_left=900,
            tiers=(SpeedBonusTier(0.2, 20.0), SpeedBonusTier(1.0, 10.0)),
        ),
    )


def _new_bridge(dsn: str, td: Path, *, enabled: bool) -> GameApiBridge:
    cfg_path = td / "strategy.json"
    save_strategy_config(
        StrategyConfig(
            operator_alerts_enabled=enabled,
            operator_alert_repeat_minutes=15,
            operator_alert_idle_minutes=5,
            operator_alert_hostile_mode="all",
            operator_alert_loss_min_resources=1_000_000,
        ),
        cfg_path,
    )
    return GameApiBridge(
        debug_port=19999,
        novnc_url="http://127.0.0.1:19999",
        env_file=td / "no.env",
        log_dir=None,
        db_path=dsn,
        db_url=dsn,
        config_path=cfg_path,
        ensure_session_fn=lambda: None,
    )


def test_operator_alerts_disabled_blocks_all_outbound_webhooks_and_keeps_internal_telemetry(
    pg_dsn: str, tmp_path: Path
) -> None:
    """When `operator_alerts_enabled=False`, zero outbound HTTP webhooks fire while internal telemetry stays active."""
    assert "operator_alerts_enabled" in SETTING_SPEC_BY_KEY
    clock = _FakeClock(datetime(2026, 11, 29, 12, 0, 0, tzinfo=_BERLIN).timestamp())
    calls: list[dict[str, object]] = []

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False):
        bridge = _new_bridge(pg_dsn, tmp_path, enabled=False)
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=clock, sync_dispatch=True)

            # 1) Status & dashboard surface configured=True, enabled=False, active=False
            status_off = get_operator_alerts_status(bridge.ctx)
            assert status_off["configured"] is True
            assert status_off["enabled"] is False
            assert status_off["active"] is False
            dash_off = bridge.get_dashboard()
            assert dash_off["operator_alerts"]["configured"] is True
            assert dash_off["operator_alerts"]["enabled"] is False
            assert dash_off["operator_alerts"]["active"] is False

            # 2) Test alert command & helper are blocked cleanly
            test_res = send_operator_alert_test(bridge.ctx)
            assert test_res["configured"] is True
            assert test_res["sent"] is False
            assert "disabled" in str(test_res["message"]).lower()
            cmd_test = bridge.handle_command({"command": "operator_alert_test"})
            assert cmd_test["sent"] is False
            assert calls == []

            # 3) Gate alert blocked while bot_control paused/gated still records internally
            bridge.record_antibot_pause(AntiBotChallengeError("Turnstile challenge detected"))
            assert evaluate_operator_alerts(bridge.ctx, now_ts=clock()) == 0
            bc = bridge.get_bot_control()
            assert bc["paused"] is True
            assert bc["captcha_blocked"] is True
            assert (
                len(
                    run_pg_query(bridge.ctx.db, "SELECT category FROM ui_notifications WHERE category = 'captcha_gate'")
                )
                == 1
            )
            assert bc["operator_alerts"]["enabled"] is False
            assert bc["operator_alerts"]["active"] is False
            bridge.handle_command({"command": "bot_control", "paused": False})

            # 4) Idle watchdog + action recovery blocked, yet notify_action_executed updates cleanly
            clock.advance(600.0)
            assert evaluate_operator_alerts(bridge.ctx, now_ts=clock()) == 0
            assert notify_action_executed(bridge.ctx, action_kind="BUILD_UPGRADE", now_ts=clock()) is False

            # 5) Hostile fleet alert blocked
            hostile_state = _state(
                clock(),
                fleet_alerts=(
                    FleetAlert(
                        mission="Attack",
                        hostile=True,
                        summary="Enemy fleet incoming",
                        target_coords="02:380:12",
                        target_name="StarHub",
                        origin_coords="02:380:99",
                        attacker="HostileFoe",
                        remaining_seconds=600.0,
                        arrival_ts=clock() + 600.0,
                        row_id=777,
                    ),
                ),
            )
            assert notify_hostile_fleet_alerts(bridge.ctx, state=hostile_state, now_ts=clock()) == 0

            # 6) Speed-bonus & special-event alerts blocked
            assert notify_speed_bonus_state(bridge.ctx, speed_bonus=hostile_state.speed_bonus, now_ts=clock()) == 0
            calendar = {
                "events": [
                    {
                        "name": "Winter Star Bonus",
                        "start_date": "2026-11-28",
                        "end_date": "2026-12-02",
                        "active": True,
                    }
                ]
            }
            assert notify_special_event_alerts(bridge.ctx, event_calendar=calendar, now_ts=clock()) == 0

            # 7) Defense loss alert sends 0 webhooks, STILL records internal attack_loss event + ui_notification!
            bat_msg = InboxMessage(
                msg_uid="id:9901",
                server_msg_id="9901",
                folder_type="battle",
                category="battle_report",
                coords="02:380:12",
                msg_date_text="2026-11-29 12:09:00",
                subject="Battle report [02:380:12]",
                parsed_data={
                    "battle_id": "9901",
                    "coords": "02:380:12",
                    "attacker": "RaiderX",
                    "defender": "Hero",
                    "outcome": "loss",
                    "rounds": 3,
                    "loot": {"pig_iron": 900_000, "metal": 600_000, "kryptonite": 400_000, "spice": 100_000},
                    "defender_lost_spice": 55_000,
                    "defender_lost_ships": {"s1": 10},
                    "defender_lost_defense": {"d2": 5},
                },
            )
            assert (
                notify_defense_battle_report(
                    bridge.ctx, msg=bat_msg, defense_coords="02:380:12", state=hostile_state, now_ts=clock()
                )
                == 0
            )
            assert calls == []

            ev_rows = run_pg_query(bridge.ctx.db, "SELECT kind FROM runtime_events WHERE kind = 'attack_loss'")
            notif_rows = run_pg_query(
                bridge.ctx.db, "SELECT category FROM ui_notifications WHERE category = 'attack_loss'"
            )
            assert len(ev_rows) == 1
            assert len(notif_rows) == 1

            # 8) Re-enabling via update_config activates status and permits test dispatch
            res_on = bridge.handle_command({"command": "update_config", "config": {"operator_alerts_enabled": True}})
            assert res_on["config"]["operator_alerts_enabled"] is True
            status_on = get_operator_alerts_status(bridge.ctx)
            assert status_on["enabled"] is True
            assert status_on["active"] is True

            res_test_on = bridge.handle_command({"command": "operator_alert_test"})
            wait_for_operator_alerts(bridge.ctx)
            assert res_test_on["sent"] is True
            assert len(calls) == 1
        finally:
            bridge.close()

    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        assert conn.execute("SELECT 1").fetchone() == (1,)


def test_autonomy_profile_switch_preserves_operator_alerts_disabled(pg_dsn: str, tmp_path: Path) -> None:
    """Switching `safe`/`autonomous` profiles must never re-enable `operator_alerts_enabled=False`."""
    cfg_path = tmp_path / "strategy.json"
    bridge = GameApiBridge(debug_port=0, config_path=cfg_path, db_path=pg_dsn, log_dir=tmp_path / "logs")
    try:
        assert bridge.ctx.strategy_config.operator_alerts_enabled is True

        # Turning off alerts keeps existing autonomy_profile untouched and persists on disk.
        res_off = bridge.handle_command({"command": "update_config", "config": {"operator_alerts_enabled": False}})
        assert res_off["config"]["operator_alerts_enabled"] is False
        assert res_off["config"]["autonomy_profile"] == "safe"
        assert load_strategy_config(cfg_path).operator_alerts_enabled is False

        # Switching to autonomous or back to safe preserves operator_alerts_enabled=False.
        res_auto = bridge.handle_command({"command": "apply_profile", "profile": "autonomous"})
        assert res_auto["config"]["autonomy_profile"] == "autonomous"
        assert res_auto["config"]["operator_alerts_enabled"] is False

        res_safe = bridge.handle_command({"command": "apply_profile", "profile": "safe"})
        assert res_safe["config"]["autonomy_profile"] == "safe"
        assert res_safe["config"]["operator_alerts_enabled"] is False
        assert load_strategy_config(cfg_path).operator_alerts_enabled is False
    finally:
        bridge.close()
