"""Hermetic tests for speed-bonus phone alerts and gate-alert speed-bonus deadline lines."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import tempfile
from unittest.mock import patch
from zoneinfo import ZoneInfo

import psycopg
import pytest

from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    Resources,
    SpeedBonusStatus,
    SpeedBonusTier,
)
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.operator_alerts import (
    SPEED_BONUS_AT_RISK_REPEAT_SECONDS,
    bind_operator_alert_hooks,
    evaluate_operator_alerts,
    format_gate_speed_bonus_line,
)
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from tests.pg_harness import get_shared_pg_harness

_FAKE_NTFY_URL = "https://ntfy.sh/si-speed-bonus-secret-topic-449911"
_BERLIN = ZoneInfo("Europe/Berlin")
_DEADLINE_TEXT = "2026-11-26 06:00:26"
_DEADLINE_TS = datetime(2026, 11, 26, 6, 0, 26, tzinfo=_BERLIN).timestamp()
_TIERS = (
    SpeedBonusTier(0.2, 20.0),
    SpeedBonusTier(0.5, 10.0),
    SpeedBonusTier(1.0, 5.0),
)


class _FakeClock:
    def __init__(self, start: float) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


def _make_sb(
    *,
    active: bool | None = True,
    points_goal: int | None = 192_632,
    points_left: int | None = 1_908,
    active_until_ts: float | None = _DEADLINE_TS,
    active_until_text: str | None = _DEADLINE_TEXT,
    active_factor: float | None = 20.0,
    current_factor: float | None = 20.0,
) -> SpeedBonusStatus:
    return SpeedBonusStatus(
        active=active,
        active_factor=active_factor,
        active_until_text=active_until_text,
        active_until_ts=active_until_ts,
        spice_first=7_899_048_086_714,
        spice_own=142_645_239,
        current_factor=current_factor,
        points_goal=points_goal,
        points_left=points_left,
        tiers=_TIERS,
    )


def _make_state(
    speed_bonus: SpeedBonusStatus | None,
    *,
    universe_id: int = 31,
    ts: float = _DEADLINE_TS - 10 * 3600.0,
) -> GameState:
    planet = PlanetState(
        planet_id=12476,
        name="Homeworld",
        coords="02:380:12",
        planet_type="normal",
        temperature=24,
        fields_used=40,
        fields_max=250,
        resources=Resources(50_000, 30_000, 20_000, 10_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(1000, 500),
        buildings={"b1": 10, "b2": 8, "b3": 9, "b4": 7, "b5": 11},
    )
    return GameState(
        universe_id=universe_id,
        user_id=103603,
        nickname="cmdr_u31",
        timestamp=ts,
        planets=(planet,),
        active_planet_id=12476,
        researches={"r1": 4},
        speedup_factor=20.0,
        speed_bonus=speed_bonus,
    )


def _new_bridge(dsn: str, td: Path) -> GameApiBridge:
    return GameApiBridge(
        debug_port=19999,
        env_file=td / "no.env",
        db_path=dsn,
        log_dir=None,
        ensure_session_fn=lambda: None,
    )


def test_format_gate_speed_bonus_line_conditions_and_recomputation() -> None:
    sb = _make_sb(active=True, points_left=1_908, active_factor=20.0)
    t_open = _DEADLINE_TS - (14 * 3600.0 + 35 * 60.0)
    line_open = format_gate_speed_bonus_line(sb, now_ts=t_open)
    assert line_open == (
        "Speed bonus x20 ends in 14 h 35 min (2026-11-26 06:00:26 Europe/Berlin) unless the bot plays before then."
    )

    # Recomputed 30 minutes later.
    line_rem = format_gate_speed_bonus_line(sb, now_ts=t_open + 30 * 60.0)
    assert line_rem == (
        "Speed bonus x20 ends in 14 h 5 min (2026-11-26 06:00:26 Europe/Berlin) unless the bot plays before then."
    )

    # Passed deadline while gate remains open reports deadline passed cleanly (never negative).
    line_past = format_gate_speed_bonus_line(sb, now_ts=_DEADLINE_TS + 600.0)
    assert line_past is not None
    assert "deadline passed" in line_past.lower()
    assert "2026-11-26 06:00:26 Europe/Berlin" in line_past
    assert "-" not in line_past.split("(", 1)[0]

    # Excluded cases: None, inactive, unknown active, points_left == 0, unknown points_left, missing deadline.
    assert format_gate_speed_bonus_line(None, now_ts=t_open) is None
    assert format_gate_speed_bonus_line(_make_sb(active=False, points_left=1_908), now_ts=t_open) is None
    assert format_gate_speed_bonus_line(_make_sb(active=None, points_left=1_908), now_ts=t_open) is None
    assert format_gate_speed_bonus_line(_make_sb(active=True, points_left=0), now_ts=t_open) is None
    assert format_gate_speed_bonus_line(_make_sb(active=True, points_left=None), now_ts=t_open) is None
    assert (
        format_gate_speed_bonus_line(_make_sb(active=True, points_left=500, active_until_ts=None), now_ts=t_open)
        is None
    )


def test_speed_bonus_at_risk_transitions_2h_repeat_and_ok_again() -> None:
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="sb_phone_risk", from_template=True)
    calls: list[dict[str, object]] = []
    # Start exactly 8 h before deadline -> still healthy (window is strictly < 8 h).
    clock = _FakeClock(_DEADLINE_TS - 8 * 3600.0)

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_sbp_risk_") as td:
        os.environ.pop("SPACEINVASION_ALERT_WEBHOOK_FORMAT", None)
        bridge = _new_bridge(dsn, Path(td))
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            # Disable idle and gate reminders to isolate the 2 h at-risk schedule.
            bridge.handle_command(
                {
                    "command": "update_config",
                    "config": {"operator_alert_idle_minutes": 0, "operator_alert_repeat_minutes": 0},
                }
            )
            sb_active = _make_sb(active=True, points_left=1_908)
            bridge.state_cache.record_state(_make_state(sb_active, ts=clock()), fetched_home=True)
            assert calls == []

            # Advance 30 min -> 7 h 30 min left (< 8 h) -> first "at risk" alert fires once.
            clock.advance(30 * 60.0)
            evaluate_operator_alerts(bridge.ctx, now_ts=clock())
            assert len(calls) == 1
            assert "at risk" in str(calls[0]["title"]).lower()
            assert "7 h 30 min" in str(calls[0]["message"])
            assert "1,908" in str(calls[0]["message"])
            assert _DEADLINE_TEXT in str(calls[0]["message"])
            assert "RETRO" in str(calls[0]["message"])

            # 1 h 59 min later -> no duplicate.
            clock.advance(SPEED_BONUS_AT_RISK_REPEAT_SECONDS - 60.0)
            evaluate_operator_alerts(bridge.ctx, now_ts=clock())
            bridge.state_cache.record_state(_make_state(sb_active, ts=clock()), fetched_home=True)
            assert len(calls) == 1

            # Exactly +2 h from first alert -> reminder fires with updated 5 h 30 min remaining.
            clock.advance(60.0)
            evaluate_operator_alerts(bridge.ctx, now_ts=clock())
            assert len(calls) == 2
            assert "reminder" in str(calls[1]["title"]).lower()
            assert "5 h 30 min" in str(calls[1]["message"])

            # Another +2 h -> second reminder with 3 h 30 min remaining.
            clock.advance(SPEED_BONUS_AT_RISK_REPEAT_SECONDS)
            evaluate_operator_alerts(bridge.ctx, now_ts=clock())
            assert len(calls) == 3
            assert "3 h 30 min" in str(calls[2]["message"])

            # Transient unknown speed_bonus block does NOT falsely clear or send "ok again".
            clock.advance(10 * 60.0)
            bridge.state_cache.record_state(_make_state(None, ts=clock()), fetched_home=False)
            evaluate_operator_alerts(bridge.ctx, now_ts=clock())
            assert len(calls) == 3

            # Bonus renewed (points_left == 0 / deadline pushed +24 h) -> one "ok again" alert immediately.
            sb_ok = _make_sb(
                active=True,
                points_left=0,
                active_until_ts=_DEADLINE_TS + 24 * 3600.0,
                active_until_text="2026-11-27 06:00:26",
            )
            bridge.state_cache.record_state(_make_state(sb_ok, ts=clock()), fetched_home=True)
            assert len(calls) == 4
            assert "ok again" in str(calls[3]["title"]).lower()
            assert "ok again" in str(calls[3]["message"]).lower()

            # Stays quiet once healthy.
            clock.advance(4 * 3600.0)
            evaluate_operator_alerts(bridge.ctx, now_ts=clock())
            assert len(calls) == 4
        finally:
            bridge.close()


def test_speed_bonus_inactive_escalation_repeat_setting_and_hot_reload() -> None:
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="sb_phone_inact", from_template=True)
    calls: list[dict[str, object]] = []
    clock = _FakeClock(_DEADLINE_TS - 4 * 3600.0)

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_sbp_inact_") as td:
        os.environ.pop("SPACEINVASION_ALERT_WEBHOOK_FORMAT", None)
        b1 = _new_bridge(dsn, Path(td))
        try:
            bind_operator_alert_hooks(b1.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            b1.handle_command(
                {
                    "command": "update_config",
                    "config": {"operator_alert_idle_minutes": 0, "operator_alert_repeat_minutes": 30},
                }
            )
            # Start in at_risk (4 h left) -> fires once.
            b1.state_cache.record_state(
                _make_state(_make_sb(active=True, points_left=1_908), ts=clock()), fetched_home=True
            )
            assert len(calls) == 1
            assert "at risk" in str(calls[0]["title"]).lower()

            # Escalate directly to inactive -> fires "not active" AT ONCE without a spurious "ok again".
            clock.advance(10 * 60.0)
            sb_inactive = _make_sb(active=False, active_factor=None, active_until_ts=None, active_until_text=None)
            b1.state_cache.record_state(_make_state(sb_inactive, ts=clock()), fetched_home=True)
            assert len(calls) == 2
            assert "not active" in str(calls[1]["title"]).lower()
            assert "ok again" not in str(calls[1]["message"]).lower()
        finally:
            b1.close()

        # Hot reload 10 min later -> hydrates speed_bonus_alert, sends NO duplicate.
        clock.advance(10 * 60.0)
        b2 = _new_bridge(dsn, Path(td))
        try:
            bind_operator_alert_hooks(b2.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            evaluate_operator_alerts(b2.ctx, now_ts=clock())
            assert len(calls) == 2

            # At +29 min since inactive alert -> still no repeat.
            clock.advance(19 * 60.0)
            evaluate_operator_alerts(b2.ctx, now_ts=clock())
            assert len(calls) == 2

            # At +30 min (operator_alert_repeat_minutes=30) -> inactive reminder fires!
            clock.advance(60.0)
            evaluate_operator_alerts(b2.ctx, now_ts=clock())
            assert len(calls) == 3
            assert "not active (reminder)" in str(calls[2]["title"]).lower()
            assert "30 min" in str(calls[2]["message"])

            # Changing operator_alert_repeat_minutes to 45 delays next reminder to 45 min.
            b2.handle_command({"command": "update_config", "config": {"operator_alert_repeat_minutes": 45}})
            clock.advance(44 * 60.0)
            evaluate_operator_alerts(b2.ctx, now_ts=clock())
            assert len(calls) == 3
            clock.advance(60.0)
            evaluate_operator_alerts(b2.ctx, now_ts=clock())
            assert len(calls) == 4

            # Disabling repeats (0) stops further inactive reminders.
            b2.handle_command({"command": "update_config", "config": {"operator_alert_repeat_minutes": 0}})
            clock.advance(2 * 3600.0)
            evaluate_operator_alerts(b2.ctx, now_ts=clock())
            assert len(calls) == 4

            # Reactivation -> sends one "ok again" alert.
            sb_ok = _make_sb(
                active=True,
                points_left=0,
                active_until_ts=_DEADLINE_TS + 24 * 3600.0,
                active_until_text="2026-11-27 06:00:26",
            )
            b2.state_cache.record_state(_make_state(sb_ok, ts=clock()), fetched_home=True)
            assert len(calls) == 5
            assert "ok again" in str(calls[4]["title"]).lower()
        finally:
            b2.close()


def test_gate_alerts_include_recomputed_speed_bonus_line_and_omit_when_not_applicable() -> None:
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="sb_phone_gate", from_template=True)
    calls: list[dict[str, object]] = []
    # Start 10 h before deadline (outside 8 h at-risk window, points_left > 0).
    clock = _FakeClock(_DEADLINE_TS - 10 * 3600.0)

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_sbp_gate_") as td:
        os.environ.pop("SPACEINVASION_ALERT_WEBHOOK_FORMAT", None)
        bridge = _new_bridge(dsn, Path(td))
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            bridge.handle_command({"command": "update_config", "config": {"operator_alert_repeat_minutes": 30}})
            sb_active = _make_sb(active=True, points_left=1_908)
            bridge.state_cache.record_state(_make_state(sb_active, ts=clock()), fetched_home=True)

            # 1. Gate detected with points_left > 0 -> includes exact deadline line, no gate details leaked.
            bridge.record_antibot_pause(AntiBotChallengeError("Turnstile token=SECRET_CHALLENGE_XYZ"))
            assert len(calls) == 1
            msg0 = str(calls[0]["message"])
            assert (
                "Speed bonus x20 ends in 10 h (2026-11-26 06:00:26 Europe/Berlin) unless the bot plays before then."
                in msg0
            )
            assert "SECRET_CHALLENGE_XYZ" not in msg0

            # 2. Gate reminder 30 min later -> recomputed to 9 h 30 min.
            clock.advance(30 * 60.0)
            bridge.get_bot_control()
            assert len(calls) == 2
            msg1 = str(calls[1]["message"])
            assert "Reminder:" in msg1
            assert (
                "Speed bonus x20 ends in 9 h 30 min (2026-11-26 06:00:26 Europe/Berlin) unless the bot plays before then."
                in msg1
            )

            # 3. Long stop crosses below 8 h (2 h more -> 7 h 30 min left) -> gate reminder recomputes AND at-risk fires.
            clock.advance(2 * 3600.0)
            bridge.get_bot_control()
            assert len(calls) == 4
            bodies = [str(c["message"]) for c in calls[2:]]
            assert any(
                "Reminder:" in b
                and "Speed bonus x20 ends in 7 h 30 min (2026-11-26 06:00:26 Europe/Berlin) unless the bot plays before then."
                in b
                for b in bodies
            )
            assert any("Speed bonus x20 at risk: ends in 7 h 30 min" in b for b in bodies)

            # 4. Gate clears -> resumed alert has NO speed bonus line.
            clock.advance(10 * 60.0)
            bridge.handle_command({"command": "bot_control", "paused": False})
            assert len(calls) == 5
            assert "resumed after" in str(calls[4]["message"])
            assert "Speed bonus" not in str(calls[4]["message"])

            # 5. Gate while points_left == 0 -> NO speed bonus line.
            calls.clear()
            bridge.state_cache.record_state(
                _make_state(_make_sb(active=True, points_left=0), ts=clock()), fetched_home=True
            )
            assert len(calls) == 1 and "ok again" in str(calls[0]["title"]).lower()
            calls.clear()
            bridge.record_login_pause(SpaceInvasionAuthError("Not logged in"))
            assert len(calls) == 1
            assert "Speed bonus" not in str(calls[0]["message"])
            bridge.handle_command({"command": "bot_control", "paused": False})

            # 6. Gate while points_left is unknown (None) -> NO speed bonus line.
            calls.clear()
            bridge.state_cache.record_state(
                _make_state(_make_sb(active=True, points_left=None), ts=clock()), fetched_home=True
            )
            bridge.record_antibot_pause(AntiBotChallengeError("Captcha"))
            assert len(calls) == 1
            assert "Speed bonus" not in str(calls[0]["message"])
            bridge.handle_command({"command": "bot_control", "paused": False})

            # 7. Gate while speed bonus is inactive -> gate message itself has NO "ends in" line;
            # universe mismatch still makes zero DB writes.
            calls.clear()
            sb_inactive = _make_sb(active=False, active_factor=None, active_until_ts=None, active_until_text=None)
            bridge.state_cache.record_state(_make_state(sb_inactive, ts=clock()), fetched_home=True)
            assert len(calls) == 1 and "not active" in str(calls[0]["title"]).lower()
            calls.clear()
            with psycopg.connect(dsn, autocommit=True) as conn:
                meta_before = conn.execute("SELECT key, value FROM meta ORDER BY key").fetchall()
            with pytest.raises(AntiBotChallengeError):
                bridge.state_cache.record_state(_make_state(sb_inactive, universe_id=32, ts=clock()))
            assert len(calls) == 1
            assert "mismatch" in str(calls[0]["message"]).lower()
            assert "Speed bonus" not in str(calls[0]["message"])
            with psycopg.connect(dsn, autocommit=True) as conn:
                meta_after = conn.execute("SELECT key, value FROM meta ORDER BY key").fetchall()
            assert meta_after == meta_before
        finally:
            bridge.close()


def test_speed_bonus_phone_alerts_send_nothing_when_webhook_unconfigured() -> None:
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="sb_phone_off", from_template=True)
    calls: list[dict[str, object]] = []
    clock = _FakeClock(_DEADLINE_TS - 4 * 3600.0)

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    with patch.dict(os.environ, {}, clear=False), tempfile.TemporaryDirectory(prefix="si_sbp_off_") as td:
        os.environ.pop("SPACEINVASION_ALERT_WEBHOOK_URL", None)
        os.environ.pop("SPACEINVASION_ALERT_WEBHOOK_FORMAT", None)
        bridge = _new_bridge(dsn, Path(td))
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            bridge.state_cache.record_state(
                _make_state(_make_sb(active=True, points_left=1_908), ts=clock()), fetched_home=True
            )
            clock.advance(2 * 3600.0)
            evaluate_operator_alerts(bridge.ctx, now_ts=clock())
            bridge.state_cache.record_state(
                _make_state(
                    _make_sb(active=False, active_factor=None, active_until_ts=None, active_until_text=None), ts=clock()
                ),
                fetched_home=True,
            )
            bridge.record_antibot_pause(AntiBotChallengeError("Captcha"))
            clock.advance(3600.0)
            bridge.get_bot_control()
            bridge.handle_command({"command": "bot_control", "paused": False})
            bridge.state_cache.record_state(
                _make_state(_make_sb(active=True, points_left=0), ts=clock()), fetched_home=True
            )
            assert calls == []
        finally:
            bridge.close()
