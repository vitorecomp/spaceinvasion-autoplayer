"""Hermetic unit and PostgreSQL tests for `operator_alert_hostile_mode` (`all` | `landed` | `off`)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch
from zoneinfo import ZoneInfo

import psycopg
import pytest

from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    QueueJob,
    Resources,
    SpeedBonusStatus,
    SpeedBonusTier,
)
from backend.core.settings import SETTING_SPEC_BY_KEY, VALID_OPERATOR_ALERT_HOSTILE_MODES
from backend.parsing import InboxMessage
from backend.planner.heuristics import plan_actions
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._hostile_battle_events import record_defense_battle_reports_on_ingest
from backend.runtime.bridge.operator_alerts import (
    bind_operator_alert_hooks,
    evaluate_operator_alerts,
    notify_action_executed,
    wait_for_operator_alerts,
)
from backend.session.auth import AntiBotChallengeError
from tests.pg_harness import get_shared_pg_harness

_FAKE_NTFY_URL = "https://ntfy.sh/si-alert-quiet-secret-998877"
_BERLIN = ZoneInfo("Europe/Berlin")


class _FakeClock:
    def __init__(self, start: float) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


def _planet(
    pid: int,
    name: str,
    coords: str,
    *,
    ships: dict[str, int] | None = None,
    resources: Resources | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=250,
        resources=resources or Resources(50_000, 40_000, 30_000, 50_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b1": 5, "b5": 5, "b8": 4, "b9": 4, "b10": 1},
        ships=ships or {},
        defense={},
    )


def _new_bridge(dsn: str, td: Path, *, cfg: StrategyConfig | None = None, write_cfg: bool = True) -> GameApiBridge:
    cfg_path = td / "strategy.json"
    if write_cfg:
        eff_cfg = cfg or StrategyConfig(operator_alert_repeat_minutes=30, operator_alert_idle_minutes=0)
        save_strategy_config(eff_cfg, cfg_path)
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


def _defense_battle_msg(
    *,
    msg_uid: str,
    battle_id: str,
    attacker: str,
    coords: str = "02:380:12",
    loot: dict[str, int] | None = None,
    outcome: str = "loss",
) -> InboxMessage:
    return InboxMessage(
        msg_uid=msg_uid,
        server_msg_id=battle_id,
        folder_type="battle",
        category="battle_report",
        coords=coords,
        msg_date_text="2026-11-26 10:15:00",
        subject=f"Combat report [{coords}]",
        parsed_data={
            "battle_id": battle_id,
            "coords": coords,
            "attacker": attacker,
            "defender": "Hero",
            "outcome": outcome,
            "rounds": 2,
            "defender_lost_spice": 0,
            "attacker_lost_spice": 120_000,
            "loot": dict(loot) if loot is not None else {},
            "loot_spice_eq": float(sum(loot.values())) if loot else 0.0,
        },
    )


def test_operator_alert_hostile_mode_schema_validation_and_persistence() -> None:
    assert StrategyConfig().operator_alert_hostile_mode == "landed"
    spec = SETTING_SPEC_BY_KEY["operator_alert_hostile_mode"]
    assert spec.default == "landed"
    assert spec.enum_values == VALID_OPERATOR_ALERT_HOSTILE_MODES == ("all", "landed", "off")

    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="aq_cfg", from_template=True)
    with tempfile.TemporaryDirectory(prefix="si_aq_cfg_") as td:
        td_path = Path(td)
        bridge = _new_bridge(dsn, td_path)
        try:
            res_get = bridge.handle_command({"command": "config"})
            assert res_get["config"]["operator_alert_hostile_mode"] == "landed"

            for invalid in ("", "silent", 123, None):
                with pytest.raises(ApiRequestError, match="operator_alert_hostile_mode"):
                    bridge.handle_command(
                        {"command": "update_config", "config": {"operator_alert_hostile_mode": invalid}}
                    )

            upd = bridge.handle_command(
                {"command": "update_config", "config": {"operator_alert_hostile_mode": "  OFF "}}
            )
            assert upd["config"]["operator_alert_hostile_mode"] == "off"
            assert bridge.ctx.strategy_config.operator_alert_hostile_mode == "off"
        finally:
            bridge.close()

        bridge_reloaded = _new_bridge(dsn, td_path, write_cfg=False)
        try:
            assert bridge_reloaded.ctx.strategy_config.operator_alert_hostile_mode == "off"
        finally:
            bridge_reloaded.close()


@pytest.mark.parametrize(
    ("mode", "expected_count"),
    [
        ("all", 4),
        ("landed", 1),
        ("off", 0),
    ],
)
def test_per_mode_dispatch_counts_for_spy_recalled_and_landed_attack(mode: str, expected_count: int) -> None:
    """For 1 spy + 1 recalled attack + 1 landed attack: `all` sends 4, `landed` sends 1, `off` sends 0."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix=f"aq_{mode}", from_template=True)
    base_ts = datetime(2026, 11, 26, 10, 0, 0, tzinfo=_BERLIN).timestamp()
    clock = _FakeClock(base_ts)
    calls: list[dict[str, object]] = []

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    cfg = StrategyConfig(
        allow_fleetsave=True,
        operator_alert_repeat_minutes=30,
        operator_alert_idle_minutes=0,
        operator_alert_hostile_mode=mode,
    )
    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix=f"si_aq_{mode}_") as td:
        hub = _planet(101, "StarHub", "02:380:12", ships={})
        col = _planet(102, "Colony", "02:380:13", ships={})
        base_state = GameState(
            universe_id=31,
            user_id=1,
            nickname="Hero",
            active_planet_id=101,
            planets=(hub, col),
            researches={},
            fleet_alerts=(),
            timestamp=clock(),
        )
        bridge = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=clock, sync_dispatch=True)

            # 1. Enemy SPY.
            spy_alert = FleetAlert(
                mission="SPY",
                hostile=False,
                summary="Enemy Spy -> [02:380:12]",
                target_coords="02:380:12",
                attacker="ProbeGuy",
                attacker_id=90,
                remaining_seconds=120.0,
                arrival_ts=clock() + 120.0,
                ships_detail="5x Spy probe",
                row_id=2001,
                source="fadata",
            )
            bridge.state_cache.record_state(
                replace(base_state, fleet_alerts=(spy_alert,), timestamp=clock()), fetched_home=True
            )

            # 2. First ATTACK -> later recalled (vanishes before arrival).
            clock.advance(60.0)
            recalled_atk = FleetAlert(
                mission="ATTACK",
                hostile=True,
                summary="Enemy Attack -> [02:380:12]",
                target_coords="02:380:12",
                attacker="FeintFoe",
                attacker_id=501,
                remaining_seconds=2400.0,
                arrival_ts=clock() + 2400.0,
                ships_detail="40x Battleship",
                row_id=3001,
                source="fadata",
            )
            st_recalled = replace(base_state, fleet_alerts=(recalled_atk,), timestamp=clock())
            bridge.state_cache.record_state(st_recalled, fetched_home=True)
            # Planner still builds P0 ESCAPE / ALERT_HOSTILE in every webhook mode.
            assert any(
                a.kind == "ALERT_HOSTILE" and a.priority == "P0"
                for a in plan_actions(st_recalled, config=cfg, now_ts=clock())
            )
            clock.advance(600.0)
            bridge.state_cache.record_state(replace(base_state, fleet_alerts=(), timestamp=clock()), fetched_home=True)

            # 3. Second ATTACK (escape already launched so 0 docked mobile ships) -> lands -> battle report (>1M stolen).
            clock.advance(60.0)
            landed_atk = FleetAlert(
                mission="ATTACK",
                hostile=True,
                summary="Enemy Attack -> [02:380:12]",
                target_coords="02:380:12",
                attacker="RealFoe",
                attacker_id=502,
                remaining_seconds=900.0,
                arrival_ts=clock() + 900.0,
                ships_detail="80x Battleship",
                row_id=3002,
                source="fadata",
            )
            bridge.state_cache.record_state(
                replace(base_state, fleet_alerts=(landed_atk,), timestamp=clock()), fetched_home=True
            )
            clock.advance(910.0)
            bridge.state_cache.record_state(replace(base_state, fleet_alerts=(), timestamp=clock()), fetched_home=True)
            record_defense_battle_reports_on_ingest(
                bridge.ctx,
                [
                    _defense_battle_msg(
                        msg_uid=f"bat:{mode}:1",
                        battle_id="7701",
                        attacker="RealFoe",
                        outcome="win",
                        loot={"pig_iron": 600_000, "metal": 500_000},
                    )
                ],
                excl={"02:380:12", "02:380:13"},
                now_ts=clock(),
            )
        finally:
            bridge.close()

    assert len(calls) == expected_count
    if mode in ("landed", "all"):
        loss_call = calls[-1]
        assert loss_call["priority"] == "low"
        assert "Defense loss" in str(loss_call["title"])
        assert "RealFoe" in str(loss_call["message"])

    # DB hostile lifecycle + attack_loss logging remains active in EVERY mode.
    with psycopg.connect(dsn, autocommit=True) as conn:
        detected_cnt = int(
            conn.execute("SELECT COUNT(*) FROM runtime_events WHERE kind = 'hostile_alert_detected'").fetchone()[0]
        )
        loss_cnt = int(conn.execute("SELECT COUNT(*) FROM runtime_events WHERE kind = 'attack_loss'").fetchone()[0])
        resolved_rows = conn.execute(
            "SELECT details_json FROM runtime_events WHERE kind = 'hostile_alert_resolved' ORDER BY id ASC"
        ).fetchall()
    assert detected_cnt == 2
    assert loss_cnt == 1
    outcomes = {(row[0] if isinstance(row[0], dict) else json.loads(str(row[0])))["outcome"] for row in resolved_rows}
    assert outcomes == {"recalled", "landed"}


def test_urgent_under_5m_unescaped_alert_in_all_mode_only_and_suppressed_in_landed() -> None:
    """`<5m, no escape` urgent phone alert fires only in `all` mode (suppressed in `landed`), per operator rule."""
    harness = get_shared_pg_harness()
    dsn_landed = harness.create_database(prefix="aq_landed_no_urg", from_template=True)
    dsn_all = harness.create_database(prefix="aq_all_urg", from_template=True)
    base_ts = datetime(2026, 11, 26, 12, 0, 0, tzinfo=_BERLIN).timestamp()
    clock = _FakeClock(base_ts)
    calls: list[dict[str, object]] = []

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_aq_urg_") as td:
        td_path = Path(td)
        hub_with_ships = _planet(101, "StarHub", "02:380:12", ships={"s16": 5})
        col = _planet(102, "Colony", "02:380:13")
        harmless = FleetAlert(
            mission="TRANSPORT",
            hostile=False,
            summary="Enemy Transport -> [02:380:12]",
            target_coords="02:380:12",
            attacker="TraderFoe",
            attacker_id=601,
            remaining_seconds=120.0,
            arrival_ts=clock() + 120.0,
            ships_detail="5x Large transport",
            row_id=4001,
            source="fadata",
        )
        atk_row = FleetAlert(
            mission="ATTACK",
            hostile=True,
            summary="Enemy Attack -> [02:380:12]",
            target_coords="02:380:12",
            attacker="LateFoe",
            attacker_id=602,
            remaining_seconds=600.0,
            arrival_ts=clock() + 600.0,
            ships_detail="90x Battleship",
            row_id=4002,
            source="fadata",
        )
        st_600 = GameState(
            universe_id=31,
            user_id=1,
            nickname="Hero",
            active_planet_id=101,
            planets=(hub_with_ships, col),
            researches={},
            fleet_alerts=(harmless, atk_row),
            timestamp=clock(),
        )
        # In `landed` mode: <5m unescaped attack sends 0 urgent phone alerts.
        cfg_landed = StrategyConfig(
            allow_fleetsave=False,
            operator_alert_repeat_minutes=15,
            operator_alert_idle_minutes=0,
            operator_alert_hostile_mode="landed",
        )
        b_landed = _new_bridge(dsn_landed, td_path / "landed", cfg=cfg_landed)
        try:
            bind_operator_alert_hooks(b_landed.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            b_landed.state_cache.record_state(st_600, fetched_home=True)
            clock.advance(360.0)
            st_240_l = replace(st_600, fleet_alerts=(atk_row,), timestamp=clock())
            b_landed.state_cache.record_state(st_240_l, fetched_home=True)
            assert calls == []
        finally:
            b_landed.close()

        # In `all` mode: initial HOSTILE ATTACK at 10m + 1 URGENT HOSTILE (<5m, no escape) at 4m + reload dedupe.
        clock = _FakeClock(base_ts)
        calls.clear()
        cfg_all = StrategyConfig(
            allow_fleetsave=False,
            operator_alert_repeat_minutes=15,
            operator_alert_idle_minutes=0,
            operator_alert_hostile_mode="all",
        )
        st_600 = replace(st_600, timestamp=clock())
        bridge = _new_bridge(dsn_all, td_path / "all", cfg=cfg_all)
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            # At 10m remaining (plus harmless TRANSPORT at 2m): 2 initial detections (ATTACK + TRANSPORT), no urgent yet.
            bridge.state_cache.record_state(st_600, fetched_home=True)
            assert len(calls) == 2
            assert not any("URGENT HOSTILE" in str(c["title"]) for c in calls)

            # Advance to 4m remaining (< 5m) with ships still docked and allow_fleetsave=False -> 1 urgent alert.
            clock.advance(360.0)
            st_240 = replace(st_600, fleet_alerts=(atk_row,), timestamp=clock())
            bridge.state_cache.record_state(st_240, fetched_home=True)
            assert len(calls) == 3
            assert "URGENT HOSTILE ATTACK" in str(calls[2]["title"])
            assert calls[2]["priority"] == "urgent"
            assert "allow_fleetsave=false" in str(calls[2]["message"])

            # Subsequent poll at 3m left -> no duplicate.
            clock.advance(60.0)
            evaluate_operator_alerts(bridge.ctx, now_ts=clock())
            assert len(calls) == 3
        finally:
            bridge.close()

        # Hot reload before impact -> urgent_alerted survives in PG meta -> still 0 duplicates.
        bridge2 = _new_bridge(dsn_all, td_path / "all", cfg=cfg_all, write_cfg=False)
        try:
            bind_operator_alert_hooks(bridge2.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            clock.advance(30.0)
            evaluate_operator_alerts(bridge2.ctx, now_ts=clock())
            assert len(calls) == 3
        finally:
            bridge2.close()

    # Additional <5m subcases under `all` mode:
    # (a) Escaped planet (only s9 solar cells left, 0 mobile cargo ships) -> 1 initial HOSTILE, 0 urgent at 4m.
    # (b) allow_fleetsave=True with docked s16 and full fleet slots (2/2) -> 1 urgent alert explaining slot block.
    dsn2 = harness.create_database(prefix="aq_slots", from_template=True)
    cfg_slots = StrategyConfig(
        allow_fleetsave=True,
        operator_alert_repeat_minutes=15,
        operator_alert_idle_minutes=0,
        operator_alert_hostile_mode="all",
    )
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_aq_slot_") as td2:
        bridge_s = _new_bridge(dsn2, Path(td2), cfg=cfg_slots)
        try:
            bind_operator_alert_hooks(bridge_s.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            calls.clear()
            escaped_p = _planet(101, "StarHub", "02:380:12", ships={"s9": 100})
            col_safe = _planet(102, "Colony", "02:380:13")
            atk_esc = FleetAlert(
                mission="ATTACK",
                hostile=True,
                summary="Enemy Attack -> [02:380:12]",
                target_coords="02:380:12",
                attacker="MissedFoe",
                attacker_id=701,
                remaining_seconds=240.0,
                arrival_ts=clock() + 240.0,
                ships_detail="50x Battleship",
                row_id=5001,
                source="fadata",
            )
            st_esc = GameState(
                universe_id=31,
                user_id=1,
                nickname="Hero",
                active_planet_id=101,
                planets=(escaped_p, col_safe),
                researches={},
                fleet_alerts=(atk_esc,),
                timestamp=clock(),
            )
            bridge_s.state_cache.record_state(st_esc, fetched_home=True)
            assert len(calls) == 1
            assert not any("URGENT HOSTILE" in str(c["title"]) for c in calls)

            calls.clear()
            busy_p = _planet(101, "StarHub", "02:380:12", ships={"s16": 4})
            full_jobs = (
                QueueJob(
                    category="fleet",
                    name="Raid 1",
                    detail="Attack -> 02:381:05",
                    remaining_seconds=900.0,
                    origin_coords="02:380:12",
                ),
                QueueJob(
                    category="fleet",
                    name="Raid 2",
                    detail="Attack -> 02:381:06",
                    remaining_seconds=900.0,
                    origin_coords="02:380:12",
                ),
            )
            atk_full = replace(atk_esc, row_id=5002, attacker="SlotBlocker")
            st_full = GameState(
                universe_id=31,
                user_id=1,
                nickname="Hero",
                active_planet_id=101,
                planets=(busy_p, col_safe),
                researches={},
                active_queues=full_jobs,
                fleet_alerts=(atk_full,),
                timestamp=clock(),
            )
            bridge_s.state_cache.record_state(st_full, fetched_home=True)
            assert any(
                "URGENT HOSTILE ATTACK" in str(c["title"]) and "all fleet slots full (2/2)" in str(c["message"])
                for c in calls
            )
        finally:
            bridge_s.close()


def test_non_hostile_phone_alerts_unchanged_when_hostile_mode_off() -> None:
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="aq_nonhostile", from_template=True)
    deadline_ts = datetime(2026, 11, 27, 6, 0, 0, tzinfo=_BERLIN).timestamp()
    clock = _FakeClock(deadline_ts - 7 * 3600.0)
    calls: list[dict[str, object]] = []

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    cfg = StrategyConfig(
        operator_alert_repeat_minutes=30,
        operator_alert_idle_minutes=30,
        operator_alert_hostile_mode="off",
    )
    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_aq_nh_") as td:
        hub = _planet(101, "StarHub", "02:380:12")
        sb = SpeedBonusStatus(
            active=True,
            active_factor=20.0,
            active_until_text="2026-11-27 06:00:00",
            active_until_ts=deadline_ts,
            spice_first=5_000_000,
            spice_own=1_000_000,
            current_factor=20.0,
            points_goal=100_000,
            points_left=2_000,
            tiers=(SpeedBonusTier(0.2, 20.0),),
        )
        bridge = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            bridge.state_cache.record_state(
                GameState(
                    universe_id=31,
                    user_id=1,
                    nickname="Hero",
                    active_planet_id=101,
                    planets=(hub,),
                    researches={},
                    speed_bonus=sb,
                    timestamp=clock(),
                ),
                fetched_home=True,
            )
            # Speed bonus at-risk alert fires even when hostile mode is "off".
            assert any("speed bonus" in str(c["title"]).lower() for c in calls)

            # CAPTCHA gate + resume still fire.
            before_gate = len(calls)
            bridge.record_antibot_pause(AntiBotChallengeError("Captcha"))
            assert len(calls) == before_gate + 1
            clock.advance(5 * 60.0)
            bridge.handle_command({"command": "bot_control", "paused": False})
            assert len(calls) == before_gate + 2

            # Idle watchdog + recovery still fire.
            clock.advance(31 * 60.0)
            bridge.get_bot_control()
            assert any("bot idle for 30 minutes" in str(c["message"]) for c in calls)
            before_act = len(calls)
            clock.advance(60.0)
            notify_action_executed(bridge.ctx, action_kind="BUILD", now_ts=clock())
            wait_for_operator_alerts(bridge.ctx)
            assert len(calls) == before_act + 1
            assert "bot active again" in str(calls[-1]["message"])
        finally:
            bridge.close()
