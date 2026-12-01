"""Tests for `fleet-folder-floor`: non-urgent fleet rotation, active/recent RECYCLE 30m cadence, and slow-tick catchup."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
import time
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.db.config_store import save_strategy_config
from backend.parsing import parse_inbox_messages_html
from backend.runtime.bridge import GameApiBridge
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _make_bridge(tmp_path: Path, client: object) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    if not cfg_path.exists():
        save_strategy_config(
            StrategyConfig(
                planner_mode="priority",
                max_planets=2,
                allow_research=False,
                allow_shipyard=False,
            ),
            cfg_path,
        )
    with patch("time.time", return_value=time.time() - 601.0):
        return GameApiBridge(
            client_factory=lambda _port: client,  # type: ignore[arg-type,return-value]
            config_path=cfg_path,
            db_path=tmp_path / "state.db",
            log_dir=None,
        )


def _state_with(
    *,
    unread: dict[str, int],
    queues: tuple[QueueJob, ...] = (),
    ts: float = 1_795_880_000.0,
) -> GameState:
    planet = PlanetState(
        planet_id=101,
        coords="02:380:12",
        name="Hub",
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=250,
        resources=Resources(50_000, 50_000, 20_000, 10_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(produced=400, used=150),
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=ts,
        planets=(planet,),
        active_planet_id=101,
        active_queues=queues,
        unread_messages=dict(unread),
    )


class _FolderStubClient:
    def __init__(self, *, clock: list[float]) -> None:
        self.driver = None
        self.last_message_ui_warnings: tuple[str, ...] = ()
        self.opened: list[str] = []
        self._clock = clock

    def open_messages(self, folder: str = "", **_kw: object) -> str:
        ftype = folder or "inbox"
        self.opened.append(ftype)
        if ftype == "fleet":
            sid = int(self._clock[0])
            return (
                "<html><body><form name='messages'><table>"
                f"<tr><td><input type='checkbox' name='check_{sid}' value='1'></td>"
                "<td>2026-11-28 14:00:00</td><td>System</td>"
                "<td>Hub [02:380:12] transport report</td></tr>"
                "</table></form></body></html>"
            )
        if ftype == "battle":
            sid = int(self._clock[0]) + 10_000
            return (
                "<html><body><form name='messages'><table>"
                f"<tr><td><input type='checkbox' name='check_{sid}' value='1'></td>"
                "<td>2026-11-28 14:00:00</td><td>System</td>"
                "<td><div data-bsum='1'>Attacker Lost: 0 Defender Destroyed 1 Looted 1.000</div></td></tr>"
                "</table></form></body></html>"
            )
        return "<html><body><div>Empty</div></body></html>"

    def expand_collapsed_messages_on_page(self, **_kw: object) -> str | None:
        return None

    def delete_messages_on_current_page(self, *_a: object, **_kw: object) -> tuple[bool, str]:
        return (False, "")


def test_stale_fleet_rotates_ahead_of_repeat_batch_due_battle(tmp_path: Path) -> None:
    """Permanently `batch_due` unread `battle` (>=10) must not starve stalest-read overdue `fleet`."""
    mono = [10_000.0]
    cli = _FolderStubClient(clock=mono)
    bridge = _make_bridge(tmp_path, cli)
    recycle_job = QueueJob(
        category="fleet",
        name="Recycle -> [02:380:01]",
        detail="Harvest 02:380:01",
        remaining_seconds=900,
    )
    try:
        with patch("time.monotonic", side_effect=lambda: mono[0]):
            # Cold start: `battle` is read first (`0.0 == 0.0` tie-break preserves `spio -> battle -> fleet`).
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _state_with(unread={"battle": 67, "fleet": 0, "total": 67}),
            )
            assert cli.opened == ["battle"]

            # Advance 25m and read `fleet` too, establishing `last_read[fleet] = 11500` and keeping RECYCLE grace open.
            cli.opened.clear()
            mono[0] += 1500.0
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _state_with(unread={"battle": 67, "fleet": 1444, "total": 1511}, queues=(recycle_job,)),
            )
            assert cli.opened == ["fleet"]

            # Advance 25m (`13000`): `battle` (`50m >= 5m`) runs, moving `last_read[battle] = 13000`, while `fleet` waits (`25m < 30m`).
            cli.opened.clear()
            mono[0] += 1500.0
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _state_with(unread={"battle": 67, "fleet": 1444, "total": 1511}, queues=(recycle_job,)),
            )
            assert cli.opened == ["battle"]

            # Advance 6m (`13360`): BOTH `battle` (6m >= 5m, `unread=67` batch_due) and `fleet` (31m >= 30m) are due;
            # `fleet` was read stalest (`11500 < 13000`) and MUST win the 1 non-urgent slot!
            cli.opened.clear()
            mono[0] += 360.0
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _state_with(unread={"battle": 67, "fleet": 1444, "total": 1511}, queues=(recycle_job,)),
            )
            assert cli.opened == ["fleet"]

            # Urgent new `spio` (`spio: 1`) still takes priority ahead of due non-urgent folders.
            cli.opened.clear()
            mono[0] += 2000.0
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _state_with(unread={"spio": 1, "battle": 67, "fleet": 1444, "total": 1512}, queues=(recycle_job,)),
            )
            assert cli.opened == ["spio", "battle"]
    finally:
        bridge.close()


def test_active_and_recent_recycle_fleet_unlocks_30m_fleet_cadence(tmp_path: Path) -> None:
    """In-flight RECYCLE (plus 1h post-arrival grace) opens the 30m `fleet` window without Rubblefields active."""
    mono = [20_000.0]
    cli = _FolderStubClient(clock=mono)
    bridge = _make_bridge(tmp_path, cli)
    recycle_job = QueueJob(
        category="fleet",
        name="Rubblefields event: Recycle",
        detail="Recycler -> 02:380:05",
        remaining_seconds=600,
    )
    try:
        with patch("time.monotonic", side_effect=lambda: mono[0]):
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _state_with(unread={"fleet": 10, "total": 10}, queues=(recycle_job,)),
            )
            assert cli.opened == ["fleet"]

            # 25m (< 30m) does not open.
            cli.opened.clear()
            mono[0] += 1500.0
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _state_with(unread={"fleet": 10, "total": 10}, queues=()),
            )
            assert cli.opened == []

            # 31m (`+360s`) with RECYCLE already returned (still inside 1h grace) opens at 30m.
            mono[0] += 360.0
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _state_with(unread={"fleet": 10, "total": 10}, queues=()),
            )
            assert cli.opened == ["fleet"]

            # Move past the 1h post-arrival grace (4000s > 3600s) and read cleanly with no RECYCLE active.
            cli.opened.clear()
            mono[0] += 4000.0
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _state_with(unread={"fleet": 10, "total": 10}, queues=()),
            )
            assert cli.opened == ["fleet"]

            # Without active/recent RECYCLE or Rubblefields, 35m stays closed and 61m opens at the 60m default.
            cli.opened.clear()
            mono[0] += 2100.0
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _state_with(unread={"fleet": 10, "total": 10}, queues=()),
            )
            assert cli.opened == []
            mono[0] += 1560.0
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _state_with(unread={"fleet": 10, "total": 10}, queues=()),
            )
            assert cli.opened == ["fleet"]
    finally:
        bridge.close()


def _build_fleet_catchup_harness(
    clock: FakeClock,
) -> tuple[FakeSpaceInvasionServer, list[tuple[str, str]], dict[str, bool]]:
    visited: list[tuple[str, str]] = []
    slow_home = {"enabled": False}
    planets: dict[int, dict[str, Any]] = {
        101: {
            "planet_id": 101,
            "name": "StarHub",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 22,
            "fields_used": 95,
            "fields_max": 310,
            "resources": [1_000_000, 1_000_000, 1_000_000, 300_000],
            "storage": [50_000_000, 50_000_000, 50_000_000, 50_000_000],
            "energy": {"produced": 600, "used": 300},
            "buildings": {"b1": 25, "b2": 22, "b3": 20, "b4": 20, "b5": 10, "b8": 12, "b9": 13, "b10": 13},
            "ships": {"s9": 50},
            "defense": {},
        }
    }
    srv = FakeSpaceInvasionServer(
        planets=planets,
        active_planet_id=101,
        clock=clock,
        unread_messages={"total": 252, "spio": 2, "fleet": 250},
    )
    orig_render = srv.render_frame

    def _custom_render(frame_id: str, url: str, form_data: dict[str, Any] | None = None) -> tuple[str, str]:
        qs = parse_qs(urlparse(url).query)
        action = str(qs.get("action", [""])[0])
        visited.append((frame_id, url))
        if action == "internalHome" and slow_home["enabled"]:
            clock.advance(22.0)
        if action == "internalMessages" and qs.get("type", [""])[0] == "fleet":
            srv.unread_messages["fleet"] = 0
            sq_amp = f"&{srv.sid_query()}" if srv.sid_query() else ""
            return (
                url,
                "<html><body><form name='messages'>"
                f"<a href='indexInternal.es?action=internalMessages&amp;type=fleet{sq_amp}'>Fleet (0)</a>"
                "<table><tr><td><input type='checkbox' name='check_8801001' value='1'></td>"
                "<td>2026-11-28 14:30:00</td><td>System</td>"
                "<td>StarHub [02:380:12] transport report</td></tr>"
                "</table>"
                "<select name='todo'><option value='DELETED'>Delete</option></select>"
                "<input type='submit' value='Proceed'>"
                "</form></body></html>",
            )
        final_url, html = orig_render(frame_id, url, form_data=form_data)
        if frame_id == "F_Navi":
            flt_cnt = int(srv.unread_messages.get("fleet", 0))
            if flt_cnt > 0:
                sq_amp = f"&{srv.sid_query()}" if srv.sid_query() else ""
                html = html.replace(
                    "</body></html>",
                    f" <a href='indexInternal.es?action=internalMessages&amp;type=fleet{sq_amp}'>Fleet ({flt_cnt})</a></body></html>",
                )
        return final_url, html

    srv.render_frame = _custom_render  # type: ignore[method-assign]
    return srv, visited, slow_home


def test_slow_light_get_state_runs_bounded_fleet_catchup_respects_buildings_and_hostile() -> None:
    """When `GET /state(include_buildings=False)` exceeds 20s, overdue `fleet` gets one bounded catchup slot."""
    clock = FakeClock(initial=datetime(2026, 11, 28, 15, 0, 0, tzinfo=timezone.utc).timestamp())
    srv, visited, slow_home = _build_fleet_catchup_harness(clock)
    cfg = StrategyConfig(allow_fleetsave=True, allow_multi_planet=False)

    def _msg_urls(items: list[tuple[str, str]]) -> list[str]:
        return [u for _f, u in items if "internalMessages" in u]

    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        h.clock.advance(601.0)
        # Strict 1-folder cap per GET /state: Tick 1 opens urgent `spio`, Tick 2 opens stalest non-urgent `fleet`.
        h.api.get_state(include_buildings=True)
        assert any("type=spio" in u for u in _msg_urls(visited))
        assert not any("type=fleet" in u for u in _msg_urls(visited))

        clock.advance(601.0)
        visited.clear()
        h.api.get_state(include_buildings=True)
        assert any("type=fleet" in u for u in _msg_urls(visited))

        # Enable 22s slow home renders (Phase 1 = 22s) and advance 65m so `spio` & `fleet` are both due.
        slow_home["enabled"] = True
        clock.advance(3900.0)
        srv.unread_messages = {"total": 252, "spio": 2, "fleet": 250}

        # 1) `include_buildings=True` runs fresh 35s Phase-2 for urgent `spio` ONLY (leaving `fleet` deferred).
        visited.clear()
        h.api.get_state(include_buildings=True)
        assert any("type=spio" in u for u in _msg_urls(visited))
        assert not any("type=fleet" in u for u in _msg_urls(visited))

        # 2) `include_buildings=False` with active hostile attack skips `fleet` catchup completely.
        srv.enemy_fadata_rows = [
            '{"cells":{"planet":"StarHub [02:380:12]","mission":"Attack","time":"00:10:00"},"rowId":9001}'
        ]
        visited.clear()
        h.api.get_state(include_buildings=False)
        assert _msg_urls(visited) == []
        srv.enemy_fadata_rows = []

        # 3) Peaceful `include_buildings=False` past 20s runs ONLY `type=fleet` (not `type=spio`!) and ingests it.
        visited.clear()
        clock.advance(605.0)
        h.api.get_state(include_buildings=False)
        msg_hits = _msg_urls(visited)
        assert msg_hits and all("type=fleet" in u for u in msg_hits)
        assert not any("type=spio" in u for u in msg_hits)
        assert h.bridge is not None and h.bridge.ctx.db is not None
        fleet_rows = h.bridge.ctx.db.get_game_messages(folder_type="fleet", limit=20)
        assert any(str(r.get("server_msg_id")) == "8801001" for r in fleet_rows)


def test_budget_expired_expand_deletes_already_ingested_on_next_visit_first(tmp_path: Path) -> None:
    """When `expand` hits the 18s cap before delete, next visit deletes ingested `known_ids` FIRST."""
    mono = [40_000.0]
    ops: list[tuple[str, int, bool]] = []
    recycle_ids = ("9901", "9902", "9903", "9904", "9905")
    return_ids = tuple(f"98{i:02d}" for i in range(1, 22))
    deleted_ids: set[str] = set()
    expanded_ids: set[str] = set()

    def _render_fleet() -> str:
        rows: list[str] = []
        for sid in return_ids:
            if sid in deleted_ids:
                continue
            rows.append(
                f"<tr><td><input type='checkbox' name='check_{sid}' value='1'></td>"
                f"<td>2026-11-28 15:00:00</td><td>System</td>"
                f"<td><a href='indexInternal.es?action=internalMessages&amp;type=fleet&amp;read={sid}'>"
                f"#PP [02:380:12] transport report</a></td></tr>"
            )
        for sid in recycle_ids:
            if sid in deleted_ids:
                continue
            exp = (
                "<div class='si-expanded-body' data-si-expanded='1'>"
                "Your fleet (5 Recycler) from planet Hub [02:380:12] reached Spacia [02:380:01] "
                "and processed 10.000 Pig iron, 5.000 Metal, 0 Kryptonite, 0 Spice.</div>"
                if sid in expanded_ids
                else ""
            )
            rows.append(
                f"<tr><td><input type='checkbox' name='check_{sid}' value='1'></td>"
                f"<td>2026-11-28 15:05:00</td><td>System</td>"
                f"<td><a href='indexInternal.es?action=internalMessages&amp;type=fleet&amp;read={sid}'>"
                f"Space rubble [02:380:01] recycling report</a>{exp}</td></tr>"
            )
        return (
            "<html><body><form name='messages'>"
            "<input type='checkbox' name='checkTop' value='1' class='js-msg-all-top'>"
            f"<table>{''.join(rows)}</table>"
            "<select name='todo_top'><option value='DELETED'>Delete</option></select>"
            "<input type='submit' name='todoTopGo' value='Proceed'></form></body></html>"
        )

    class _NextVisitDeleteClient:
        driver = None
        last_expand_fetch_count = 0
        last_delete_single_clicks = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()
        last_message_ui_warnings: tuple[str, ...] = ()

        def open_messages(self, folder: str = "", **_kw: object) -> str:
            assert folder == "fleet"
            mono[0] += 2.0
            return _render_fleet()

        def expand_collapsed_messages_on_page(
            self,
            *,
            max_fetches: int = 4,
            known_server_msg_ids: object = (),
            **_kw: object,
        ) -> str | None:
            known = {str(x) for x in (known_server_msg_ids or ())}
            cands = [
                sid for sid in recycle_ids if sid not in deleted_ids and sid not in expanded_ids and sid not in known
            ][:max_fetches]
            expanded_ids.update(cands)
            self.last_expand_fetch_count = len(cands)
            ops.append(("expand", len(cands), False))
            # Slow WebDriver expansion consumes remaining 18s budget before post-expand delete!
            mono[0] += 17.0
            return _render_fleet() if cands else None

        def delete_messages_on_current_page(
            self,
            server_msg_ids: list[str] = (),  # type: ignore[assignment]
            *,
            all_on_page_persisted: bool = False,
            max_checkbox_clicks: int = 20,
            **_kw: object,
        ) -> tuple[bool, str]:
            chosen = list(server_msg_ids) if all_on_page_persisted else list(server_msg_ids)[:max_checkbox_clicks]
            assert "9905" not in chosen or all_on_page_persisted
            deleted_ids.update(chosen)
            self.last_delete_single_clicks = 0 if all_on_page_persisted else len(chosen)
            self.last_deleted_server_msg_ids = tuple(chosen)
            ops.append(("delete", len(chosen), bool(all_on_page_persisted)))
            mono[0] += 1.5
            return True, _render_fleet()

    cli = _NextVisitDeleteClient()
    bridge = _make_bridge(tmp_path, cli)
    try:
        with patch("time.monotonic", side_effect=lambda: mono[0]):
            # Visit 1: 4 expands expire the 18s budget -> persists 4 recycles + 21 transports, 0 deletes yet.
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _state_with(unread={"fleet": 26, "total": 26}),
            )
            assert [op[0] for op in ops] == ["expand"]
            assert deleted_ids == set()
            assert bridge.ctx.db is not None
            saved_rec = {str(r.get("server_msg_id")) for r in bridge.ctx.db.get_recycle_reports(limit=20)}
            assert {"9901", "9902", "9903", "9904"}.issubset(saved_rec) and "9905" not in saved_rec

            # Visit 2: NEXT visit deletes 20 known IDs FIRST before spending time on the remaining unexpanded `9905`!
            ops.clear()
            mono[0] += 3700.0
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _state_with(unread={"fleet": 26, "total": 26}),
            )
            assert ops[0] == ("delete", 20, False)
            assert ops[1] == ("expand", 1, False)
            assert len(deleted_ids) == 20 and "9905" not in deleted_ids
            saved_rec2 = {str(r.get("server_msg_id")) for r in bridge.ctx.db.get_recycle_reports(limit=20)}
            assert "9905" in saved_rec2

            # Visit 3: Remaining 6 messages are now ALL in `known_ids` -> pre-expand delete clears all 6 via checkTop!
            ops.clear()
            mono[0] += 3700.0
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _state_with(unread={"fleet": 6, "total": 6}),
            )
            assert ops == [("delete", 6, True), ("expand", 0, False)]
            assert len(deleted_ids) == 26
    finally:
        bridge.close()


def test_next_visit_predelete_all_known_unblocks_page2_recycle_in_same_visit(tmp_path: Path) -> None:
    """When Page 1 holds all `known_ids`, pre-delete clears Page 1 via `checkTop` so Page 2 expands right away."""
    mono = [60_000.0]
    ops: list[tuple[str, list[str], bool]] = []
    on_page1 = [True]
    p2_expanded = [False]

    def _html() -> str:
        if on_page1[0]:
            rows = "".join(
                f"<tr><td><input type='checkbox' name='check_{7100 + i}' value='1'></td>"
                f"<td>2026-11-28 16:00:0{i}</td><td>System</td>"
                f"<td>#PP [02:380:12] transport report</td></tr>"
                for i in range(10)
            )
        else:
            exp = (
                "<div class='si-expanded-body' data-si-expanded='1'>"
                "Your fleet (860 Recycler) from planet Hub [02:380:12] reached Spacia [02:380:09] "
                "and processed 2.000.000 Pig iron, 1.500.000 Metal, 500.000 Kryptonite, 100.000 Spice.</div>"
                if p2_expanded[0]
                else ""
            )
            rows = (
                "<tr><td><input type='checkbox' name='check_7201' value='1'></td>"
                "<td>2026-11-28 15:40:00</td><td>System</td>"
                f"<td><a href='indexInternal.es?action=internalMessages&amp;type=fleet&amp;read=7201'>"
                f"Space rubble [02:380:09] recycling report</a>{exp}</td></tr>"
            )
        return f"<html><body><form name='messages'><table>{rows}</table></form></body></html>"

    class _PagedClient:
        driver = None
        last_expand_fetch_count = 0
        last_delete_single_clicks = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()
        last_message_ui_warnings: tuple[str, ...] = ()

        def open_messages(self, folder: str = "", **_kw: object) -> str:
            assert folder == "fleet"
            mono[0] += 1.0
            return _html()

        def expand_collapsed_messages_on_page(self, **_kw: object) -> str | None:
            if on_page1[0] or p2_expanded[0]:
                self.last_expand_fetch_count = 0
                return None
            p2_expanded[0] = True
            self.last_expand_fetch_count = 1
            ops.append(("expand", ["7201"], False))
            mono[0] += 2.0
            return _html()

        def delete_messages_on_current_page(
            self,
            server_msg_ids: list[str] = (),  # type: ignore[assignment]
            *,
            all_on_page_persisted: bool = False,
            **_kw: object,
        ) -> tuple[bool, str]:
            ops.append(("delete", list(server_msg_ids), bool(all_on_page_persisted)))
            if on_page1[0]:
                on_page1[0] = False
                self.last_deleted_server_msg_ids = tuple(server_msg_ids)
                return True, _html()
            return False, _html()

    cli = _PagedClient()
    bridge = _make_bridge(tmp_path, cli)
    try:
        assert bridge.ctx.db is not None
        seed_msgs = parse_inbox_messages_html(_html(), folder_type="fleet")
        bridge.ctx.db.record_game_messages(seed_msgs)
        with patch("time.monotonic", side_effect=lambda: mono[0]):
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _state_with(unread={"fleet": 11, "total": 11}),
            )
            assert ops[0] == ("delete", [f"710{i}" for i in range(10)], True)
            assert ops[1] == ("expand", ["7201"], False)
            rec = bridge.ctx.db.get_recycle_reports(limit=10)
            assert any(str(r.get("server_msg_id")) == "7201" and r.get("recycler_count") == 860 for r in rec)
    finally:
        bridge.close()
