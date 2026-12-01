"""Hermetic tests for reload-safe shutdown (a-d) and incremental boot/deferred snapshot (e)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import io
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import psycopg
import pytest
import requests

from backend.core.browser_restart import fresh_login_flag_path
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
)
from backend.runtime.api.http_server import create_api_server
from backend.runtime.bridge import GameApiBridge
from backend.runtime.cli_support import (
    API_RELOAD_GRACE_SECONDS,
    resolve_api_reload_grace_seconds,
)
from backend.runtime.reloader import watch_and_run
from backend.session import auth as session_auth
from backend.session.client import GameBrowserClient, PageViewLimiter
from backend.session.executor import ExecutionResult


def _sample_state(*, now_ts: float | None = None) -> GameState:
    ts = time.time() if now_ts is None else float(now_ts)
    planet = PlanetState(
        planet_id=12476,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=-5,
        fields_used=120,
        fields_max=280,
        resources=Resources(250_000, 180_000, 120_000, 60_000),
        storage=Resources(1_000_000, 1_000_000, 1_000_000, 1_000_000),
        energy=EnergyBalance(8000, 4000),
        buildings={"b1": 20, "b2": 18, "b3": 16, "b4": 14, "b5": 18, "b6": 10},
        ships={"s1": 20, "s3": 40, "s10": 10, "s11": 5},
        building_offers=(
            BuildingOffer(
                building_id=1,
                name="Pig iron mine",
                current_level=20,
                target_level=21,
                cost=Resources(10_000, 5_000, 0, 0),
                can_build=True,
                status_text="Build",
                build_href="indexInternal.es?action=internalBuildings&bau=1",
            ),
        ),
    )
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="Operator",
        timestamp=ts,
        planets=(planet,),
        active_planet_id=12476,
        researches={"r1": 10, "r2": 10},
        research_names={"r1": "Mining", "r2": "Energy"},
    )


class _FakeClient:
    def __init__(self, state: GameState, *, on_read: threading.Event | None = None) -> None:
        self._state = state
        self._on_read = on_read
        self.driver = None
        self.current_url = "https://example.invalid/indexInternal.es?action=internalHome"

    def ensure_in_game(self, *, priority: str = "normal") -> None:
        _ = priority

    def read_full_snapshot(self, **_kwargs: object) -> GameState:
        if self._on_read is not None:
            self._on_read.set()
        return self._state


class _SlowGateExecutor:
    """Executor that pauses inside `execute_action` so tests can trigger SIGTERM/shutdown mid-flight."""

    def __init__(
        self,
        *,
        entered_ev: threading.Event,
        release_ev: threading.Event,
        seen_marker: list[object],
        seen_paths: list[Path] | None = None,
        sessions_dir: Path | None = None,
        abort_before_return: bool = False,
    ) -> None:
        self._entered = entered_ev
        self._release = release_ev
        self._seen_marker = seen_marker
        self._seen_paths = seen_paths if seen_paths is not None else []
        self._sessions_dir = sessions_dir
        self._abort_before_return = abort_before_return
        self.last_observed_active_planet_id: int | None = 12476
        self.last_observed_active_planet_confirmed: bool | None = True
        self.last_economy_rates: dict[int, dict[str, int]] = {}
        self.last_galaxy_slots: list[object] = []

    def drain_fallback_notices(self) -> list[str]:
        return []

    def execute_action(
        self,
        _client: object,
        state: GameState,
        action: PlannedAction,
        **_kwargs: object,
    ) -> ExecutionResult:
        if self._sessions_dir is not None:
            files = sorted(self._sessions_dir.glob(".inflight_browser_cmd_*.json"))
            for fp in files:
                self._seen_paths.append(fp)
                self._seen_marker.append(json.loads(fp.read_text(encoding="utf-8")))
        self._entered.set()
        self._release.wait(timeout=10.0)
        if self._abort_before_return:
            raise RuntimeError("simulated crash")
        return ExecutionResult(
            action=action,
            executed=True,
            dry_run=False,
            validated=True,
            message=f"Executed {action.kind} on [{action.planet_coords}]",
            updated_state=state,
        )


def _make_bridge(
    pg_dsn: str,
    state: GameState,
    *,
    defer_initial_snapshot: bool = False,
    sessions_dir: Path | None = None,
) -> GameApiBridge:
    @contextmanager
    def _client_factory(_port: int) -> Iterator[_FakeClient]:
        yield _FakeClient(state)

    bridge = GameApiBridge(
        db_path=pg_dsn,
        log_dir=None,
        client_factory=_client_factory,  # type: ignore[arg-type]
        ensure_session_fn=lambda: None,
        page_limiter=PageViewLimiter(max_views_per_minute=600, min_delay_range=(0.0, 0.0)),
        sessions_dir=sessions_dir,
        defer_initial_snapshot=defer_initial_snapshot,
    )
    bridge.ctx.last_state = state
    bridge.ctx.last_snapshot_at = time.monotonic()
    bridge.ctx.last_home_fetched = True
    bridge.ctx.last_home_at = time.monotonic()
    return bridge


def test_shutdown_drains_one_inflight_command_and_rejects_new_browser_and_planner_jobs(
    pg_dsn: str,
    tmp_path: Path,
) -> None:
    """Requirement (a) & (c): drain ONE in-flight action cleanly, reject new browser/planner work, clear marker."""
    state = _sample_state()
    sessions_dir = tmp_path / "sessions"
    bridge = _make_bridge(pg_dsn, state, sessions_dir=sessions_dir)
    entered_ev = threading.Event()
    release_ev = threading.Event()
    seen_markers: list[object] = []
    bridge.ctx.live_executor = _SlowGateExecutor(  # type: ignore[assignment]
        entered_ev=entered_ev,
        release_ev=release_ev,
        seen_marker=seen_markers,
        sessions_dir=sessions_dir,
    )

    server = create_api_server(bridge, host="127.0.0.1", port=0)
    port = int(server.server_address[1])
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    inflight_resp: dict[str, object] = {}

    def _run_inflight_build() -> None:
        r = requests.post(
            f"http://127.0.0.1:{port}/command",
            json={"command": "build", "planet_id": 12476, "building_id": 1, "dry_run": False},
            timeout=10.0,
        )
        inflight_resp["status"] = r.status_code
        inflight_resp["body"] = r.json()

    try:
        t_cmd = threading.Thread(target=_run_inflight_build, daemon=True)
        t_cmd.start()
        assert entered_ev.wait(timeout=5.0), "in-flight browser command did not reach execute_action"

        # Marker must already be persisted in PG naming the exact command/action while Selenium executes.
        assert len(seen_markers) == 1
        marker = seen_markers[0]
        assert isinstance(marker, dict)
        assert marker.get("command") == "build"
        assert marker.get("action_kind") == "BUILD"
        assert marker.get("planet_coords") == "02:380:12"

        # Start shutdown drain (simulating SIGTERM) while the ONE browser command is mid-flight.
        # First queue a second browser command on ctx.lock BEFORE shutdown to verify queued waiters also abort!
        queued_resp: dict[str, object] = {}

        def _run_queued_cmd() -> None:
            r = requests.post(
                f"http://127.0.0.1:{port}/command",
                json={"command": "home_check"},
                timeout=10.0,
            )
            queued_resp["status"] = r.status_code
            queued_resp["body"] = r.json()

        t_queued = threading.Thread(target=_run_queued_cmd, daemon=True)
        t_queued.start()
        deadline_q = time.monotonic() + 3.0
        while bridge.ctx.inflight_browser_waiters < 2 and time.monotonic() < deadline_q:
            time.sleep(0.01)

        bridge.begin_shutdown()

        # New browser command and /state must immediately be rejected with HTTP 503 shutting_down=True.
        r_new_cmd = requests.post(
            f"http://127.0.0.1:{port}/command",
            json={"command": "home_check"},
            timeout=5.0,
        )
        assert r_new_cmd.status_code == 503
        assert r_new_cmd.json().get("shutting_down") is True

        r_new_state = requests.get(f"http://127.0.0.1:{port}/state", timeout=5.0)
        assert r_new_state.status_code == 503
        assert r_new_state.json().get("shutting_down") is True

        # New planner jobs must also be refused once shutdown starts.
        r_co = requests.post(
            f"http://127.0.0.1:{port}/command",
            json={"command": "config_optimizer_run", "sync": False},
            timeout=5.0,
        )
        assert r_co.status_code == 200
        assert r_co.json().get("closed") is True

        # Start bridge.close() in background — it must wait for the ONE in-flight command to finish!
        close_done = threading.Event()
        close_elapsed: list[float] = []

        def _do_close() -> None:
            t0 = time.monotonic()
            bridge.close(browser_drain_timeout_s=5.0, persist_lock_timeout_s=1.0)
            close_elapsed.append(time.monotonic() - t0)
            close_done.set()

        t_close = threading.Thread(target=_do_close, daemon=True)
        t_close.start()
        time.sleep(0.15)
        assert not close_done.is_set(), "close() must wait for the in-flight browser command before closing DB"

        # Release the in-flight command: it finishes, records action_history, clears marker, sends HTTP 200.
        release_ev.set()
        t_cmd.join(timeout=5.0)
        t_queued.join(timeout=5.0)
        t_close.join(timeout=5.0)
        assert close_done.is_set()
        assert inflight_resp.get("status") == 200
        assert isinstance(inflight_resp.get("body"), dict)
        assert inflight_resp["body"].get("executed") is True
        assert queued_resp.get("status") == 503
        assert isinstance(queued_resp.get("body"), dict)
        assert queued_resp["body"].get("shutting_down") is True
    finally:
        server.shutdown()
        server.server_close()
        srv_thread.join(timeout=5.0)

    # Reopen a fresh bridge on the same PG DB: action recorded, marker file removed, zero PG meta rows added.
    assert list(sessions_dir.glob(".inflight_browser_cmd_*.json")) == []
    with _make_bridge(pg_dsn, state, sessions_dir=sessions_dir) as b2:
        assert b2.ctx.db is not None
        assert b2.ctx.db.load_meta_json("inflight_browser_command") is None
        recent = b2.ctx.db.get_recent_actions(limit=10)
        assert any(r.get("kind") == "BUILD" and bool(r.get("executed")) for r in recent)
        unclean = b2.ctx.db.get_runtime_events(kinds=("unclean_shutdown",), limit=10)
        assert unclean == []


def test_shutdown_cancels_planner_worker_within_1_5s(pg_dsn: str) -> None:
    """Requirement (a): an active planner job/subprocess cancels inside 1.5 s on close()."""
    state = _sample_state()
    bridge = _make_bridge(pg_dsn, state)
    started_ev = threading.Event()

    def _fake_sleep_subprocess(
        _ctx: object,
        *,
        kind: str,
        job_id: str,
        request: object,
        progress_cb: object = None,
    ) -> dict[str, object]:
        _ = (kind, job_id, request, progress_cb)
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            started_ev.set()
            deadline = time.monotonic() + 30.0
            while not bridge.ctx.planner_closed and time.monotonic() < deadline:
                time.sleep(0.02)
            proc.terminate()
            proc.wait(timeout=1.0)
            raise RuntimeError("cancelled")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=1.0)

    with patch(
        "backend.runtime.bridge._planner_proc.run_planner_job_in_subprocess", side_effect=_fake_sleep_subprocess
    ):
        resp = bridge.handle_command({"command": "config_optimizer_run", "sync": False})
        assert resp.get("ok") is True
        assert started_ev.wait(timeout=5.0)
        t0 = time.monotonic()
        bridge.close(browser_drain_timeout_s=2.0, persist_lock_timeout_s=0.5)
        elapsed = time.monotonic() - t0
    assert elapsed <= 1.5, f"Planner cancellation exceeded 1.5s budget: {elapsed:.3f}s"
    assert bridge.ctx.db_closed is True


def test_reloader_waits_bounded_grace_for_clean_drain_and_kills_wedged_child(tmp_path: Path) -> None:
    """Requirement (b): reloader waits up to `grace_seconds` for clean drain, then SIGKILLs wedged children."""
    assert resolve_api_reload_grace_seconds() == API_RELOAD_GRACE_SECONDS
    with patch.dict("os.environ", {"SPACEINVASION_RELOAD_GRACE_SECONDS": "90"}):
        assert resolve_api_reload_grace_seconds() == 90.0

    # Part 1: child catches SIGTERM, drains 0.35s, writes clean marker, exits 0 -> NO SIGKILL!
    watched = tmp_path / "watched_clean.py"
    watched.write_text("V = 1\n", encoding="utf-8")
    ready1 = tmp_path / "ready1.flag"
    drained_flag = tmp_path / "drained.flag"
    exit_second = tmp_path / "exit_second.flag"

    child_clean = (
        "import pathlib, signal, sys, time; "
        f"r1 = pathlib.Path({str(ready1)!r}); "
        f"dr = pathlib.Path({str(drained_flag)!r}); "
        f"ex = pathlib.Path({str(exit_second)!r}); "
        "stopping = False\n"
        "def _h(_s, _f):\n"
        "    global stopping\n"
        "    stopping = True\n"
        "signal.signal(signal.SIGTERM, _h)\n"
        "if ex.exists():\n"
        "    sys.exit(0)\n"
        "r1.write_text('1', encoding='utf-8')\n"
        "while not stopping:\n"
        "    time.sleep(0.02)\n"
        "time.sleep(0.35)\n"
        "dr.write_text('clean', encoding='utf-8')\n"
        "sys.exit(0)\n"
    )

    def _trigger_reload() -> None:
        deadline = time.monotonic() + 5.0
        while not ready1.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        exit_second.write_text("1", encoding="utf-8")
        watched.write_text("V = 2\n", encoding="utf-8")

    t_ed = threading.Thread(target=_trigger_reload, daemon=True)
    t_ed.start()
    out_buf = io.StringIO()
    with patch("sys.stdout", out_buf):
        rc = watch_and_run(
            label="API_TEST",
            cmd=[sys.executable, "-c", child_clean],
            watch_paths=[watched],
            poll_interval=0.05,
            debounce_seconds=0.05,
            grace_seconds=3.0,
        )
    t_ed.join(timeout=5.0)
    assert rc == 0
    assert drained_flag.read_text(encoding="utf-8") == "clean"
    assert "closed cleanly" in out_buf.getvalue()

    # Part 2: child ignores SIGTERM -> reloader escalates to SIGKILL after bounded grace_seconds.
    watched2 = tmp_path / "watched_stuck.py"
    watched2.write_text("V = 1\n", encoding="utf-8")
    ready2 = tmp_path / "ready2.flag"
    exit_second2 = tmp_path / "exit_second2.flag"
    child_stuck = (
        "import pathlib, signal, sys, time; "
        f"r2 = pathlib.Path({str(ready2)!r}); "
        f"ex2 = pathlib.Path({str(exit_second2)!r}); "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "if ex2.exists():\n"
        "    sys.exit(0)\n"
        "r2.write_text('1', encoding='utf-8')\n"
        "time.sleep(30)\n"
    )

    def _trigger_reload2() -> None:
        deadline = time.monotonic() + 5.0
        while not ready2.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        exit_second2.write_text("1", encoding="utf-8")
        watched2.write_text("V = 2\n", encoding="utf-8")

    t_ed2 = threading.Thread(target=_trigger_reload2, daemon=True)
    t_ed2.start()
    out_buf2 = io.StringIO()
    t_kill0 = time.monotonic()
    with patch("sys.stdout", out_buf2):
        rc2 = watch_and_run(
            label="API_STUCK",
            cmd=[sys.executable, "-c", child_stuck],
            watch_paths=[watched2],
            poll_interval=0.05,
            debounce_seconds=0.05,
            grace_seconds=0.2,
        )
    kill_elapsed = time.monotonic() - t_kill0
    t_ed2.join(timeout=5.0)
    assert rc2 == 0
    assert kill_elapsed < 3.0
    assert "killed by SIGKILL" in out_buf2.getvalue()


def test_unclean_shutdown_marker_emits_single_runtime_event_on_next_boot(pg_dsn: str, tmp_path: Path) -> None:
    """Requirement (c): surviving in-flight marker writes ONE `unclean_shutdown` event naming what was in flight."""
    state = _sample_state()
    sessions_dir = tmp_path / "sessions"
    seen_markers: list[object] = []
    seen_paths: list[Path] = []
    entered_ev = threading.Event()
    release_ev = threading.Event()
    release_ev.set()

    # Run one real browser command to discover the exact atomic marker file path, then simulate SIGKILL mid-TRANSPORT.
    with _make_bridge(pg_dsn, state, sessions_dir=sessions_dir) as b_seed:
        b_seed.ctx.live_executor = _SlowGateExecutor(  # type: ignore[assignment]
            entered_ev=entered_ev,
            release_ev=release_ev,
            seen_marker=seen_markers,
            seen_paths=seen_paths,
            sessions_dir=sessions_dir,
        )
        b_seed.handle_command({"command": "build", "planet_id": 12476, "building_id": 1, "dry_run": False})
    assert len(seen_paths) == 1
    marker_path = seen_paths[0]
    assert not marker_path.exists(), "marker file must be removed on clean command completion"

    marker_path.write_text(
        json.dumps(
            {
                "command": "transport",
                "action_kind": "TRANSPORT",
                "planet_coords": "02:380:12",
                "target_name": "Transport -> 02:380:06 (#TB Planet)",
                "boot_id": "deadbeef",
                "pid": 127644,
                "started_ts": round(time.time() - 42.0, 3),
                "dry_run": False,
            }
        ),
        encoding="utf-8",
    )

    # Next boot detects marker, emits ONE `unclean_shutdown` event naming the in-flight transport, and removes it.
    with _make_bridge(pg_dsn, state, sessions_dir=sessions_dir) as b_boot1:
        assert b_boot1.ctx.db is not None
        assert not marker_path.exists()
        events = b_boot1.ctx.db.get_runtime_events(kinds=("unclean_shutdown",), limit=10)
        assert len(events) == 1
        ev = events[0]
        assert "transport" in str(ev.get("message") or "").lower()
        assert "02:380:12" in str(ev.get("message") or "")
        det = ev.get("details")
        assert isinstance(det, dict)
        assert det.get("command") == "transport"
        assert det.get("action_kind") == "TRANSPORT"
        assert det.get("planet_coords") == "02:380:12"
        assert "02:380:06" in str(det.get("target_name") or "")

    # Subsequent clean boot must NOT emit a duplicate `unclean_shutdown` event.
    with _make_bridge(pg_dsn, state, sessions_dir=sessions_dir) as b_boot2:
        assert b_boot2.ctx.db is not None
        events2 = b_boot2.ctx.db.get_runtime_events(kinds=("unclean_shutdown",), limit=10)
        assert len(events2) == 1


def test_persist_never_waits_on_browser_lock_longer_than_budget(pg_dsn: str) -> None:
    """Requirement (d): close() bounds browser-lock wait to `persist_lock_timeout_s` and still persists state."""
    state = _sample_state()
    bridge = _make_bridge(pg_dsn, state)
    bridge.ctx.page_limiter.record_view(3)
    bridge.ctx.bot_control["paused"] = True

    lock_held = threading.Event()
    release_lock = threading.Event()

    def _hog_browser_lock() -> None:
        bridge.ctx.lock.acquire()
        try:
            lock_held.set()
            release_lock.wait(timeout=10.0)
        finally:
            bridge.ctx.lock.release()

    hog = threading.Thread(target=_hog_browser_lock, daemon=True)
    hog.start()
    assert lock_held.wait(timeout=5.0)

    try:
        t0 = time.monotonic()
        bridge.close(browser_drain_timeout_s=0.15, persist_lock_timeout_s=0.15)
        elapsed = time.monotonic() - t0
    finally:
        release_lock.set()
        hog.join(timeout=5.0)

    assert elapsed < 0.8, f"close() waited beyond persist_lock_timeout_s budget: {elapsed:.3f}s"
    assert bridge.ctx.db_closed is True

    # Verify runtime_state WAS persisted despite ctx.lock being held past budget.
    with _make_bridge(pg_dsn, state) as b_check:
        assert b_check.ctx.db is not None
        rt = b_check.ctx.db.load_runtime_state()
        bc = rt.get("bot_control")
        assert isinstance(bc, dict)
        assert bc.get("paused") is True


def test_incremental_message_backfill_and_deferred_initial_snapshot(pg_dsn: str) -> None:
    """Requirement (e): startup backfill only scans rows > reports_backfill_v2, and deferred boot snapshot works."""
    state = _sample_state()
    with _make_bridge(pg_dsn, state) as b1:
        assert b1.ctx.db is not None

    # Insert 2 old messages and stamp reports_backfill_v2 at row 2, then insert 1 new battle message (row 3).
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO game_messages (ingested_ts, msg_uid, server_msg_id, folder_type, category, "
                "msg_date_text, sender, subject, coords, body_text, raw_html, parsed_json, deleted_in_game) VALUES "
                "(1700000001, 'uid:old1', 'old1', 'general', 'other', '11/16/2026 10:00:00', 'Sys', 'Old1', '', 'old body 1', '', '{}', 0), "
                "(1700000002, 'uid:old2', 'old2', 'general', 'other', '11/16/2026 10:01:00', 'Sys', 'Old2', '', 'old body 2', '', '{}', 0) "
                "RETURNING id"
            )
            old_ids = [r[0] for r in cur.fetchall()]
            prev_max = max(old_ids)
            cur.execute(
                "INSERT INTO meta (key, value, updated_ts) VALUES ('reports_backfill_v2', %s, %s) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_ts = EXCLUDED.updated_ts",
                (str(prev_max), time.time()),
            )
            # Corrupt old row 1's category to sentinel 'untouched_old' — incremental backfill must NOT re-scan it!
            cur.execute("UPDATE game_messages SET category = 'untouched_old' WHERE id = %s", (old_ids[0],))
            cur.execute(
                "INSERT INTO game_messages (ingested_ts, msg_uid, server_msg_id, folder_type, category, "
                "msg_date_text, sender, subject, coords, body_text, raw_html, parsed_json, deleted_in_game) VALUES "
                "(1700000099, 'uid:new3', 'new3', 'battle', 'battle_report', '11/16/2026 18:40:00', 'System', "
                "'Battle report Spacia [02:383:02]', '02:383:02', 'Battle report #998877 Attacker Operator vs Defender Spacia [02:383:02] Winner: Attacker', "
                "%s, '{}', 0) RETURNING id",
                (
                    '<div data-battle-json=\'{"ok":true,"id":998877,"winner":1,"rounds":1,'
                    '"stolen":[{"r":1,"v":"1.000"},{"r":2,"v":"2.000"},{"r":3,"v":"0"},{"r":4,"v":"0"}],'
                    '"rubble":[],"attacker":{"name":"Operator","lost":0},"defender":{"name":"Spacia","lost":0}}\'></div>',
                ),
            )
            new_id = cur.fetchone()[0]

    # Boot with defer_initial_snapshot=True: snapshot is NOT built synchronously in __init__, yet /health & /bot_status work!
    with _make_bridge(pg_dsn, state, defer_initial_snapshot=True) as b2:
        assert b2.ctx.snapshot_publisher.current() is None
        assert b2.ctx.snapshot_dirty is True
        h = b2.health()
        assert isinstance(h, dict)
        assert "debug_port_open" in h and "bot_control" in h
        bc = b2.get_bot_control()
        assert bc.get("ok") is True

        # Background warm-up populates the snapshot cleanly.
        assert b2.schedule_initial_snapshot_rebuild() is True
        assert b2.wait_for_snapshot_rebuild(timeout_s=10.0) is True
        assert b2.ctx.snapshot_publisher.current() is not None

    # Verify incremental backfill stamped new_id, backfilled battle_report #998877, and NEVER re-touched old row 1!
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM meta WHERE key = 'reports_backfill_v2'")
            assert cur.fetchone()[0] == str(new_id)
            cur.execute("SELECT category FROM game_messages WHERE id = %s", (old_ids[0],))
            assert cur.fetchone()[0] == "untouched_old"
            cur.execute("SELECT count(*) FROM battle_reports WHERE battle_id = '998877'")
            assert cur.fetchone()[0] == 1


def test_game_api_reload_child_skips_redundant_browser_attach_and_defers_snapshot(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement (e): hot-reload child with open debug port defers initial snapshot and skips throwaway attach."""
    import bin.game_api as game_api_cli

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text('{"planner_mode": "priority"}', encoding="utf-8")

    prepare_calls: list[str] = []
    bridge_kwargs: list[dict[str, object]] = []
    scheduled_bg: list[bool] = []

    class _InstantServer:
        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            return None

    real_bridge_cls = GameApiBridge

    def _spy_bridge(*args: object, **kwargs: object) -> GameApiBridge:
        bridge_kwargs.append(dict(kwargs))
        kwargs["db_path"] = pg_dsn
        kwargs["db_backend"] = None
        kwargs["db_url"] = None
        kwargs["log_dir"] = None
        b = real_bridge_cls(*args, **kwargs)  # type: ignore[arg-type]
        orig_sched = b.schedule_initial_snapshot_rebuild

        def _spy_sched() -> bool:
            scheduled_bg.append(True)
            return orig_sched()

        b.schedule_initial_snapshot_rebuild = _spy_sched  # type: ignore[method-assign]
        return b

    monkeypatch.setenv("SPACEINVASION_RELOAD_CHILD", "1")
    monkeypatch.setenv("SPACEINVASION_SESSIONS_DIR", str(sessions_dir))
    monkeypatch.setattr(game_api_cli, "is_debug_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        game_api_cli, "_prepare_browser_or_defer", lambda _a: (prepare_calls.append("called") or True, None)
    )
    monkeypatch.setattr(game_api_cli, "GameApiBridge", _spy_bridge)
    monkeypatch.setattr(game_api_cli, "create_api_server", lambda *_a, **_kw: _InstantServer())

    out_buf = io.StringIO()
    with patch("sys.stdout", out_buf):
        rc = game_api_cli.main(["--host", "127.0.0.1", "--port", "0", "--config", str(cfg_path)])

    assert rc == 0
    assert prepare_calls == [], "reload child with open Chrome port must skip redundant pre-listen Selenium attach"
    assert len(bridge_kwargs) == 1
    assert bridge_kwargs[0].get("defer_initial_snapshot") is True
    assert scheduled_bg == [True]
    assert "Shutdown complete" in out_buf.getvalue()


@pytest.mark.parametrize(
    ("gate_mode", "flag_key", "msg_key", "expected_msg"),
    [
        ("login", "login_blocked", "login_message", "Manual BitMeUp login required in Chrome"),
        ("captcha", "captcha_blocked", "captcha_message", "Turnstile CAPTCHA verification required"),
    ],
)
def test_game_api_reload_child_with_fresh_login_flag_preserves_gate_and_zero_browser_calls(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gate_mode: str,
    flag_key: str,
    msg_key: str,
    expected_msg: str,
) -> None:
    """Hot-reload child with persistent fresh-login flag & active gate must make 0 browser calls and keep gate state."""
    import bin.game_api as game_api_cli

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(
        json.dumps(
            {
                "planner_mode": "priority",
                "browser_fresh_login_on_restart": True,
                "allow_galaxy_scan": True,
            }
        ),
        encoding="utf-8",
    )

    # Seed PG with persisted state, fresh_login_flag_path on disk, and paused + login/captcha gate active.
    state = _sample_state()
    with GameApiBridge(
        db_path=pg_dsn,
        config_path=cfg_path,
        log_dir=None,
        sessions_dir=sessions_dir,
        ensure_session_fn=lambda: None,
        page_limiter=PageViewLimiter(max_views_per_minute=600, min_delay_range=(0.0, 0.0)),
    ) as seed_bridge:
        seed_bridge.state_cache.record_state(state, fetched_buildings=True, fetched_home=True)
        if gate_mode == "login":
            seed_bridge.record_login_pause(session_auth.SpaceInvasionAuthError(expected_msg))
        else:
            seed_bridge.record_antibot_pause(session_auth.AntiBotChallengeError(expected_msg))

    flag_file = fresh_login_flag_path(sessions_dir, "default")
    assert flag_file.exists(), "persistent fresh_login_flag_path must exist when browser_fresh_login_on_restart=True"

    prepare_calls: list[str] = []
    attach_calls: list[str] = []
    login_calls: list[str] = []
    observed: dict[str, object] = {}

    def _forbid_attach(*_a: object, **_kw: object) -> object:
        attach_calls.append("attach")
        raise AssertionError("GameBrowserClient.attach must not be called during gated hot-reload")

    def _forbid_login(*_a: object, **_kw: object) -> object:
        login_calls.append("login")
        raise AssertionError("login_with_browser must not be called during gated hot-reload")

    real_bridge_cls = GameApiBridge

    def _spy_bridge(*args: object, **kwargs: object) -> GameApiBridge:
        kwargs["db_path"] = pg_dsn
        kwargs["db_backend"] = None
        kwargs["db_url"] = None
        kwargs["log_dir"] = None
        return real_bridge_cls(*args, **kwargs)  # type: ignore[arg-type]

    class _CheckingServer:
        def __init__(self, bridge: GameApiBridge) -> None:
            self._bridge = bridge

        def serve_forever(self) -> None:
            # Let deferred snapshot rebuild AND sweep worker loop spin briefly while gated.
            observed["snapshot_settled"] = self._bridge.wait_for_snapshot_rebuild(timeout_s=10.0)
            time.sleep(0.15)
            observed["bot_status"] = self._bridge.get_bot_control()
            observed["health"] = self._bridge.health()
            observed["dashboard"] = self._bridge.dashboard(refresh=False)
            raise KeyboardInterrupt

        def server_close(self) -> None:
            return None

    monkeypatch.setenv("SPACEINVASION_RELOAD_CHILD", "1")
    monkeypatch.setenv("SPACEINVASION_SESSIONS_DIR", str(sessions_dir))
    monkeypatch.setattr(game_api_cli, "is_debug_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr("backend.session.browser.is_debug_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        game_api_cli,
        "_prepare_browser_or_defer",
        lambda _a: (prepare_calls.append("prepare") or True, None),
    )
    monkeypatch.setattr(GameBrowserClient, "attach", classmethod(lambda cls, *a, **kw: _forbid_attach(*a, **kw)))
    monkeypatch.setattr("backend.session.browser.login_with_browser", _forbid_login)
    monkeypatch.setattr(game_api_cli, "ensure_debug_browser_ready", _forbid_login)
    monkeypatch.setattr("backend.runtime.bridge._sweep_worker.random.uniform", lambda _a, _b: 0.02)
    monkeypatch.setattr(game_api_cli, "GameApiBridge", _spy_bridge)
    monkeypatch.setattr(
        game_api_cli,
        "create_api_server",
        lambda bridge, **_kw: _CheckingServer(bridge),
    )

    out_buf = io.StringIO()
    with patch("sys.stdout", out_buf):
        rc = game_api_cli.main(["--host", "127.0.0.1", "--port", "0", "--config", str(cfg_path)])

    assert rc == 0
    assert prepare_calls == [], "hot-reload child must skip _prepare_browser_or_defer even with fresh_login flag"
    assert attach_calls == [], "hot-reload child must never attach Selenium to Chrome while gated"
    assert login_calls == [], "hot-reload child must never invoke login_with_browser while gated"
    assert observed.get("snapshot_settled") is True

    bot_status = observed["bot_status"]
    assert isinstance(bot_status, dict)
    assert bot_status.get("paused") is True
    assert bot_status.get(flag_key) is True
    assert expected_msg in str(bot_status.get(msg_key) or "")

    health = observed["health"]
    assert isinstance(health, dict)
    assert health.get("in_game") is False
    h_bc = health["bot_control"]
    assert isinstance(h_bc, dict)
    assert h_bc.get("paused") is True
    assert h_bc.get(flag_key) is True
    assert expected_msg in str(h_bc.get(msg_key) or "")

    dash = observed["dashboard"]
    assert isinstance(dash, dict)
    d_bc = dash["bot_control"]
    assert isinstance(d_bc, dict)
    assert d_bc.get("paused") is True
    assert d_bc.get(flag_key) is True
    assert expected_msg in str(d_bc.get(msg_key) or "")


def test_game_api_cold_start_with_fresh_login_flag_still_prepares_browser(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Genuine cold start (RELOAD_CHILD unset) still calls `_prepare_browser_or_defer` when fresh flag exists."""
    import bin.game_api as game_api_cli

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    flag_file = fresh_login_flag_path(sessions_dir, "default")
    flag_file.write_text("1\n", encoding="utf-8")
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text('{"planner_mode": "priority", "browser_fresh_login_on_restart": true}', encoding="utf-8")

    prepare_calls: list[str] = []

    class _InstantServer:
        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            return None

    real_bridge_cls = GameApiBridge

    def _spy_bridge(*args: object, **kwargs: object) -> GameApiBridge:
        kwargs["db_path"] = pg_dsn
        kwargs["db_backend"] = None
        kwargs["db_url"] = None
        kwargs["log_dir"] = None
        return real_bridge_cls(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.delenv("SPACEINVASION_RELOAD_CHILD", raising=False)
    monkeypatch.setenv("SPACEINVASION_SESSIONS_DIR", str(sessions_dir))
    monkeypatch.setattr(game_api_cli, "is_debug_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        game_api_cli,
        "_prepare_browser_or_defer",
        lambda _a: (prepare_calls.append("prepare") or True, None),
    )
    monkeypatch.setattr(game_api_cli, "GameApiBridge", _spy_bridge)
    monkeypatch.setattr(game_api_cli, "create_api_server", lambda *_a, **_kw: _InstantServer())

    out_buf = io.StringIO()
    with patch("sys.stdout", out_buf):
        rc = game_api_cli.main(["--host", "127.0.0.1", "--port", "0", "--config", str(cfg_path)])

    assert rc == 0
    assert prepare_calls == ["prepare"]
