"""Tests for revision ``0006`` (``toplist_snapshots``), repository/gateway IO, and daily pace math."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import inspect

from backend.combat.points import build_ranking_evolution
from backend.core.model import GameState
from backend.core.rank_watch import (
    PASS_DATE_ALREADY_AHEAD,
    PASS_DATE_NEVER_AT_THIS_PACE,
    ToplistSample,
    compute_our_daily_gain,
    compute_rank_watch_payload,
    utc_day_key,
)
from backend.db.migrations import NO_BACKUP, upgrade_database, verify_models_match_migrations
from backend.db.repos import ToplistEntryInput
from backend.db.session import DatabaseEngine, count_statements
from backend.db.store import DatabaseStore
from backend.runtime.bridge import GameApiBridge
from tests.pg_harness import DisposablePostgresServer


def test_revision_0006_adds_toplist_snapshots_and_matches_orm(pg_harness: DisposablePostgresServer) -> None:
    """Revision ``0006`` creates ``toplist_snapshots`` and aligns 1:1 with SQLAlchemy metadata."""
    dsn = pg_harness.create_database(prefix="rank_watch_mig", from_template=False)
    with DatabaseEngine.from_dsn(dsn, pool_size=1, max_overflow=0) as db:
        assert upgrade_database(db, "0005", backup_fn=NO_BACKUP).current_revision == "0005"
        assert "toplist_snapshots" not in set(inspect(db.engine).get_table_names(schema="public"))

        res = upgrade_database(db, "0006", backup_fn=NO_BACKUP)
        assert [r.revision for r in res.applied_revisions] == ["0006"]
        assert "toplist_snapshots" in set(inspect(db.engine).get_table_names(schema="public"))
        assert verify_models_match_migrations(db) == []


def test_toplist_repository_and_gateway_append_only_roundtrip(
    pg_dsn: str,
    tmp_path: Path,
) -> None:
    """``ToplistRepository`` and ``RuntimeDatabaseGateway`` append and query multi-day snapshots cleanly."""
    day1_ts = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    day2_ts = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc).timestamp()

    with DatabaseStore.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as store:
        with count_statements(store.db_engine, max_statements=2) as cnt:
            with store.repositories() as repos:
                written = repos.toplist.record_entries(
                    [
                        ToplistEntryInput(rank=1, name="Leader", alliance="TOP", points=1_000_000_000),
                        ToplistEntryInput(rank=10, name="TopTen", alliance="", points=500_000_000),
                    ],
                    day_utc=utc_day_key(day1_ts),
                    page_place=0,
                    ts=day1_ts,
                )
        assert written == 2
        assert cnt.count <= 2

    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text('{"planner_mode": "priority"}', encoding="utf-8")
    bridge = GameApiBridge(
        config_path=cfg_path,
        db_path=pg_dsn,
        log_dir=None,
        ensure_session_fn=lambda: None,
    )
    try:
        gw = bridge.ctx.db
        assert gw is not None
        assert gw.get_toplist_latest_day_utc() == "2026-11-28"
        gw.record_toplist_snapshot(
            [
                {"rank": 1, "name": "Leader", "alliance": "TOP", "points": 1_005_000_000},
                {"rank": 10, "name": "TopTen", "alliance": "", "points": 502_000_000},
            ],
            day_utc="2026-11-29",
            page_place=0,
            ts=day2_ts,
        )
        assert gw.get_toplist_latest_day_utc() == "2026-11-29"
        rows = gw.get_toplist_watch_samples(window_days=10, now_ts=day2_ts)
        assert len(rows) == 4
        assert [(r.day_utc, r.rank, r.points) for r in rows] == [
            ("2026-11-28", 1, 1_000_000_000),
            ("2026-11-28", 10, 500_000_000),
            ("2026-11-29", 1, 1_005_000_000),
            ("2026-11-29", 10, 502_000_000),
        ]
        # Pure DB check: `query_rank_watch_own_window` handles empty table gracefully.
        assert gw.get_rank_watch_own_window(now_ts=day2_ts) == []
    finally:
        bridge.close()


def test_rank_watch_daily_gains_and_pass_dates_and_never_at_this_pace() -> None:
    """Two+ daily snapshots compute daily gains and UTC pass dates (or ``'never at this pace'``)."""
    t1 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    t2 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc).timestamp()

    # Own pace = 2,000 pts/day; current score at t2 = 10,000, rank 115
    rank_hist = [
        {"ts": t1, "server_points": 8_000, "server_rank": 120, "estimated_points": 8_000.0},
        {"ts": t2, "server_points": 10_000, "server_rank": 115, "estimated_points": 10_000.0},
    ]
    assert compute_our_daily_gain(rank_hist) == 2_000.0

    # Benchmarks: 1 (+3,000/d >= us -> never), 10 (+1,000/d, 9k gap -> +9d = 2026-12-08), 50 (+2,000/d == us -> never), 100 (already ahead -> passed)
    # Ahead for rank 115: ranks 105..114 (exact 10 ranks immediately above us)
    day1_rows = [
        ToplistSample(ts=t1, day_utc="2026-11-28", rank=1, name="One", alliance="A1", points=97_000),
        ToplistSample(ts=t1, day_utc="2026-11-28", rank=10, name="Ten", alliance="A10", points=18_000),
        ToplistSample(ts=t1, day_utc="2026-11-28", rank=50, name="Fifty", alliance="A50", points=12_000),
        ToplistSample(ts=t1, day_utc="2026-11-28", rank=100, name="Hundred", alliance="A100", points=7_000),
    ] + [
        ToplistSample(
            ts=t1,
            day_utc="2026-11-28",
            rank=rk,
            name=f"P{rk}",
            alliance="",
            points=10_500 + (115 - rk) * 500,
        )
        for rk in range(105, 115)
    ]
    day2_rows = [
        ToplistSample(ts=t2, day_utc="2026-11-29", rank=1, name="One", alliance="A1", points=100_000),
        ToplistSample(ts=t2, day_utc="2026-11-29", rank=10, name="Ten", alliance="A10", points=19_000),
        ToplistSample(ts=t2, day_utc="2026-11-29", rank=50, name="Fifty", alliance="A50", points=14_000),
        ToplistSample(ts=t2, day_utc="2026-11-29", rank=100, name="Hundred", alliance="A100", points=7_500),
    ] + [
        ToplistSample(
            ts=t2,
            day_utc="2026-11-29",
            rank=rk,
            name=f"P{rk}",
            alliance="",
            points=11_500 + (115 - rk) * 500,
        )
        for rk in range(105, 115)
    ]

    state = GameState(
        universe_id=31,
        user_id=103603,
        nickname="Me",
        timestamp=t2,
        planets=(),
        active_planet_id=0,
        account_points=10_000,
        account_rank=115,
    )
    evo = build_ranking_evolution(
        state,
        rank_hist,
        toplist_rows=[*day1_rows, *day2_rows],
    )
    rw = evo["rank_watch"]
    assert rw["our_rank"] == 115
    assert rw["our_points"] == 10_000
    assert rw["our_gain_per_day"] == 2_000.0
    assert rw["observed_days"] == 2

    bench = {r["rank"]: r for r in rw["benchmarks"]}
    assert list(bench) == [1, 10, 50, 100]
    assert bench[1]["points"] == 100_000
    assert bench[1]["gain_per_day"] == 3_000.0
    assert bench[1]["pass_date"] == PASS_DATE_NEVER_AT_THIS_PACE

    assert bench[10]["points"] == 19_000
    assert bench[10]["gain_per_day"] == 1_000.0
    assert bench[10]["pass_date"] == "2026-12-08"

    assert bench[50]["gain_per_day"] == 2_000.0
    assert bench[50]["pass_date"] == PASS_DATE_NEVER_AT_THIS_PACE

    assert bench[100]["gain_per_day"] == 500.0
    assert bench[100]["pass_date"] == PASS_DATE_ALREADY_AHEAD

    ahead = rw["ahead"]
    assert [r["rank"] for r in ahead] == list(range(105, 115))
    # Rank 114: Day1=11000, Day2=12000 -> +1000/d; gap from 10000 = 2000; net = 1000/d -> 2d = 2026-12-01.
    r114 = ahead[-1]
    assert r114["points"] == 12_000
    assert r114["gain_per_day"] == 1_000.0
    assert r114["pass_date"] == "2026-12-01"

    # With only 1 day observed, gain_per_day is None (never fabricates daily gains or "never" for higher targets).
    rw_one_day = compute_rank_watch_payload(state, rank_hist, day2_rows)
    b1_one = {r["rank"]: r for r in rw_one_day["benchmarks"]}
    assert b1_one[1]["gain_per_day"] is None
    assert b1_one[1]["pass_date"] is None
