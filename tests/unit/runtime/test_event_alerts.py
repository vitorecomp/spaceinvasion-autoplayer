"""Unit tests for non-rotation special-event parsing, one-shot phone alerts, and dashboard exposure."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import time
from zoneinfo import ZoneInfo

import pytest

from backend.core.config import StrategyConfig
from backend.core.event_rules import (
    EVENT_RUBBLEFIELDS,
    EVENT_SPACIA_RAID,
    canonical_special_event_key,
    extract_special_events,
    format_special_event_dates,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.db.config_store import save_strategy_config
from backend.parsing import parse_universe_events
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.operator_alerts import (
    bind_operator_alert_hooks,
    evaluate_operator_alerts,
    notify_special_event_alerts,
    wait_for_operator_alerts,
)

_BERLIN = ZoneInfo("Europe/Berlin")


def _berlin_today(ref_ts: float) -> date:
    return datetime.fromtimestamp(ref_ts, tz=timezone.utc).astimezone(_BERLIN).date()


def _named_span(start_d: date, end_d: date) -> str:
    if start_d.month == end_d.month:
        return f"{start_d.day}. -> {end_d.day}. {end_d.strftime('%B')}"
    return f"{start_d.day}. {start_d.strftime('%B')} -> {end_d.day}. {end_d.strftime('%B')}"


def _dm_span(start_d: date, end_d: date) -> str:
    return f"{start_d.day:02d}.{start_d.month:02d}.{start_d.year} -> {end_d.day:02d}.{end_d.month:02d}.{end_d.year}"


def _build_universe_html(
    *,
    cards: list[tuple[str, str, bool]],
    upcoming_rows: list[tuple[str, str]] = (),
) -> str:
    card_html = []
    for title, span_txt, is_green in cards:
        bg = "rgba(0, 150, 0, 0.6)" if is_green else "rgba(0, 0, 0, 0.6)"
        card_html.append(
            f'<div style="position:relative; background: {bg};">'
            f"<div>{title}</div><div>{span_txt}</div>"
            f'<div style="display:none;">boost</div></div>'
        )
    row_html = "".join(
        f"<table><tbody><tr><td>{span_txt}</td><td>{title}</td></tr></tbody></table>"
        for span_txt, title in upcoming_rows
    )
    return (
        "<html><body><table><tbody>"
        "<tr><td>Event Rotation: upcoming Events</td></tr>"
        f"<tr><td><div>Events this Month</div>{''.join(card_html)}</td><td>{row_html}</td></tr>"
        "</tbody></table></body></html>"
    )


def test_parse_and_extract_non_rotation_special_events_excludes_rotation_and_past() -> None:
    ref_ts = time.time()
    today = _berlin_today(ref_ts)
    rot_start, rot_end = today - timedelta(days=1), today + timedelta(days=5)
    past_start, past_end = today - timedelta(days=20), today - timedelta(days=14)
    outpost_start, outpost_end = today + timedelta(days=6), today + timedelta(days=12)
    xmas_start, xmas_end = today + timedelta(days=20), today + timedelta(days=22)

    html = _build_universe_html(
        cards=[
            ("Treasure Chests", _named_span(past_start, past_end), False),
            ("Spacia-Raid", _named_span(rot_start, rot_end), True),
            ("Old Special Event", _dm_span(past_start, past_end), False),
            ("Outpost Invasion", _named_span(outpost_start, outpost_end), False),
        ],
        upcoming_rows=[
            (_named_span(outpost_start, outpost_end), "Rubblefields"),
            (_named_span(outpost_start, outpost_end), "Alien-Attack"),
            (_dm_span(xmas_start, xmas_end), "Christmas Event"),
        ],
    )
    parsed = parse_universe_events(html, ref_ts=ref_ts)
    assert parsed["active_event"] == EVENT_SPACIA_RAID
    assert len(parsed["entries"]) == 4  # type: ignore[arg-type]
    raw_special = parsed.get("special_events")
    assert isinstance(raw_special, list)
    assert {str(ev["name"]) for ev in raw_special} == {"Old Special Event", "Outpost Invasion", "Christmas Event"}

    active_or_upcoming = extract_special_events(parsed, now_ts=ref_ts, include_past=False)
    assert [str(ev["name"]) for ev in active_or_upcoming] == ["Outpost Invasion", "Christmas Event"]
    assert active_or_upcoming[0]["start_date"] == outpost_start.isoformat()
    assert active_or_upcoming[0]["end_date"] == outpost_end.isoformat()
    assert (
        format_special_event_dates(
            active_or_upcoming[0]["start_date"],
            active_or_upcoming[0]["end_date"],
            active_or_upcoming[0]["dates_text"],
        )
        == f"{outpost_start.isoformat()} to {outpost_end.isoformat()}"
    )
    assert canonical_special_event_key("Outpost Invasion", outpost_start.isoformat(), outpost_end.isoformat()) == (
        f"outpost invasion|{outpost_start.isoformat()}|{outpost_end.isoformat()}"
    )

    # Rotation-only calendar produces no special_events key and empty extraction.
    rot_only_html = _build_universe_html(
        cards=[
            ("Treasure Chests", _named_span(past_start, past_end), False),
            ("Alien-Attack", _named_span(rot_start, rot_end), False),
            ("Spacia-Raid", _named_span(rot_start, rot_end), True),
            ("Rubblefields", _named_span(outpost_start, outpost_end), False),
        ]
    )
    rot_parsed = parse_universe_events(rot_only_html, ref_ts=ref_ts)
    assert "special_events" not in rot_parsed
    assert rot_parsed["unknown_rows"] == []
    assert extract_special_events(rot_parsed, now_ts=ref_ts) == []


def test_active_special_event_takes_no_bot_action_in_planner() -> None:
    ref_ts = time.time()
    today = _berlin_today(ref_ts)
    ev_start, ev_end = today - timedelta(days=1), today + timedelta(days=5)
    html = _build_universe_html(
        cards=[("Alien-Galaxy Invasion", _named_span(ev_start, ev_end), True)],
    )
    parsed = parse_universe_events(html, ref_ts=ref_ts)
    assert parsed["active_event"] is None
    special = extract_special_events(parsed, now_ts=ref_ts)
    assert len(special) == 1
    assert special[0]["active"] is True

    planet = PlanetState(
        planet_id=1,
        name="Home",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=10,
        fields_max=200,
        resources=Resources(pig_iron=100, metal=100, kryptonite=100, spice=100),
        storage=Resources(pig_iron=100_000, metal=100_000, kryptonite=100_000, spice=100_000),
        energy=EnergyBalance(produced=1000, used=200),
    )
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="tester",
        timestamp=ref_ts,
        active_planet_id=1,
        planets=(planet,),
        raid_stats={"event_calendar": parsed},
    )
    actions = plan_actions(state, config=StrategyConfig(), now_ts=ref_ts)
    assert all("outpost" not in (a.reason or "").lower() for a in actions)
    assert all("invasion" not in (a.reason or "").lower() for a in actions)
    assert all(a.kind != EVENT_RUBBLEFIELDS for a in actions)


@pytest.mark.usefixtures("pg_dsn")
def test_non_rotation_event_sends_one_phone_alert_persists_across_restart_and_shows_on_dashboard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPACEINVASION_ALERT_WEBHOOK_URL", "https://ntfy.sh/test-events-topic")
    monkeypatch.setenv("SPACEINVASION_ALERT_WEBHOOK_FORMAT", "ntfy")

    ref_ts = time.time()
    today = _berlin_today(ref_ts)
    rot_start, rot_end = today - timedelta(days=1), today + timedelta(days=5)
    inv_start, inv_end = today + timedelta(days=6), today + timedelta(days=12)
    xmas_start, xmas_end = today + timedelta(days=20), today + timedelta(days=22)
    easter_start, easter_end = today + timedelta(days=40), today + timedelta(days=46)

    html_day1 = _build_universe_html(
        cards=[
            ("Spacia-Raid", _named_span(rot_start, rot_end), True),
            ("Alien-Galaxy Invasion", _named_span(inv_start, inv_end), False),
        ],
        upcoming_rows=[
            (_named_span(inv_start, inv_end), "Rubblefields"),
            (_dm_span(xmas_start, xmas_end), "Christmas Event"),
        ],
    )
    # Day 2: same two events (Alien-Galaxy Invasion now marked green/active) -> 0 duplicate alerts.
    html_day2 = _build_universe_html(
        cards=[
            ("Alien-Galaxy Invasion", _named_span(inv_start, inv_end), True),
            ("Christmas Event", _dm_span(xmas_start, xmas_end), False),
        ],
    )
    # Day 3: a third distinct special event appears -> exactly 1 new alert.
    html_day3 = _build_universe_html(
        cards=[
            ("Alien-Galaxy Invasion", _named_span(inv_start, inv_end), True),
            ("Christmas Event", _dm_span(xmas_start, xmas_end), False),
        ],
        upcoming_rows=[
            (_dm_span(easter_start, easter_end), "Easter Hunt"),
        ],
    )

    sent_alerts: list[tuple[str, str]] = []

    def _fake_sender(*, url: str, fmt: str, message: str, title: str, timeout: float = 5.0) -> tuple[bool, str | None]:
        assert url == "https://ntfy.sh/test-events-topic"
        assert fmt == "ntfy"
        assert timeout > 0
        sent_alerts.append((title, message))
        return True, None

    html_box = {"html": html_day1}

    class _FakeDriver:
        current_url = "https://spaceinvasion.bitmeup.com/indexGame.es"

    class _FakeNavClient:
        driver = _FakeDriver()

        def __enter__(self) -> _FakeNavClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def ensure_in_game(self, *, priority: str = "normal") -> None:
            return None

        def navigate_menu(self, action: str, *, priority: str = "normal") -> str:
            assert action == "internalUniverse"
            return html_box["html"]

    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(operator_alert_idle_minutes=0), cfg_path)

    bridge1 = GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "events_alert.db",
    )
    try:
        bridge1.ctx.client_factory = lambda _p: _FakeNavClient()  # type: ignore[assignment,return-value]
        bind_operator_alert_hooks(bridge1.ctx, sender=_fake_sender, sync_dispatch=True)

        # Day 1 ingest via public `navigate` command -> 1 alert per special event (2 total), 0 for rotation weeks.
        nav_res = bridge1.handle_command({"command": "navigate", "action": "internalUniverse"})
        assert nav_res["ok"] is True
        wait_for_operator_alerts(bridge1.ctx)
        assert len(sent_alerts) == 2
        titles_and_bodies = "\n".join(f"{t} | {b}" for t, b in sent_alerts)
        assert "Alien-Galaxy Invasion" in titles_and_bodies
        assert f"{inv_start.isoformat()} to {inv_end.isoformat()}" in titles_and_bodies
        assert "Christmas Event" in titles_and_bodies
        assert f"{xmas_start.isoformat()} to {xmas_end.isoformat()}" in titles_and_bodies
        assert "Spacia-Raid" not in titles_and_bodies
        assert "Rubblefields" not in titles_and_bodies
        assert all("No bot action taken." in body for _t, body in sent_alerts)

        # Dashboard payload exposes both special events cleanly.
        bridge1.get_dashboard()
        bridge1.wait_for_snapshot_rebuild()
        dash = bridge1.get_dashboard()
        uni_cal = dash["universe_status"]["event_calendar"]
        assert isinstance(uni_cal, dict)
        dash_special = uni_cal.get("special_events")
        assert isinstance(dash_special, list)
        assert {str(ev["name"]) for ev in dash_special} == {"Alien-Galaxy Invasion", "Christmas Event"}

        # Day 2 re-read with same events (even after transitioning to active green) -> 0 new alerts.
        html_box["html"] = html_day2
        bridge1.handle_command({"command": "navigate", "action": "internalUniverse"})
        assert evaluate_operator_alerts(bridge1.ctx, now_ts=ref_ts + 86400.0) == 0
        wait_for_operator_alerts(bridge1.ctx)
        assert len(sent_alerts) == 2
    finally:
        bridge1.close()

    # Restart simulation: brand-new bridge against the SAME DB hydrates sent keys -> 0 duplicates, 1 alert for new event.
    bridge2 = GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "events_alert.db",
    )
    try:
        bridge2.ctx.client_factory = lambda _p: _FakeNavClient()  # type: ignore[assignment,return-value]
        bind_operator_alert_hooks(bridge2.ctx, sender=_fake_sender, sync_dispatch=True)
        html_box["html"] = html_day2
        bridge2.handle_command({"command": "navigate", "action": "internalUniverse"})
        assert evaluate_operator_alerts(bridge2.ctx, now_ts=ref_ts + 2 * 86400.0) == 0
        assert len(sent_alerts) == 2

        # Day 3 adds Easter Hunt -> exactly 1 new phone alert.
        html_box["html"] = html_day3
        bridge2.handle_command({"command": "navigate", "action": "internalUniverse"})
        wait_for_operator_alerts(bridge2.ctx)
        assert len(sent_alerts) == 3
        assert "Easter Hunt" in sent_alerts[-1][0]
        assert f"{easter_start.isoformat()} to {easter_end.isoformat()}" in sent_alerts[-1][1]
    finally:
        bridge2.close()


def test_special_event_alert_waits_until_webhook_configured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SPACEINVASION_ALERT_WEBHOOK_URL", raising=False)
    ref_ts = time.time()
    today = _berlin_today(ref_ts)
    ev_start, ev_end = today + timedelta(days=3), today + timedelta(days=9)
    cal = parse_universe_events(
        _build_universe_html(cards=[("Outpost Invasion", _named_span(ev_start, ev_end), False)]),
        ref_ts=ref_ts,
    )
    sent: list[tuple[str, str]] = []

    class _FakeCtx:
        db = None
        account = "default"
        last_state = None
        last_home_check_ts = None
        bot_control = {
            "paused": False,
            "captcha_blocked": False,
            "login_blocked": False,
            "universe_mismatch_blocked": False,
        }
        strategy_config = StrategyConfig()
        universe_status = {"event_calendar": cal}

        def invalidate_dashboard_cache(self) -> None:
            return None

    ctx = _FakeCtx()
    bind_operator_alert_hooks(
        ctx,  # type: ignore[arg-type]
        sender=lambda *, url, fmt, message, title, timeout=5.0: (sent.append((title, message)) or True, None),
        sync_dispatch=True,
    )
    # Without webhook URL: 0 alerts sent, key NOT marked sent.
    assert notify_special_event_alerts(ctx, event_calendar=cal, now_ts=ref_ts) == 0  # type: ignore[arg-type]
    assert evaluate_operator_alerts(ctx, now_ts=ref_ts) == 0  # type: ignore[arg-type]
    assert sent == []

    # Once configured: sends exactly ONE alert and does not repeat.
    monkeypatch.setenv("SPACEINVASION_ALERT_WEBHOOK_URL", "https://ntfy.sh/late-configured")
    assert evaluate_operator_alerts(ctx, now_ts=ref_ts + 60.0) == 1  # type: ignore[arg-type]
    assert evaluate_operator_alerts(ctx, now_ts=ref_ts + 120.0) == 0  # type: ignore[arg-type]
    assert len(sent) == 1
    assert "Outpost Invasion" in sent[0][1]
    assert f"{ev_start.isoformat()} to {ev_end.isoformat()}" in sent[0][1]
