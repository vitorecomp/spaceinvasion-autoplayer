"""Unit tests for `internalUniverse` weekly Event Rotation parser and dispatch table."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from backend.core.config import StrategyConfig
from backend.core.event_rules import (
    EVENT_ALIEN_ATTACK,
    EVENT_RUBBLEFIELDS,
    EVENT_RULES,
    EVENT_SPACIA_RAID,
    EVENT_TREASURE_CHESTS,
    active_event_from_calendar,
    normalize_event_slug,
)
from backend.db.config_store import save_strategy_config
from backend.parsing import parse_universe_events
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._ledgers_universe import get_universe_status, ingest_universe_page_for_ctx

_BERLIN = ZoneInfo("Europe/Berlin")


def _berlin_ts(year: int, month: int, day: int, hour: int = 12) -> float:
    return datetime(year, month, day, hour, 0, tzinfo=_BERLIN).timestamp()


def test_parse_universe_events_cards_green_boost_and_unknown_rows() -> None:
    html = """
    <html><body>
      <table>
        <tr><td>Events this Month</td></tr>
        <tr><td>
          <div>Event Rotation</div>
          <div style="background-color: rgba(0,0,0,0.4);">
            <div>06. -> 12. November</div>
            <div>Treasure Chests</div>
            <div style="display: none;">Boost</div>
          </div>
          <div style="background-color: rgba(0, 150, 0, 0.6);">
            <div>20. -> 26. November</div>
            <div>Spacia-Raid</div>
            <div><span>Boost</span></div>
          </div>
          <div style="background-color: rgba(0,0,0,0.4);">
            <div>27. -> 3. December</div>
            <div>Rubblefields</div>
            <div style="display: none;">Boost</div>
          </div>
          <div style="background-color: rgba(0,0,0,0.4);">
            <div>04. -> 10. December</div>
            <div>Mystery Armada</div>
          </div>
        </td></tr>
      </table>
    </body></html>
    """
    ref = _berlin_ts(2026, 11, 25)
    parsed = parse_universe_events(html, ref_ts=ref)
    assert parsed["active_event"] == EVENT_SPACIA_RAID
    assert parsed["active_start"] == "2026-11-20"
    assert parsed["active_end"] == "2026-11-26"
    assert parsed["has_boost"] is True
    assert parsed["unknown_rows"] == ["Mystery Armada 04. -> 10. December"]

    entries = parsed["entries"]
    assert isinstance(entries, list)
    assert len(entries) == 3
    by_slug = {e["slug"]: e for e in entries}
    assert by_slug[EVENT_TREASURE_CHESTS]["boost"] is False
    assert by_slug[EVENT_SPACIA_RAID]["active"] is True
    assert by_slug[EVENT_RUBBLEFIELDS]["start_date"] == "2026-11-27"
    assert by_slug[EVENT_RUBBLEFIELDS]["end_date"] == "2026-12-03"


def test_parse_universe_events_year_rollover_and_empty_input() -> None:
    empty = parse_universe_events("")
    assert empty["active_event"] is None
    assert empty["entries"] == []
    assert empty["unknown_rows"] == []

    html = """
    <div id="wrap">
      <div>Event Rotation</div>
      <div style="background-color: rgba(0, 150, 0, 0.6);">
        <div>29. -> 4. January</div>
        <div>Rubblefields</div>
      </div>
    </div>
    """
    dec_parsed = parse_universe_events(html, ref_ts=_berlin_ts(2026, 12, 30))
    assert dec_parsed["active_event"] == EVENT_RUBBLEFIELDS
    assert dec_parsed["active_start"] == "2026-12-29"
    assert dec_parsed["active_end"] == "2027-01-04"

    jan_parsed = parse_universe_events(html, ref_ts=_berlin_ts(2027, 1, 2))
    assert jan_parsed["active_start"] == "2026-12-29"
    assert jan_parsed["active_end"] == "2027-01-04"


def test_event_rules_table_and_active_event_fallback() -> None:
    assert normalize_event_slug("Rubblefields") == EVENT_RUBBLEFIELDS
    assert normalize_event_slug("Spacia-Raid") == EVENT_SPACIA_RAID
    assert normalize_event_slug("Alien-Attack") == EVENT_ALIEN_ATTACK
    assert normalize_event_slug("Treasure Chests") == EVENT_TREASURE_CHESTS
    assert normalize_event_slug("Something Unseen") is None
    assert EVENT_RULES[EVENT_RUBBLEFIELDS].rubble_event_mode is True
    assert EVENT_RULES[EVENT_SPACIA_RAID].spacia_loot_boost is True

    # Date span fallback resolves active week even without green active flag.
    cal = {
        "entries": [
            {
                "slug": EVENT_RUBBLEFIELDS,
                "name": "Rubblefields",
                "start_date": "2026-11-27",
                "end_date": "2026-12-03",
                "active": False,
            }
        ]
    }
    assert active_event_from_calendar(cal, now_ts=_berlin_ts(2026, 11, 25))["slug"] is None
    assert active_event_from_calendar(cal, now_ts=_berlin_ts(2026, 11, 28))["slug"] == EVENT_RUBBLEFIELDS


@pytest.mark.usefixtures("pg_dsn")
def test_ingest_universe_page_persists_calendar_and_notifies_unknown_rows(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(), cfg_path)
    bridge = GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "events.db",
    )
    try:
        html = """
        <div>
          <div>Event Rotation</div>
          <div style="background-color: rgba(0, 150, 0, 0.6);">
            <div>27. -> 3. December</div>
            <div>Rubblefields</div>
          </div>
          <div style="background-color: rgba(0,0,0,0.4);">
            <div>04. -> 10. December</div>
            <div>Nova Mystery Week</div>
          </div>
        </div>
        """
        now_ts = _berlin_ts(2026, 11, 28)
        ingest_universe_page_for_ctx(bridge.ctx, html, ts=now_ts)
        uni = get_universe_status(bridge.ctx)
        assert uni["event_calendar"]["active_event"] == EVENT_RUBBLEFIELDS

        notifs = bridge.ctx.db.get_notifications(status=None, limit=20)
        unknown = [n for n in notifs if n.get("title") == "Unknown event row on internalUniverse"]
        assert len(unknown) == 1
        assert "Nova Mystery Week" in str(unknown[0].get("message") or "")
    finally:
        bridge.close()
