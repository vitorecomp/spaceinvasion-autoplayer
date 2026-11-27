"""Structural invariants for defender loss alerts: no own-raid alerts, ntfy `low` priority, and coord safety."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import tempfile
from unittest.mock import patch
import urllib.request
from zoneinfo import ZoneInfo

import psycopg
import pytest

from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.parsing import InboxMessage, parse_inbox_messages_html
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._hostile_battle_events import record_defense_battle_reports_on_ingest
from backend.runtime.bridge.operator_alerts import bind_operator_alert_hooks
from tests.pg_harness import get_shared_pg_harness

_BERLIN = ZoneInfo("Europe/Berlin")
_FAKE_NTFY_URL = "https://ntfy.sh/si-loss-invariant-secret-112233"


class _FakeHttpResponse:
    def __init__(self, status: int = 200, body: bytes = b"ok") -> None:
        self._status = status
        self._body = body

    def getcode(self) -> int:
        return self._status

    def read(self, amt: int = -1) -> bytes:
        return self._body if amt < 0 else self._body[:amt]

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


def _new_bridge(dsn: str, td: Path, *, mode: str = "landed") -> GameApiBridge:
    cfg_path = td / "strategy.json"
    save_strategy_config(
        StrategyConfig(
            operator_alert_hostile_mode=mode,
            operator_alert_loss_min_resources=1_000_000,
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


def _hero_state(now_ts: float) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        active_planet_id=101,
        planets=(
            PlanetState(
                planet_id=101,
                name="StarHub",
                coords="02:380:12",
                planet_type="normal",
                temperature=20,
                fields_used=40,
                fields_max=250,
                resources=Resources(50_000, 40_000, 30_000, 20_000),
                storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
                energy=EnergyBalance(500, 200),
                buildings={"b1": 5, "b5": 5},
                ships={},
                defense={},
            ),
        ),
        researches={},
        fleet_alerts=(),
        timestamp=now_ts,
    )


@pytest.mark.invariants
def test_own_raid_never_triggers_loss_alert_or_attack_loss_event() -> None:
    """Invariant: battle reports where we are the attacker NEVER fire `loss-alert` or `attack_loss` events."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="inv_own_raid", from_template=True)
    now_ts = datetime(2026, 11, 27, 12, 0, 0, tzinfo=_BERLIN).timestamp()
    phone_calls: list[dict[str, object]] = []

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        phone_calls.append(dict(kwargs))
        return True, None

    own_raid_html = """
    <table>
      <tr id="msg_9501">
        <td><input type="checkbox" name="check_9501" value="9501"/></td>
        <td>2026-11-27 11:55:00</td>
        <td>Fleet Command</td>
        <td>
          Battle report [02:381:09]
          <div class="si-expanded-body" data-si-expanded="1">
            Attacker Hero [02:380:12] against Defender Spacia [02:381:09].
            Attacker won the battle!
            Plundered Pig iron: 800.000 Metal: 700.000 Kryptonite: 600.000 Spice: 500.000.
          </div>
        </td>
      </tr>
      <tr id="msg_9502">
        <td><input type="checkbox" name="check_9502" value="9502"/></td>
        <td>2026-11-27 11:56:00</td>
        <td>Fleet Command</td>
        <td>
          <div class="si-expanded-body" data-si-expanded="1"
               data-battle-json='{"ok":true,"id":9502,"winner":1,"rounds":2,"attacker":{"name":"Hero","self":true,"lost":0},"defender":{"name":"Rival","lost":50000},"stolen":[{"r":1,"v":900000},{"r":2,"v":900000}]}'>
            Battle report [02:390:04]
          </div>
        </td>
      </tr>
    </table>
    """
    parsed_raids = parse_inbox_messages_html(own_raid_html, folder_type="battle", exclude_coords=("02:380:12",))
    poisoned_raid = InboxMessage(
        msg_uid="id:9503",
        server_msg_id="9503",
        folder_type="battle",
        category="battle_report",
        coords="02:380:12",
        subject="Battle report",
        body_text="Attacker Hero [02:380:12] against Defender Victim [02:399:05]",
        parsed_data={"battle_id": "9503", "attacker": "Hero", "defender": "Victim", "loot": {"metal": 3_000_000}},
    )
    poisoned_unknown_def = InboxMessage(
        msg_uid="id:9504",
        server_msg_id="9504",
        folder_type="battle",
        category="battle_report",
        coords="02:380:12",
        subject="Battle report [02:399:06]",
        body_text="Attacker Hero [02:380:12] won!",
        parsed_data={"battle_id": "9504", "attacker": "Hero", "defender": "", "loot": {"spice": 2_500_000}},
    )

    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_inv_raid_") as td:
        bridge = _new_bridge(dsn, Path(td), mode="all")
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=lambda: now_ts, sync_dispatch=True)
            bridge.state_cache.record_state(_hero_state(now_ts), fetched_home=True)
            record_defense_battle_reports_on_ingest(
                bridge.ctx,
                [*parsed_raids, poisoned_raid, poisoned_unknown_def],
                excl={"02:380:12"},
                now_ts=now_ts,
            )
        finally:
            bridge.close()

    assert phone_calls == []
    with psycopg.connect(dsn, autocommit=True) as conn:
        loss_ev = int(conn.execute("SELECT COUNT(*) FROM runtime_events WHERE kind = 'attack_loss'").fetchone()[0])
        loss_notifs = int(
            conn.execute("SELECT COUNT(*) FROM ui_notifications WHERE category = 'attack_loss'").fetchone()[0]
        )
    assert loss_ev == 0
    assert loss_notifs == 0


@pytest.mark.invariants
def test_loss_alert_ntfy_header_is_strictly_low_priority() -> None:
    """Invariant: every `loss-alert` HTTP request sets ntfy `Priority: low` (never `high` or `urgent`)."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="inv_ntfy_low", from_template=True)
    now_ts = datetime(2026, 11, 27, 13, 0, 0, tzinfo=_BERLIN).timestamp()
    captured_reqs: list[urllib.request.Request] = []

    def _fake_urlopen(req: urllib.request.Request, *, timeout: float = 5.0) -> _FakeHttpResponse:
        _ = timeout
        captured_reqs.append(req)
        return _FakeHttpResponse(200)

    def_msg = InboxMessage(
        msg_uid="id:9601",
        server_msg_id="9601",
        folder_type="battle",
        category="battle_report",
        coords="02:380:12",
        msg_date_text="2026-11-27 12:59:00",
        subject="Battle report [02:380:12]",
        parsed_data={
            "battle_id": "9601",
            "coords": "02:380:12",
            "attacker": "BigRaider",
            "defender": "Hero",
            "outcome": "win",
            "rounds": 2,
            "loot": {"pig_iron": 600_000, "metal": 500_000, "kryptonite": 0, "spice": 0},
        },
    )
    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with (
        patch.dict(os.environ, env, clear=False),
        patch("backend.runtime.webhook_sender._default_urlopen", side_effect=_fake_urlopen),
        tempfile.TemporaryDirectory(prefix="si_inv_low_") as td,
    ):
        bridge = _new_bridge(dsn, Path(td), mode="landed")
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=None, clock=lambda: now_ts, sync_dispatch=True)
            bridge.state_cache.record_state(_hero_state(now_ts), fetched_home=True)
            record_defense_battle_reports_on_ingest(bridge.ctx, [def_msg], excl={"02:380:12"}, now_ts=now_ts)
        finally:
            bridge.close()

    assert len(captured_reqs) == 1
    req = captured_reqs[0]
    assert req.get_header("Priority") == "low"
    assert req.get_header("Priority") not in ("high", "urgent")
