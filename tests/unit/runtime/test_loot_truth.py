"""End-to-end hermetic tests for `#1447` package `loot-truth` (`(a)`–`(e)`)."""

from __future__ import annotations

from collections.abc import Sequence
import datetime as dt
import json
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

from bs4 import BeautifulSoup
import psycopg
import pytest

from backend.core.battle_loot_fallback import (
    DETAIL_EXPAND_MAX_FAILURES,
    SPACIA_DEFAULT_LOOT_SHARES,
    WATCHDOG_DEDUPE_SECONDS,
    split_spice_eq_into_resources,
)
from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.db.models import ActionHistory, BattleReport, GameMessage, LootRecycleHourly
from backend.db.queries import query_raid_stats
from backend.db.queries._hub_ledger_snaps import load_returned_loot_events
from backend.db.queries._raid_shortfalls import query_raid_shortfalls_24h
from backend.db.queries._slot_saturation import query_slot_saturation_48h
from backend.db.queries.hub_ledger import query_hub_ledger
from backend.db.repos import BattleReportInput, RaidsRepository
from backend.db.session import DatabaseEngine, db_uow
from backend.parsing import parse_inbox_messages_html
from backend.parsing.models import InboxMessage
from backend.runtime.bridge import BridgeContext, GameApiBridge
from backend.runtime.bridge._message_budget import BATTLE_EXPAND_MAX_FETCHES, MESSAGE_EXPAND_MAX_FETCHES
from backend.runtime.bridge._message_hygiene import (
    note_folder_deleted,
    note_folder_read,
    note_folder_synced_unread,
    select_due_message_folders,
)
from backend.runtime.bridge.battle_loot_watchdog import check_battle_loot_watchdog
from backend.session.client._messages_plan import merge_captured_bodies_into_list_html, plan_message_expansions
from scripts._mission_scoreboard_judge import build_judge_board
from scripts._plan_outcomes_metrics import Period
from scripts.mission_scoreboard import build_scoreboard, format_scoreboard

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures"
OWN_COORDS = "02:380:12"


def _load_fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def _extract_overlay_html(expanded_fixture_html: str) -> str:
    soup = BeautifulSoup(expanded_fixture_html, "html.parser")
    ov = soup.select_one("#battle-overlay")
    assert ov is not None
    return str(ov)


def _sample_state(*, unread: dict[str, int] | None = None, ts: float = 1_795_900_000.0) -> GameState:
    return GameState(
        universe_id=31,
        user_id=990001,
        nickname="Commander",
        timestamp=ts,
        speedup_factor=20.0,
        active_planet_id=100,
        unread_messages=unread or {},
        planets=(
            PlanetState(
                planet_id=100,
                name="Hub",
                coords=OWN_COORDS,
                planet_type="normal",
                temperature=25,
                fields_used=150,
                fields_max=300,
                energy=EnergyBalance(produced=35_000, used=25_000),
                buildings={"b1": 30, "b2": 26, "b5": 28},
                resources=Resources(pig_iron=5_000_000, metal=5_000_000, kryptonite=5_000_000, spice=5_000_000),
                storage=Resources(51_200_000, 51_200_000, 51_200_000, 25_600_000),
                ships={"s1": 500, "s3": 200, "s16": 2},
            ),
        ),
    )


def _make_bridge(tmp_path: Path, client_factory: object | None = None) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    if not cfg_path.exists():
        save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=2), cfg_path)
    return GameApiBridge(
        client_factory=client_factory or (lambda _p: MagicMock()),  # type: ignore[arg-type]
        config_path=cfg_path,
        db_path=tmp_path / "state.db",
        log_dir=None,
    )


def test_sanitized_battle_fixtures_parse_collapsed_vs_expanded() -> None:
    collapsed_html = _load_fixture("internal_messages_battle_collapsed_sanitized.html")
    expanded_html = _load_fixture("internal_messages_battle_expanded_sanitized.html")
    overlay_html = _extract_overlay_html(expanded_html)

    collapsed_msgs = parse_inbox_messages_html(collapsed_html, folder_type="battle", exclude_coords=(OWN_COORDS,))
    assert len(collapsed_msgs) == 1
    cm = collapsed_msgs[0]
    assert cm.server_msg_id == "9910001"
    assert cm.category == "battle_report"
    assert cm.body_complete is False
    assert cm.parsed_data["rounds"] == 0
    assert cm.parsed_data["loot"] == {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0}
    assert cm.parsed_data["loot_spice_eq"] == pytest.approx(810_286.0)

    tasks = plan_message_expansions(collapsed_html, folder_type="battle")
    assert [(t.server_msg_id, t.kind, t.target_id) for t in tasks] == [("9910001", "battle_hover", "1610001")]

    merged_html = merge_captured_bodies_into_list_html(collapsed_html, {"1610001": overlay_html})
    merged_msgs = parse_inbox_messages_html(merged_html, folder_type="battle", exclude_coords=(OWN_COORDS,))
    assert len(merged_msgs) == 1
    mm = merged_msgs[0]
    assert mm.body_complete is True
    assert mm.parsed_data["rounds"] == 1
    assert mm.parsed_data["loot"] == {
        "pig_iron": 559_897,
        "metal": 1_959_344,
        "kryptonite": 2_286_079,
        "spice": 1_166_170,
    }


def test_unexpanded_detail_rows_are_never_ingested_known_or_deleted(tmp_path: Path) -> None:
    collapsed_battle = _load_fixture("internal_messages_battle_collapsed_sanitized.html")
    expanded_full = _load_fixture("internal_messages_battle_expanded_sanitized.html")
    overlay_html = _extract_overlay_html(expanded_full)
    colonize_row = (
        '<tr><td><input type="checkbox" name="check_9910005" value="1"></td>'
        "<td>2026-11-29 14:55:00</td><td>System</td>"
        '<td><a href="indexInternal.es?action=internalMessages&amp;type=fleet&amp;read=9910005">'
        "Colonization [02:380:09] report</a></td></tr>"
    )
    mixed_fleet_html = (
        '<html><body><form name="messages"><table>'
        '<tr><td><input type="checkbox" name="check_9910004" value="1"></td>'
        "<td>2026-11-29 14:50:00</td><td>System</td>"
        '<td><a href="indexInternal.es?action=internalMessages&amp;type=fleet&amp;read=9910004">'
        "Fleet return [02:380:12]</a></td></tr>"
        f"{colonize_row}"
        "</table></form></body></html>"
    )
    delete_calls: list[list[str]] = []
    allow_hover = [False]

    class _Client:
        driver = None
        last_expand_fetch_count = 0
        last_expand_failed_server_msg_ids: tuple[str, ...] = ()
        last_message_ui_warnings: tuple[str, ...] = ()
        last_delete_single_clicks = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()

        def open_messages(self, folder: str = "", **_kw: object) -> str:
            return collapsed_battle if folder == "battle" else mixed_fleet_html

        def expand_collapsed_messages_on_page(self, *, folder_type: str = "", **_kw: object) -> str | None:
            self.last_expand_fetch_count = 0
            self.last_expand_failed_server_msg_ids = ()
            if folder_type == "battle" and allow_hover[0]:
                self.last_expand_fetch_count = 1
                return merge_captured_bodies_into_list_html(collapsed_battle, {"1610001": overlay_html})
            return None

        def delete_messages_on_current_page(self, server_msg_ids: Sequence[str], **_kw: object) -> tuple[bool, str]:
            delete_calls.append(list(server_msg_ids))
            self.last_delete_single_clicks = len(server_msg_ids)
            self.last_deleted_server_msg_ids = tuple(server_msg_ids)
            return True, "<html><body></body></html>"

    cli = _Client()
    bridge = _make_bridge(tmp_path, lambda _p: cli)
    try:
        # Budget-starved / skipped expand (last_expand_fetch_count=0): collapsed battle stays out of DB and inbox deletion.
        bridge.intel_sync.ingest_and_delete_page_messages(
            cli, collapsed_battle, folder_type="battle", force_delete=True
        )  # type: ignore[arg-type]
        assert bridge.ctx.db is not None
        assert bridge.ctx.db.get_battle_reports(limit=20) == []
        assert bridge.ctx.db.get_game_messages(folder_type="battle", limit=20) == []
        assert "9910001" not in bridge.ctx.db.get_known_complete_server_msg_ids(folder_type="battle")
        assert delete_calls == []

        # Collapsed colonize read= row is NOT ingested or deleted while fleet_return notice beside it IS ingested and deleted.
        bridge.intel_sync.ingest_and_delete_page_messages(cli, mixed_fleet_html, folder_type="fleet", force_delete=True)  # type: ignore[arg-type]
        fleet_msgs = bridge.ctx.db.get_game_messages(folder_type="fleet", limit=20)
        assert [str(r["server_msg_id"]) for r in fleet_msgs] == ["9910004"]
        assert "9910005" not in bridge.ctx.db.get_known_complete_server_msg_ids(folder_type="fleet")
        assert delete_calls == [["9910004"]]

        # Next tick succeeds in hovering: full battle report (rounds=1 + 4 resources) lands and is cleaned up.
        delete_calls.clear()
        allow_hover[0] = True
        bridge.intel_sync.ingest_and_delete_page_messages(
            cli, collapsed_battle, folder_type="battle", force_delete=True
        )  # type: ignore[arg-type]
        battles = bridge.ctx.db.get_battle_reports(limit=20)
        assert len(battles) == 1
        assert battles[0]["rounds"] == 1
        assert battles[0]["loot"] == {
            "pig_iron": 559_897,
            "metal": 1_959_344,
            "kryptonite": 2_286_079,
            "spice": 1_166_170,
            "spice_eq": pytest.approx(1875309.9),
        }
        assert "9910001" in bridge.ctx.db.get_known_complete_server_msg_ids(folder_type="battle")
        assert delete_calls == [["9910001"]]
    finally:
        bridge.close()


def test_battle_gets_expand_budget_and_priority_before_fleet(tmp_path: Path) -> None:
    mixed_inbox = (
        '<html><body><form name="messages"><table>'
        '<tr><td><input type="checkbox" name="check_8101" value="1"></td>'
        "<td>2026-11-29 14:01:00</td><td>System</td>"
        '<td><a href="indexInternal.es?action=internalMessages&amp;type=fleet&amp;read=8101">Recycling report [02:380:01]</a></td></tr>'
        '<tr><td><input type="checkbox" name="check_8102" value="1"></td>'
        "<td>2026-11-29 14:02:00</td><td>System</td>"
        '<td><a href="indexInternal.es?action=internalMessages&amp;type=fleet&amp;read=8102">Colonization [02:380:02]</a></td></tr>'
        '<tr><td><input type="checkbox" name="check_8103" value="1"></td>'
        '<td>2026-11-29 14:03:00</td><td data-bsum="1610010">Looted 500.000</td>'
        '<td><a href="#" onclick="showBattleReport(\'1610010\')">[02:380:03] Spacia</a></td></tr>'
        '<tr><td><input type="checkbox" name="check_8104" value="1"></td>'
        "<td>2026-11-29 14:04:00</td><td>System</td>"
        '<td><a href="#" onclick="showSpionageReport(8104);">Espionage report [02:380:04]</a></td></tr>'
        "</table></form></body></html>"
    )
    tasks = plan_message_expansions(mixed_inbox, folder_type="inbox", max_reads=2)
    assert [(t.server_msg_id, t.kind) for t in tasks] == [
        ("8103", "battle_hover"),
        ("8104", "spio_popup"),
    ]

    mono = [10_000.0]
    opened: list[str] = []
    caps_by_folder: list[tuple[str, int]] = []

    class _BudgetClient:
        driver = None
        last_expand_fetch_count = 0
        last_message_ui_warnings: tuple[str, ...] = ()
        last_delete_single_clicks = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()

        def __init__(self) -> None:
            self._folder = ""

        def open_messages(self, folder: str = "", **_kw: object) -> str:
            self._folder = folder or "inbox"
            opened.append(self._folder)
            if self._folder == "spio":
                rows = "".join(
                    f'<tr><td><input type="checkbox" name="check_{700 + i}" value="1"></td>'
                    f'<td><a href="#" onclick="showSpionageReport({700 + i});">Espionage report [02:380:0{i + 1}]</a></td></tr>'
                    for i in range(6)
                )
                return f'<html><body><form name="messages"><table>{rows}</table></form></body></html>'
            return _load_fixture("internal_messages_battle_collapsed_sanitized.html")

        def expand_collapsed_messages_on_page(
            self, *, max_fetches: int = 4, folder_type: str = "", **_kw: object
        ) -> str | None:
            caps_by_folder.append((folder_type, max_fetches))
            self.last_expand_fetch_count = min(max_fetches, MESSAGE_EXPAND_MAX_FETCHES) if folder_type == "spio" else 0
            return None

        def delete_messages_on_current_page(self, *_a: object, **_kw: object) -> tuple[bool, str]:
            return (False, "")

    cli = _BudgetClient()
    bridge = _make_bridge(tmp_path, lambda _p: cli)
    try:
        with (
            patch("backend.runtime.bridge._intel_spio_sync.time.monotonic", side_effect=lambda: mono[0]),
            patch("backend.runtime.bridge._message_hygiene.time.monotonic", side_effect=lambda: mono[0]),
            patch("backend.runtime.bridge._intel_spio_sync.is_ctx_gate_probation_active", return_value=False),
        ):
            note_folder_read(bridge.ctx, "fleet", now_mono=mono[0] - 4000.0)
            note_folder_deleted(bridge.ctx, "fleet", now_mono=mono[0] - 4000.0)
            note_folder_read(bridge.ctx, "battle", now_mono=mono[0] - 400.0)
            note_folder_synced_unread(bridge.ctx, "battle", 0)
            # `fleet` was read older (4000s ago) than `battle` (400s ago), yet NEW battle unread beats `fleet`.
            due, spio_u, bat_u = select_due_message_folders(
                bridge.ctx, {"spio": 6, "battle": 2, "fleet": 50, "total": 58}, now_mono=mono[0]
            )
            assert spio_u is True and bat_u is False
            assert due == ["spio", "battle", "fleet"]

            # Even after `spio` uses all 4 shared fetches, `battle` retains its dedicated `BATTLE_EXPAND_MAX_FETCHES` cap!
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _sample_state(unread={"spio": 6, "battle": 2, "fleet": 50, "total": 58}),
            )
            assert opened == ["spio", "battle"]
            assert caps_by_folder == [("spio", MESSAGE_EXPAND_MAX_FETCHES), ("battle", BATTLE_EXPAND_MAX_FETCHES)]
    finally:
        bridge.close()


def test_n_failed_reads_trigger_target_and_spacia_fallback_mix(tmp_path: Path) -> None:
    collapsed_target_a = _load_fixture("internal_messages_battle_collapsed_sanitized.html")
    collapsed_target_b = (
        collapsed_target_a.replace("9910001", "9910099")
        .replace("1610001", "1610099")
        .replace("[02:380:03]", "[02:380:77]")
        .replace("810.286", "1.000.000")
    )
    delete_calls: list[list[str]] = []

    class _FailClient:
        driver = None
        last_expand_fetch_count = 1
        last_expand_attempted_server_msg_ids: tuple[str, ...] = ()
        last_expand_failed_server_msg_ids: tuple[str, ...] = ()
        last_message_ui_warnings: tuple[str, ...] = ("messages:battle_hover: overlay missing",)
        last_delete_single_clicks = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()

        def expand_collapsed_messages_on_page(self, *_a: object, **_kw: object) -> str | None:
            return None

        def delete_messages_on_current_page(self, server_msg_ids: Sequence[str], **_kw: object) -> tuple[bool, str]:
            delete_calls.append(list(server_msg_ids))
            self.last_delete_single_clicks = len(server_msg_ids)
            self.last_deleted_server_msg_ids = tuple(server_msg_ids)
            return True, "<html><body></body></html>"

    cli = _FailClient()
    bridge = _make_bridge(tmp_path, lambda _p: cli)
    try:
        assert bridge.ctx.db is not None
        # Seed a prior full report ONLY for Target A (`02:380:03`), skewed 50/50 Metal/Spice (`[0, 500k, 0, 500k]`).
        bridge.ctx.db.record_game_messages(
            [
                InboxMessage(
                    msg_uid="id:9900001",
                    server_msg_id="9900001",
                    folder_type="battle",
                    category="battle_report",
                    coords="02:380:03",
                    body_text="Attacker wins Battle over 1 round Loot 0 500.000 0 500.000 = 700.000",
                    parsed_data={
                        "coords": "02:380:03",
                        "outcome": "win",
                        "rounds": 1,
                        "loot": {"pig_iron": 0, "metal": 500_000, "kryptonite": 0, "spice": 500_000},
                        "loot_spice_eq": 700_000.0,
                    },
                    body_complete=True,
                )
            ],
            ts=1_795_800_000.0,
        )

        # Attempts 1 & 2 on both rows leave them unpersisted and undeleted.
        cli.last_expand_attempted_server_msg_ids = ("9910001", "9910099")
        cli.last_expand_failed_server_msg_ids = ("9910001", "9910099")
        both_html = collapsed_target_a.replace(
            "</tbody>", f"{BeautifulSoup(collapsed_target_b, 'html.parser').find('tr')}</tbody>"
        )
        for _attempt in range(DETAIL_EXPAND_MAX_FAILURES - 1):
            bridge.intel_sync.ingest_and_delete_page_messages(cli, both_html, folder_type="battle", force_delete=True)  # type: ignore[arg-type]
            assert len(bridge.ctx.db.get_battle_reports(limit=20)) == 1
            assert delete_calls == []

        # Attempt 3 crosses DETAIL_EXPAND_MAX_FAILURES -> ingests fallback, sets detail_missing, enters known_ids, deletes!
        bridge.intel_sync.ingest_and_delete_page_messages(cli, both_html, folder_type="battle", force_delete=True)  # type: ignore[arg-type]
        assert len(delete_calls) == 1 and set(delete_calls[0]) == {"9910001", "9910099"}
        assert {"9910001", "9910099"}.issubset(bridge.ctx.db.get_known_complete_server_msg_ids(folder_type="battle"))

        msgs = {str(m["server_msg_id"]): m for m in bridge.ctx.db.get_game_messages(folder_type="battle", limit=20)}
        msg_a = msgs["9910001"]
        msg_b = msgs["9910099"]
        assert "detail_missing" in str(msg_a["body_text"])
        assert "target last full report mix" in str(msg_a["body_text"])
        assert "Spacia default mix" in str(msg_b["body_text"])
        pa = cast(dict[str, object], msg_a["parsed"])
        pb = cast(dict[str, object], msg_b["parsed"])
        assert pa["detail_missing"] is True and pb["detail_missing"] is True
        assert pa["fallback_loot"] == {
            "pig_iron": 0,
            "metal": split_spice_eq_into_resources(810_286.0, reference_counts=(0, 500_000, 0, 500_000))[1],
            "kryptonite": 0,
            "spice": split_spice_eq_into_resources(810_286.0, reference_counts=(0, 500_000, 0, 500_000))[3],
        }
        expected_spacia = split_spice_eq_into_resources(1_000_000.0)
        assert pb["fallback_loot"] == {
            "pig_iron": expected_spacia[0],
            "metal": expected_spacia[1],
            "kryptonite": expected_spacia[2],
            "spice": expected_spacia[3],
        }
        assert sum(SPACIA_DEFAULT_LOOT_SHARES) == pytest.approx(1.0001, abs=1e-4)
    finally:
        bridge.close()


def _seed_historical_stub_fixture(pg_dsn: str) -> tuple[float, float, float, float]:
    day_start = dt.datetime(2026, 11, 29, 0, 0, tzinfo=dt.timezone.utc).timestamp()
    t1, t2, t3 = day_start + 3600.0, day_start + 5400.0, day_start + 7200.0
    with DatabaseEngine.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as db:
        with db_uow(db) as session:
            RaidsRepository(session).upsert_battle_reports(
                [
                    BattleReportInput(
                        msg_uid="id:70001",
                        target_coords="02:380:03",
                        server_msg_id="70001",
                        outcome="win",
                        rounds=1,
                        pig_iron=100_000,
                        metal=400_000,
                        kryptonite=200_000,
                        spice=100_000,
                        loot_spice_eq=343_333.33,
                        ts=day_start - 7200.0,
                    ),
                    BattleReportInput(
                        msg_uid="id:70002",
                        target_coords="02:380:03",
                        server_msg_id="70002",
                        outcome="win",
                        rounds=0,
                        loot_spice_eq=1_000_000.0,
                        raw_text="2026-11-29 01:00:00 Cmdr Lost: 0 Spacia Destroyed 0 Looted 1.000.000 [02:380:03] Spacia",
                        ts=t1,
                    ),
                    BattleReportInput(
                        msg_uid="id:70003",
                        target_coords="02:380:88",
                        server_msg_id="70003",
                        outcome="win",
                        rounds=0,
                        loot_spice_eq=800_000.0,
                        raw_text="2026-11-29 01:30:00 Cmdr Lost: 0 Spacia Destroyed 0 Looted 800.000 [02:380:88] Spacia",
                        ts=t2,
                    ),
                    BattleReportInput(
                        msg_uid="id:70004",
                        target_coords="02:380:89",
                        server_msg_id="70004",
                        outcome="win",
                        rounds=0,
                        loot_spice_eq=600_000.0,
                        raw_text="2026-11-29 02:00:00 Cmdr Lost: 0 Spacia Destroyed 0 Looted 600.000 [02:380:89] Spacia",
                        ts=t3,
                    ),
                ],
                ts=t3,
            )
            session.add(
                LootRecycleHourly(
                    hour_bucket=int(t1 // 3600.0) * 3600,
                    attack_count=2,
                    updated_at=t2,
                )
            )
            session.add(
                GameMessage(
                    msg_uid="id:70002",
                    server_msg_id="70002",
                    folder_type="battle",
                    category="battle_report",
                    coords="02:380:03",
                    body_text="short collapsed stub",
                    raw_html="<table></table>",
                    parsed_json="{}",
                    deleted_in_game=0,
                    ingested_ts=t1,
                )
            )
            session.add(
                ActionHistory(
                    ts=t1 - 600.0,
                    source="commander",
                    command="attack",
                    kind="ATTACK",
                    priority="P2",
                    planet_id=100,
                    planet_coords=OWN_COORDS,
                    target_name="[02:380:03] Spacia",
                    executed=1,
                    dry_run=0,
                    reason="Raid 02:380:03",
                    details_json=json.dumps(
                        {
                            "origin_planet_id": 100,
                            "target_coords": "02:380:03",
                            "flight_seconds_round_trip": 1200.0,
                        }
                    ),
                )
            )
    return day_start, t1, t2, t3


def test_historical_stubs_corrected_across_readers_and_scoreboard(pg_dsn: str, tmp_path: Path) -> None:
    day_start, _t1, _t2, t3 = _seed_historical_stub_fixture(pg_dsn)
    with DatabaseEngine.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as db:
        with db_uow(db) as session:
            raw_rows = session.query(BattleReport).order_by(BattleReport.id.asc()).all()
            assert len(raw_rows) == 4
            assert raw_rows[1].pig_iron == 0 and raw_rows[1].rounds == 0

            stats = query_raid_stats(session, now_ts=t3 + 60.0)
            assert stats.overall.wins == 4
            assert stats.overall.metal > 400_000
            assert stats.overall.recency_weighted_loot_spice_eq > 0.0

            sat = query_slot_saturation_48h(session, now=t3 + 60.0)
            assert sat["window_hours"] == 48.0
            sf = query_raid_shortfalls_24h(session, now=t3 + 60.0)
            assert sf == []
            loot_evs = load_returned_loot_events(
                session,
                since_ts=day_start,
                until_ts=day_start + 86_400.0,
                coords_to_pid={OWN_COORDS: 100},
            )
            assert len(loot_evs) == 1
            assert loot_evs[0].kind == "raid"
            assert loot_evs[0].resources["metal"] > 0
            hub_ledger = query_hub_ledger(session, since_ts=day_start, until_ts=day_start + 86_400.0, hub_planet_id=100)
            assert isinstance(hub_ledger, dict)

    ctx = BridgeContext(db_url=pg_dsn, log_dir=tmp_path)
    try:
        assert ctx.db is not None
        known = ctx.db.get_known_complete_server_msg_ids(folder_type="battle")
        assert "70001" in known and "70002" not in known

        resolved_br = {str(r["server_msg_id"]): r for r in ctx.db.get_battle_reports(limit=10)}
        assert resolved_br["70002"]["detail_missing"] is True
        exp_70002 = split_spice_eq_into_resources(1_000_000.0, reference_counts=(100_000, 400_000, 200_000, 100_000))
        assert resolved_br["70002"]["loot"] == {
            "pig_iron": exp_70002[0],
            "metal": exp_70002[1],
            "kryptonite": exp_70002[2],
            "spice": exp_70002[3],
            "spice_eq": 1_000_000.0,
        }
        lrh = ctx.db.get_loot_recycle_hourly(hours=24, now_ts=t3 + 60.0)
        assert float(cast(dict[str, object], lrh["summary"])["total_stolen"]) > 0.0
    finally:
        if ctx.db is not None:
            ctx.db.close()

    with psycopg.connect(pg_dsn, options="-c default_transaction_read_only=on") as conn:
        days = [Period("2026-11-29", day_start, day_start + 86_400.0)]
        sb = build_scoreboard(conn, days, until=day_start + 86_400.0)
        rendered = format_scoreboard(sb)
        assert "detail missing: 3 reports, about" in rendered
        assert "0.00M loot" not in rendered
        j_out = build_judge_board(conn, since=day_start, until=day_start + 86_400.0)
        assert j_out["current"] is not None
        assert json.dumps(sb)


def test_battle_loot_watchdog_ignores_empty_planet_and_dedupes_three_in_six_hours(pg_dsn: str, tmp_path: Path) -> None:
    ctx = BridgeContext(db_url=pg_dsn, log_dir=tmp_path)
    t0 = 1_795_900_000.0
    try:
        assert ctx.db is not None
        with DatabaseEngine.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as db:
            with db_uow(db) as session:
                RaidsRepository(session).upsert_battle_reports(
                    [
                        BattleReportInput(
                            msg_uid="id:60001",
                            target_coords="02:380:01",
                            server_msg_id="60001",
                            outcome="win",
                            rounds=0,
                            raw_text="Spacia [02:380:01] Your embattled fleet found no more enemy when arriving!",
                            ts=t0 + 60.0,
                        ),
                        BattleReportInput(
                            msg_uid="id:60002",
                            target_coords="02:380:02",
                            server_msg_id="60002",
                            outcome="win",
                            rounds=0,
                            loot_spice_eq=500_000.0,
                            ts=t0 + 120.0,
                        ),
                        BattleReportInput(
                            msg_uid="id:60003",
                            target_coords="02:380:03",
                            server_msg_id="60003",
                            outcome="win",
                            rounds=0,
                            loot_spice_eq=400_000.0,
                            ts=t0 + 180.0,
                        ),
                    ]
                )
        # Only 2 qualifying zero-booked-loot wins (empty planet excluded) -> does NOT trigger.
        assert check_battle_loot_watchdog(ctx, now_ts=t0 + 200.0) is False

        with DatabaseEngine.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as db:
            with db_uow(db) as session:
                RaidsRepository(session).upsert_battle_reports(
                    [
                        BattleReportInput(
                            msg_uid="id:60004",
                            target_coords="02:380:04",
                            server_msg_id="60004",
                            outcome="win",
                            rounds=0,
                            loot_spice_eq=300_000.0,
                            ts=t0 + 240.0,
                        )
                    ]
                )
        # 3rd zero-booked-loot win triggers ONCE inside 6h and never requires action.
        assert check_battle_loot_watchdog(ctx, now_ts=t0 + 300.0) is True
        assert check_battle_loot_watchdog(ctx, now_ts=t0 + 3600.0) is False
        notes = [n for n in ctx.db.get_notifications(limit=20) if n.get("category") == "battle_loot_missing"]
        assert len(notes) == 1
        assert notes[0]["severity"] == "warning"
        assert cast(dict[str, object], notes[0]["details"])["requires_action"] is False

        # After 6h dedupe expires, still inside a new regression window fires once again.
        with DatabaseEngine.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as db:
            with db_uow(db) as session:
                RaidsRepository(session).upsert_battle_reports(
                    [
                        BattleReportInput(
                            msg_uid=f"id:6001{i}",
                            target_coords=f"02:380:1{i}",
                            server_msg_id=f"6001{i}",
                            outcome="win",
                            rounds=0,
                            loot_spice_eq=200_000.0,
                            ts=t0 + WATCHDOG_DEDUPE_SECONDS + 100.0 + i * 60.0,
                        )
                        for i in range(3)
                    ]
                )
        assert check_battle_loot_watchdog(ctx, now_ts=t0 + WATCHDOG_DEDUPE_SECONDS + 400.0) is True
        notes_after = [n for n in ctx.db.get_notifications(limit=20) if n.get("category") == "battle_loot_missing"]
        assert len(notes_after) == 2
    finally:
        if ctx.db is not None:
            ctx.db.close()
