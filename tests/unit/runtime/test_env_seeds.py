"""Unit & PG16 tests for `.env` StrategyConfig seeding (`SPACEINVASION_OPERATOR_QUIET_HOURS_UTC`) and console precedence."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from backend.core.config import StrategyConfig
from backend.core.env_seeds import (
    CONFIG_HAND_SET_KEYS_META_KEY,
    ENV_CONFIG_SEED_SPECS,
    clear_env_seed_warning_cache,
    merge_hand_set_seed_keys,
    parse_hand_set_seed_keys,
    resolve_env_config_seeds,
)
from backend.core.quiet_hours import is_quiet_hours_utc
from backend.db.config_store import (
    load_strategy_config as load_strategy_config_from_store,
)
from backend.db.config_store import (
    load_strategy_config_from_postgres,
    save_strategy_config_to_postgres,
)
from backend.runtime.bridge import GameApiBridge
from tests.pg_harness import get_shared_pg_harness

_REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture()
def fresh_pg_dsn() -> str:
    return get_shared_pg_harness().create_database(prefix="env_seeds", from_template=True)


def test_env_seed_helper_and_hand_set_key_parsers() -> None:
    clear_env_seed_warning_cache()
    assert any(
        s.env_var == "SPACEINVASION_OPERATOR_QUIET_HOURS_UTC" and s.config_key == "operator_quiet_hours_utc"
        for s in ENV_CONFIG_SEED_SPECS
    )
    assert parse_hand_set_seed_keys(None) == set()
    assert parse_hand_set_seed_keys('["operator_quiet_hours_utc", "", 123]') == {"operator_quiet_hours_utc"}
    assert parse_hand_set_seed_keys("operator_quiet_hours_utc, extra ") == {"operator_quiet_hours_utc", "extra"}
    assert merge_hand_set_seed_keys([], ["allow_raids", "min_colony_fields"]) is None
    assert merge_hand_set_seed_keys(["foo"], ["operator_quiet_hours_utc", "allow_raids"]) == [
        "foo",
        "operator_quiet_hours_utc",
    ]

    seeded = resolve_env_config_seeds(
        {"operator_quiet_hours_utc": ""},
        env={"SPACEINVASION_OPERATOR_QUIET_HOURS_UTC": "3:30 - 13:30"},
    )
    assert seeded.values["operator_quiet_hours_utc"] == "03:30-13:30"
    assert seeded.seeded_keys == ("operator_quiet_hours_utc",)
    assert seeded.warnings == ()

    # Hand-set or non-empty value blocks seeding.
    blocked_hand = resolve_env_config_seeds(
        {"operator_quiet_hours_utc": ""},
        hand_set_keys={"operator_quiet_hours_utc"},
        env={"SPACEINVASION_OPERATOR_QUIET_HOURS_UTC": "03:30-13:30"},
    )
    assert blocked_hand.values["operator_quiet_hours_utc"] == ""
    assert blocked_hand.seeded_keys == ()

    blocked_nonempty = resolve_env_config_seeds(
        {"operator_quiet_hours_utc": "01:00-06:00"},
        env={"SPACEINVASION_OPERATOR_QUIET_HOURS_UTC": "03:30-13:30"},
    )
    assert blocked_nonempty.values["operator_quiet_hours_utc"] == "01:00-06:00"
    assert blocked_nonempty.seeded_keys == ()


def test_fresh_db_seeds_quiet_hours_and_console_set_or_clear_wins_on_restart(
    fresh_pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_env_seed_warning_cache()
    monkeypatch.setenv("SPACEINVASION_OPERATOR_QUIET_HOURS_UTC", "3:30-13:30")

    # 1. Fresh DB without hand-set value boots autonomous + seeds normalized quiet hours.
    b1 = GameApiBridge(debug_port=0, db_path=fresh_pg_dsn, log_dir=tmp_path / "logs1")
    try:
        assert b1.ctx.strategy_config.autonomy_profile == "autonomous"
        assert b1.ctx.strategy_config.operator_quiet_hours_utc == "03:30-13:30"
    finally:
        b1.close()

    # Standalone config_store loader matches persisted seeded DB and also seeds empty DB via explicit env.
    loaded = load_strategy_config_from_store(fresh_pg_dsn)
    assert loaded.operator_quiet_hours_utc == "03:30-13:30"

    # 2. Console update to another value wins over .env on subsequent restarts.
    b2 = GameApiBridge(debug_port=0, db_path=fresh_pg_dsn, log_dir=tmp_path / "logs2")
    try:
        res_upd = b2.handle_command({"command": "update_config", "config": {"operator_quiet_hours_utc": "02:00-07:00"}})
        assert res_upd["ok"] is True
        assert res_upd["config"]["operator_quiet_hours_utc"] == "02:00-07:00"
        assert b2.ctx.db is not None
        assert b2.ctx.db.load_meta_json(CONFIG_HAND_SET_KEYS_META_KEY) == ["operator_quiet_hours_utc"]
    finally:
        b2.close()

    monkeypatch.setenv("SPACEINVASION_OPERATOR_QUIET_HOURS_UTC", "05:00-11:00")
    b3 = GameApiBridge(debug_port=0, db_path=fresh_pg_dsn, log_dir=tmp_path / "logs3")
    try:
        assert b3.ctx.strategy_config.operator_quiet_hours_utc == "02:00-07:00"
        # 3. Explicitly clearing in the console also counts as hand-set and beats .env on restart!
        res_clr = b3.handle_command({"command": "update_config", "config": {"operator_quiet_hours_utc": ""}})
        assert res_clr["ok"] is True
        assert res_clr["config"]["operator_quiet_hours_utc"] == ""
    finally:
        b3.close()

    b4 = GameApiBridge(debug_port=0, db_path=fresh_pg_dsn, log_dir=tmp_path / "logs4")
    try:
        assert b4.ctx.strategy_config.operator_quiet_hours_utc == ""
    finally:
        b4.close()


def test_preexisting_db_nonempty_wins_and_unseeded_empty_db_gets_seed(
    fresh_pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_env_seed_warning_cache()
    # Case A: pre-existing DB already has a non-empty value even without config_hand_set_keys meta.
    save_strategy_config_to_postgres(StrategyConfig(operator_quiet_hours_utc="01:00-05:00"), fresh_pg_dsn)
    monkeypatch.setenv("SPACEINVASION_OPERATOR_QUIET_HOURS_UTC", "03:30-13:30")
    b1 = GameApiBridge(debug_port=0, db_path=fresh_pg_dsn, log_dir=tmp_path / "logs1")
    try:
        assert b1.ctx.strategy_config.operator_quiet_hours_utc == "01:00-05:00"
    finally:
        b1.close()

    # Case B: empty PostgreSQL DB checked directly via config_store without prior GameApiBridge boot.
    empty_dsn = get_shared_pg_harness().create_database(prefix="env_seeds_empty", from_template=True)
    assert load_strategy_config_from_postgres(empty_dsn, env={}) is None
    seeded_empty = load_strategy_config_from_postgres(
        empty_dsn,
        env={"SPACEINVASION_OPERATOR_QUIET_HOURS_UTC": "04:00-12:00"},
    )
    assert seeded_empty is not None
    assert seeded_empty.operator_quiet_hours_utc == "04:00-12:00"


def test_invalid_env_seed_ignored_with_single_warning_and_console_notice(
    fresh_pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clear_env_seed_warning_cache()
    monkeypatch.setenv("SPACEINVASION_OPERATOR_QUIET_HOURS_UTC", "25:99-not-valid")

    with caplog.at_level(logging.WARNING):
        b1 = GameApiBridge(debug_port=0, db_path=fresh_pg_dsn, log_dir=tmp_path / "logs1")
        try:
            assert b1.ctx.strategy_config.operator_quiet_hours_utc == ""
            assert b1.ctx.db is not None
            notifs = b1.handle_command({"command": "notifications_list"})
            seed_notifs = [
                n for n in notifs["items"] if n.get("target_name") == "SPACEINVASION_OPERATOR_QUIET_HOURS_UTC"
            ]
            assert len(seed_notifs) == 1
            assert "25:99-not-valid" in seed_notifs[0]["message"]
        finally:
            b1.close()

        # Re-hydrating / calling config_store with the same bad value emits zero extra warnings.
        load_strategy_config_from_store(fresh_pg_dsn)
        warn_recs = [rec for rec in caplog.records if "SPACEINVASION_OPERATOR_QUIET_HOURS_UTC" in rec.getMessage()]
        assert len(warn_recs) == 1


@pytest.mark.parametrize("delta_days", [-365, 0, 365])
def test_seeded_quiet_hours_plus_minus_365_day_clock_invariants(delta_days: int) -> None:
    clear_env_seed_warning_cache()
    seeded = resolve_env_config_seeds(env={"SPACEINVASION_OPERATOR_QUIET_HOURS_UTC": "03:30-13:30"})
    window = str(seeded.values["operator_quiet_hours_utc"])
    assert window == "03:30-13:30"

    base_midnight = 1_795_651_200.0 + delta_days * 86400.0  # 2026-11-26 00:00:00 UTC +/- 365d
    assert is_quiet_hours_utc(window, now_ts=base_midnight + 3 * 3600 + 29 * 60) is False
    assert is_quiet_hours_utc(window, now_ts=base_midnight + 3 * 3600 + 30 * 60) is True
    assert is_quiet_hours_utc(window, now_ts=base_midnight + 13 * 3600 + 29 * 60) is True
    assert is_quiet_hours_utc(window, now_ts=base_midnight + 13 * 3600 + 30 * 60) is False


def test_env_example_and_manual_document_account_env_seeds() -> None:
    env_example = (_REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    manual = (_REPO_ROOT / "docs" / "manual.md").read_text(encoding="utf-8")
    for var_name in (
        "SPACEINVASION_SPECIALIZATION",
        "SPACEINVASION_ACCOUNT_END_UTC",
        "SPACEINVASION_OPERATOR_QUIET_HOURS_UTC",
    ):
        assert var_name in env_example
        assert var_name in manual
