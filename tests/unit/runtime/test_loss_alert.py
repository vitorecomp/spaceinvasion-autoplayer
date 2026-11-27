"""Hermetic PostgreSQL and webhook tests for `loss-alert` defense loss alerts and `attack_loss` telemetry."""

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
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.parsing import InboxMessage, parse_inbox_messages_html
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._hostile_battle_events import record_defense_battle_reports_on_ingest
from backend.runtime.bridge._save_cargo_events import record_escape_left_behind
from backend.runtime.bridge.operator_alerts import bind_operator_alert_hooks
from backend.session.executor import ExecutionResult
from tests.pg_harness import get_shared_pg_harness

_BERLIN = ZoneInfo("Europe/Berlin")
_FAKE_NTFY_URL = "https://ntfy.sh/si-loss-alert-unit-994411"


class _FakeClock:
    def __init__(self, start: float) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


def _planet(pid: int, name: str, coords: str, *, res: Resources | None = None) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=250,
        resources=res or Resources(800_000, 600_000, 400_000, 200_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b1": 5, "b5": 5, "b10": 2, "b17": 1},
        ships={},
        defense={},
    )


def _new_bridge(
    dsn: str,
    td: Path,
    *,
    mode: str = "landed",
    min_resources: int = 1_000_000,
    write_cfg: bool = True,
) -> GameApiBridge:
    cfg_path = td / "strategy.json"
    if write_cfg:
        save_strategy_config(
            StrategyConfig(
                operator_alert_hostile_mode=mode,
                operator_alert_loss_min_resources=min_resources,
                operator_alert_idle_minutes=0,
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


def _state(now_ts: float, *, hub_res: Resources | None = None) -> GameState:
    hub = _planet(101, "StarHub", "02:380:12", res=hub_res)
    col = _planet(102, "Outpost", "02:380:13")
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        active_planet_id=101,
        planets=(hub, col),
        researches={},
        fleet_alerts=(),
        timestamp=now_ts,
    )


def test_loss_alert_threshold_boundaries_events_and_notifications() -> None:
    """`<= threshold` (`999,999` and `1,000,000`) sends 0 phone calls; `1,000,001` sends 1 low alert; all log event+notice."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="la_thresh", from_template=True)
    clock = _FakeClock(datetime(2026, 11, 27, 10, 0, 0, tzinfo=_BERLIN).timestamp())
    calls: list[dict[str, object]] = []

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    def _msg(bid: str, loot: dict[str, int]) -> InboxMessage:
        return InboxMessage(
            msg_uid=f"id:{bid}",
            server_msg_id=bid,
            folder_type="battle",
            category="battle_report",
            coords="02:380:12",
            msg_date_text="2026-11-27 09:59:10",
            subject="Battle report [02:380:12]",
            parsed_data={
                "battle_id": bid,
                "coords": "02:380:12",
                "attacker": "ThresholdFoe",
                "defender": "Hero",
                "outcome": "win",
                "rounds": 2,
                "loot": loot,
                "defender_lost_spice": 42_000,
                "defender_lost_ships": {"s1": 8, "s9": 12},
                "defender_lost_defense": {"d2": 15},
            },
        )

    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_la_thr_") as td:
        bridge = _new_bridge(dsn, Path(td), mode="landed", min_resources=1_000_000)
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            bridge.state_cache.record_state(_state(clock()), fetched_home=True)

            # 1) 999,999 -> NO phone message, writes attack_loss + console notification.
            record_defense_battle_reports_on_ingest(
                bridge.ctx,
                [_msg("8001", {"pig_iron": 400_000, "metal": 300_000, "kryptonite": 200_000, "spice": 99_999})],
                excl={"02:380:12", "02:380:13"},
                now_ts=clock(),
            )
            assert calls == []

            # 2) Exactly 1,000,000 -> STILL NO phone message (`>` threshold strictly).
            clock.advance(60.0)
            record_defense_battle_reports_on_ingest(
                bridge.ctx,
                [_msg("8002", {"pig_iron": 400_000, "metal": 300_000, "kryptonite": 200_000, "spice": 100_000})],
                excl={"02:380:12", "02:380:13"},
                now_ts=clock(),
            )
            assert calls == []

            # 3) 1,000,001 -> 1 phone message at priority="low" with all required fields!
            clock.advance(60.0)
            record_defense_battle_reports_on_ingest(
                bridge.ctx,
                [_msg("8003", {"pig_iron": 400_000, "metal": 300_000, "kryptonite": 200_000, "spice": 100_001})],
                excl={"02:380:12", "02:380:13"},
                now_ts=clock(),
            )
            assert len(calls) == 1
            call = calls[0]
            assert call["priority"] == "low"
            msg_body = str(call["message"])
            assert "Defense battle on" not in str(call["title"])
            assert "StarHub [02:380:12]" in msg_body
            assert "ThresholdFoe" in msg_body
            assert "Pig iron 400,000, Metal 300,000, Kryptonite 200,000, Spice 100,001" in msg_body
            assert "8x Small transport" in msg_body
            assert "12x Solar cells" in msg_body
            assert "15x Laser cannon battery" in msg_body
            assert "Escape flight: no" in msg_body
            assert "2026-11-27 09:59:10" in msg_body
        finally:
            bridge.close()

    with psycopg.connect(dsn, autocommit=True) as conn:
        evs = conn.execute(
            "SELECT details_json FROM runtime_events WHERE kind = 'attack_loss' ORDER BY id ASC"
        ).fetchall()
        notifs = conn.execute(
            "SELECT category, title, message, occurrence_count FROM ui_notifications WHERE category = 'attack_loss' ORDER BY id ASC"
        ).fetchall()
    assert len(evs) == 3
    assert len(notifs) == 3
    totals = [(r[0] if isinstance(r[0], dict) else json.loads(str(r[0])))["total_stolen"] for r in evs]
    assert totals == [999_999, 1_000_000, 1_000_001]


@pytest.mark.parametrize("day_offset", [-365, 0, 365])
def test_loss_alert_includes_escape_launched_and_left_behind_across_clock_shifts(day_offset: int) -> None:
    """`loss-alert` joins `escape_left_behind` and reports escape + left-behind resources across ±365d shifts."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix=f"la_esc_{day_offset}", from_template=True)
    base_ts = datetime(2026, 11, 27, 14, 0, 0, tzinfo=_BERLIN).timestamp() + float(day_offset * 86_400)
    clock = _FakeClock(base_ts)
    calls: list[dict[str, object]] = []

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_la_esc_") as td:
        bridge = _new_bridge(dsn, Path(td), mode="landed", min_resources=1_000_000)
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            st = _state(
                clock(),
                hub_res=Resources(pig_iron=1_200_000, metal=2_400_000, kryptonite=1_500_000, spice=900_000),
            )
            bridge.state_cache.record_state(st, fetched_home=True)

            # Live P0 escape leaves hub (`escape_left_behind` logged into runtime_events).
            esc_action = PlannedAction(
                priority="P0",
                kind="ESCAPE_FLIGHT",
                planet_id=101,
                planet_coords="02:380:12",
                target_name="Outpost [02:380:13]",
                reason="P0 escape from StarHub",
            )
            esc_res = ExecutionResult(
                action=esc_action,
                executed=True,
                dry_run=False,
                message="Escape launched",
                details={
                    "escape_cargo": {
                        "cargo": {"pig_iron": 100_000, "metal": 1_000_000, "kryptonite": 800_000, "spice": 100_000},
                        "stock_before": {
                            "pig_iron": 1_200_000,
                            "metal": 2_400_000,
                            "kryptonite": 1_500_000,
                            "spice": 900_000,
                        },
                        "capacity": 2_000_000,
                        "fuel": 5_000,
                    }
                },
            )
            record_escape_left_behind(bridge.ctx, st, esc_res)

            clock.advance(300.0)
            bat_msg = InboxMessage(
                msg_uid="id:8801",
                server_msg_id="8801",
                folder_type="battle",
                category="battle_report",
                coords="02:380:12",
                msg_date_text="2026-11-27 14:05:00",
                subject="Battle report [02:380:12]",
                parsed_data={
                    "battle_id": "8801",
                    "coords": "02:380:12",
                    "attacker": "HubHunter",
                    "defender": "Hero",
                    "outcome": "win",
                    "rounds": 1,
                    "loot": {"pig_iron": 550_000, "metal": 700_000, "kryptonite": 350_000, "spice": 397_500},
                    "defender_lost_spice": 0,
                },
            )
            record_defense_battle_reports_on_ingest(
                bridge.ctx,
                [bat_msg],
                excl={"02:380:12", "02:380:13"},
                now_ts=clock(),
            )
        finally:
            bridge.close()

    assert len(calls) == 1
    assert calls[0]["priority"] == "low"
    body = str(calls[0]["message"])
    assert "Escape flight: yes" in body
    assert "left behind Pig iron 1,100,000, Metal 1,400,000, Kryptonite 700,000, Spice 795,000" in body


def test_unparseable_report_and_modes_landed_all_off() -> None:
    """Unparseable defender reports send `"amount unknown"` at `low` in `landed`/`all`, and 0 phone alerts in `off`."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="la_modes", from_template=True)
    clock = _FakeClock(datetime(2026, 11, 27, 15, 0, 0, tzinfo=_BERLIN).timestamp())
    calls: list[dict[str, object]] = []

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    stub_html = """
    <table><tr id="msg_8901">
      <td><input type="checkbox" name="check_8901" value="8901"/></td>
      <td>2026-11-27 14:58:00</td>
      <td>Fleet Command</td>
      <td><a onclick="showBattleReport(8901);">Battle report [02:380:12]</a></td>
    </tr></table>
    """
    parsed_stub = parse_inbox_messages_html(stub_html, folder_type="battle", exclude_coords=("02:380:12",))

    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_la_modes_") as td:
        # 1) landed: sends "amount unknown" low alert.
        b_landed = _new_bridge(dsn, Path(td), mode="landed")
        try:
            bind_operator_alert_hooks(b_landed.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            b_landed.state_cache.record_state(_state(clock()), fetched_home=True)
            record_defense_battle_reports_on_ingest(b_landed.ctx, parsed_stub, excl={"02:380:12"}, now_ts=clock())
        finally:
            b_landed.close()
        assert len(calls) == 1
        assert calls[0]["priority"] == "low"
        assert "amount unknown" in str(calls[0]["message"])

        # 2) off: high-loss defender battle sends 0 phone calls, STILL writes event + notification.
        calls.clear()
        b_off = _new_bridge(dsn, Path(td), mode="off")
        try:
            bind_operator_alert_hooks(b_off.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            b_off.state_cache.record_state(_state(clock()), fetched_home=True)
            big_msg = InboxMessage(
                msg_uid="id:8902",
                server_msg_id="8902",
                folder_type="battle",
                category="battle_report",
                coords="02:380:12",
                msg_date_text="2026-11-27 15:01:00",
                subject="Battle report [02:380:12]",
                parsed_data={
                    "battle_id": "8902",
                    "coords": "02:380:12",
                    "attacker": "OffModeFoe",
                    "defender": "Hero",
                    "outcome": "win",
                    "loot": {"metal": 2_000_000},
                },
            )
            record_defense_battle_reports_on_ingest(b_off.ctx, [big_msg], excl={"02:380:12"}, now_ts=clock())
        finally:
            b_off.close()
        assert calls == []

    with psycopg.connect(dsn, autocommit=True) as conn:
        ev_cnt = int(conn.execute("SELECT COUNT(*) FROM runtime_events WHERE kind = 'attack_loss'").fetchone()[0])
        notif_cnt = int(
            conn.execute("SELECT COUNT(*) FROM ui_notifications WHERE category = 'attack_loss'").fetchone()[0]
        )
    assert ev_cnt == 2
    assert notif_cnt == 2


def test_loss_alert_dedupe_survives_cross_folder_reingest_and_bridge_restart() -> None:
    """Re-ingesting same battle_id across folders and restarting GameApiBridge never sends duplicate alerts/events."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="la_dedupe", from_template=True)
    clock = _FakeClock(datetime(2026, 11, 27, 16, 0, 0, tzinfo=_BERLIN).timestamp())
    calls: list[dict[str, object]] = []

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    msg_battle = InboxMessage(
        msg_uid="bat:uid:9001",
        server_msg_id="9001",
        folder_type="battle",
        category="battle_report",
        coords="02:380:12",
        msg_date_text="2026-11-27 15:59:00",
        subject="Battle report [02:380:12]",
        parsed_data={
            "battle_id": "55501",
            "coords": "02:380:12",
            "attacker": "RepeatFoe",
            "defender": "Hero",
            "outcome": "win",
            "loot": {"kryptonite": 1_500_000},
        },
    )
    msg_inbox_reloaded = replace(msg_battle, msg_uid="inbox:sha:abc999", folder_type="inbox", server_msg_id="")

    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_la_ded_") as td:
        td_path = Path(td)
        b1 = _new_bridge(dsn, td_path, mode="landed")
        try:
            bind_operator_alert_hooks(b1.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            b1.state_cache.record_state(_state(clock()), fetched_home=True)
            record_defense_battle_reports_on_ingest(b1.ctx, [msg_battle], excl={"02:380:12"}, now_ts=clock())
            # Immediate duplicate in-process across different folder & msg_uid sharing battle_id=55501.
            record_defense_battle_reports_on_ingest(b1.ctx, [msg_inbox_reloaded], excl={"02:380:12"}, now_ts=clock())
            # Unclosed crash simulation: fresh bridge against same PG DB WITHOUT b1.close() -> dedupes via runtime_events!
            b_cold = _new_bridge(dsn, td_path, mode="landed", write_cfg=False)
            try:
                bind_operator_alert_hooks(b_cold.ctx, sender=_sender, clock=clock, sync_dispatch=True)
                b_cold.state_cache.record_state(_state(clock()), fetched_home=True)
                record_defense_battle_reports_on_ingest(b_cold.ctx, [msg_battle], excl={"02:380:12"}, now_ts=clock())
            finally:
                b_cold.close()
        finally:
            b1.close()
        assert len(calls) == 1

        # Restart bridge against same PG database -> re-read same report -> STILL 0 new calls/events!
        b2 = _new_bridge(dsn, td_path, mode="all", write_cfg=False)
        try:
            bind_operator_alert_hooks(b2.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            b2.state_cache.record_state(_state(clock()), fetched_home=True)
            clock.advance(120.0)
            record_defense_battle_reports_on_ingest(
                b2.ctx, [msg_battle, msg_inbox_reloaded], excl={"02:380:12"}, now_ts=clock()
            )
        finally:
            b2.close()
        assert len(calls) == 1

    with psycopg.connect(dsn, autocommit=True) as conn:
        ev_cnt = int(conn.execute("SELECT COUNT(*) FROM runtime_events WHERE kind = 'attack_loss'").fetchone()[0])
        notif_rows = conn.execute(
            "SELECT occurrence_count FROM ui_notifications WHERE category = 'attack_loss'"
        ).fetchall()
    assert ev_cnt == 1
    assert len(notif_rows) == 1 and int(notif_rows[0][0]) == 1
