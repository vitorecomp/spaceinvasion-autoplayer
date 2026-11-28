"""Unit tests for the speed-bonus alarm notification lifecycle and bridge state propagation."""

from __future__ import annotations

from pathlib import Path
import tempfile
import time
from unittest.mock import MagicMock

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
from backend.runtime.bridge._speed_bonus_alarm import (
    SPEED_BONUS_ALARM_CATEGORY,
    SPEED_BONUS_ALARM_DEDUPE_KEY,
    evaluate_speed_bonus_alarm,
    sync_speed_bonus_alarm_for_db,
)
from backend.session.client.reader import StateSnapshotReader
from backend.session.executor._planet_state import build_updated_state_impl
from backend.session.executor._protocols import ExecutorContext
from tests.pg_harness import open_test_db
from tests.unit.parsing.test_speed_bonus import ACTIVE_SPEED_BONUS_HTML

_DEADLINE_TS = 1_795_496_426.0
_DEADLINE_TEXT = "2026-11-24 06:00:26"
_TIERS = (
    SpeedBonusTier(0.2, 20.0),
    SpeedBonusTier(0.5, 10.0),
    SpeedBonusTier(1.0, 5.0),
)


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


def _make_state(speed_bonus: SpeedBonusStatus | None, *, timestamp: float = _DEADLINE_TS - 7200.0) -> GameState:
    planet = PlanetState(
        planet_id=12476,
        name="Home",
        coords="02:380:12",
        planet_type="normal",
        temperature=24,
        fields_used=40,
        fields_max=250,
        resources=Resources(10_000, 10_000, 10_000, 10_000),
        storage=Resources(100_000, 100_000, 100_000, 100_000),
        energy=EnergyBalance(1000, 500),
    )
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="cmdr",
        timestamp=timestamp,
        planets=(planet,),
        active_planet_id=12476,
        speedup_factor=20.0,
        speed_bonus=speed_bonus,
    )


def test_evaluate_speed_bonus_alarm_conditions() -> None:
    assert evaluate_speed_bonus_alarm(None, now_ts=_DEADLINE_TS - 3600.0) == ("unknown", None)

    # Exactly 8 hours left is still healthy (trigger is strictly less than 8 hours).
    sb_active = _make_sb(active=True, points_left=1_908)
    assert evaluate_speed_bonus_alarm(sb_active, now_ts=_DEADLINE_TS - 8 * 3600.0) == ("healthy", None)

    # 7 hours left (inside the widened 8-hour risk window) triggers at_risk.
    disp_7h, alarm_7h = evaluate_speed_bonus_alarm(sb_active, now_ts=_DEADLINE_TS - 7 * 3600.0)
    assert disp_7h == "alarm" and alarm_7h is not None and alarm_7h.reason == "at_risk"

    # Less than 8 hours left, but 0 points missing -> healthy.
    sb_goal_met = _make_sb(active=True, points_left=0)
    assert evaluate_speed_bonus_alarm(sb_goal_met, now_ts=_DEADLINE_TS - 3600.0) == ("healthy", None)

    # Less than 8 hours left and points still missing -> at_risk warning with numbers.
    disp, alarm = evaluate_speed_bonus_alarm(sb_active, now_ts=_DEADLINE_TS - (3 * 3600.0 + 20 * 60.0))
    assert disp == "alarm" and alarm is not None
    assert alarm.reason == "at_risk"
    assert alarm.severity == "warning"
    assert "x20" in alarm.title
    assert "3h 20m" in alarm.message
    assert "1,908" in alarm.message
    assert "192,632" in alarm.message
    assert _DEADLINE_TEXT in alarm.message

    # Inactive status triggers error alarm regardless of remaining time or points left.
    sb_inactive = _make_sb(active=False, active_factor=None, active_until_ts=None, active_until_text=None)
    disp_in, alarm_in = evaluate_speed_bonus_alarm(sb_inactive, now_ts=_DEADLINE_TS - 20 * 3600.0)
    assert disp_in == "alarm" and alarm_in is not None
    assert alarm_in.reason == "inactive"
    assert alarm_in.severity == "error"
    assert "not active" in alarm_in.message.lower()
    assert "1,908" in alarm_in.message
    assert "192,632" in alarm_in.message


def test_speed_bonus_alarm_db_lifecycle_raise_dedupe_escalate_and_clear() -> None:
    with tempfile.TemporaryDirectory(prefix="si_sb_alarm_") as td:
        db = open_test_db(Path(td) / "alarm.db")
        try:
            # Healthy block creates no notification.
            sb_healthy = _make_sb(active=True, points_left=1_908)
            assert sync_speed_bonus_alarm_for_db(db, sb_healthy, now_ts=_DEADLINE_TS - 8 * 3600.0) == "noop"
            assert db.unread_notification_count() == 0

            # Under 8 hours remaining with missing points raises one persistent notification.
            t_risk = _DEADLINE_TS - 4 * 3600.0
            assert sync_speed_bonus_alarm_for_db(db, sb_healthy, now_ts=t_risk) == "raised"
            active_notifs = db.get_notifications(status="active", limit=20)
            assert len(active_notifs) == 1
            assert active_notifs[0]["category"] == SPEED_BONUS_ALARM_CATEGORY
            assert active_notifs[0]["dedupe_key"] == SPEED_BONUS_ALARM_DEDUPE_KEY
            assert active_notifs[0]["severity"] == "warning"
            assert db.unread_notification_count() == 1

            # Repeated polls during the same risk window keep the single notification without bumping.
            assert sync_speed_bonus_alarm_for_db(db, sb_healthy, now_ts=t_risk + 60.0) == "kept"
            active_after = db.get_notifications(status="active", limit=20)
            assert len(active_after) == 1
            assert active_after[0]["occurrence_count"] == 1

            # Escalation to inactive updates the single active notification to error severity.
            sb_inactive = _make_sb(active=False, active_factor=None, active_until_ts=None, active_until_text=None)
            assert sync_speed_bonus_alarm_for_db(db, sb_inactive, now_ts=_DEADLINE_TS + 60.0) == "raised"
            active_esc = db.get_notifications(status="active", limit=20)
            assert len(active_esc) == 1
            assert active_esc[0]["severity"] == "error"
            assert active_esc[0]["details"]["alarm_reason"] == "inactive"

            # Healthy again (points reached or renewed) clears the alarm cleanly.
            sb_renewed = _make_sb(active=True, points_left=0)
            assert sync_speed_bonus_alarm_for_db(db, sb_renewed, now_ts=_DEADLINE_TS + 120.0) == "cleared"
            assert db.unread_notification_count() == 0
            assert db.get_notifications(status="active", limit=20) == []
        finally:
            db.close()


def test_bridge_carries_speed_bonus_in_state_snapshots_dashboard_and_partial_polls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "time", lambda: _DEADLINE_TS - 7200.0)
    with tempfile.TemporaryDirectory(prefix="si_sb_bridge_") as td:
        td_path = Path(td)
        bridge = GameApiBridge(
            debug_port=19999,
            env_file=td_path / "no.env",
            db_path=td_path / "bridge.db",
            log_dir=None,
            ensure_session_fn=lambda: None,
        )
        try:
            sb = _make_sb(active=True, points_left=1_908, active_until_ts=_DEADLINE_TS + 8 * 3600.0)
            st_home = _make_state(sb)
            bridge.state_cache.record_state(st_home, fetched_home=True, observed_active_planet=True)

            # Partial poll without home fetch carries speed_bonus forward.
            st_partial = _make_state(None)
            merged = bridge.state_cache.record_state(st_partial, fetched_home=False, observed_active_planet=True)
            assert merged.speed_bonus == sb

            # Persisted snapshot reloads speed_bonus through the codec.
            assert bridge.ctx.db is not None
            reloaded = bridge.ctx.db.load_latest_game_state()
            assert reloaded is not None and reloaded.speed_bonus == sb

            # Dashboard state payload includes speed_bonus.
            bridge.dashboard(refresh=False)
            bridge.wait_for_snapshot_rebuild()
            dash = bridge.dashboard(refresh=False)
            dash_sb = dash["state"]["speed_bonus"]
            assert dash_sb["active"] is True
            assert dash_sb["points_goal"] == 192_632
            assert dash_sb["points_left"] == 1_908
            assert len(dash_sb["tiers"]) == 3
            assert dash["notifications"]["unread_count"] == 0

            # Recording an inactive speed bonus automatically surfaces one alarm on dashboard, then clears when healthy.
            sb_inactive = _make_sb(active=False, active_factor=None, active_until_ts=None, active_until_text=None)
            bridge.state_cache.record_state(_make_state(sb_inactive), fetched_home=True, observed_active_planet=True)
            bridge.publish_snapshot()
            dash_alarm = bridge.dashboard(refresh=False)
            assert dash_alarm["notifications"]["unread_count"] == 1
            assert dash_alarm["notifications"]["items"][0]["category"] == SPEED_BONUS_ALARM_CATEGORY

            bridge.state_cache.record_state(
                _make_state(_make_sb(active=True, points_left=0, active_until_ts=_DEADLINE_TS + 8 * 3600.0)),
                fetched_home=True,
                observed_active_planet=True,
            )
            bridge.publish_snapshot()
            dash_cleared = bridge.dashboard(refresh=False)
            assert dash_cleared["notifications"]["unread_count"] == 0
            assert dash_cleared["notifications"]["items"] == []
        finally:
            bridge.close()


def test_home_readers_extract_speed_bonus_alongside_home_metadata() -> None:
    session_state = MagicMock()
    reader = StateSnapshotReader(session_state, MagicMock(), MagicMock())
    _tut, _pid, speedup, sb, _newbie, _queues, _alerts = reader._parse_home_fields(
        ACTIVE_SPEED_BONUS_HTML, ACTIVE_SPEED_BONUS_HTML, "indexInternal.es?action=internalHome"
    )
    assert speedup == 20.0
    assert sb is not None
    assert sb.active is True
    assert sb.points_goal == 192_632
    assert sb.points_left == 1_908

    base_state = _make_state(None)
    fake_client = MagicMock()
    fake_client.read_menu_status.return_value = ({}, 190_724, 150)
    action = MagicMock(planet_id=12476)
    updated = build_updated_state_impl(
        ExecutorContext(),
        {},
        fake_client,
        base_state,
        action,
        base_state,
        page_html=ACTIVE_SPEED_BONUS_HTML,
        is_home=True,
    )
    assert updated is not None
    assert updated.speedup_factor == 20.0
    assert updated.speed_bonus == sb
