"""Hermetic unit & regression tests for per-tick message deletion fix and daily `inbox_sweep`."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import time
from unittest.mock import patch

import pytest

from backend.core.config import StrategyConfig
from backend.core.inbox_sweep import (
    INBOX_SWEEP_EVENT_KIND,
    INBOX_SWEEP_PRE_WAVE_BLOCK_SECONDS,
    INBOX_SWEEP_SLICE_MAX_SECONDS,
    is_in_pre_wave_window,
)
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    QueueJob,
    Resources,
)
from backend.core.wave_predict import RECENT_HOSTILE_ALERT_EVENTS_META_KEY
from backend.db.config_store import save_strategy_config
from backend.parsing import (
    InboxMessage,
    parse_inbox_messages_html,
    parse_inbox_pager_info,
)
from backend.runtime.bridge import GameApiBridge
from backend.session.auth import AntiBotChallengeError
from scripts import mission_scoreboard as ms_mod

_BASE_TS: float = 1_795_881_600.0  # 2026-11-26 16:00:00 UTC


def _make_bridge(
    tmp_path: Path,
    client: object | None = None,
    *,
    allow_research: bool = False,
    inbox_sweep_hour_utc: int = 15,
    inbox_sweep_delete_personal: bool = False,
    gate_probation_minutes: int = 0,
) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(
        StrategyConfig(
            planner_mode="priority",
            max_planets=2,
            allow_research=allow_research,
            allow_shipyard=False,
            inbox_sweep_hour_utc=inbox_sweep_hour_utc,
            inbox_sweep_delete_personal=inbox_sweep_delete_personal,
            gate_probation_minutes=gate_probation_minutes,
        ),
        cfg_path,
    )
    with patch("time.time", return_value=time.time() - 720.0):
        return GameApiBridge(
            client_factory=lambda _port: client,  # type: ignore[arg-type,return-value]
            config_path=cfg_path,
            db_path=tmp_path / "state.db",
            log_dir=None,
        )


def _sample_state(
    *,
    ts: float = _BASE_TS,
    unread: dict[str, int] | None = None,
    queues: tuple[QueueJob, ...] = (),
    fleet_alerts: tuple[FleetAlert, ...] = (),
    raid_stats: dict[str, object] | None = None,
    buildings: dict[int, int] | None = None,
) -> GameState:
    planet = PlanetState(
        planet_id=101,
        coords="02:380:12",
        name="Hub",
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=250,
        buildings=dict(buildings or {1: 10, 8: 5}),
        resources=Resources(200_000, 200_000, 100_000, 50_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(produced=600, used=150),
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=ts,
        planets=(planet,),
        active_planet_id=101,
        active_queues=queues,
        fleet_alerts=fleet_alerts,
        unread_messages=dict(unread or {}),
        raid_stats=dict(raid_stats or {}),
    )


def _folder_bar_html(counts: dict[str, tuple[int, int]]) -> str:
    divs = []
    for ft in ("normal", "alliance", "spio", "battle", "fleet", "admin"):
        u, tot = counts.get(ft, (0, 0))
        divs.append(f'<div class="info" id="msg-{ft}"><span class="counter">{u} / {tot}</span></div>')
    return "".join(divs)


def _render_folder_html(
    *,
    folder: str,
    rows: list[dict[str, object]],
    counts: dict[str, tuple[int, int]],
    start: int = 0,
    page_size: int = 25,
    total_in_folder: int | None = None,
    include_pager: bool = True,
) -> str:
    tot = total_in_folder if total_in_folder is not None else counts.get(folder, (0, len(rows)))[1]
    pager_links = []
    if include_pager and tot > page_size:
        for off in range(0, tot, page_size):
            if off == start:
                pager_links.append(f"<strong>{(off // page_size) + 1}</strong>")
            else:
                pager_links.append(
                    f'<a href="indexInternal.es?action=internalMessages&amp;type={folder}&amp;start={off}&amp;sid=SECRET999">'
                    f"{(off // page_size) + 1}</a>"
                )
    pager_inner = " ".join(pager_links)
    size_opts = "".join(
        f'<option value="{sz}"{" selected" if sz == page_size else ""}>{sz}</option>' for sz in (10, 25, 50, 75, 100)
    )
    tr_html = []
    for r in rows:
        sid = str(r["sid"])
        sender = str(r.get("sender", "System"))
        subj = str(r.get("subject", "Notice"))
        body = str(r.get("body", ""))
        expanded = bool(r.get("expanded", False))
        needs_read = bool(r.get("needs_read", False))
        dt_str = str(r.get("dt", "2026-11-29 14:00:00"))
        if expanded:
            cell = f"{subj}<div class='si-expanded-body' data-si-expanded='1'>{body}</div>"
        elif needs_read:
            cell = (
                f"<a class='bau' href='indexInternal.es?action=internalMessages&amp;type={folder}"
                f"&amp;read={sid}&amp;sid=SECRET999'>{subj}</a>"
            )
        else:
            cell = f"{subj} {body}".strip()
        tr_html.append(
            f"<tr class='hover-ui'>"
            f"<td><input type='checkbox' name='check_{sid}' value='1'></td>"
            f"<td>{dt_str}</td><td>{sender}</td><td>{cell}</td>"
            f"</tr>"
        )
    return (
        f"<html><body>{_folder_bar_html(counts)}"
        f"<form name='messages' action='indexInternal.es?action=internalMessages&amp;type={folder}&amp;start={start}&amp;sid=SECRET999' method='POST'>"
        f"<div class='msg-top'>"
        f"<input type='checkbox' name='checkTop' value='1' class='js-msg-all-top'>"
        f"<select name='todo_top'><option value='DELETED'>Delete</option>"
        f"<option value='ALLDELETED'>Delete all messages</option></select>"
        f"<select>{size_opts}</select>"
        f"<span class='msg-top__pager'>{pager_inner}</span>"
        f"</div>"
        f"<table>{''.join(tr_html)}</table>"
        f"<div class='msg-bot__pager'>{pager_inner}</div>"
        f"</form></body></html>"
    )


def test_per_tick_deletes_fleet_returns_beside_known_collapsed_recycle_reports(tmp_path: Path) -> None:
    """Defect 1 regression: already-known collapsed `recycle_report`s must not stall post-ingest delete of `fleet_return`."""
    rows_state = [
        {
            "sid": "8801",
            "subject": "Space rubble [02:380:09] recycling report",
            "body": "Your fleet (500 Recycler) from planet Hub [02:380:12] reached Spacia [02:380:09] and processed 100.000 Pig iron, 100.000 Metal, 0 Kryptonite, 0 Spice.",
            "needs_read": True,
            "expanded": False,
        },
        {
            "sid": "8802",
            "subject": "#Hub [02:380:12] fleet return",
            "body": "Returning from [02:380:05] with 50.000 Pig iron.",
            "needs_read": False,
            "expanded": False,
        },
        {
            "sid": "8803",
            "subject": "#Hub [02:380:12] transport report",
            "body": "Delivered 25.000 Metal.",
            "needs_read": False,
            "expanded": False,
        },
    ]
    keep_sid_in_post = [False]
    delete_calls: list[tuple[list[str], bool]] = []

    class _PerTickClient:
        driver = None
        last_expand_fetch_count = 0
        last_delete_single_clicks = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()
        last_message_ui_warnings: tuple[str, ...] = ()

        def _render(self) -> str:
            return _render_folder_html(
                folder="fleet",
                rows=rows_state,
                counts={"fleet": (len(rows_state), len(rows_state))},
            )

        def open_messages(self, folder: str = "", **_kw: object) -> str:
            assert folder == "fleet"
            return self._render()

        def expand_collapsed_messages_on_page(self, **_kw: object) -> str | None:
            # Known recycle_report `8801` is skipped by plan_message_expansions -> returns None, leaving `8801` collapsed.
            self.last_expand_fetch_count = 0
            return None

        def delete_messages_on_current_page(
            self,
            server_msg_ids: list[str] = (),  # type: ignore[assignment]
            *,
            all_on_page_persisted: bool = False,
            **_kw: object,
        ) -> tuple[bool, str]:
            delete_calls.append((list(server_msg_ids), bool(all_on_page_persisted)))
            chosen = set(server_msg_ids)
            if keep_sid_in_post[0]:
                chosen.discard("8802")  # Simulate server failing to delete `8802`
            rows_state[:] = [r for r in rows_state if str(r["sid"]) not in chosen]
            self.last_deleted_server_msg_ids = tuple(server_msg_ids)
            return True, self._render()

    cli = _PerTickClient()
    bridge = _make_bridge(tmp_path, cli)
    try:
        assert bridge.ctx.db is not None
        # Seed `8801` already stored in DB as a complete recycle_report (`deleted_in_game=0`)
        bridge.ctx.db.record_game_messages(
            [
                InboxMessage(
                    msg_uid="id:8801",
                    server_msg_id="8801",
                    folder_type="fleet",
                    category="recycle_report",
                    sender="System",
                    subject="Space rubble [02:380:09] recycling report",
                    msg_date_text="2026-11-29 14:00:00",
                    coords="02:380:09",
                    body_text="Your fleet (500 Recycler) processed 100.000 Pig iron, 100.000 Metal.",
                    raw_html="<div class='si-expanded-body'>full</div>",
                    parsed_data={
                        "coords": "02:380:09",
                        "harvested": {"pig_iron": 100_000, "metal": 100_000, "kryptonite": 0, "spice": 0},
                        "recycler_count": 500,
                        "full_body": True,
                    },
                    body_complete=True,
                )
            ]
        )

        # With `force_delete` (or >=10 rows / 30m batch window), `8801` (already-known collapsed recycle)
        # + `8802, 8803` are persisted & deleted without stalling on known-collapsed `8801`!
        keep_sid_in_post[0] = True
        page_html = cli._render()
        _reps, _ing, del_ok, _post = bridge.intel_sync.ingest_and_delete_page_messages(
            cli,  # type: ignore[arg-type]
            page_html,
            folder_type="fleet",
            own_coords={"02:380:12"},
        )
        assert del_ok is True
        # Pre-delete removed `8801`; post-ingest removed remaining rows when `row_count >= 10` or `_NoPreDelClient` skips pre-delete.
        stored_pre = {
            str(r["server_msg_id"]): int(r["deleted_in_game"])
            for r in bridge.ctx.db.get_game_messages(folder_type="fleet", limit=20)
        }
        assert stored_pre["8801"] == 1
        assert stored_pre["8802"] == 0  # `8802` & `8803` stayed queued under <10 row batching after pre-delete

        # Now prove the Nov 29-30 regression fix directly: when known collapsed `8801` remains into post-ingest delete
        # alongside NEW `8804`, post-ingest delete STILL fires (`all_on_page_persisted=True`) and `keep_sid_in_post`
        # keeps `8804` at `deleted_in_game=0` while marking absent `8801` as `1`!
        rows_state[:] = [
            {
                "sid": "8801",
                "subject": "Space rubble [02:380:09] recycling report",
                "body": "",
                "needs_read": True,
                "expanded": False,
            },
            {
                "sid": "8804",
                "subject": "#Hub [02:380:12] fleet return",
                "body": "Returning from [02:380:07] with 75.000 Pig iron.",
                "needs_read": False,
                "expanded": False,
            },
        ]
        cli2_delete_calls: list[tuple[list[str], bool]] = []

        class _NoPreDelClient(_PerTickClient):
            def delete_messages_on_current_page(
                self,
                server_msg_ids: list[str] = (),  # type: ignore[assignment]
                *,
                all_on_page_persisted: bool = False,
                **_kw: object,
            ) -> tuple[bool, str]:
                if not all_on_page_persisted:
                    return False, self._render()
                cli2_delete_calls.append((list(server_msg_ids), bool(all_on_page_persisted)))
                chosen = set(server_msg_ids) - {"8804"}  # Simulate `8804` remaining in reloaded page!
                rows_state[:] = [r for r in rows_state if str(r["sid"]) not in chosen]
                return True, self._render()

        _r2, _i2, del_ok2, _p2 = bridge.intel_sync.ingest_and_delete_page_messages(
            _NoPreDelClient(),  # type: ignore[arg-type]
            _render_folder_html(folder="fleet", rows=rows_state, counts={"fleet": (2, 2)}),
            folder_type="fleet",
            own_coords={"02:380:12"},
            force_delete=True,
        )
        assert del_ok2 is True
        assert len(cli2_delete_calls) == 1
        assert cli2_delete_calls[0][1] is True
        assert set(cli2_delete_calls[0][0]) == {"8801", "8804"}
        stored2 = {
            str(r["server_msg_id"]): int(r["deleted_in_game"])
            for r in bridge.ctx.db.get_game_messages(folder_type="fleet", limit=20)
        }
        assert stored2["8801"] == 1
        assert stored2["8804"] == 0
    finally:
        bridge.close()


def test_list_complete_ids_prioritizes_undeleted_backlog_over_deleted_rows(tmp_path: Path) -> None:
    """`list_complete_server_msg_ids(limit=500)` must prioritize `deleted_in_game=0` ahead of newer deleted rows."""
    bridge = _make_bridge(tmp_path)
    try:
        assert bridge.ctx.db is not None
        # Seed old undeleted row first
        bridge.ctx.db.record_game_messages(
            [
                InboxMessage(
                    msg_uid="id:1001",
                    server_msg_id="1001",
                    folder_type="fleet",
                    category="fleet_return",
                    sender="System",
                    subject="#Hub [02:380:12] fleet return",
                    msg_date_text="2026-11-27 07:18:00",
                    coords="02:380:12",
                    body_text="Fleet returned.",
                    body_complete=True,
                )
            ],
            ts=_BASE_TS - 10_000.0,
        )
        # Flood DB with 550 newer already-deleted rows
        newer = [
            InboxMessage(
                msg_uid=f"id:{2000 + i}",
                server_msg_id=f"{2000 + i}",
                folder_type="fleet",
                category="fleet_return",
                sender="System",
                subject="#Hub [02:380:12] fleet return",
                msg_date_text="2026-11-29 12:00:00",
                coords="02:380:12",
                body_text="Fleet returned.",
                body_complete=True,
            )
            for i in range(550)
        ]
        uids, _ = bridge.ctx.db.record_game_messages(newer, ts=_BASE_TS)
        bridge.ctx.db.mark_game_messages_deleted(uids, ts=_BASE_TS + 1.0)

        known = bridge.ctx.db.get_known_complete_server_msg_ids(folder_type="fleet", limit=500)
        assert "1001" in known
        assert len(known) == 500
    finally:
        bridge.close()


def test_inbox_pager_parser_multi_page_and_page_size_select() -> None:
    """`parse_inbox_pager_info` extracts `start=` offsets, page-size select, next offset, and scrubs `sid=`."""
    rows = [{"sid": f"400{i}", "subject": "#Hub [02:380:12] fleet return"} for i in range(100)]
    html = _render_folder_html(
        folder="fleet",
        rows=rows,
        counts={"fleet": (249, 250)},
        start=0,
        page_size=100,
        total_in_folder=250,
    )
    info = parse_inbox_pager_info(html, folder_type="fleet", default_start=0)
    assert info.current_start == 0
    assert info.selected_page_size == 100
    assert info.page_size_options == (10, 25, 50, 75, 100)
    assert info.pager_offsets == (100, 200)
    assert info.next_start == 100
    assert info.visible_rows == 100
    assert info.total_count == 250
    assert info.unread_count == 249
    assert "SECRET999" not in info.pager_html
    assert "SECRET999" not in info.next_href
    assert "ALLDELETED" not in info.pager_html


def test_inbox_sweep_multi_page_rereads_before_delete_and_confirms_absence(tmp_path: Path) -> None:
    """Sweep walks 2+ pages per folder, expands collapsed rows, re-reads before delete, never deletes unstored rows, and keeps DB append-only."""
    p_rows: dict[str, list[dict[str, object]]] = {
        "spio": [],
        "battle": [
            {
                "sid": "5001",
                "subject": "Combat [02:380:09]",
                "body": "Attacker Lost: 0 Defender Destroyed 1.000 Looted Pig iron 5.000 Metal 4.000",
                "needs_read": True,
                "expanded": False,
            }
        ],
        "fleet": [
            {
                "sid": "6001",
                "subject": "Space rubble [02:380:09] recycling report",
                "body": "Your fleet (400 Recycler) from planet Hub [02:380:12] reached Spacia [02:380:09] and processed 800.000 Pig iron, 700.000 Metal, 0 Kryptonite, 0 Spice.",
                "needs_read": True,
                "expanded": False,
            },
            {
                "sid": "6002",
                "subject": "#Hub [02:380:12] fleet return",
                "body": "Returning from [02:380:09].",
            },
            {
                "sid": "6003",
                "subject": "#Hub [02:380:12] fleet return",
                "body": "Returning from [02:380:08].",
            },
        ],
        "normal": [],
        "alliance": [],
        "admin": [],
    }
    page_size = [2]  # Force multi-page pagination in `fleet` (3 rows -> 2 pages: start=0 has 2, start=2 has 1)
    open_log: list[tuple[str, int]] = []
    delete_log: list[tuple[list[str], bool]] = []
    injected_late_fleet = [False]

    class _MultiPageSweepClient:
        driver = None
        last_expand_fetch_count = 0
        last_delete_single_clicks = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()
        last_message_ui_warnings: tuple[str, ...] = ()

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def _counts(self) -> dict[str, tuple[int, int]]:
            return {k: (len(v), len(v)) for k, v in p_rows.items()}

        def open_messages(self, msg_type: str = "", *, start: int | None = None, **_kw: object) -> str:
            folder = msg_type or "inbox"
            off = int(start or 0)
            open_log.append((folder, off))
            rows = p_rows.get(folder, [])
            slc = rows[off : off + page_size[0]]
            return _render_folder_html(
                folder=folder,
                rows=slc,
                counts=self._counts(),
                start=off,
                page_size=page_size[0],
                total_in_folder=len(rows),
            )

        def read_page_frames(self, *, frame: str = "F_Hauptframe", include_html: bool = True) -> object:
            folder, off = open_log[-1]
            # Simulate a brand-new fleet_return `6999` appearing in the open live DOM before delete!
            if folder == "fleet" and off == 0 and not injected_late_fleet[0]:
                injected_late_fleet[0] = True
                p_rows["fleet"].insert(
                    0,
                    {"sid": "6999", "subject": "#Hub [02:380:12] fleet return", "body": "Fresh late arrival"},
                )
            rows = p_rows.get(folder, [])
            slc = rows[off : off + page_size[0]]
            html_now = _render_folder_html(
                folder=folder,
                rows=slc,
                counts=self._counts(),
                start=off,
                page_size=page_size[0],
                total_in_folder=len(rows),
            )
            return type("_FrameSnap", (), {"selected_html": html_now, "frame": frame, "include_html": include_html})()

        def expand_collapsed_messages_on_page(self, *, folder_type: str = "", **_kw: object) -> str | None:
            rows = p_rows.get(folder_type, [])
            changed = 0
            for r in rows[: page_size[0]]:
                if r.get("needs_read") and not r.get("expanded"):
                    r["expanded"] = True
                    changed += 1
            self.last_expand_fetch_count = changed
            if not changed:
                return None
            return _render_folder_html(
                folder=folder_type,
                rows=rows[: page_size[0]],
                counts=self._counts(),
                start=0,
                page_size=page_size[0],
                total_in_folder=len(rows),
            )

        def delete_messages_on_current_page(
            self,
            server_msg_ids: Sequence[str] = (),
            *,
            all_on_page_persisted: bool = False,
            **_kw: object,
        ) -> tuple[bool, str]:
            folder = open_log[-1][0]
            off = open_log[-1][1]
            rows = p_rows.get(folder, [])
            page_ids = {str(r["sid"]) for r in rows[off : off + page_size[0]]}
            chosen = page_ids if all_on_page_persisted else (set(server_msg_ids) & page_ids)
            delete_log.append((sorted(chosen), bool(all_on_page_persisted)))
            p_rows[folder] = [r for r in rows if str(r["sid"]) not in chosen]
            self.last_deleted_server_msg_ids = tuple(sorted(chosen))
            new_rows = p_rows[folder][off : off + page_size[0]]
            return True, _render_folder_html(
                folder=folder,
                rows=new_rows,
                counts=self._counts(),
                start=off,
                page_size=page_size[0],
                total_in_folder=len(p_rows[folder]),
            )

    cli = _MultiPageSweepClient()
    cli.driver = object()  # type: ignore[assignment]
    bridge = _make_bridge(tmp_path, cli)
    try:
        mono = [100.0]
        res = bridge.intel_sync.inbox_sweep_locked(
            cli,  # type: ignore[arg-type]
            _sample_state(),
            dry_run=False,
            clock_fn=lambda: mono[0],
            wall_clock_fn=lambda: _BASE_TS,
        )
        assert res["ok"] is True
        for step in range(8):
            if res["completed"]:
                break
            res = bridge.intel_sync.inbox_sweep_locked(
                cli,  # type: ignore[arg-type]
                _sample_state(),
                dry_run=False,
                clock_fn=lambda: mono[0],
                wall_clock_fn=lambda s=step: _BASE_TS + (s + 1) * 5.0,
            )
        assert res["completed"] is True
        assert res["left"] == 0
        # Live DOM check spotted late unseen `6999` and prevented Select-All on that first fleet delete!
        assert any((ids == ["6001"] or "6999" not in ids) and all_p is False for ids, all_p in delete_log)
        # Subsequent fleet page passes emptied ALL 4 fleet messages (`6001, 6002, 6003, 6999`) + `battle` (`5001`)!
        assert p_rows["fleet"] == []
        assert p_rows["battle"] == []
        assert bridge.ctx.db is not None
        # Every stored row has deleted_in_game=1 and ZERO rows were removed from game_messages (append-only)!
        fleet_db = bridge.ctx.db.get_game_messages(folder_type="fleet", limit=50)
        assert {str(r["server_msg_id"]) for r in fleet_db} == {"6001", "6002", "6003", "6999"}
        assert all(int(r["deleted_in_game"]) == 1 for r in fleet_db)
        battle_db = bridge.ctx.db.get_game_messages(folder_type="battle", limit=50)
        assert [str(r["server_msg_id"]) for r in battle_db] == ["5001"]
        assert int(battle_db[0]["deleted_in_game"]) == 1
        # Zero redundant re-reads (`spio` had 1 initial check before header cached, plus 1 open per deleted page)!
        assert len(delete_log) == 4
        assert open_log.count(("battle", 0)) == 1
        assert len(open_log) == 1 + len(delete_log)
    finally:
        bridge.close()


def test_inbox_sweep_personal_alliance_admin_notifications_and_delete_flag(tmp_path: Path) -> None:
    """`normal`, `alliance`, `admin`: stored + 1 bell each (`admin` warning, others info, 300-char preview); kept in-game by default."""
    long_admin_body = "Important staff notice: " + ("A" * 340) + " TAIL_OVER_300"
    p_rows: dict[str, list[dict[str, object]]] = {
        "spio": [],
        "battle": [],
        "fleet": [],
        "normal": [
            {
                "sid": "7101",
                "sender": "AllyFriend",
                "subject": "Hi there",
                "body": "Need crystal trade?",
                "needs_read": True,
                "expanded": False,
            }
        ],
        "alliance": [
            {
                "sid": "7201",
                "sender": "Leader",
                "subject": "Alliance op",
                "body": "Rally at 20:00 UTC.",
                "needs_read": True,
                "expanded": False,
            }
        ],
        "admin": [
            {
                "sid": "7301",
                "sender": "Admin",
                "subject": "Event Update",
                "body": long_admin_body,
                "needs_read": True,
                "expanded": False,
            }
        ],
    }
    delete_folders: list[str] = []

    class _PersonalClient:
        driver = None
        last_expand_fetch_count = 0
        last_delete_single_clicks = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()
        last_message_ui_warnings: tuple[str, ...] = ()

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def _counts(self) -> dict[str, tuple[int, int]]:
            return {k: (len(v), len(v)) for k, v in p_rows.items()}

        def open_messages(self, msg_type: str = "", *, start: int | None = None, **_kw: object) -> str:
            folder = msg_type or "inbox"
            self._cur_folder = folder
            rows = p_rows.get(folder, [])
            off = int(start or 0)
            return _render_folder_html(folder=folder, rows=rows[off : off + 25], counts=self._counts(), start=off)

        def expand_collapsed_messages_on_page(self, *, folder_type: str = "", **_kw: object) -> str | None:
            rows = p_rows.get(folder_type, [])
            changed = 0
            for r in rows:
                if r.get("needs_read") and not r.get("expanded"):
                    r["expanded"] = True
                    changed += 1
            self.last_expand_fetch_count = changed
            if not changed:
                return None
            return _render_folder_html(folder=folder_type, rows=rows, counts=self._counts())

        def delete_messages_on_current_page(
            self, server_msg_ids: Sequence[str] = (), **_kw: object
        ) -> tuple[bool, str]:
            delete_folders.append(self._cur_folder)
            p_rows[self._cur_folder] = [r for r in p_rows[self._cur_folder] if str(r["sid"]) not in set(server_msg_ids)]
            return True, _render_folder_html(
                folder=self._cur_folder, rows=p_rows[self._cur_folder], counts=self._counts()
            )

    cli = _PersonalClient()
    bridge = _make_bridge(tmp_path, cli, inbox_sweep_delete_personal=False)
    try:
        res1: dict[str, object] = {"completed": False}
        for step in range(5):
            res1 = bridge.intel_sync.inbox_sweep_locked(
                cli, _sample_state(), dry_run=False, wall_clock_fn=lambda s=step: _BASE_TS + s * 5.0
            )  # type: ignore[arg-type]
            if res1["completed"]:
                break
        assert res1["completed"] is True
        assert delete_folders == []  # Default False: normal/alliance/admin kept in game!
        assert len(p_rows["normal"]) == 1 and len(p_rows["alliance"]) == 1 and len(p_rows["admin"]) == 1
        assert bridge.ctx.db is not None
        bells = bridge.ctx.db.get_notifications(categories=["inbox_message"], limit=20)
        assert len(bells) == 3
        by_folder = {str((b.get("details") or {}).get("folder_type")): b for b in bells}
        assert by_folder["admin"]["severity"] == "warning"
        assert all(bool(b["requires_action"]) is False for b in bells)
        assert by_folder["normal"]["severity"] == "info"
        assert by_folder["alliance"]["severity"] == "info"
        assert "Admin" in str(by_folder["admin"]["message"])
        assert "Event Update" in str(by_folder["admin"]["message"])
        assert "TAIL_OVER_300" not in str(by_folder["admin"]["message"])
        assert len(str((by_folder["admin"].get("details") or {}).get("body_preview") or "")) == 300

        # Re-running does NOT emit duplicate bell notifications!
        for step in range(5):
            r_dup = bridge.intel_sync.inbox_sweep_locked(
                cli, _sample_state(), dry_run=False, wall_clock_fn=lambda s=step: _BASE_TS + 60.0 + s * 5.0
            )  # type: ignore[arg-type]
            if r_dup["completed"]:
                break
        assert len(bridge.ctx.db.get_notifications(categories=["inbox_message"], limit=20)) == 3

        # With inbox_sweep_delete_personal=True, they are deleted after storage & confirmation!
        bridge.ctx.strategy_config = StrategyConfig(inbox_sweep_delete_personal=True)
        res2: dict[str, object] = {"completed": False}
        for step in range(5):
            res2 = bridge.intel_sync.inbox_sweep_locked(
                cli, _sample_state(), dry_run=False, wall_clock_fn=lambda s=step: _BASE_TS + 120.0 + s * 5.0
            )  # type: ignore[arg-type]
            if res2["completed"]:
                break
        assert res2["completed"] is True
        assert set(delete_folders) == {"normal", "alliance", "admin"}
        assert p_rows["normal"] == [] and p_rows["alliance"] == [] and p_rows["admin"] == []
    finally:
        bridge.close()


def test_inbox_sweep_resumable_slices_event_dry_run_and_scoreboard(tmp_path: Path) -> None:
    """Slices pause under `<=18s`, resume seamlessly, emit 1 `inbox_sweep_done` event, render in scoreboard, and support `dry_run`."""
    p_rows: dict[str, list[dict[str, object]]] = {
        "spio": [{"sid": "101", "subject": "Spy [02:380:04]", "body": "Pig iron: 10000 Metal: 10000"}],
        "battle": [],
        "fleet": [
            {"sid": f"20{i}", "subject": "#Hub [02:380:12] fleet return", "body": f"Return {i}"} for i in range(4)
        ],
        "normal": [],
        "alliance": [],
        "admin": [],
    }
    clock = [100.0]

    class _SliceClient:
        driver = None
        last_expand_fetch_count = 0
        last_delete_single_clicks = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()
        last_message_ui_warnings: tuple[str, ...] = ()

        def __enter__(self) -> _SliceClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def open_messages(self, msg_type: str = "", *, start: int | None = None, **_kw: object) -> str:
            folder = msg_type or "inbox"
            self._cur = folder
            clock[0] += 6.0  # Empties 1 folder per slice (~12s) and hits 18s slice budget cleanly!
            off = int(start or 0)
            counts = {k: (len(v), len(v)) for k, v in p_rows.items()}
            return _render_folder_html(
                folder=folder,
                rows=p_rows[folder][off : off + 25],
                counts=counts,
                start=off,
                total_in_folder=len(p_rows[folder]),
            )

        def expand_collapsed_messages_on_page(self, **_kw: object) -> str | None:
            return None

        def delete_messages_on_current_page(
            self, server_msg_ids: Sequence[str] = (), **_kw: object
        ) -> tuple[bool, str]:
            p_rows[self._cur] = [r for r in p_rows[self._cur] if str(r["sid"]) not in set(server_msg_ids)]
            counts = {k: (len(v), len(v)) for k, v in p_rows.items()}
            return True, _render_folder_html(folder=self._cur, rows=p_rows[self._cur], counts=counts)

    cli = _SliceClient()
    bridge = _make_bridge(tmp_path, cli)
    try:
        # 1) dry_run returns pager_html & page_size_options with ZERO deletes!
        with patch.object(bridge.ctx, "is_browser_port_open", return_value=True):
            dry = bridge.handle_command({"command": "inbox_sweep", "dry_run": True})
        assert dry["ok"] is True and dry["dry_run"] is True
        assert dry["page_size_options"] == [10, 25, 50, 75, 100]
        assert len(p_rows["fleet"]) == 4 and len(p_rows["spio"]) == 1

        # 2) Live slice 1 stops under <=18s budget without emitting `inbox_sweep_done` yet
        s1 = bridge.intel_sync.inbox_sweep_locked(
            cli,
            _sample_state(),
            dry_run=False,
            clock_fn=lambda: clock[0],
            wall_clock_fn=lambda: _BASE_TS,  # type: ignore[arg-type]
        )
        assert s1["resumable"] is True and s1["completed"] is False
        assert bridge.ctx.db is not None
        assert bridge.ctx.db.get_runtime_events(kinds=(INBOX_SWEEP_EVENT_KIND,)) == []

        # Keep stepping slices until run completes
        final = s1
        for step in range(10):
            if final["completed"]:
                break
            final = bridge.intel_sync.inbox_sweep_locked(
                cli,  # type: ignore[arg-type]
                _sample_state(),
                dry_run=False,
                clock_fn=lambda: clock[0],
                wall_clock_fn=lambda s=step: _BASE_TS + 30.0 * (s + 1),
            )
        assert final["completed"] is True
        events = bridge.ctx.db.get_runtime_events(kinds=(INBOX_SWEEP_EVENT_KIND,))
        assert len(events) == 1
        det = events[0]["details"]
        assert det["pages"] == final["pages"]
        assert det["stored"] == final["stored"]
        assert det["deleted"] == final["deleted"]
        assert det["left"] == 0
        assert det["seconds"] > 0.0
        # Zero failure bells on clean success
        assert bridge.ctx.db.get_notifications(categories=["inbox_sweep"], limit=20) == []

        # Scoreboard formatting consumes the `inbox_sweep_done` row
        day = ms_mod.Period("2026-11-26", _BASE_TS - 16 * 3600.0, _BASE_TS + 8 * 3600.0)
        with patch.dict("os.environ", {}, clear=False):
            # Build scoreboard directly against the live test PG connection via gateway store session
            with bridge.ctx.db._store.session() as pg_sess:
                raw_conn = pg_sess.connection().connection
                sb = ms_mod.build_scoreboard(raw_conn, [day], until=day.end)
                rendered = ms_mod.format_scoreboard(sb)
        assert "inbox sweep" in rendered
        assert f"+{det['stored']} stored, {det['deleted']} deleted" in rendered
    finally:
        bridge.close()


def test_inbox_sweep_defers_for_antibot_probation_wave_and_priority_work(tmp_path: Path) -> None:
    """Defer on anti-bot gate, gate/boot probation, 12m pre-wave window, hostile watch, due research, and AntiBotChallengeError."""

    class _StubCli:
        driver = None
        last_expand_fetch_count = 0
        last_message_ui_warnings: tuple[str, ...] = ()

        def ensure_in_game(self, **_kw: object) -> None:
            raise AntiBotChallengeError("Turnstile")

    cli = _StubCli()
    bridge = _make_bridge(tmp_path, cli, allow_research=True, gate_probation_minutes=45)
    try:
        # 1) Gate / Anti-bot block
        bridge.ctx.bot_control["captcha_blocked"] = True
        r_cap = bridge.intel_sync.inbox_sweep_locked(cli, _sample_state(), wall_clock_fn=lambda: _BASE_TS)  # type: ignore[arg-type]
        assert r_cap["deferred"] is True and r_cap["reason"] == "antibot_gate"
        bridge.ctx.bot_control["captcha_blocked"] = False

        # 2) Gate probation block
        assert bridge.ctx.db is not None
        bridge.ctx.db.record_runtime_event("gate_cleared", source="test", message="cleared", ts=_BASE_TS - 300.0)
        r_prob = bridge.intel_sync.inbox_sweep_locked(cli, _sample_state(), wall_clock_fn=lambda: _BASE_TS)  # type: ignore[arg-type]
        assert r_prob["deferred"] is True and str(r_prob["reason"]).startswith("probation:")
        bridge.ctx.strategy_config = StrategyConfig(allow_research=True, gate_probation_minutes=0)

        # 3) 12-minute pre-wave window (`3600s` cadence from alert 50 min ago -> wave in 10 min <= 720s!)
        wave_near, delta_near = is_in_pre_wave_window(
            _sample_state(raid_stats={RECENT_HOSTILE_ALERT_EVENTS_META_KEY: [_BASE_TS - 3000.0]}),
            now_ts=_BASE_TS,
            block_seconds=INBOX_SWEEP_PRE_WAVE_BLOCK_SECONDS,
        )
        assert wave_near is True and delta_near == 600.0
        r_wave = bridge.intel_sync.inbox_sweep_locked(
            cli,  # type: ignore[arg-type]
            _sample_state(raid_stats={RECENT_HOSTILE_ALERT_EVENTS_META_KEY: [_BASE_TS - 3000.0]}),
            wall_clock_fn=lambda: _BASE_TS,
        )
        assert r_wave["deferred"] is True and r_wave["reason"] == "pre_wave_12m"

        # 4) Matured research queue defers cleanly (`due_research`)
        r_res = bridge.intel_sync.inbox_sweep_locked(
            cli,  # type: ignore[arg-type]
            _sample_state(
                queues=(
                    QueueJob(category="research", name="Mining tech", remaining_seconds=0, finish_ts=_BASE_TS - 5.0),
                )
            ),
            wall_clock_fn=lambda: _BASE_TS,
        )
        assert r_res["deferred"] is True and r_res["reason"] == "due_research"

        # 5) Active hostile attack defers cleanly
        r_att = bridge.intel_sync.inbox_sweep_locked(
            cli,  # type: ignore[arg-type]
            _sample_state(
                fleet_alerts=(
                    FleetAlert(
                        mission="attack",
                        summary="Incoming fleet",
                        target_coords="02:380:12",
                        remaining_seconds=600,
                        arrival_ts=_BASE_TS + 600.0,
                        hostile=True,
                    ),
                )
            ),
            wall_clock_fn=lambda: _BASE_TS,
        )
        assert r_att["deferred"] is True and r_att["reason"] == "hostile_alert"

        # 6) Clear preconditions: AntiBotChallengeError, RateLimitError, SpaceInvasionAuthError propagate
        # without emitting duplicate inbox_sweep bells; unexpected RuntimeError creates requires_action=False bell!
        from backend.runtime.bridge._inbox_sweep_ops import load_inbox_sweep_state
        from backend.session.auth import SpaceInvasionAuthError
        from backend.session.limiter import RateLimitError

        bridge.ctx.strategy_config = StrategyConfig(allow_research=False, gate_probation_minutes=0)
        with pytest.raises(AntiBotChallengeError):
            bridge.intel_sync.inbox_sweep_locked(cli, _sample_state(), wall_clock_fn=lambda: _BASE_TS)  # type: ignore[arg-type]
        assert bridge.ctx.db is not None
        assert bridge.ctx.db.get_notifications(categories=["inbox_sweep"], limit=10) == []
        assert "AntiBotChallengeError" in load_inbox_sweep_state(bridge.ctx).last_error

        class _RateErrClient(_StubCli):
            def ensure_in_game(self, **_kw: object) -> None:
                raise RateLimitError("Too fast", retry_after=30.0)

        with pytest.raises(RateLimitError):
            bridge.intel_sync.inbox_sweep_locked(_RateErrClient(), _sample_state(), wall_clock_fn=lambda: _BASE_TS)  # type: ignore[arg-type]
        assert bridge.ctx.db.get_notifications(categories=["inbox_sweep"], limit=10) == []

        class _AuthErrClient(_StubCli):
            def ensure_in_game(self, **_kw: object) -> None:
                raise SpaceInvasionAuthError("Session expired")

        with pytest.raises(SpaceInvasionAuthError):
            bridge.intel_sync.inbox_sweep_locked(_AuthErrClient(), _sample_state(), wall_clock_fn=lambda: _BASE_TS)  # type: ignore[arg-type]
        assert bridge.ctx.db.get_notifications(categories=["inbox_sweep"], limit=10) == []

        class _RuntimeErrClient(_StubCli):
            def ensure_in_game(self, **_kw: object) -> None:
                raise RuntimeError("DOM vanished")

        res_rt = bridge.intel_sync.inbox_sweep_locked(
            _RuntimeErrClient(),
            _sample_state(),
            wall_clock_fn=lambda: _BASE_TS,  # type: ignore[arg-type]
        )
        assert res_rt["ok"] is False
        err_bells = bridge.ctx.db.get_notifications(categories=["inbox_sweep"], limit=10)
        assert len(err_bells) == 1 and err_bells[0]["severity"] == "error"
        assert bool(err_bells[0]["requires_action"]) is False
    finally:
        bridge.close()


def test_commander_runs_scheduled_inbox_sweep_only_when_priority_clear(tmp_path: Path) -> None:
    """Commander post-tick hook triggers `inbox_sweep` only when enabled, due, and no P0/save/research is next."""
    import logging

    from backend.core.model import PlannedAction
    from backend.runtime.commander import BotControlSnapshot, run_post_tick_maintenance

    sent: list[dict[str, object]] = []

    class _FakeApi:
        def health(self) -> dict[str, object]:
            return {"ok": True}

        def get_bot_control(self) -> dict[str, object]:
            return {}

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            _ = include_buildings
            return _sample_state()

        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            sent.append(dict(payload))
            return {"ok": True, "resumable": True}

        def close(self) -> None:
            return None

    due_snap = BotControlSnapshot(inbox_sweep={"enabled": True, "due": True})
    log = logging.getLogger("test.inbox_sweep")
    # 1) Deferred when due research is next
    res_wait = run_post_tick_maintenance(
        _FakeApi(),
        snapshot=due_snap,
        state=_sample_state(),
        actual_action=None,
        actual_result=None,
        next_action=PlannedAction(
            kind="START_RESEARCH",
            priority="P2",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=101,
            target_name="Lab",
            reason="Due research",
            executable_now=True,
        ),
        outcomes=[],
        sleep_s=90.0,
        eff_min_interval_s=30.0,
        run_loop=True,
        effective_live=True,
        probation_active=False,
        logger=log,
    )
    assert sent == [] and res_wait == 90.0

    # 2) Deferred during probation
    run_post_tick_maintenance(
        _FakeApi(),
        snapshot=due_snap,
        state=_sample_state(),
        actual_action=None,
        actual_result=None,
        next_action=None,
        outcomes=[],
        sleep_s=90.0,
        eff_min_interval_s=30.0,
        run_loop=True,
        effective_live=True,
        probation_active=True,
        logger=log,
    )
    assert sent == []

    # 3) Runs cleanly when clear and shortens wakeup for resumable slices
    res_go = run_post_tick_maintenance(
        _FakeApi(),
        snapshot=due_snap,
        state=_sample_state(),
        actual_action=None,
        actual_result=None,
        next_action=None,
        outcomes=[],
        sleep_s=90.0,
        eff_min_interval_s=30.0,
        run_loop=True,
        effective_live=True,
        probation_active=False,
        logger=log,
    )
    assert sent == [{"command": "inbox_sweep", "dry_run": False}]
    assert res_go == 45.0


def test_inbox_sweep_defaults_commander_schedule_hydration_and_safety_guards(tmp_path: Path) -> None:
    """Verify dry_run default, Commander scheduled=True + boot hydration, login HTML guard, click-cap hold, and >250-row query."""
    from backend.core.inbox_sweep import InboxSweepRunState, utc_day_and_hour
    from backend.runtime.api.handlers._exec_nav_pages import InboxSweepParams
    from backend.runtime.bridge._helpers_sig import automation_caller_scope
    from backend.runtime.bridge._inbox_sweep_ops import (
        get_inbox_sweep_status,
        page_known_complete_ids,
        save_inbox_sweep_state,
        stored_uids_for_page,
    )
    from backend.runtime.bridge._intel_messages_ops import delete_persisted_messages_on_page

    # 1) Parameter default MUST be dry_run=True
    assert InboxSweepParams().dry_run is True

    # 2) Non-messages (login redirect / rate-limit) post_html never marks rows deleted_in_game=1
    bridge = _make_bridge(tmp_path)
    try:
        assert bridge.ctx.db is not None
        m_page = InboxMessage(
            msg_uid="id:9501",
            server_msg_id="9501",
            folder_type="fleet",
            category="fleet_return",
            sender="System",
            subject="#Hub [02:380:12] fleet return",
            body_text="Fleet returned.",
            body_complete=True,
        )
        bridge.ctx.db.record_game_messages([m_page], ts=_BASE_TS)

        class _BadPostCli:
            driver = None
            last_delete_single_clicks = 0
            last_deleted_server_msg_ids: tuple[str, ...] = ()

            def __enter__(self) -> _BadPostCli:
                return self

            def __exit__(self, *_a: object) -> None:
                return None

            def delete_messages_on_current_page(self, *_a: object, **_kw: object) -> tuple[bool, str]:
                return True, '<div class="bitmeup-login"><input name="password"></div>'

        del_ok, _ = delete_persisted_messages_on_page(
            bridge.ctx,
            _BadPostCli(),  # type: ignore[arg-type]
            _render_folder_html(
                folder="fleet", rows=[{"sid": "9501", "subject": "fleet return"}], counts={"fleet": (1, 1)}
            ),
            [m_page],
            ["id:9501"],
            is_real_method_fn=lambda c, n: hasattr(c, n),
            folder_type="fleet",
            priority="interactive",
            delete_after_persist=True,
            force_delete=True,
        )
        assert del_ok is False
        rows_db = bridge.ctx.db.get_game_messages(folder_type="fleet", limit=5)
        assert rows_db[0]["deleted_in_game"] == 0

        # 3) >250 rows in DB: stored_uids_for_page & page_known_complete_ids find old rows beyond 250!
        seed_many = [
            InboxMessage(
                msg_uid=f"id:{10000 + i}",
                server_msg_id=f"{10000 + i}",
                folder_type="fleet",
                category="fleet_return",
                sender="System",
                subject="#Hub [02:380:12] fleet return",
                body_text="Fleet returned.",
                body_complete=True,
            )
            for i in range(300)
        ]
        bridge.ctx.db.record_game_messages(seed_many, ts=_BASE_TS + 10.0)
        assert stored_uids_for_page(bridge.ctx, "fleet", [m_page]) == ["id:9501"]
        assert "9501" in page_known_complete_ids(bridge.ctx, "fleet", [m_page])

        # 4) Commander caller marks scheduled=True so paused / already_done_today blocks execution + boot hydrates mem_only status
        real_day, _ = utc_day_and_hour(time.time())
        save_inbox_sweep_state(bridge.ctx, InboxSweepRunState(day_utc=real_day, done_day_utc=real_day), ts=time.time())
        bridge.close()

        bridge2 = _make_bridge(tmp_path, _BadPostCli())
        try:
            mem_status = get_inbox_sweep_status(bridge2.ctx, mem_only=True, now_ts=time.time())
            assert mem_status["done_day_utc"] == real_day and mem_status["due"] is False

            bridge2.ctx.bot_control["paused"] = False
            bridge2.ctx.last_state = _sample_state(ts=time.time())
            bridge2.ctx.last_home_check_ts = time.time() - 5.0
            with automation_caller_scope("commander"):
                resp = bridge2.handle_command({"command": "inbox_sweep", "dry_run": False})
            assert resp.get("deferred") is True and resp.get("reason") == "already_done_today"
        finally:
            bridge2.close()
    finally:
        bridge.close()


def test_inbox_sweep_holds_page_on_click_cap_and_unexpanded_personal_rows(tmp_path: Path) -> None:
    """Click-cap partial failure holds page cursor; unexpanded collapsed personal read= rows wait instead of belled empty."""
    from backend.runtime.bridge._inbox_sweep_ops import load_inbox_sweep_state

    # Part A: collapsed normal read= rows past max_expands(4) yield on same page without empty-body DB insert or bell
    normal_rows = [
        {
            "sid": f"75{i:02d}",
            "sender": "Ally",
            "subject": f"Note {i}",
            "body": f"Secret text #{i}",
            "needs_read": True,
            "expanded": False,
        }
        for i in range(6)
    ]
    opened_starts: list[int] = []

    class _NormClient:
        driver = None
        last_expand_fetch_count = 0
        last_delete_single_clicks = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()
        last_message_ui_warnings: tuple[str, ...] = ()

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def open_messages(self, msg_type: str = "", *, start: int | None = None, **_kw: object) -> str:
            folder = msg_type or "inbox"
            off = int(start or 0)
            if folder == "normal":
                opened_starts.append(off)
                br1.ctx.page_limiter.record_view(2)  # Simulate open + page-size reload views
            rows = normal_rows if folder == "normal" else []
            counts = {
                f: (len(normal_rows), len(normal_rows)) if f == "normal" else (0, 0)
                for f in ("spio", "battle", "fleet", "normal", "alliance", "admin")
            }
            return _render_folder_html(folder=folder, rows=rows, counts=counts, start=off, total_in_folder=len(rows))

        def expand_collapsed_messages_on_page(
            self, *, max_fetches: int = 4, folder_type: str = "", known_server_msg_ids: object = (), **_kw: object
        ) -> str | None:
            if folder_type != "normal":
                return None
            known_s = set(known_server_msg_ids)  # type: ignore[arg-type]
            changed = 0
            for r in normal_rows:
                if changed >= max_fetches:
                    break
                if r.get("needs_read") and not r.get("expanded") and str(r["sid"]) not in known_s:
                    r["expanded"] = True
                    changed += 1
            self.last_expand_fetch_count = changed
            counts = {
                f: (len(normal_rows), len(normal_rows)) if f == "normal" else (0, 0)
                for f in ("spio", "battle", "fleet", "normal", "alliance", "admin")
            }
            return _render_folder_html(
                folder="normal", rows=normal_rows, counts=counts, start=0, total_in_folder=len(normal_rows)
            )

    cli_norm = _NormClient()
    br1 = _make_bridge(tmp_path / "norm", cli_norm, inbox_sweep_delete_personal=False)
    try:
        br1.ctx.page_limiter.record_view(1)
        res1 = br1.intel_sync.inbox_sweep_locked(
            cli_norm, _sample_state(), dry_run=False, wall_clock_fn=lambda: _BASE_TS
        )  # type: ignore[arg-type]
        assert res1["resumable"] is True
        st1 = load_inbox_sweep_state(br1.ctx)
        assert st1.folder_index == 3 and st1.current_start == 0  # Held at normal start=0!
        assert int(res1["pages"]) >= 6  # Tracks PageViewLimiter delta (open/resize + expands)
        assert br1.ctx.db is not None
        assert len(br1.ctx.db.get_notifications(categories=["inbox_message"], limit=20)) == 4
        # Slice 2 finishes remaining 2 rows -> total 6 bells with real text
        res2 = br1.intel_sync.inbox_sweep_locked(
            cli_norm, _sample_state(), dry_run=False, wall_clock_fn=lambda: _BASE_TS + 20.0
        )  # type: ignore[arg-type]
        assert res2["completed"] is True
        bells2 = br1.ctx.db.get_notifications(categories=["inbox_message"], limit=20)
        assert len(bells2) == 6
        assert all("Secret text #" in str(b["message"]) for b in bells2)
    finally:
        br1.close()

    # Part B: delete returning False (e.g. click-cap exhaustion) holds page cursor instead of skipping!
    fleet_rows = [{"sid": "8901", "subject": "#Hub [02:380:12] fleet return", "body": "Returned."}]

    class _ClickCapCli:
        driver = None
        last_expand_fetch_count = 0
        last_delete_single_clicks = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()
        last_message_ui_warnings: tuple[str, ...] = ()

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def open_messages(self, msg_type: str = "", **_kw: object) -> str:
            folder = msg_type or "inbox"
            rows = fleet_rows if folder == "fleet" else []
            counts = {
                f: (1, 1) if f == "fleet" else (0, 0)
                for f in ("spio", "battle", "fleet", "normal", "alliance", "admin")
            }
            return _render_folder_html(folder=folder, rows=rows, counts=counts)

        def delete_messages_on_current_page(self, *_a: object, **_kw: object) -> tuple[bool, str]:
            return False, _render_folder_html(folder="fleet", rows=fleet_rows, counts={"fleet": (1, 1)})

    cli_cap = _ClickCapCli()
    br2 = _make_bridge(tmp_path / "cap", cli_cap)
    try:
        res_cap = br2.intel_sync.inbox_sweep_locked(
            cli_cap, _sample_state(), dry_run=False, wall_clock_fn=lambda: _BASE_TS
        )  # type: ignore[arg-type]
        assert res_cap["resumable"] is True
        st_cap = load_inbox_sweep_state(br2.ctx)
        assert st_cap.folder_index == 2 and st_cap.current_start == 0  # Still on fleet page 1, NOT skipped!
    finally:
        br2.close()

    # Part C (#1804): rows previously mis-marked deleted_in_game=1 in DB while still in game are re-deleted cleanly!
    battle_left = [{"sid": "9101", "subject": "Combat [02:380:09]", "body": "Attacker Lost: 0", "needs_read": True}]

    class _ReDeleteCli:
        driver = None
        last_expand_fetch_count = 0
        last_delete_single_clicks = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()
        last_message_ui_warnings: tuple[str, ...] = ()

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def open_messages(self, msg_type: str = "", **_kw: object) -> str:
            folder = msg_type or "inbox"
            rows = battle_left if folder == "battle" else []
            counts = {
                f: (len(battle_left), len(battle_left)) if f == "battle" else (0, 0)
                for f in ("spio", "battle", "fleet", "normal", "alliance", "admin")
            }
            return _render_folder_html(folder=folder, rows=rows, counts=counts)

        def delete_messages_on_current_page(
            self, server_msg_ids: Sequence[str] = (), **_kw: object
        ) -> tuple[bool, str]:
            battle_left[:] = [r for r in battle_left if str(r["sid"]) not in set(server_msg_ids)]
            return True, _render_folder_html(folder="battle", rows=battle_left, counts={"battle": (0, 0)})

    cli_rd = _ReDeleteCli()
    br3 = _make_bridge(tmp_path / "redelete", cli_rd)
    try:
        assert br3.ctx.db is not None
        uids_rd, _ = br3.ctx.db.record_game_messages(
            [
                InboxMessage(
                    msg_uid="id:9101",
                    server_msg_id="9101",
                    folder_type="battle",
                    category="battle_report",
                    sender="System",
                    subject="Combat [02:380:09]",
                    body_text="Attacker Lost: 0 Looted Pig iron 10.000",
                    raw_html="<div class='si-expanded-body'>Combat full</div>",
                    body_complete=True,
                )
            ],
            ts=_BASE_TS - 3600.0,
        )
        br3.ctx.db.mark_game_messages_deleted(uids_rd, ts=_BASE_TS - 3500.0)
        res_rd = br3.intel_sync.inbox_sweep_locked(
            cli_rd, _sample_state(), dry_run=False, wall_clock_fn=lambda: _BASE_TS
        )  # type: ignore[arg-type]
        assert res_rd["completed"] is True
        assert res_rd["deleted"] == 1
        assert battle_left == []
        db_after = br3.ctx.db.get_game_messages(folder_type="battle", limit=10)
        assert len(db_after) == 1 and int(db_after[0]["deleted_in_game"]) == 1
    finally:
        br3.close()


def test_inbox_sweep_under_never_ending_watch_freshness_budget_and_alert_yield(tmp_path: Path) -> None:
    """Under an unending SPY watch: gate start on <30s home obs, cap slice to <=15s (<50s obs), yield on open alert, and still finish across slices."""
    import logging

    from backend.core.inbox_sweep import (
        INBOX_SWEEP_WATCH_SLICE_MAX_SECONDS,
        resolve_inbox_sweep_slice_budget_seconds,
    )
    from backend.runtime.commander import BotControlSnapshot, run_post_tick_maintenance

    assert resolve_inbox_sweep_slice_budget_seconds(watch_active=False, obs_age_seconds=None) == 45.0
    assert resolve_inbox_sweep_slice_budget_seconds(watch_active=True, obs_age_seconds=None) == 0.0
    assert resolve_inbox_sweep_slice_budget_seconds(watch_active=True, obs_age_seconds=10.0) == 40.0
    assert resolve_inbox_sweep_slice_budget_seconds(watch_active=True, obs_age_seconds=40.0) == 10.0
    assert INBOX_SWEEP_WATCH_SLICE_MAX_SECONDS == 40.0

    clock = {"mono": 500.0, "wall": _BASE_TS}
    watch_state = lambda: _sample_state(ts=clock["wall"])  # noqa: E731
    spy_trigger_alert = lambda: FleetAlert(  # noqa: E731
        mission="SPY",
        summary="Enemy spy",
        target_coords="02:380:12",
        remaining_seconds=120,
        arrival_ts=clock["wall"] + 120.0,
        hostile=False,
    )
    p_rows: dict[str, list[dict[str, object]]] = {
        "spio": [],
        "battle": [
            {
                "sid": "8101",
                "subject": "Combat [02:380:09]",
                "body": "Attacker Lost: 0 Looted Pig iron 10.000",
                "needs_read": True,
            },
        ],
        "fleet": [
            {"sid": "8201", "subject": "Transport returned", "body": "Delivered Pig iron 50.000", "needs_read": True},
        ],
        "normal": [
            {"sid": "8301", "sender": "Ally", "subject": "Hi", "body": "All set", "needs_read": True},
        ],
        "alliance": [],
        "admin": [],
    }
    opens: list[str] = []
    deletes: list[list[str]] = []
    inject_open_alert_on_open = [False]

    class _WatchClient:
        driver = None
        last_expand_fetch_count = 0
        last_delete_single_clicks = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()
        last_message_ui_warnings: tuple[str, ...] = ()

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def open_messages(self, msg_type: str = "", **_kw: object) -> str:
            folder = msg_type or "inbox"
            opens.append(folder)
            clock["mono"] += 4.5
            clock["wall"] += 4.5
            if inject_open_alert_on_open[0] and folder == "battle":
                br_ref[0].ctx.bot_control["hostile_alert_active"] = True
            counts = {f: (len(p_rows[f]), len(p_rows[f])) for f in p_rows}
            return _render_folder_html(folder=folder, rows=list(p_rows.get(folder, [])), counts=counts)

        def expand_collapsed_messages_on_page(self, *, folder_type: str = "", **_kw: object) -> str | None:
            rows = p_rows.get(folder_type, [])
            changed = 0
            for r in rows:
                if r.get("needs_read") and not r.get("expanded"):
                    r["expanded"] = True
                    changed += 1
            self.last_expand_fetch_count = changed
            if not changed:
                return None
            clock["mono"] += 2.0
            clock["wall"] += 2.0
            counts = {f: (len(p_rows[f]), len(p_rows[f])) for f in p_rows}
            return _render_folder_html(folder=folder_type, rows=list(rows), counts=counts)

        def delete_messages_on_current_page(
            self,
            server_msg_ids: Sequence[str] = (),
            *,
            all_on_page_persisted: bool = False,
            **_kw: object,
        ) -> tuple[bool, str]:
            cur_folder = opens[-1] if opens else "inbox"
            cur_rows = p_rows.get(cur_folder, [])
            page_ids = {str(r["sid"]) for r in cur_rows}
            chosen = page_ids if all_on_page_persisted else (set(str(s) for s in server_msg_ids) & page_ids)
            deletes.append(sorted(chosen))
            self.last_deleted_server_msg_ids = tuple(sorted(chosen))
            clock["mono"] += 4.5
            clock["wall"] += 4.5
            p_rows[cur_folder] = [r for r in cur_rows if str(r["sid"]) not in chosen]
            counts = {f: (len(p_rows[f]), len(p_rows[f])) for f in p_rows}
            return True, _render_folder_html(folder=cur_folder, rows=list(p_rows[cur_folder]), counts=counts)

    cli = _WatchClient()
    br = _make_bridge(tmp_path / "watch", cli)
    br_ref = [br]
    try:
        # Arm the 2h enemy SPY watch via bridge state recording, then reset last_home_check_ts to test missing/stale gate!
        br.state_cache.record_state(
            _sample_state(ts=clock["wall"], fleet_alerts=(spy_trigger_alert(),)),
            fetched_home=True,
        )
        br.ctx.last_home_check_ts = None

        # 1) Never-observed or >=30s home observation defers both dry_run and live under watch with 0 page opens!
        assert (
            br.intel_sync.inbox_sweep_locked(cli, watch_state(), dry_run=True, wall_clock_fn=lambda: clock["wall"])[  # type: ignore[arg-type]
                "reason"
            ]
            == "watch_home_stale"
        )
        br.ctx.last_home_check_ts = clock["wall"] - 30.0
        st_defer = br.intel_sync.inbox_sweep_locked(
            cli,
            watch_state(),
            dry_run=True,
            wall_clock_fn=lambda: clock["wall"],  # type: ignore[arg-type]
        )
        assert st_defer["deferred"] is True and st_defer["reason"] == "watch_home_stale"
        assert st_defer["seconds_since_last_valid_home_observation"] == 30.0
        assert opens == []

        # 2) Open hostile alert STILL blocks unconditionally even when home obs is 2s fresh!
        br.ctx.last_home_check_ts = clock["wall"] - 2.0
        open_att_state = _sample_state(
            ts=clock["wall"],
            fleet_alerts=(
                FleetAlert(
                    mission="ATTACK",
                    summary="Incoming attack",
                    target_coords="02:380:12",
                    remaining_seconds=600,
                    arrival_ts=clock["wall"] + 600.0,
                    hostile=True,
                ),
            ),
        )
        assert (
            br.intel_sync.inbox_sweep_locked(cli, open_att_state, dry_run=True, wall_clock_fn=lambda: clock["wall"])[  # type: ignore[arg-type]
                "reason"
            ]
            == "hostile_alert"
        )

        # 3) Dry run succeeds when home obs < 30s, stays bounded by <=15s watch cap & yields immediately on open alert!
        dry_ok = br.intel_sync.inbox_sweep_locked(
            cli,
            watch_state(),
            dry_run=True,
            clock_fn=lambda: clock["mono"],
            wall_clock_fn=lambda: clock["wall"],  # type: ignore[arg-type]
        )
        assert dry_ok["ok"] is True and dry_ok["dry_run"] is True
        assert dry_ok["pages"] == 3  # fleet + battle + normal (1 page per non-empty folder, <15s)
        assert (clock["wall"] - br.ctx.last_home_check_ts) < 50.0
        assert deletes == []

        # Dry run also yields immediately if an alert opens mid-dry-run!
        br.ctx.last_home_check_ts = clock["wall"] - 2.0
        opens.clear()
        inject_open_alert_on_open[0] = True
        dry_yield = br.intel_sync.inbox_sweep_locked(
            cli,
            watch_state(),
            dry_run=True,
            clock_fn=lambda: clock["mono"],
            wall_clock_fn=lambda: clock["wall"],  # type: ignore[arg-type]
        )
        assert dry_yield["yield_reason"] == "hostile_alert"
        assert opens == ["fleet", "battle"]
        br.ctx.bot_control["hostile_alert_active"] = False
        inject_open_alert_on_open[0] = False

        # 4) Live sweep under unending watch: yields immediately when an alert opens mid-slice before delete!
        br.ctx.last_home_check_ts = clock["wall"] - 2.0
        inject_open_alert_on_open[0] = True
        res_alert = br.intel_sync.inbox_sweep_locked(
            cli,
            watch_state(),
            dry_run=False,
            clock_fn=lambda: clock["mono"],
            wall_clock_fn=lambda: clock["wall"],  # type: ignore[arg-type]
        )
        assert res_alert["ok"] is True and res_alert["reason"] == "hostile_alert" and res_alert["resumable"] is True
        assert deletes == []
        br.ctx.bot_control["hostile_alert_active"] = False
        inject_open_alert_on_open[0] = False

        # 5) Unending watch + Commander post-tick loop: watch stays True forever, home checks refresh at <=57-61s cadence,
        # and the sweep completes ALL folders across slices with home observation age staying < 50s on every slice!
        class _LoopApi:
            def health(self) -> dict[str, object]:
                return {"ok": True}

            def get_bot_control(self) -> dict[str, object]:
                return {}

            def get_state(self, *, include_buildings: bool = True) -> GameState:
                return watch_state()

            def send_command(self, payload: dict[str, object]) -> dict[str, object]:
                assert payload == {"command": "inbox_sweep", "dry_run": False}
                return br.intel_sync.inbox_sweep_locked(
                    cli,
                    watch_state(),
                    dry_run=False,
                    clock_fn=lambda: clock["mono"],
                    wall_clock_fn=lambda: clock["wall"],  # type: ignore[arg-type]
                )

            def close(self) -> None:
                return None

        log = logging.getLogger("test.inbox_sweep.watch")
        completed_resp = False
        for tick in range(15):
            # Re-arm watch & simulate watch's periodic home check refreshing every ~55-61s whenever obs_age >= 55s
            if (clock["wall"] - float(br.ctx.last_home_check_ts or 0.0)) >= 55.0:
                br.state_cache.record_state(
                    _sample_state(ts=clock["wall"], fleet_alerts=(spy_trigger_alert(),)),
                    fetched_home=True,
                )
                br.ctx.last_home_check_ts = clock["wall"]
            snap = BotControlSnapshot(
                enemy_spy_watch_active=True,
                seconds_since_last_valid_home_observation=clock["wall"] - float(br.ctx.last_home_check_ts or 0.0),
                home_observation_known=True,
                inbox_sweep={"enabled": True, "due": not completed_resp},
            )
            sleep_out = run_post_tick_maintenance(
                _LoopApi(),
                snapshot=snap,
                state=watch_state(),
                actual_action=None,
                actual_result=None,
                next_action=None,
                outcomes=[],
                sleep_s=57.0,
                eff_min_interval_s=30.0,
                run_loop=True,
                effective_live=True,
                probation_active=False,
                logger=log,
            )
            # Observation age at end of every slice NEVER reaches 50s!
            obs_end = clock["wall"] - float(br.ctx.last_home_check_ts or 0.0)
            assert obs_end < 50.0, f"tick {tick} pushed obs age to {obs_end}"
            assert sleep_out is not None and sleep_out <= 57.0
            if not p_rows["battle"] and not p_rows["fleet"]:
                assert br.ctx.db is not None
                if br.ctx.db.get_runtime_events(kinds=(INBOX_SWEEP_EVENT_KIND,)):
                    completed_resp = True
                    break
            clock["mono"] += float(sleep_out)
            clock["wall"] += float(sleep_out)

        assert completed_resp is True
        assert p_rows["battle"] == [] and p_rows["fleet"] == []
        assert br.ctx.db is not None
        assert len(br.ctx.db.get_game_messages(folder_type="normal", limit=10)) == 1
        events = br.ctx.db.get_runtime_events(kinds=(INBOX_SWEEP_EVENT_KIND,))
        assert len(events) == 1
    finally:
        br.close()


def test_inbox_sweep_pace_budgets_min_remaining_skip_zero_folders_and_fresh_day(tmp_path: Path) -> None:
    """Verify #1862 budgets (`45s` / watch `<=40s` from `<20s`), `<24s` floor, 0-count skip, `start_fresh_run`, and `unread > 0` override."""
    from backend.core.inbox_sweep import (
        INBOX_SWEEP_MIN_PAGE_BUDGET_SECONDS,
        INBOX_SWEEP_WATCH_HOME_OBS_START_MAX_SECONDS,
        resolve_inbox_sweep_slice_budget_seconds,
    )

    assert INBOX_SWEEP_MIN_PAGE_BUDGET_SECONDS == 24.0
    assert INBOX_SWEEP_WATCH_HOME_OBS_START_MAX_SECONDS == 20.0
    assert resolve_inbox_sweep_slice_budget_seconds(watch_active=False, obs_age_seconds=None) == 45.0
    assert resolve_inbox_sweep_slice_budget_seconds(watch_active=True, obs_age_seconds=0.0) == 40.0
    assert resolve_inbox_sweep_slice_budget_seconds(watch_active=True, obs_age_seconds=19.0) == 31.0

    clock = {"mono": 100.0, "wall": _BASE_TS}
    opens: list[str] = []
    p_rows: dict[str, list[dict[str, object]]] = {
        "spio": [],
        "battle": [
            {
                "sid": "201",
                "subject": "Combat [02:380:09]",
                "body": "Attacker Lost: 0 Looted Pig iron 5.000 Metal 4.000",
                "needs_read": False,
            },
            {
                "sid": "202",
                "subject": "Combat [02:380:09]",
                "body": "Attacker Lost: 0 Looted Pig iron 5.000 Metal 4.000",
                "needs_read": False,
            },
        ],
        "fleet": [{"sid": "301", "subject": "#Hub [02:380:12] fleet return", "body": "Ok", "needs_read": False}],
        "normal": [],
        "alliance": [],
        "admin": [],
    }

    class _PaceCli:
        driver = object()
        last_expand_fetch_count = 0
        last_delete_single_clicks = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()
        last_message_ui_warnings: tuple[str, ...] = ()

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def open_messages(self, msg_type: str = "", **_kw: object) -> str:
            folder = msg_type or "inbox"
            opens.append(folder)
            clock["mono"] += 12.0
            clock["wall"] += 12.0
            counts = {k: (len(v), len(v)) for k, v in p_rows.items()}
            return _render_folder_html(
                folder=folder,
                rows=list(p_rows[folder][:1]),
                counts=counts,
                start=0,
                page_size=1,
                total_in_folder=len(p_rows[folder]),
            )

        def read_page_frames(self, **_kw: object) -> object:
            folder = opens[-1]
            counts = {k: (len(v), len(v)) for k, v in p_rows.items()}
            html = _render_folder_html(
                folder=folder,
                rows=list(p_rows[folder][:1]),
                counts=counts,
                start=0,
                page_size=1,
                total_in_folder=len(p_rows[folder]),
            )
            return type("_Snap", (), {"selected_html": html})()

        def delete_messages_on_current_page(
            self,
            server_msg_ids: Sequence[str] = (),
            *,
            all_on_page_persisted: bool = False,
            **_kw: object,
        ) -> tuple[bool, str]:
            folder = opens[-1]
            clock["mono"] += 12.0
            clock["wall"] += 12.0
            cur_ids = {str(r["sid"]) for r in p_rows[folder][:1]}
            chosen = cur_ids if all_on_page_persisted else (cur_ids & set(server_msg_ids))
            p_rows[folder] = [r for r in p_rows[folder] if str(r["sid"]) not in chosen]
            counts = {k: (len(v), len(v)) for k, v in p_rows.items()}
            return True, _render_folder_html(
                folder=folder,
                rows=list(p_rows[folder][:1]),
                counts=counts,
                start=0,
                page_size=1,
                total_in_folder=len(p_rows[folder]),
            )

    cli = _PaceCli()
    br = _make_bridge(tmp_path, cli)
    try:
        # 1) Under watch (`obs_age = 15s` -> `35s` budget): opening uncached empty `spio` takes 12s -> 23s < 24s left -> stops BEFORE `battle`!
        spy_alert = FleetAlert(
            mission="SPY",
            summary="Spy",
            target_coords="02:380:12",
            remaining_seconds=120,
            arrival_ts=clock["wall"] + 120.0,
            hostile=False,
        )
        br.state_cache.record_state(_sample_state(ts=clock["wall"], fleet_alerts=(spy_alert,)), fetched_home=True)
        br.ctx.last_home_check_ts = clock["wall"] - 15.0
        s_guard = br.intel_sync.inbox_sweep_locked(
            cli,
            _sample_state(ts=clock["wall"]),
            dry_run=False,
            clock_fn=lambda: clock["mono"],
            wall_clock_fn=lambda: clock["wall"],  # type: ignore[arg-type]
        )
        assert s_guard["resumable"] is True
        assert opens == ["spio"]
        assert (clock["wall"] - float(br.ctx.last_home_check_ts or 0.0)) < 50.0

        # 2) `obs_age = 20.0s` defers immediately (`watch_home_stale`) with zero page loads
        opens.clear()
        br.ctx.last_home_check_ts = clock["wall"] - 20.0
        s_stale = br.intel_sync.inbox_sweep_locked(
            cli,
            _sample_state(ts=clock["wall"]),
            dry_run=False,
            clock_fn=lambda: clock["mono"],
            wall_clock_fn=lambda: clock["wall"],  # type: ignore[arg-type]
        )
        assert s_stale["deferred"] is True and s_stale["reason"] == "watch_home_stale"
        assert opens == []

        # 3) Fresh `obs_age = 0.0s` skips cached `spio=0`, runs 1 `battle` page (no re-read), stops after 1 page!
        br.ctx.last_home_check_ts = clock["wall"]
        s_one = br.intel_sync.inbox_sweep_locked(
            cli,
            _sample_state(ts=clock["wall"]),
            dry_run=False,
            clock_fn=lambda: clock["mono"],
            wall_clock_fn=lambda: clock["wall"],  # type: ignore[arg-type]
        )
        assert s_one["resumable"] is True and s_one["deleted"] == 1
        assert opens == ["battle"]

        # 4) Next day `start_fresh_run` clears `folder_totals={}`, and `unread_messages > 0` overrides even a recent 0 cache!
        p_rows["spio"] = [{"sid": "199", "subject": "Spy [02:380:04]", "body": "Metal: 5000", "needs_read": False}]
        opens.clear()
        day2_wall = clock["wall"] + 86_400.0
        br.ctx.last_home_check_ts = day2_wall
        s_day2 = br.intel_sync.inbox_sweep_locked(
            cli,
            _sample_state(ts=day2_wall, unread={"spio": 1}),
            dry_run=False,
            clock_fn=lambda: clock["mono"],
            wall_clock_fn=lambda: day2_wall,  # type: ignore[arg-type]
        )
        assert opens == ["spio"] and s_day2["deleted"] == 1
    finally:
        br.close()


def test_inbox_sweep_commander_priority_cadence_and_wave_throughput_metrics(tmp_path: Path) -> None:
    """Test #1862 priority order, `<=1 slice / 3 ticks`, `>=1 slice / 3m`, `home_check` refresh, 10-page cap time & pages/hr."""
    import logging

    from backend.core.model import PlannedAction
    from backend.runtime.commander import CommanderOptions, run_commander_loop

    def _p2_transport(pid: int = 101) -> PlannedAction:
        return PlannedAction(
            kind="BUILD",
            priority="P2",
            planet_id=pid,
            planet_coords="02:380:12",
            target_id=8,
            target_name="Metal mine",
            target_level=6,
            reason="Upgrade Metal mine",
            executable_now=True,
        )

    def _p1_build() -> PlannedAction:
        return PlannedAction(
            kind="BUILD",
            priority="P1",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=8,
            target_name="Metal mine",
            reason="Critical P1 build",
            executable_now=True,
        )

    def _standing_save() -> PlannedAction:
        return PlannedAction(
            kind="ESCAPE_FLIGHT",
            priority="P1",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=102,
            target_name="[02:380:13]",
            reason="Standing save launch",
            executable_now=True,
        )

    def _p0_escape() -> PlannedAction:
        return PlannedAction(
            kind="ESCAPE_FLIGHT",
            priority="P0",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=102,
            target_name="[02:380:13]",
            reason="Hostile escape",
            executable_now=True,
        )

    def _due_research() -> PlannedAction:
        return PlannedAction(
            kind="RESEARCH",
            priority="P2",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=3,
            target_name="Energy tech",
            reason="Due research",
            executable_now=True,
        )

    # Part A: Verify Commander batch ordering (`home_check` -> `inbox_sweep` -> P2; behind alert/P0/save/research/P1; <=1/3 ticks)
    with patch("time.monotonic", return_value=1000.0):
        # 1) Ahead of P2 with stale watch obs (25s >= 20s): refreshes home_check -> runs inbox_sweep -> runs P2
        cmds_order: list[str] = []

        class _OrderApi:
            def __init__(
                self,
                planned: list[PlannedAction],
                *,
                st: GameState,
                obs_age: float = 25.0,
                hostile_alert_active: bool = False,
            ) -> None:
                self._planned = planned
                self._st = st
                self._obs_age = obs_age
                self._alert = hostile_alert_active

            def health(self) -> dict[str, object]:
                return {"ok": True}

            def get_bot_control(self) -> dict[str, object]:
                return {
                    "enemy_spy_watch_active": True,
                    "home_observation_known": True,
                    "seconds_since_last_valid_home_observation": self._obs_age,
                    "hostile_alert_active": self._alert,
                    "inbox_sweep": {"enabled": True, "due": True},
                }

            def get_state(self, *, include_buildings: bool = True) -> GameState:
                return self._st

            def send_command(self, payload: dict[str, object]) -> dict[str, object]:
                cmd = str(payload.get("command") or "")
                cmds_order.append(cmd)
                if cmd == "plan":
                    from dataclasses import asdict as _asdict

                    return {
                        "ok": True,
                        "effective_planner_mode": "ai_planner",
                        "state": self._st,
                        "actions": [_asdict(a) for a in self._planned],
                        "enemy_spy_watch_active": True,
                        "seconds_since_last_valid_home_observation": self._obs_age,
                    }
                if cmd == "home_check":
                    self._obs_age = 0.0
                    return {
                        "ok": True,
                        "seconds_since_last_valid_home_observation": 0.0,
                        "enemy_spy_watch_active": True,
                    }
                if cmd == "inbox_sweep":
                    return {"ok": True, "resumable": True, "completed": False, "deferred": False}
                return {"ok": True, "executed": True, "message": f"{cmd} ok"}

            def close(self) -> None:
                return None

        # Multi-tick cadence test through public `run_commander_loop`: Tick 1 sweeps (`home_check` -> `inbox_sweep` -> `transport`),
        # Ticks 2 & 3 skip sweep (`<= 1 / 3 ticks`), Tick 4 sweeps again!
        sim_a = [1000.0]

        class _CadenceApi(_OrderApi):
            def send_command(self, payload: dict[str, object]) -> dict[str, object]:
                if str(payload.get("command") or "") == "inbox_sweep":
                    self._obs_age = 25.0
                return super().send_command(payload)

        opts_4 = CommanderOptions(
            api_url="http://127.0.0.1:8787",
            live=True,
            once=False,
            loop=True,
            interval=30.0,
            max_ticks=4,
            max_actions=1,
            log_dir=None,
        )
        run_commander_loop(
            opts_4,
            api=_CadenceApi([_p2_transport()], st=_sample_state(), obs_age=25.0),
            config_loader=lambda _p: StrategyConfig(planner_mode="ai_planner"),
            logger=logging.getLogger("test.inbox_sweep.cadence"),
            jitter_fn=lambda a, _b: a,
            sleep_fn=lambda s: sim_a.__setitem__(0, sim_a[0] + float(s)),
            monotonic_fn=lambda: sim_a[0],
        )
        # Expect: Tick 1 (plan, home_check, inbox_sweep, build, plan), Ticks 2 & 3 (plan, build, plan), Tick 4 (plan, home_check, inbox_sweep, build, plan)
        assert cmds_order == [
            "plan",
            "home_check",
            "inbox_sweep",
            "build",
            "plan",
            "plan",
            "build",
            "plan",
            "plan",
            "build",
            "plan",
            "plan",
            "home_check",
            "inbox_sweep",
            "build",
            "plan",
        ]

        # 3) Behind open alert, P0, escape, standing save, due research, and P1!
        opts_1 = CommanderOptions(
            api_url="http://127.0.0.1:8787",
            live=True,
            once=False,
            loop=True,
            interval=30.0,
            max_ticks=1,
            max_actions=1,
            log_dir=None,
        )
        for label, st_case, planned_case, alert_flag in (
            ("open_alert", _sample_state(), [_p2_transport()], True),
            ("p0_escape", _sample_state(), [_p0_escape(), _p2_transport()], False),
            ("standing_save", _sample_state(), [_standing_save()], False),
            ("due_research", _sample_state(), [_due_research()], False),
            ("p1_work", _sample_state(), [_p1_build()], False),
        ):
            cmds_order.clear()
            run_commander_loop(
                opts_1,
                api=_OrderApi(planned_case, st=st_case, obs_age=0.0, hostile_alert_active=alert_flag),
                config_loader=lambda _p: StrategyConfig(planner_mode="ai_planner"),
                logger=logging.getLogger("test.inbox_sweep.prio"),
                jitter_fn=lambda a, _b: a,
                sleep_fn=lambda _s: None,
                monotonic_fn=lambda: 1160.0,
            )
            assert "inbox_sweep" not in cmds_order, f"inbox_sweep ran ahead of {label}: {cmds_order}"

    # Part B: Full Commander loop simulation with `12s/page + 12s/delete` under permanent SPY watch + hourly 12m wave block
    def _run_wave_sim(
        *, total_pages: int, rows_per_page: int, stop_on_complete: bool, max_sim_s: float
    ) -> dict[str, float]:
        sim = {"mono": 1000.0, "wall": _BASE_TS + 60.0}  # Start right after :00 hourly wave so 48m clear first
        p_rows: dict[str, list[dict[str, object]]] = {
            "spio": [],
            "battle": [
                {
                    "sid": str(10_000 + i),
                    "subject": "Combat [02:380:09]",
                    "body": "Attacker Lost: 0 Looted Pig iron 5.000 Metal 4.000",
                    "needs_read": False,
                }
                for i in range(total_pages * rows_per_page)
            ],
            "fleet": [],
            "normal": [],
            "alliance": [],
            "admin": [],
        }
        slice_starts: list[float] = []
        slice_ticks: list[int] = []
        tick_counter = [0]

        class _SimClient:
            driver = object()
            last_expand_fetch_count = 0
            last_delete_single_clicks = 0
            last_deleted_server_msg_ids: tuple[str, ...] = ()
            last_message_ui_warnings: tuple[str, ...] = ()

            def ensure_in_game(self, **_kw: object) -> None:
                return None

            def open_messages(self, msg_type: str = "", **_kw: object) -> str:
                folder = msg_type or "inbox"
                sim["mono"] += 12.0
                sim["wall"] += 12.0
                self._cur = folder
                counts = {k: (len(v), len(v)) for k, v in p_rows.items()}
                return _render_folder_html(
                    folder=folder,
                    rows=list(p_rows[folder][:rows_per_page]),
                    counts=counts,
                    start=0,
                    page_size=rows_per_page,
                    total_in_folder=len(p_rows[folder]),
                )

            def read_page_frames(self, **_kw: object) -> object:
                counts = {k: (len(v), len(v)) for k, v in p_rows.items()}
                html = _render_folder_html(
                    folder=self._cur,
                    rows=list(p_rows[self._cur][:rows_per_page]),
                    counts=counts,
                    start=0,
                    page_size=rows_per_page,
                    total_in_folder=len(p_rows[self._cur]),
                )
                return type("_Snap", (), {"selected_html": html})()

            def delete_messages_on_current_page(
                self,
                server_msg_ids: Sequence[str] = (),
                *,
                all_on_page_persisted: bool = False,
                **_kw: object,
            ) -> tuple[bool, str]:
                sim["mono"] += 12.0
                sim["wall"] += 12.0
                cur_ids = {str(r["sid"]) for r in p_rows[self._cur][:rows_per_page]}
                sids = cur_ids if all_on_page_persisted else (cur_ids & set(server_msg_ids))
                p_rows[self._cur] = [r for r in p_rows[self._cur] if str(r["sid"]) not in sids]
                counts = {k: (len(v), len(v)) for k, v in p_rows.items()}
                return True, _render_folder_html(
                    folder=self._cur,
                    rows=list(p_rows[self._cur][:rows_per_page]),
                    counts=counts,
                    start=0,
                    page_size=rows_per_page,
                    total_in_folder=len(p_rows[self._cur]),
                )

        cli = _SimClient()
        sim_dir = tmp_path / f"sim_{total_pages}_{rows_per_page}"
        br = _make_bridge(sim_dir, cli)
        try:
            assert br.ctx.db is not None
            br.ctx.db.save_meta_json(
                RECENT_HOSTILE_ALERT_EVENTS_META_KEY,
                [{"arrival_ts": _BASE_TS - 3600.0}, {"arrival_ts": _BASE_TS}],
            )

            def _watch_state() -> GameState:
                return _sample_state(
                    ts=sim["wall"],
                    fleet_alerts=(
                        FleetAlert(
                            mission="SPY",
                            summary="Enemy spy",
                            target_coords="02:380:12",
                            remaining_seconds=120,
                            arrival_ts=sim["wall"] + 120.0,
                            hostile=False,
                        ),
                    ),
                )

            br.state_cache.record_state(_watch_state(), fetched_home=True)
            br.ctx.last_home_check_ts = sim["wall"]
            cfg_sim = StrategyConfig(
                planner_mode="ai_planner",
                max_planets=2,
                allow_research=False,
                allow_shipyard=False,
                inbox_sweep_hour_utc=15,
            )

            class _BridgeLoopApi:
                def health(self) -> dict[str, object]:
                    return {"ok": True}

                def get_bot_control(self) -> dict[str, object]:
                    tick_counter[0] += 1
                    due_flag = not stop_done[0]
                    if sim["wall"] - start_ts >= max_sim_s:
                        raise KeyboardInterrupt
                    return {
                        "enemy_spy_watch_active": True,
                        "home_observation_known": True,
                        "seconds_since_last_valid_home_observation": max(
                            0.0, sim["wall"] - float(br.ctx.last_home_check_ts or 0.0)
                        ),
                        "inbox_sweep": {"enabled": True, "due": due_flag},
                    }

                def get_state(self, *, include_buildings: bool = True) -> GameState:
                    return _watch_state()

                def send_command(self, payload: dict[str, object]) -> dict[str, object]:
                    cmd = str(payload.get("command") or "")
                    obs_age = max(0.0, sim["wall"] - float(br.ctx.last_home_check_ts or 0.0))
                    if cmd == "plan":
                        from dataclasses import asdict as _asdict

                        return {
                            "ok": True,
                            "effective_planner_mode": "ai_planner",
                            "state": _watch_state(),
                            "actions": [_asdict(_p2_transport())],
                            "enemy_spy_watch_active": True,
                            "seconds_since_last_valid_home_observation": obs_age,
                        }
                    if cmd == "home_check":
                        br.state_cache.record_state(_watch_state(), fetched_home=True)
                        br.ctx.last_home_check_ts = sim["wall"]
                        return {
                            "ok": True,
                            "seconds_since_last_valid_home_observation": 0.0,
                            "enemy_spy_watch_active": True,
                        }
                    if cmd == "inbox_sweep":
                        t0_slice = sim["wall"]
                        # Keep cached state current on bridge too
                        br.state_cache.record_state(_watch_state(), fetched_home=False)
                        resp = br.intel_sync.inbox_sweep_locked(
                            cli,
                            _watch_state(),
                            dry_run=False,
                            clock_fn=lambda: sim["mono"],
                            wall_clock_fn=lambda: sim["wall"],  # type: ignore[arg-type]
                        )
                        if not resp.get("deferred"):
                            slice_starts.append(t0_slice)
                            slice_ticks.append(tick_counter[0])
                            assert (sim["wall"] - float(br.ctx.last_home_check_ts or 0.0)) < 50.0
                            if stop_on_complete and (
                                resp.get("completed") or str(resp.get("reason") or "").startswith("run_max_")
                            ):
                                stop_done[0] = True
                                end_ts[0] = sim["wall"]
                        return resp
                    return {"ok": True, "executed": True, "message": "transport ok"}

                def close(self) -> None:
                    return None

            stop_done = [False]
            start_ts = sim["wall"]
            end_ts = [start_ts]

            def _sleep(sec: float) -> None:
                if stop_on_complete and stop_done[0]:
                    raise KeyboardInterrupt
                sim["mono"] += float(sec)
                sim["wall"] += float(sec)

            opts = CommanderOptions(
                api_url="http://127.0.0.1:8787",
                live=True,
                once=False,
                loop=True,
                interval=0.0,
                max_ticks=500,
                max_actions=2,
                log_dir=None,
            )
            with patch("time.monotonic", side_effect=lambda: sim["mono"]):
                run_commander_loop(
                    opts,
                    api=_BridgeLoopApi(),
                    config_loader=lambda _p: cfg_sim,
                    logger=logging.getLogger("test.inbox_sweep.sim"),
                    jitter_fn=lambda a, _b: a,
                    sleep_fn=_sleep,
                    monotonic_fn=lambda: sim["mono"],
                )
            for a, b in zip(slice_ticks, slice_ticks[1:], strict=False):
                assert (b - a) >= 3
            return {
                "pages": float(len(slice_starts)),
                "elapsed_s": (end_ts[0] - start_ts) if stop_on_complete else (sim["wall"] - start_ts),
                "pages_per_hour": (len(slice_starts) * 3600.0) / max(1.0, sim["wall"] - start_ts),
            }
        finally:
            br.close()

    # Run 1: Today's first 10-page / 1,000-deletes run under permanent SPY watch + hourly 12m wave block
    m_10 = _run_wave_sim(total_pages=10, rows_per_page=100, stop_on_complete=True, max_sim_s=7200.0)
    assert m_10["pages"] == 10.0
    assert 1400.0 <= m_10["elapsed_s"] <= 1650.0  # Observed: 1509.0s (25.15m)

    # Run 2: 2-hour steady-state throughput under permanent SPY watch + hourly 12m wave block (`rows_per_page=10`, relaxed daily cap)
    with patch("backend.runtime.bridge._inbox_sweep.has_hit_daily_sweep_cap", return_value=None):
        m_2h = _run_wave_sim(total_pages=80, rows_per_page=10, stop_on_complete=False, max_sim_s=7200.0)
    assert m_2h["elapsed_s"] >= 7200.0
    assert 18.0 <= m_2h["pages_per_hour"] <= 24.0  # Observed: 21.96 pages/hour (44 pages / 7213.0s)


def test_inbox_sweep_post_slice_control_recheck_pre_wave_cap_and_dry_budget(tmp_path: Path) -> None:
    """Verify post-sweep control/hostile/watch re-check, `pre_wave_12m` wakeup cap, dry budget >=12s, and numeric SIDs."""
    from dataclasses import replace
    import logging

    from backend.core.model import BuildingOffer, PlannedAction
    from backend.runtime.commander import (
        BotControlSnapshot,
        execute_tick_batch,
        run_post_tick_maintenance,
    )
    from backend.runtime.commander._inbox_sweep import InboxSweepTickState
    from backend.runtime.commander_client import GameApiError

    cfg = StrategyConfig(planner_mode="priority", max_planets=1, allow_research=False, allow_shipyard=False)
    p2_build = PlannedAction(
        priority="P2",
        kind="BUILD",
        planet_id=1,
        planet_coords="02:380:12",
        target_id=1,
        target_level=6,
        target_name="Metal mine",
        reason="build",
        executable_now=True,
    )

    def _run_batch(mode: str) -> tuple[list[str], list[str], dict[str, int]]:
        cmds: list[str] = []
        stops: list[str] = []
        counts = {"home_check": 0}
        ctrl: dict[str, object] = {"paused": False, "captcha_blocked": False, "login_blocked": False}
        base_state = _sample_state(ts=_BASE_TS)
        base_state = replace(
            base_state,
            planets=(
                replace(
                    base_state.planets[0],
                    building_offers=(
                        BuildingOffer(
                            building_id=1,
                            name="Metal mine",
                            current_level=5,
                            target_level=6,
                            cost=Resources(pig_iron=100, metal=100, kryptonite=100, spice=0),
                            can_build=True,
                            status_text="Ready",
                        ),
                    ),
                ),
            ),
        )
        refreshed_alerts = (
            FleetAlert(
                mission="attack",
                summary="Incoming fleet",
                origin_coords="02:390:01",
                target_coords="02:380:12",
                remaining_seconds=90,
                arrival_ts=_BASE_TS + 90.0,
                hostile=True,
            ),
        )

        class _BatchApi:
            def get_bot_control(self) -> dict[str, object]:
                return dict(ctrl)

            def get_state(self, *, refresh: bool = False, include_buildings: bool = False) -> GameState:
                del refresh, include_buildings
                return replace(
                    base_state,
                    timestamp=_BASE_TS + 25.0,
                    fleet_alerts=refreshed_alerts if mode == "hostile_refresh" else (),
                )

            def send_command(self, payload: dict[str, object]) -> dict[str, object]:
                cmd = str(payload.get("command") or "")
                cmds.append(cmd)
                if cmd == "home_check":
                    counts["home_check"] += 1
                    return {
                        "ok": True,
                        "executed": True,
                        "seconds_since_last_valid_home_observation": 0.0,
                        "enemy_spy_watch_active": False,
                        "fleet_alerts": [
                            {
                                "enemy_name": "Raider",
                                "origin_coords": "02:390:01",
                                "target_coords": "02:380:12",
                                "eta_seconds": 90,
                                "mission": "Attack",
                                "is_hostile": True,
                            }
                        ]
                        if mode == "hostile_refresh"
                        else [],
                    }
                if cmd == "inbox_sweep":
                    if mode == "pause_after_hostile_defer":
                        ctrl["paused"] = True
                        return {"ok": True, "deferred": True, "reason": "hostile_alert"}
                    if mode == "captcha_503":
                        ctrl["captcha_blocked"] = True
                        raise GameApiError("HTTP 503 CAPTCHA")
                    if mode == "restart_409":
                        ctrl["browser_restart"] = {"priority_hold_active": True}
                        raise GameApiError("HTTP 409 restart priority hold")
                    if mode == "hostile_refresh":
                        return {"ok": True, "deferred": True, "reason": "hostile_alert"}
                    if mode == "watch_aged":
                        return {
                            "ok": True,
                            "pages": 1,
                            "enemy_spy_watch_active": True,
                            "seconds_since_last_valid_home_observation": 160.0,
                        }
                return {"ok": True, "executed": True, "message": f"{cmd} ok"}

        def _recompute(st: object, _mq: object) -> list[PlannedAction]:
            if mode == "hostile_refresh" and hasattr(st, "fleet_alerts") and st.fleet_alerts:
                return [
                    PlannedAction(
                        priority="P0",
                        kind="ESCAPE_FLIGHT",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_name="02:380:13",
                        reason="Hostile attack",
                        executable_now=True,
                    )
                ]
            return [p2_build]

        tick_st = InboxSweepTickState(
            enabled_due=True,
            hostile_alert_active=False,
            tick=1,
            last_sweep_tick=-10,
            last_sweep_at=0.0,
        )
        execute_tick_batch(
            _BatchApi(),  # type: ignore[arg-type]
            base_state,
            [p2_build],
            None,
            live=True,
            max_actions=2,
            cfg=cfg,
            is_ai_planner=False,
            active_fsc={},
            recompute=_recompute,
            enemy_spy_watch_active=(mode == "watch_aged"),
            seconds_since_last_valid_home_observation=18.0 if mode == "watch_aged" else 5.0,
            home_observation_known=True,
            on_control_stop=stops.append,
            inbox_sweep_tick_state=tick_st,
        )
        return cmds, stops, counts

    cmds_pause, stops_pause, counts_pause = _run_batch("pause_after_hostile_defer")
    assert cmds_pause == ["inbox_sweep"]
    assert stops_pause == ["paused"]
    assert counts_pause["home_check"] == 0

    cmds_cap, stops_cap, _ = _run_batch("captcha_503")
    assert cmds_cap == ["inbox_sweep"]
    assert stops_cap == ["paused"]

    cmds_409, stops_409, _ = _run_batch("restart_409")
    assert cmds_409 == ["inbox_sweep"]
    assert stops_409 == ["restart_hold"]

    cmds_hostile, stops_hostile, counts_hostile = _run_batch("hostile_refresh")
    assert cmds_hostile == ["inbox_sweep", "home_check", "escape_flight"]
    assert stops_hostile == []
    assert counts_hostile["home_check"] == 1

    cmds_aged, stops_aged, counts_aged = _run_batch("watch_aged")
    assert cmds_aged == ["inbox_sweep", "home_check", "build"]
    assert stops_aged == []
    assert counts_aged["home_check"] == 1

    # 2) `pre_wave_12m` caps Commander sleep at <= 60s via `run_post_tick_maintenance`
    tick_wave = InboxSweepTickState(
        enabled_due=True,
        hostile_alert_active=False,
        tick=1,
        last_sweep_tick=-10,
        last_sweep_at=0.0,
        attempted=True,
        last_response={"ok": True, "deferred": True, "reason": "pre_wave_12m"},
    )
    sleep_cap = run_post_tick_maintenance(
        object(),  # type: ignore[arg-type]
        snapshot=BotControlSnapshot(),
        state=_sample_state(),
        actual_action=None,
        actual_result=None,
        next_action=None,
        outcomes=[],
        sleep_s=300.0,
        eff_min_interval_s=5.0,
        run_loop=True,
        effective_live=False,
        probation_active=False,
        logger=logging.getLogger("test.inbox_sweep.wave_cap"),
        inbox_sweep_tick_state=tick_wave,
    )
    assert sleep_cap == 60.0

    # 3) `run_dry_sweep` enforces >=12s remaining budget before opening additional folders & ignores non-numeric `check_all`
    dry_clock = {"wall": _BASE_TS + 50.0, "mono": 500.0}
    dry_opens: list[str] = []
    dry_deletes: list[list[str]] = []

    class _DryBudgetClient:
        driver = None
        last_expand_fetch_count = 0
        last_delete_single_clicks = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()
        last_message_ui_warnings: tuple[str, ...] = ()

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def open_messages(self, msg_type: str = "", **_kw: object) -> str:
            f = msg_type or "inbox"
            dry_opens.append(f)
            dry_clock["mono"] += 12.0
            dry_clock["wall"] += 12.0
            extra_all = "<input type='checkbox' name='check_all' value='1'>"
            rows_html = {
                "fleet": [{"sid": "555", "subject": "#Hub [02:380:12] fleet return", "body": "ok"}],
                "spio": [{"sid": "556", "subject": "Spy [02:380:04]", "body": "Metal: 5000"}],
                "battle": [{"sid": "557", "subject": "Combat [02:380:09]", "body": "Attacker Lost: 0"}],
            }
            html = _render_folder_html(
                folder=f,
                rows=rows_html.get(f, []),
                counts={"fleet": (1, 1), "spio": (1, 1), "battle": (1, 1)},
            )
            return html.replace("<tbody>", f"<tbody>{extra_all}", 1)

        def delete_messages_on_current_page(
            self, server_msg_ids: Sequence[str] = (), **_kw: object
        ) -> tuple[bool, str]:
            dry_deletes.append(list(server_msg_ids))
            return True, _render_folder_html(
                folder="fleet", rows=[], counts={"fleet": (0, 0), "spio": (1, 1), "battle": (1, 1)}
            )

    dry_cli = _DryBudgetClient()
    br_dry = _make_bridge(tmp_path / "dry_budget", dry_cli)
    try:
        watch_st = _sample_state(
            ts=dry_clock["wall"],
            fleet_alerts=(
                FleetAlert(
                    mission="SPY",
                    summary="Enemy spy",
                    origin_coords="02:390:01",
                    target_coords="02:380:12",
                    remaining_seconds=120,
                    arrival_ts=dry_clock["wall"] + 120.0,
                    hostile=True,
                ),
            ),
        )
        br_dry.state_cache.record_state(watch_st, fetched_home=True)
        br_dry.ctx.last_home_check_ts = dry_clock["wall"] - 15.0  # watch budget = 35.0s; 2x12s=24s leaves 11s < 12s
        dry_res = br_dry.intel_sync.inbox_sweep_locked(
            dry_cli,  # type: ignore[arg-type]
            watch_st,
            dry_run=True,
            clock_fn=lambda: dry_clock["mono"],
            wall_clock_fn=lambda: dry_clock["wall"],  # type: ignore[arg-type]
        )
        assert dry_res["ok"] is True
        assert dry_res["pages"] == 2
        assert dry_res["yield_reason"] == "slice_budget"
        assert dry_opens == ["fleet", "spio"]
        assert (dry_clock["wall"] - float(br_dry.ctx.last_home_check_ts or 0.0)) == 39.0 < 50.0

        # Non-numeric `check_all` is ignored and numeric `check_556` (`spio`) deletes normally
        br_dry.ctx.last_home_check_ts = dry_clock["wall"] - 2.0
        live_res = br_dry.intel_sync.inbox_sweep_locked(
            dry_cli,  # type: ignore[arg-type]
            watch_st,
            dry_run=False,
            clock_fn=lambda: dry_clock["mono"],
            wall_clock_fn=lambda: dry_clock["wall"],  # type: ignore[arg-type]
        )
        assert live_res["ok"] is True and live_res["deleted"] == 1
        assert dry_deletes == [["556"]]
    finally:
        br_dry.close()


def test_inbox_sweep_passes_all_persisted_ids_for_inverted_select_all_and_raised_caps(tmp_path: Path) -> None:
    """`inbox_sweep` passes all persisted IDs on mixed 100-row pages (no `[:20]` truncation) and uses raised daily caps."""
    from backend.core.inbox_sweep import (
        INBOX_SWEEP_RUN_MAX_DELETES,
        INBOX_SWEEP_RUN_MAX_MINUTES,
        INBOX_SWEEP_RUN_MAX_PAGES,
        InboxSweepRunState,
        has_hit_daily_sweep_cap,
    )

    assert INBOX_SWEEP_RUN_MAX_DELETES == 5000
    assert INBOX_SWEEP_RUN_MAX_PAGES == 120
    assert INBOX_SWEEP_RUN_MAX_MINUTES == 15.0
    assert has_hit_daily_sweep_cap(InboxSweepRunState(pages=60, deleted=1000, seconds=600.0)) is None
    assert has_hit_daily_sweep_cap(InboxSweepRunState(pages=120)) == "run_max_pages"
    assert has_hit_daily_sweep_cap(InboxSweepRunState(deleted=5000)) == "run_max_deletes"
    assert has_hit_daily_sweep_cap(InboxSweepRunState(seconds=900.0)) == "run_max_minutes"

    def _run_mixed_100_case(sub: str, *, mode: str) -> None:
        fleet_rows: list[dict[str, str]] = [
            {
                "sid": str(9000 + i),
                "subject": "Fleet return [02:380:04]",
                "body": f"Your fleet returns from [02:380:04] to [02:380:12] #{i}",
            }
            for i in range(95)
        ] + [
            {
                "sid": str(9095 + j),
                "subject": f"Recycling report [02:380:0{j + 1}]",
                "body": "",
                "collapsed": "1",
            }
            for j in range(5)
        ]
        delete_calls: list[tuple[list[str], bool, int]] = []

        def _render_fleet() -> str:
            parts: list[str] = []
            for r in fleet_rows:
                if r.get("collapsed"):
                    parts.append(
                        f'<tr><td><input type="checkbox" name="check_{r["sid"]}" value="1"></td>'
                        f"<td>2026-11-26 15:00:00</td><td>System</td>"
                        f'<td><a href="indexInternal.es?action=internalMessages&amp;type=fleet&amp;read={r["sid"]}">'
                        f"{r['subject']}</a></td></tr>"
                    )
                else:
                    parts.append(
                        f'<tr><td><input type="checkbox" name="check_{r["sid"]}" value="1"></td>'
                        f"<td>2026-11-26 15:00:00</td><td>System</td>"
                        f"<td>{r['subject']} — {r['body']}</td></tr>"
                    )
            return (
                "<html><body>"
                '<div class="info" id="msg-spio"><span class="counter">0 / 0</span></div>'
                '<div class="info" id="msg-battle"><span class="counter">0 / 0</span></div>'
                f'<div class="info" id="msg-fleet"><span class="counter">{len(fleet_rows)} / {len(fleet_rows)}</span></div>'
                '<div class="info" id="msg-normal"><span class="counter">0 / 0</span></div>'
                '<div class="info" id="msg-alliance"><span class="counter">0 / 0</span></div>'
                '<div class="info" id="msg-admin"><span class="counter">0 / 0</span></div>'
                '<form name="messages">'
                '<input type="checkbox" name="checkTop" class="js-msg-all-top" value="1">'
                f"<table>{''.join(parts)}</table>"
                '<select name="todo_top"><option value="DELETED">Delete</option></select>'
                '<input type="submit" name="todoTopGo" value="Proceed">'
                "</form></body></html>"
            )

        class _Mixed100Client:
            driver = None
            last_expand_fetch_count = 0
            last_delete_single_clicks = 0
            last_deleted_server_msg_ids: tuple[str, ...] = ()
            last_message_ui_warnings: tuple[str, ...] = ()

            def __enter__(self) -> _Mixed100Client:
                return self

            def __exit__(self, *_a: object) -> None:
                return None

            def ensure_in_game(self, **_kw: object) -> None:
                return None

            def open_messages(self, folder: str = "", **_kw: object) -> str:
                if folder == "fleet":
                    return _render_fleet()
                return (
                    "<html><body>"
                    '<div class="info" id="msg-spio"><span class="counter">0 / 0</span></div>'
                    '<div class="info" id="msg-battle"><span class="counter">0 / 0</span></div>'
                    f'<div class="info" id="msg-fleet"><span class="counter">{len(fleet_rows)} / {len(fleet_rows)}</span></div>'
                    '<div class="info" id="msg-normal"><span class="counter">0 / 0</span></div>'
                    '<div class="info" id="msg-alliance"><span class="counter">0 / 0</span></div>'
                    '<div class="info" id="msg-admin"><span class="counter">0 / 0</span></div>'
                    '<form name="messages"><table></table></form></body></html>'
                )

            def expand_collapsed_messages_on_page(self, **_kw: object) -> str | None:
                self.last_expand_fetch_count = 0
                return None

            def delete_messages_on_current_page(
                self,
                server_msg_ids: Sequence[str] = (),
                *,
                all_on_page_persisted: bool = False,
                max_checkbox_clicks: int = 20,
                **_kw: object,
            ) -> tuple[bool, str]:
                nonlocal fleet_rows
                ids_list = [str(x) for x in server_msg_ids]
                delete_calls.append((ids_list, bool(all_on_page_persisted), int(max_checkbox_clicks)))
                chosen = ids_list if mode == "inverted" else ids_list[:max_checkbox_clicks]
                chosen_set = set(chosen)
                fleet_rows = [r for r in fleet_rows if r["sid"] not in chosen_set]
                self.last_delete_single_clicks = 5 if mode == "inverted" else len(chosen)
                self.last_deleted_server_msg_ids = tuple(chosen)
                return True, _render_fleet()

        cli = _Mixed100Client()
        br = _make_bridge(tmp_path / sub, cli)
        try:
            res = br.intel_sync.inbox_sweep_locked(
                cli,  # type: ignore[arg-type]
                _sample_state(),
                dry_run=False,
                clock_fn=lambda: 100.0,
                wall_clock_fn=lambda: _BASE_TS,
            )
            assert res["ok"] is True
            assert len(delete_calls) == 1
            call_ids, call_all_p, call_cap = delete_calls[0]
            assert call_all_p is False
            assert call_cap == 20
            assert len(call_ids) == 95
            assert all(str(9095 + j) not in call_ids for j in range(5))
            expected_del = 95 if mode == "inverted" else 20
            assert res["deleted"] == expected_del
            assert len(fleet_rows) == 100 - expected_del
            assert br.ctx.db is not None
            db_rows = br.ctx.db.get_game_messages(folder_type="fleet", limit=200)
            del_sids = {str(r["server_msg_id"]) for r in db_rows if int(r["deleted_in_game"]) == 1}
            kept_sids = {str(r["server_msg_id"]) for r in db_rows if int(r["deleted_in_game"]) == 0}
            assert len(del_sids) == expected_del
            assert all(str(9095 + j) not in del_sids for j in range(5))
            if mode == "direct":
                assert len(kept_sids) == 75
        finally:
            br.close()

    _run_mixed_100_case("inv_100", mode="inverted")
    _run_mixed_100_case("dir_100", mode="direct")
