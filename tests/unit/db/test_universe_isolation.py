"""Hermetic unit and PostgreSQL 16 integration tests for per-universe database isolation."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import MagicMock, patch
import urllib.error
import urllib.request
import uuid

import psycopg
import pytest

from backend.combat.points import load_rank_history, record_rank_snapshot
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.db.bootstrap import ensure_database_exists
from backend.db.dsn import (
    DEFAULT_PG_DB,
    build_default_postgres_url,
    extract_db_name,
    replace_db_name,
    resolve_database_config,
    resolve_postgres_db_name,
    validate_postgres_db_name,
)
from backend.db.migrations import NO_BACKUP
from backend.db.migrations.cli import build_cli_parser as build_migrate_cli_parser
from backend.db.repos import PlanetSnapshotInput, RankSnapshotInput, StateSnapshotInput
from backend.db.store import DatabaseStore
from backend.runtime.api.http_server import create_api_server
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.universe_guard import (
    UNIVERSE_MISMATCH_CATEGORY,
    UNIVERSE_MISMATCH_NOTIFICATION_CODE,
    UNIVERSE_STAMP_META_KEY,
    UniverseMismatchError,
    format_universe_mismatch_message,
    get_universe_stamp,
    is_universe_mismatch_blocked,
)
from backend.runtime.commander.errors import is_captcha_error
from backend.runtime.commander.wakeup import parse_bot_control_snapshot
from backend.runtime.postgres_ctl import ensure_postgres_container_ready
from scripts import enable_pg_stats, plan_outcomes_report, validate_adaptive_execution
from tests.pg_harness import get_shared_pg_harness


def _make_state(universe_id: int, *, planet_id: int = 12476, coords: str = "02:380:12", ts: float = 0.0) -> GameState:
    planet = PlanetState(
        planet_id=planet_id,
        name=f"HomeU{universe_id}",
        coords=coords,
        planet_type="normal",
        temperature=24,
        fields_used=40,
        fields_max=250,
        resources=Resources(12_000, 9_000, 6_000, 3_000),
        storage=Resources(100_000, 100_000, 100_000, 100_000),
        energy=EnergyBalance(1000, 500),
        buildings={"b1": 10, "b2": 8, "b3": 9, "b4": 7, "b5": 11},
    )
    return GameState(
        universe_id=universe_id,
        user_id=103603,
        nickname=f"cmdr_u{universe_id}",
        timestamp=ts or time.time(),
        planets=(planet,),
        active_planet_id=planet_id,
        researches={"r1": 4},
        speedup_factor=10.0,
    )


def _snapshot_db_audit_state(dsn: str) -> dict[str, object]:
    tables = (
        "state_snapshots",
        "planet_snapshots",
        "rank_snapshots",
        "latest_state_hot",
        "empire_planets_hot",
        "action_history",
        "hourly_production_history",
        "plan_eval_samples",
        "runtime_events",
        "ui_notifications",
        "economy_rates_cache",
        "strategy_config_store",
    )
    out: dict[str, object] = {}
    with psycopg.connect(dsn, autocommit=True) as conn:
        for tbl in tables:
            row = conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()
            out[tbl] = int(row[0]) if row is not None else 0
        meta_rows = conn.execute("SELECT key, value FROM meta ORDER BY key").fetchall()
        out["meta"] = [(str(r[0]), str(r[1])) for r in meta_rows]
    return out


def test_spaceinvasion_db_name_precedence_dsn_helpers_and_script_flags() -> None:
    assert resolve_postgres_db_name({}) == DEFAULT_PG_DB
    assert resolve_postgres_db_name({"SPACEINVASION_PG_DB": "legacy_db"}) == "legacy_db"
    assert (
        resolve_postgres_db_name({"SPACEINVASION_PG_DB": "legacy_db", "SPACEINVASION_DB_NAME": "spaceinvasion_u32"})
        == "spaceinvasion_u32"
    )

    url_default = build_default_postgres_url({"SPACEINVASION_DB_NAME": "spaceinvasion_u32"})
    assert extract_db_name(url_default) == "spaceinvasion_u32"

    # SPACEINVASION_DB_NAME overrides the DB segment inside SPACEINVASION_DB_URL (podman-compose pattern).
    compose_env = {
        "SPACEINVASION_CONTAINER": "1",
        "SPACEINVASION_DB_URL": "postgresql://spaceinvasion:pw@postgres:5432/spaceinvasion",
        "SPACEINVASION_DB_NAME": "spaceinvasion_u44",
    }
    cfg = resolve_database_config(env=compose_env)
    assert cfg.postgres_url == "postgresql://spaceinvasion:pw@postgres:5432/spaceinvasion_u44"

    # Explicit CLI --db-url stays authoritative over env overrides.
    cfg_cli = resolve_database_config(
        explicit_db_url="postgresql://u:p@127.0.0.1:5433/explicit_cli",
        env=compose_env,
    )
    assert cfg_cli.postgres_url == "postgresql://u:p@127.0.0.1:5433/explicit_cli"

    # Unix-socket query parameters are preserved verbatim when replacing the database name.
    sock_dsn = "postgresql:///test_1?host=/tmp/si_pgsock&user=postgres"
    assert replace_db_name(sock_dsn, "spaceinvasion_u99") == (
        "postgresql:///spaceinvasion_u99?host=/tmp/si_pgsock&user=postgres"
    )

    for bad_name in ("", "   ", "bad/name", "bad name", "bad\nname", "a" * 64):
        with pytest.raises(ValueError):
            validate_postgres_db_name(bad_name)

    # CLI scripts expose --db-name and honor SPACEINVASION_DB_NAME in default_dsn().
    with patch.dict(os.environ, {"SPACEINVASION_DB_NAME": "spaceinvasion_u77"}, clear=False):
        assert extract_db_name(enable_pg_stats.default_dsn()) == "spaceinvasion_u77"
    assert enable_pg_stats.build_parser().parse_args(["--db-name", "u88"]).db_name == "u88"
    assert plan_outcomes_report.build_parser().parse_args(["--db-name", "u88"]).db_name == "u88"
    assert build_migrate_cli_parser().parse_args(["--db-name", "u88", "status"]).db_name == "u88"


def test_auto_create_second_database_and_migrate_to_head() -> None:
    harness = get_shared_pg_harness()
    dsn_a = harness.create_database(prefix="uni_a", from_template=True)
    new_db_name = f"spaceinvasion_u32_{uuid.uuid4().hex[:8]}"
    dsn_b = harness.dsn_for(new_db_name)
    new_db_store_name = f"spaceinvasion_u33_{uuid.uuid4().hex[:8]}"
    dsn_c = harness.dsn_for(new_db_store_name)

    # Target database does not exist yet on the disposable Postgres server.
    with pytest.raises(psycopg.OperationalError, match="does not exist"):
        psycopg.connect(dsn_b, autocommit=True)

    # ensure_postgres_container_ready creates the missing database via maintenance connection.
    ready = ensure_postgres_container_ready(dsn_b, auto_start=False)
    assert ready["ok"] is True
    assert ready["created_database"] is True
    assert ready["started_container"] is False
    # Calling ensure_database_exists again is idempotent (already exists).
    assert ensure_database_exists(dsn_b) is False

    # Opening a bridge against the brand-new DB runs Alembic migrations to head cleanly.
    with tempfile.TemporaryDirectory(prefix="si_uni_auto_") as td:
        td_path = Path(td)
        bridge_a = GameApiBridge(
            debug_port=19999,
            env_file=td_path / "no.env",
            db_path=dsn_a,
            log_dir=None,
            ensure_session_fn=lambda: None,
        )
        bridge_b = GameApiBridge(
            debug_port=19999,
            env_file=td_path / "no.env",
            db_path=dsn_b,
            log_dir=None,
            ensure_session_fn=lambda: None,
        )
        try:
            assert bridge_a.ctx.db is not None and bridge_b.ctx.db is not None
            ver_b = bridge_b.ctx.db.verify_schema(full_integrity=True)
            assert ver_b["ok"] is True
            assert ver_b["up_to_date"] is True

            # Verify strict isolation between DB A and DB B.
            bridge_a.state_cache.record_state(_make_state(31, planet_id=11111, coords="01:100:05"))
            bridge_b.state_cache.record_state(_make_state(32, planet_id=22222, coords="02:200:06"))
            assert bridge_a.ctx.db.load_meta_json(UNIVERSE_STAMP_META_KEY)["universe_id"] == 31  # type: ignore[index]
            assert bridge_b.ctx.db.load_meta_json(UNIVERSE_STAMP_META_KEY)["universe_id"] == 32  # type: ignore[index]
            st_a = bridge_a.ctx.db.load_latest_game_state()
            st_b = bridge_b.ctx.db.load_latest_game_state()
            assert st_a is not None and st_a.universe_id == 31 and st_a.active_planet_id == 11111
            assert st_b is not None and st_b.universe_id == 32 and st_b.active_planet_id == 22222
        finally:
            bridge_a.close()
            bridge_b.close()

    # DatabaseStore.ensure_ready also auto-creates and migrates a missing DB directly.
    with DatabaseStore.from_dsn(dsn_c, pool_size=1, max_overflow=0) as store_c:
        mig_res = store_c.ensure_ready(backup_fn=NO_BACKUP, verify_schema=True)
        assert mig_res.current_revision
        assert store_c.verify().ok is True


def test_first_live_state_stamps_universe_and_existing_db_adopts_newest_snapshot() -> None:
    harness = get_shared_pg_harness()
    fresh_dsn = harness.create_database(prefix="uni_fresh", from_template=True)
    legacy_dsn = harness.create_database(prefix="uni_legacy", from_template=True)

    with tempfile.TemporaryDirectory(prefix="si_uni_stamp_") as td:
        td_path = Path(td)
        # 1. Fresh DB starts unstamped, then stamps on first live GameState.
        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.driver = MagicMock(current_url="https://spaceinvasion.bitmeup.com/indexGame.es")
        fake_client.last_home_daily_bonus_present = None
        fake_client.last_building_upgrades = None
        fake_client.last_snapshot_observed_active_planet = True
        fake_client.read_full_snapshot.return_value = _make_state(31)

        with patch.dict(os.environ, {"SPACEINVASION_UNIVERSE": "RETRO"}, clear=False):
            bridge = GameApiBridge(
                debug_port=19999,
                env_file=td_path / "no.env",
                db_path=fresh_dsn,
                log_dir=None,
                client_factory=lambda _port: fake_client,
                ensure_session_fn=lambda: None,
            )
            try:
                assert get_universe_stamp(bridge.ctx) is None
                assert bridge.ctx.db is not None
                assert bridge.ctx.db.load_meta_json(UNIVERSE_STAMP_META_KEY) is None
                bridge.get_state()
                stamp = bridge.ctx.db.load_meta_json(UNIVERSE_STAMP_META_KEY)
                assert isinstance(stamp, dict)
                assert stamp["universe_id"] == 31
                assert stamp["universe_name"] == "RETRO"
                assert stamp["source"] == "live"
            finally:
                bridge.close()

        # 2. Existing unstamped DB adopts the universe_id of its newest snapshot rows (ignoring .env universe).
        with DatabaseStore.from_dsn(legacy_dsn, pool_size=1, max_overflow=0) as store:
            with store.repositories() as repos:
                repos.snapshots.record_rank_snapshot(
                    RankSnapshotInput(
                        universe_id=12,
                        nickname="old_uni",
                        server_points=5000,
                        server_rank=100,
                        estimated_points=5000.0,
                        pts_per_hr=10.0,
                        spice_value=1000.0,
                        planets=1,
                        ts=1_700_000_100.0,
                    ),
                    min_interval_seconds=0.0,
                )
                repos.snapshots.record_planet_snapshots(
                    [
                        PlanetSnapshotInput(
                            planet_id=501,
                            coords="01:10:02",
                            name="Older",
                            planet_type="normal",
                            temperature=20,
                            fields_used=10,
                            fields_max=200,
                            pig_iron=100,
                            metal=100,
                            kryptonite=100,
                            spice=100,
                            energy_produced=100,
                            energy_used=50,
                            buildings={"b1": 5},
                            ships={},
                            defense={},
                            economy_rates={},
                        )
                    ],
                    researches={},
                    universe_id=12,
                    planet_min_interval_seconds=0.0,
                    ts=1_700_000_200.0,
                )
                repos.snapshots.record_full_state_snapshot(
                    StateSnapshotInput(
                        source="bridge",
                        universe_id=31,
                        user_id=103603,
                        nickname="newer_uni",
                        active_planet_id=12476,
                        planet_count=1,
                        state_payload={"universe_id": 31},
                        plan_payload=[],
                        ts=1_700_000_900.0,
                    ),
                    min_interval_seconds=0.0,
                )

        with patch.dict(os.environ, {"SPACEINVASION_UNIVERSE": "WRONG_ENV_NAME"}, clear=False):
            legacy_bridge = GameApiBridge(
                debug_port=19999,
                env_file=td_path / "no.env",
                db_path=legacy_dsn,
                log_dir=None,
                ensure_session_fn=lambda: None,
            )
            try:
                adopted = get_universe_stamp(legacy_bridge.ctx)
                assert adopted is not None
                assert adopted["universe_id"] == 31
                assert adopted["source"] == "adopted"
                assert adopted["universe_name"] == ""
                assert legacy_bridge.ctx.db is not None
                stored = legacy_bridge.ctx.db.load_meta_json(UNIVERSE_STAMP_META_KEY)
                assert isinstance(stored, dict) and stored["universe_id"] == 31
            finally:
                legacy_bridge.close()


def test_universe_mismatch_guard_pauses_alerts_refuses_resume_and_zero_writes() -> None:
    harness = get_shared_pg_harness()
    dsn_u31 = harness.create_database(prefix="uni_guard_31", from_template=True)
    dsn_u32 = harness.dsn_for(f"spaceinvasion_u32_{uuid.uuid4().hex[:8]}")

    with tempfile.TemporaryDirectory(prefix="si_uni_guard_") as td:
        td_path = Path(td)
        # Seed DB A with valid universe 31 history and stamp.
        seed_bridge = GameApiBridge(
            debug_port=19999,
            env_file=td_path / "no.env",
            db_path=dsn_u31,
            log_dir=None,
            ensure_session_fn=lambda: None,
        )
        try:
            seed_bridge.state_cache.record_state(_make_state(31, ts=1_750_000_000.0), fetched_home=True)
        finally:
            seed_bridge.close()

        # Boot bridge pointing at universe 31's DB while browser is logged in to universe 32.
        browser_calls = {"factory": 0, "snapshot": 0}
        state_u32 = _make_state(32, planet_id=99887, coords="03:120:09", ts=1_750_001_000.0)

        def _client_factory(_port: int) -> MagicMock:
            browser_calls["factory"] += 1
            cli = MagicMock()
            cli.__enter__.return_value = cli
            cli.driver = MagicMock(current_url="https://spaceinvasion.bitmeup.com/indexGame.es")
            cli.last_home_daily_bonus_present = True
            cli.last_building_upgrades = {"b1": {"available": True}}
            cli.last_snapshot_observed_active_planet = True

            def _read_snap(**_kwargs: object) -> GameState:
                browser_calls["snapshot"] += 1
                return state_u32

            cli.read_full_snapshot.side_effect = _read_snap
            return cli

        bridge = GameApiBridge(
            debug_port=19999,
            env_file=td_path / "no.env",
            db_path=dsn_u31,
            log_dir=None,
            client_factory=_client_factory,
            ensure_session_fn=lambda: None,
        )
        try:
            # Capture exact DB snapshot right after boot (before the mismatching live read).
            before_db = _snapshot_db_audit_state(dsn_u31)
            expected_msg = format_universe_mismatch_message(31, 32)
            assert expected_msg == (
                "This database belongs to universe 31; the browser is logged in to universe 32. "
                "Set `SPACEINVASION_DB_NAME=spaceinvasion_u32` in `.env` and restart."
            )

            # First live state read trips the universe mismatch guard immediately.
            with pytest.raises(UniverseMismatchError) as exc_info:
                bridge.get_state()
            assert str(exc_info.value) == expected_msg
            assert is_universe_mismatch_blocked(bridge.ctx) is True
            assert browser_calls == {"factory": 1, "snapshot": 1}

            # Automation is paused like a gate, and commander recognizes it immediately.
            bc = bridge.get_bot_control()
            assert bc["paused"] is True
            assert bc["captcha_blocked"] is True
            assert bc["universe_mismatch_blocked"] is True
            assert bc["captcha_message"] == expected_msg
            assert is_captcha_error(expected_msg) is True
            cmd_snap = parse_bot_control_snapshot(bc, StrategyConfig(), run_loop=True, effective_live=True)
            assert cmd_snap.captcha_blocked is True
            assert cmd_snap.paused is True

            # Persistent console alert appears in both /dashboard and notifications_list.
            dash = bridge.dashboard(refresh=False)
            assert dash["bot_control"]["paused"] is True
            assert dash["bot_control"]["captcha_blocked"] is True
            assert dash["bot_control"]["captcha_message"] == expected_msg
            assert dash["notifications"]["unread_count"] == 1
            alert_item = dash["notifications"]["items"][0]
            assert alert_item["category"] == UNIVERSE_MISMATCH_CATEGORY
            assert alert_item["severity"] == "error"
            assert alert_item["message"] == expected_msg
            assert alert_item["notification_code"] == UNIVERSE_MISMATCH_NOTIFICATION_CODE

            notif_resp = bridge.handle_command({"command": "notifications_list"})
            assert notif_resp["unread_count"] == 1
            assert notif_resp["items"][0]["message"] == expected_msg  # type: ignore[index]

            # Resume via bot_control MUST be refused while mismatched.
            with pytest.raises(ApiRequestError):
                bridge.handle_command({"command": "bot_control", "paused": False})
            with pytest.raises(ApiRequestError):
                bridge.handle_command({"command": "bot_control", "action": "resume"})
            assert bridge.get_bot_control()["paused"] is True
            assert bridge.get_bot_control()["captcha_blocked"] is True

            # Idempotent pause from commander stays silent with zero DB writes.
            pause_resp = bridge.handle_command({"command": "bot_control", "paused": True})
            assert pause_resp["ok"] is True

            # Subsequent browser reads, dashboard refresh, mutating commands, and direct state writes do ZERO browser calls & ZERO DB writes.
            with pytest.raises(UniverseMismatchError):
                bridge.get_state()
            with pytest.raises(UniverseMismatchError):
                bridge.handle_command({"command": "plan"})
            with pytest.raises(UniverseMismatchError):
                bridge.handle_command({"command": "rename_planet", "planet_id": 12476, "name": "Blocked"})
            with pytest.raises(UniverseMismatchError):
                bridge.handle_command({"command": "update_config", "updates": {"allow_raids": False}})
            with pytest.raises(UniverseMismatchError):
                bridge.handle_command({"command": "notification_ack", "notification_code": "NTF-UNIV"})
            with pytest.raises(UniverseMismatchError):
                bridge.state_cache.record_state(state_u32)
            bridge.dashboard(refresh=True)
            bridge.lifecycle.persist_runtime_state()

            assert browser_calls == {"factory": 1, "snapshot": 1}
            after_db = _snapshot_db_audit_state(dsn_u31)
            assert after_db == before_db
        finally:
            bridge.close()

        # Restarting against a matching DB for universe 32 (auto-created!) works cleanly.
        restarted = GameApiBridge(
            debug_port=19999,
            env_file=td_path / "no.env",
            db_path=dsn_u32,
            log_dir=None,
            client_factory=_client_factory,
            ensure_session_fn=lambda: None,
        )
        try:
            state_resp = restarted.get_state()
            assert state_resp["universe_id"] == 32
            assert is_universe_mismatch_blocked(restarted.ctx) is False
            assert restarted.get_bot_control()["paused"] is False
            assert restarted.ctx.db is not None
            assert restarted.ctx.db.load_meta_json(UNIVERSE_STAMP_META_KEY)["universe_id"] == 32  # type: ignore[index]
        finally:
            restarted.close()


def test_file_based_state_rank_history_and_capacity_log_universe_guards() -> None:
    with tempfile.TemporaryDirectory(prefix="si_uni_files_") as td:
        td_path = Path(td)
        # 1. JSON rank history fallback stamps universe_id and refuses cross-universe overwrite.
        rank_file = td_path / "rank_history.json"
        s1 = record_rank_snapshot(rank_file, _make_state(31, ts=1_750_000_000.0))
        assert len(s1) == 1 and s1[0]["universe_id"] == 31
        raw_before = rank_file.read_text(encoding="utf-8")

        # Recording a different universe must not mix into or overwrite universe 31's file.
        s2 = record_rank_snapshot(rank_file, _make_state(32, ts=1_750_001_000.0))
        assert len(s2) == 1 and s2[0]["universe_id"] == 32
        assert rank_file.read_text(encoding="utf-8") == raw_before
        assert len(load_rank_history(rank_file, universe_id=31)) == 1
        assert load_rank_history(rank_file, universe_id=32) == []

        # 2. Adaptive validation furnace capacity JSONL cache scopes readings by universe_id.
        cap_log = td_path / "furnace_capacity.jsonl"
        assert validate_adaptive_execution.append_capacity_log(cap_log, 1000.0, 500_000.0, 150, universe_id=31)
        assert validate_adaptive_execution.append_capacity_log(cap_log, 2000.0, 12_000.0, 12, universe_id=32)
        rows = [json.loads(line) for line in cap_log.read_text(encoding="utf-8").splitlines()]
        assert [r["universe_id"] for r in rows] == [31, 32]
        assert validate_adaptive_execution.read_capacity_log(cap_log, universe_id=31) == [(1000.0, 500_000.0)]
        assert validate_adaptive_execution.read_capacity_log(cap_log, universe_id=32) == [(2000.0, 12_000.0)]

        # 3. Backup filename scopes non-default databases without changing default naming.
        from backend.runtime import postgres_ctl

        def _fake_dump(_cmd: list[str], tmp_path: Path, *, timeout_seconds: float) -> tuple[bool, str]:
            _ = timeout_seconds
            tmp_path.write_bytes(b"PGDMP")
            return (True, "")

        with (
            patch("backend.runtime.postgres_ctl.shutil.which", return_value="/usr/bin/pg_dump"),
            patch("backend.runtime.postgres_ctl._run_pg_dump_to_file", side_effect=_fake_dump),
        ):
            p_def = postgres_ctl.create_postgres_backup(
                "postgresql://u:p@127.0.0.1:5433/spaceinvasion", label="snap", backup_dir=td_path
            )
            p_u32 = postgres_ctl.create_postgres_backup(
                "postgresql://u:p@127.0.0.1:5433/spaceinvasion_u32", label="snap", backup_dir=td_path
            )
            assert p_def.name.startswith("spaceinvasion_pg.snap.")
            assert p_u32.name.startswith("spaceinvasion_u32_pg.snap.")


def test_http_api_universe_mismatch_returns_503_without_captcha_prefix_and_refuses_resume() -> None:
    harness = get_shared_pg_harness()
    dsn_u31 = harness.create_database(prefix="uni_http_31", from_template=True)
    with tempfile.TemporaryDirectory(prefix="si_uni_http_") as td:
        td_path = Path(td)
        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.driver = MagicMock(current_url="https://spaceinvasion.bitmeup.com/indexGame.es")
        fake_client.last_home_daily_bonus_present = None
        fake_client.last_building_upgrades = None
        fake_client.last_snapshot_observed_active_planet = True
        fake_client.read_full_snapshot.return_value = _make_state(32)

        bridge = GameApiBridge(
            debug_port=19999,
            env_file=td_path / "no.env",
            db_path=dsn_u31,
            log_dir=None,
            client_factory=lambda _port: fake_client,
            ensure_session_fn=lambda: None,
        )
        bridge.state_cache.record_state(_make_state(31), fetched_home=True)
        bridge.ctx.last_snapshot_at = 0.0  # force live refresh on /state

        srv = create_api_server(bridge, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            with pytest.raises(urllib.error.HTTPError) as state_err:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/state", timeout=5.0)
            assert state_err.value.code == 503
            body_503 = json.loads(state_err.value.read().decode("utf-8"))
            expected = format_universe_mismatch_message(31, 32)
            assert body_503["universe_mismatch"] is True
            assert body_503["paused"] is True
            assert body_503["error"] == expected

            req_resume = urllib.request.Request(
                f"http://127.0.0.1:{port}/command",
                data=json.dumps({"command": "bot_control", "paused": False}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with pytest.raises(urllib.error.HTTPError) as resume_err:
                urllib.request.urlopen(req_resume, timeout=5.0)
            assert resume_err.value.code == 400
            body_400 = json.loads(resume_err.value.read().decode("utf-8"))
            assert expected in body_400["error"]
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=3.0)
            bridge.close()
