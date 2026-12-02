"""Hermetic tests for Full Boost `inbox_sweep` backlog bypass, uncapped drain, delete grace, and 1-tick cadence."""

from __future__ import annotations

from collections.abc import Sequence
import logging
from pathlib import Path
from unittest.mock import patch

from backend.core.config import StrategyConfig
from backend.core.inbox_sweep import (
    INBOX_SWEEP_SLICE_MAX_SECONDS,
    InboxSweepRunState,
    compute_inbox_sweep_backlog,
    has_hit_daily_sweep_cap,
    is_scheduled_inbox_sweep_due,
    utc_day_and_hour,
)
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    Resources,
)
from backend.db.config_store import save_strategy_config
from backend.runtime.bridge import GameApiBridge
from backend.runtime.commander import CommanderOptions, run_commander_loop

_BASE_TS: float = 1_795_881_600.0  # 2026-11-26 16:00:00 UTC


def _sample_state(
    *,
    ts: float = _BASE_TS,
    unread: dict[str, int] | None = None,
    fleet_alerts: tuple[FleetAlert, ...] = (),
) -> GameState:
    planet = PlanetState(
        planet_id=101,
        coords="02:380:12",
        name="Hub",
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=250,
        buildings={1: 10, 8: 5},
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
        active_queues=(),
        fleet_alerts=fleet_alerts,
        unread_messages=dict(unread or {}),
        raid_stats={},
    )


def _render_folder_html(
    *,
    folder: str,
    rows: list[dict[str, object]],
    counts: dict[str, tuple[int, int]],
    start: int = 0,
    page_size: int = 100,
    total_in_folder: int | None = None,
) -> str:
    divs = []
    for ft in ("normal", "alliance", "spio", "battle", "fleet", "admin"):
        u, tot = counts.get(ft, (0, 0))
        divs.append(f'<div class="info" id="msg-{ft}"><span class="counter">{u} / {tot}</span></div>')
    tot = total_in_folder if total_in_folder is not None else counts.get(folder, (0, len(rows)))[1]
    pager_links = []
    if tot > page_size:
        for off in range(0, tot, page_size):
            if off == start:
                pager_links.append(f"<strong>{(off // page_size) + 1}</strong>")
            else:
                pager_links.append(
                    f'<a href="indexInternal.es?action=internalMessages&amp;type={folder}&amp;start={off}">'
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
        subj = str(r.get("subject", "Fleet return"))
        body = str(r.get("body", ""))
        expanded = bool(r.get("expanded", False))
        needs_read = bool(r.get("needs_read", False))
        if expanded:
            cell = f"{subj}<div class='si-expanded-body' data-si-expanded='1'>{body}</div>"
        elif needs_read:
            cell = f"<a class='bau' href='indexInternal.es?action=internalMessages&amp;type={folder}&amp;read={sid}'>{subj}</a>"
        else:
            cell = f"{subj} {body}".strip()
        tr_html.append(
            f"<tr class='hover-ui'><td><input type='checkbox' name='check_{sid}' value='1'></td>"
            f"<td>2026-11-26 15:00:00</td><td>{sender}</td><td>{cell}</td></tr>"
        )
    return (
        f"<html><body>{''.join(divs)}"
        f"<form name='messages' action='indexInternal.es?action=internalMessages&amp;type={folder}&amp;start={start}' method='POST'>"
        f"<div class='msg-top'><input type='checkbox' name='checkTop' value='1' class='js-msg-all-top'>"
        f"<select name='todo_top'><option value='DELETED'>Delete</option></select><select>{size_opts}</select>"
        f"<span class='msg-top__pager'>{pager_inner}</span></div>"
        f"<table>{''.join(tr_html)}</table><div class='msg-bot__pager'>{pager_inner}</div>"
        f"</form></body></html>"
    )


def _make_bridge(
    tmp_path: Path,
    pg_dsn: str,
    client: object | None = None,
    *,
    full_boost_enabled: bool = True,
    inbox_sweep_hour_utc: int = 15,
) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(
        StrategyConfig(
            planner_mode="priority",
            max_planets=2,
            allow_research=False,
            allow_shipyard=False,
            full_boost_enabled=full_boost_enabled,
            inbox_sweep_hour_utc=inbox_sweep_hour_utc,
            inbox_sweep_delete_personal=False,
            gate_probation_minutes=15,
        ),
        cfg_path,
    )
    with patch("time.time", return_value=_BASE_TS):
        return GameApiBridge(
            client_factory=lambda _port: client,  # type: ignore[arg-type,return-value]
            config_path=cfg_path,
            db_path=pg_dsn,
            db_url=pg_dsn,
            log_dir=None,
            ensure_session_fn=lambda: None,
        )


def test_scheduled_due_and_daily_caps_with_full_boost_and_backlog() -> None:
    """Verify `boost_backlog`, `resume_slice`, `disabled`/`error_cooldown` priority, and uncapped run limits."""
    today, _ = utc_day_and_hour(_BASE_TS)
    morning_done = InboxSweepRunState(day_utc=today, done_day_utc=today, folder_totals={"fleet": 3792, "normal": 12})

    # Normal mode respects already_done_today and before_scheduled_hour
    assert is_scheduled_inbox_sweep_due(
        morning_done, hour_utc=15, now_ts=_BASE_TS, full_boost=False, backlog_count=3792
    ) == (False, "already_done_today")
    # Disabled and error_cooldown still apply even under Full Boost
    assert is_scheduled_inbox_sweep_due(
        morning_done, hour_utc=-1, now_ts=_BASE_TS, full_boost=True, backlog_count=3792
    ) == (False, "disabled")
    err_state = InboxSweepRunState(day_utc=today, done_day_utc=today, last_error_ts=_BASE_TS - 30.0)
    assert is_scheduled_inbox_sweep_due(
        err_state, hour_utc=15, now_ts=_BASE_TS, full_boost=True, backlog_count=3792
    ) == (
        False,
        "error_cooldown",
    )

    # Full Boost + backlog > 0 bypasses BOTH already_done_today and before_scheduled_hour
    early_ts = _BASE_TS - 5 * 3600.0  # 11:00 UTC < 15 UTC
    assert is_scheduled_inbox_sweep_due(
        morning_done, hour_utc=15, now_ts=early_ts, full_boost=True, backlog_count=42
    ) == (
        True,
        "boost_backlog",
    )
    # Zero backlog still stops as already_done_today
    assert is_scheduled_inbox_sweep_due(
        morning_done, hour_utc=15, now_ts=_BASE_TS, full_boost=True, backlog_count=0
    ) == (
        False,
        "already_done_today",
    )
    # Active state resumes cleanly
    active_state = InboxSweepRunState(day_utc="2026-11-25", active=True, folder_totals={"fleet": 120})
    assert is_scheduled_inbox_sweep_due(
        active_state, hour_utc=15, now_ts=_BASE_TS, full_boost=True, backlog_count=0
    ) == (
        True,
        "resume_slice",
    )

    # Daily run caps return exact cap when normal and None when full_boost=True
    capped = InboxSweepRunState(pages=150, deleted=6000, seconds=1200.0)
    assert has_hit_daily_sweep_cap(capped, full_boost=False) == "run_max_pages"
    assert has_hit_daily_sweep_cap(InboxSweepRunState(deleted=5000), full_boost=False) == "run_max_deletes"
    assert has_hit_daily_sweep_cap(InboxSweepRunState(seconds=900.0), full_boost=False) == "run_max_minutes"
    assert has_hit_daily_sweep_cap(capped, full_boost=True) is None

    # Backlog helper ignores personal unless delete_personal=True and uses active max
    assert (
        compute_inbox_sweep_backlog(morning_done, unread_messages={"fleet": 3792, "normal": 50}, delete_personal=False)
        == 3792
    )
    assert (
        compute_inbox_sweep_backlog(morning_done, unread_messages={"fleet": 3792, "normal": 50}, delete_personal=True)
        == 3842
    )
    assert compute_inbox_sweep_backlog(active_state, unread_messages={"fleet": 10}, delete_personal=False) == 120

    # Inactive post-sweep clamping prevents stale pre-sweep unread from causing post-completion spin,
    # while a newer GameState (state_ts > last_slice_ts) re-triggers cleanly.
    finished = InboxSweepRunState(
        day_utc=today,
        done_day_utc=today,
        active=False,
        folder_totals={"spio": 0, "battle": 0, "fleet": 0},
        last_slice_ts=_BASE_TS,
    )
    assert compute_inbox_sweep_backlog(finished, unread_messages={"fleet": 3792}, state_ts=_BASE_TS - 30.0) == 0
    assert compute_inbox_sweep_backlog(finished, unread_messages={"fleet": 5}, state_ts=_BASE_TS + 30.0) == 5


def test_full_boost_sweeps_multiple_pages_bypasses_daily_done_and_yields_to_safety(tmp_path: Path, pg_dsn: str) -> None:
    """Multi-page Full Boost slice drains capped backlog immediately and yields to P0 hostile alert or watch stale."""
    clock = {"mono": 100.0, "wall": _BASE_TS}
    rows_fleet = [
        {"sid": str(900 + i), "subject": f"#Hub fleet return {i}", "body": "Arrived cleanly"} for i in range(3)
    ]
    opens: list[str] = []

    class _MultiPageClient:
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
            clock["mono"] += 1.0
            counts = {k: (0, 0) for k in ("normal", "alliance", "spio", "battle", "admin")}
            counts["fleet"] = (len(rows_fleet), len(rows_fleet))
            return _render_folder_html(
                folder=folder,
                rows=list(rows_fleet[:1]) if folder == "fleet" else [],
                counts=counts,
                start=0,
                page_size=1,
                total_in_folder=len(rows_fleet) if folder == "fleet" else 0,
            )

        def read_page_frames(self, **_kw: object) -> object:
            folder = opens[-1]
            counts = {k: (0, 0) for k in ("normal", "alliance", "spio", "battle", "admin")}
            counts["fleet"] = (len(rows_fleet), len(rows_fleet))
            html = _render_folder_html(
                folder=folder,
                rows=list(rows_fleet[:1]) if folder == "fleet" else [],
                counts=counts,
                start=0,
                page_size=1,
                total_in_folder=len(rows_fleet) if folder == "fleet" else 0,
            )
            return type("_Snap", (), {"selected_html": html})()

        def delete_messages_on_current_page(
            self, server_msg_ids: Sequence[str] = (), *, all_on_page_persisted: bool = False, **_kw: object
        ) -> tuple[bool, str]:
            del_set = {str(r["sid"]) for r in rows_fleet[:1]} if all_on_page_persisted else set(server_msg_ids)
            rows_fleet[:] = [r for r in rows_fleet if str(r["sid"]) not in del_set]
            clock["mono"] += 1.0
            counts = {k: (0, 0) for k in ("normal", "alliance", "spio", "battle", "admin")}
            counts["fleet"] = (len(rows_fleet), len(rows_fleet))
            return True, _render_folder_html(
                folder="fleet",
                rows=list(rows_fleet[:1]),
                counts=counts,
                start=0,
                page_size=1,
                total_in_folder=len(rows_fleet),
            )

    cli = _MultiPageClient()
    bridge = _make_bridge(tmp_path, pg_dsn, cli, full_boost_enabled=True, inbox_sweep_hour_utc=20)
    try:
        today, _ = utc_day_and_hour(clock["wall"])
        assert bridge.ctx.db is not None
        bridge.ctx.db.save_meta_json(
            "inbox_sweep_state",
            {
                "day_utc": today,
                "run_id": 1,
                "active": False,
                "done_day_utc": today,
                "event_emitted": True,
                "pages": 120,
                "deleted": 5000,
                "seconds": 900.0,
                "folder_totals": {"spio": 0, "battle": 0, "fleet": 3},
            },
            ts=clock["wall"] - 600.0,
        )
        live_st = _sample_state(ts=clock["wall"], unread={"fleet": 3})
        bridge.state_cache.record_state(live_st, fetched_home=True)

        # /bot_status reports due=True ('boost_backlog') despite done_day_utc == today and hour 16 < 20
        with patch("time.time", side_effect=lambda: clock["wall"]):
            sw_status = bridge.get_bot_control()["inbox_sweep"]
        assert sw_status["due"] is True
        assert sw_status["reason"] == "boost_backlog"

        # Single scheduled slice drains ALL 3 fleet pages without stopping at 1 page or daily cap!
        res = bridge.intel_sync.inbox_sweep_locked(
            cli,
            live_st,
            dry_run=False,
            scheduled=True,
            clock_fn=lambda: clock["mono"],
            wall_clock_fn=lambda: clock["wall"],
        )
        assert res["ok"] is True
        assert res["completed"] is True
        assert res["reason"] == "completed"
        assert res["deleted"] == 3
        assert rows_fleet == []

        # Immediately quiescent without needing a fresh internalHome poll!
        assert bridge.ctx.last_state is not None
        assert bridge.ctx.last_state.unread_messages.get("fleet") == 0
        with patch("time.time", side_effect=lambda: clock["wall"]):
            sw_after = bridge.get_bot_control()["inbox_sweep"]
        assert sw_after["due"] is False
        assert sw_after["reason"] == "already_done_today"

        # New unread mail on a newer GameState re-triggers Full Boost backlog sweep cleanly
        clock["wall"] += 120.0
        bridge.state_cache.record_state(_sample_state(ts=clock["wall"], unread={"fleet": 2}), fetched_home=True)
        with patch("time.time", side_effect=lambda: clock["wall"]):
            sw_new = bridge.get_bot_control()["inbox_sweep"]
        assert sw_new["due"] is True
        assert sw_new["reason"] == "boost_backlog"

        # Yield immediately on P0 hostile alert even with Full Boost ON
        hostile_st = _sample_state(
            ts=clock["wall"],
            unread={"fleet": 5},
            fleet_alerts=(
                FleetAlert(
                    mission="ATTACK",
                    hostile=True,
                    summary="Incoming attack",
                    target_coords="02:380:12",
                    origin_coords="02:390:01",
                    attacker="Raider",
                    remaining_seconds=300.0,
                    arrival_ts=clock["wall"] + 300.0,
                ),
            ),
        )
        res_hostile = bridge.intel_sync.inbox_sweep_locked(
            cli,
            hostile_st,
            dry_run=False,
            scheduled=True,
            clock_fn=lambda: clock["mono"],
            wall_clock_fn=lambda: clock["wall"],
        )
        assert res_hostile["deferred"] is True and res_hostile["reason"] == "hostile_alert"

        # Yield immediately on stale watch home observation even with Full Boost ON
        spy_watch_st = _sample_state(
            ts=clock["wall"],
            unread={"fleet": 5},
            fleet_alerts=(
                FleetAlert(
                    mission="SPY",
                    hostile=False,
                    summary="Incoming spy",
                    target_coords="02:380:12",
                    remaining_seconds=180.0,
                    arrival_ts=clock["wall"] + 180.0,
                ),
            ),
        )
        bridge.state_cache.record_state(spy_watch_st, fetched_home=True)
        bridge.ctx.last_home_check_ts = clock["wall"] - 25.0
        res_watch = bridge.intel_sync.inbox_sweep_locked(
            cli,
            spy_watch_st,
            dry_run=False,
            scheduled=True,
            clock_fn=lambda: clock["mono"],
            wall_clock_fn=lambda: clock["wall"],
        )
        assert res_watch["deferred"] is True and res_watch["reason"] == "watch_home_stale"
    finally:
        bridge.close()


def test_open_page_delete_runs_after_slow_expand_exhausts_slice_timer(tmp_path: Path, pg_dsn: str) -> None:
    """When row expansion eats the `45s` slice budget, already-open page still runs delete unless safety yields."""
    clock = {"mono": 100.0, "wall": _BASE_TS}
    delete_headrooms: list[float] = []
    trigger_hostile_during_expand = {"active": False}
    page_rows = [
        {"sid": "701", "subject": "Combat [02:380:20]", "needs_read": True, "expanded": False},
        {
            "sid": "702",
            "subject": "Combat [02:380:21]",
            "body": "Attacker Lost: 0 Defender Destroyed 1.000 Looted Pig iron 5.000 Metal 4.000",
            "expanded": True,
        },
        {
            "sid": "703",
            "subject": "Combat [02:380:22]",
            "body": "Attacker Lost: 0 Defender Destroyed 1.000 Looted Pig iron 5.000 Metal 4.000",
            "expanded": True,
        },
    ]

    class _SlowExpandClient:
        driver = object()
        last_expand_fetch_count = 0
        last_delete_single_clicks = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()
        last_message_ui_warnings: tuple[str, ...] = ()

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def _counts(self) -> dict[str, tuple[int, int]]:
            return {
                "normal": (0, 0),
                "alliance": (0, 0),
                "spio": (0, 0),
                "battle": (len(page_rows), len(page_rows)),
                "fleet": (0, 0),
                "admin": (0, 0),
            }

        def open_messages(self, msg_type: str = "", **_kw: object) -> str:
            folder = msg_type or "battle"
            return _render_folder_html(
                folder=folder, rows=list(page_rows) if folder == "battle" else [], counts=self._counts()
            )

        def expand_collapsed_messages_on_page(self, **_kw: object) -> str | None:
            # Consume more than 45s slice budget expanding 1 row!
            clock["mono"] += INBOX_SWEEP_SLICE_MAX_SECONDS + 5.0
            for r in page_rows:
                if r.get("needs_read") and not r.get("expanded"):
                    r["expanded"] = True
                    r["body"] = "Attacker Lost: 0 Defender Destroyed 1.000 Looted Pig iron 9.000 Metal 2.000"
                    self.last_expand_fetch_count = 1
                    break
            if trigger_hostile_during_expand["active"]:
                bridge.ctx.bot_control["hostile_alert_active"] = True
            return _render_folder_html(folder="battle", rows=list(page_rows), counts=self._counts())

        def read_page_frames(self, **_kw: object) -> object:
            return type(
                "_Snap",
                (),
                {"selected_html": _render_folder_html(folder="battle", rows=list(page_rows), counts=self._counts())},
            )()

        def delete_messages_on_current_page(
            self,
            server_msg_ids: Sequence[str] = (),
            *,
            all_on_page_persisted: bool = False,
            deadline_mono: float | None = None,
            **_kw: object,
        ) -> tuple[bool, str]:
            if deadline_mono is not None:
                delete_headrooms.append(float(deadline_mono) - clock["mono"])
            del_set = {str(r["sid"]) for r in page_rows} if all_on_page_persisted else set(server_msg_ids)
            page_rows[:] = [r for r in page_rows if str(r["sid"]) not in del_set]
            clock["mono"] += 1.5
            return True, _render_folder_html(folder="battle", rows=list(page_rows), counts=self._counts())

    cli = _SlowExpandClient()
    bridge = _make_bridge(tmp_path, pg_dsn, cli, full_boost_enabled=True)
    try:
        # 1) Safety clear: even though expand pushed mono +50s (>45s budget), delete grace allows deleting all 3 rows!
        st = _sample_state(ts=clock["wall"], unread={"battle": 3})
        res = bridge.intel_sync.inbox_sweep_locked(
            cli,
            st,
            dry_run=False,
            scheduled=True,
            clock_fn=lambda: clock["mono"],
            wall_clock_fn=lambda: clock["wall"],
        )
        assert res["ok"] is True
        assert res["deleted"] == 3
        assert len(delete_headrooms) == 1 and delete_headrooms[0] >= 4.0

        # 2) If safety yield triggers during slow expand, delete MUST NOT run!
        delete_headrooms.clear()
        page_rows[:] = [
            {"sid": "704", "subject": "Combat [02:380:23]", "needs_read": True, "expanded": False},
            {
                "sid": "705",
                "subject": "Combat [02:380:24]",
                "body": "Attacker Lost: 0 Defender Destroyed 1.000 Looted Pig iron 1.000 Metal 1.000",
                "expanded": True,
            },
        ]
        trigger_hostile_during_expand["active"] = True
        clock["wall"] += 60.0
        st2 = _sample_state(ts=clock["wall"], unread={"battle": 2})
        res2 = bridge.intel_sync.inbox_sweep_locked(
            cli,
            st2,
            dry_run=False,
            scheduled=True,
            clock_fn=lambda: clock["mono"],
            wall_clock_fn=lambda: clock["wall"],
        )
        assert res2["reason"] == "hostile_alert"
        assert delete_headrooms == []
        assert len(page_rows) == 2
    finally:
        bridge.close()


def test_commander_full_boost_inbox_sweep_runs_every_tick_with_5s_sleep_cap() -> None:
    """With Full Boost ON, Commander runs `inbox_sweep` every tick (no 3-tick wait) and caps inter-slice sleep <=5s."""
    cmds_order: list[str] = []
    sleeps: list[float] = []
    mono = [1000.0]

    class _BoostLoopApi:
        def health(self) -> dict[str, object]:
            return {"ok": True}

        def get_bot_control(self) -> dict[str, object]:
            return {
                "paused": False,
                "captcha_blocked": False,
                "login_blocked": False,
                "inbox_sweep": {"enabled": True, "due": True, "reason": "boost_backlog"},
            }

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            _ = include_buildings
            return _sample_state()

        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            cmd = str(payload.get("command") or "")
            cmds_order.append(cmd)
            if cmd == "plan":
                return {"ok": True, "effective_planner_mode": "priority", "state": _sample_state(), "actions": []}
            if cmd == "inbox_sweep":
                return {"ok": True, "resumable": True, "completed": False, "deferred": False}
            return {"ok": True, "executed": True}

        def close(self) -> None:
            return None

    def _sleep(sec: float) -> None:
        sleeps.append(float(sec))
        mono[0] += float(sec)

    opts = CommanderOptions(
        api_url="http://127.0.0.1:19999",
        live=True,
        once=False,
        loop=True,
        interval=None,
        max_ticks=3,
        max_actions=1,
        log_dir=None,
    )
    run_commander_loop(
        opts,
        api=_BoostLoopApi(),
        config_loader=lambda _p: StrategyConfig(
            planner_mode="priority",
            full_boost_enabled=True,
            allow_research=False,
            allow_shipyard=False,
        ),
        logger=logging.getLogger("test.inbox_sweep.full_boost"),
        jitter_fn=lambda a, _b: a,
        sleep_fn=_sleep,
        monotonic_fn=lambda: mono[0],
    )
    assert cmds_order.count("inbox_sweep") == 3
    assert len(sleeps) == 2
    assert all(0.0 < s <= 5.0 for s in sleeps), f"Expected <=5.0s inter-slice sleep in Full Boost, got {sleeps}"
