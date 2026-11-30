"""Tests for revision `0005`: plan evaluation samples, runtime events, and plan provenance on actions."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import inspect, text

from backend.db.migrations import NO_BACKUP, upgrade_database, verify_models_match_migrations
from backend.db.repos import PLAN_EVAL_SAMPLE_SECONDS, PlanEvalRepository, TelemetryRepository, plan_eval_bucket
from backend.db.session import DatabaseEngine, db_uow
from backend.db.store import DatabaseStore
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from tests.pg_harness import DisposablePostgresServer

T0: float = 1_795_000_000.0
TOTALS: dict[str, object] = {
    "total_colonies": 11,
    "active_builders": 3,
    "idle_with_affordable": 2,
    "furnaces_on": 6,
    "furnace_capacity_per_hour": 719_300.0,
    "metal_per_hour": 336_457.2,
    "stock_total": 40_160_000.0,
    "lost_per_hour": 12_345.6,
}
EMPIRE: dict[str, object] = {"binding": "metal", "stock": {"pig_iron": 26_890_000, "metal": 740_000}}
COLONIES: list[dict[str, object]] = [
    {"planet_id": 12452, "state": "waiting_metal", "full": ["kryptonite"]},
    {"planet_id": 12453, "state": "building", "full": []},
]


def test_revision_0005_adds_the_tables_and_column_and_matches_the_orm(pg_harness: DisposablePostgresServer) -> None:
    dsn = pg_harness.create_database(prefix="plan_eval_mig", from_template=False)
    with DatabaseEngine.from_dsn(dsn, pool_size=1, max_overflow=0) as db:
        assert upgrade_database(db, "0004", backup_fn=NO_BACKUP).current_revision == "0004"
        before = set(inspect(db.engine).get_table_names(schema="public"))
        assert {"plan_eval_samples", "runtime_events"}.isdisjoint(before)

        res = upgrade_database(db, "0005", backup_fn=NO_BACKUP)
        assert [r.revision for r in res.applied_revisions] == ["0005"]
        insp = inspect(db.engine)
        assert {"plan_eval_samples", "runtime_events"} <= set(insp.get_table_names(schema="public"))
        details_col = next(c for c in insp.get_columns("action_history") if c["name"] == "details_json")
        assert details_col["nullable"] is True
        assert upgrade_database(db, "0006", backup_fn=NO_BACKUP).current_revision == "0006"
        assert verify_models_match_migrations(db) == []


def test_one_sample_per_bucket_and_time_window_reads(pg_dsn: str) -> None:
    with DatabaseEngine.from_dsn(pg_dsn, pool_size=1, max_overflow=0) as db:
        with db_uow(db) as session:
            repo = PlanEvalRepository(session)
            first, inserted = repo.record_sample(
                planner_mode="ai_planner",
                adaptive_execution=True,
                plan_run_id=36,
                totals=TOTALS,
                empire=EMPIRE,
                colonies=COLONIES,
                ts=T0 + 7.0,
            )
            assert inserted is True and first is not None
            assert first.sample_bucket == plan_eval_bucket(T0 + 7.0) == int((T0 + 7.0) // 300) * 300
            assert (first.planner_mode, first.adaptive_execution, first.plan_run_id) == ("ai_planner", True, 36)
            assert (first.total_colonies, first.active_builders, first.idle_with_affordable) == (11, 3, 2)
            assert (first.furnaces_on, first.furnace_capacity_per_hour) == (6, 719_300.0)
            assert (first.metal_per_hour, first.stock_total, first.lost_per_hour) == (336_457.2, 40_160_000.0, 12_345.6)
            assert json.loads(first.empire_json) == EMPIRE
            assert json.loads(first.colonies_json) == COLONIES

            # A second sample in the same 5-minute bucket is dropped; the next bucket is stored.
            again, inserted_again = repo.record_sample(totals={"active_builders": 9}, ts=T0 + 120.0)
            assert (again, inserted_again) == (None, False)
            later, inserted_later = repo.record_sample(ts=T0 + PLAN_EVAL_SAMPLE_SECONDS + 7.0)
            assert inserted_later is True and later is not None
            assert (later.planner_mode, later.adaptive_execution, later.plan_run_id) == ("", False, None)
            assert (later.active_builders, json.loads(later.empire_json), json.loads(later.colonies_json)) == (
                0,
                {},
                [],
            )

            assert [s.active_builders for s in repo.list_samples()] == [3, 0]
            assert [s.ts for s in repo.list_samples(since_ts=T0 + 100.0)] == [later.ts]
            assert [s.ts for s in repo.list_samples(until_ts=T0 + 100.0)] == [first.ts]
            assert [s.ts for s in repo.list_samples(limit=1)] == [later.ts]


def test_runtime_events_are_appended_and_filtered(pg_dsn: str) -> None:
    with DatabaseEngine.from_dsn(pg_dsn, pool_size=1, max_overflow=0) as db:
        with db_uow(db) as session:
            repo = PlanEvalRepository(session)
            boot = repo.record_event(
                " API_Boot ", source="bridge", message="API process started", details={"boot_id": "ab12cd34"}, ts=T0
            )
            repo.record_event("bot_paused", source="api", ts=T0 + 10.0)
            repo.record_event("bot_resumed", source="api", plan_run_id=36, ts=T0 + 20.0)
            assert (boot.kind, boot.source, boot.message, boot.plan_run_id) == (
                "api_boot",
                "bridge",
                "API process started",
                None,
            )
            assert json.loads(boot.details_json) == {"boot_id": "ab12cd34"}

            assert [e.kind for e in repo.list_events()] == ["api_boot", "bot_paused", "bot_resumed"]
            assert [e.kind for e in repo.list_events(kinds=["bot_paused", "BOT_RESUMED"])] == [
                "bot_paused",
                "bot_resumed",
            ]
            assert [e.kind for e in repo.list_events(since_ts=T0 + 5.0, until_ts=T0 + 15.0)] == ["bot_paused"]
            assert [e.plan_run_id for e in repo.list_events(limit=1)] == [36]
            with pytest.raises(ValueError, match="must not be empty"):
                repo.record_event("   ")


def test_a_secret_in_an_event_or_sample_is_redacted_before_it_is_stored(pg_dsn: str) -> None:
    with DatabaseEngine.from_dsn(pg_dsn, pool_size=1, max_overflow=0) as db:
        with db_uow(db) as session:
            repo = PlanEvalRepository(session)
            event = repo.record_event(
                "gate_detected",
                message="blocked at indexGame.es?sid=abcdef0123456789",
                details={"url": "x?sid=abcdef0123456789"},
            )
            sample, _ = repo.record_sample(empire={"note": "sid=abcdef0123456789"}, ts=T0)
        assert sample is not None
        for stored in (event.message, event.details_json, sample.empire_json):
            assert "abcdef0123456789" not in stored


def test_action_history_keeps_plan_provenance_only_when_given(pg_dsn: str) -> None:
    details = {
        "plan": {"tag": "fill", "seq": 212, "reason": "AI-Planner fill #212: build Metal warehouse L6"},
        "adaptive": True,
    }
    with DatabaseEngine.from_dsn(pg_dsn, pool_size=1, max_overflow=0) as db:
        with db_uow(db) as session:
            repo = TelemetryRepository(session)
            with_details = repo.record_action(
                source="api",
                command="build",
                kind="BUILD",
                executed=True,
                dry_run=False,
                message="Built",
                details=details,
            )
            plain = repo.record_action(
                source="api", command="build", kind="BUILD", executed=True, dry_run=False, message="Built"
            )
            assert json.loads(with_details.details_json or "null") == details
        with db.engine.connect() as conn:
            rows = conn.execute(
                text("SELECT id, details_json IS NULL, details_json->'plan'->>'tag' FROM action_history ORDER BY id")
            ).all()
        assert [(r[1], r[2]) for r in rows] == [(False, "fill"), (True, None)]
        assert [r[0] for r in rows] == [with_details.id, plain.id]


def test_store_writers_report_a_database_fault_instead_of_raising(pg_harness: DisposablePostgresServer) -> None:
    """A database without revision 0005 stands in for any database fault while the bot is planning."""
    dsn = pg_harness.create_database(prefix="plan_eval_fault", from_template=False)
    with DatabaseEngine.from_dsn(dsn, pool_size=1, max_overflow=0) as db:
        upgrade_database(db, "0004", backup_fn=NO_BACKUP)
    with DatabaseStore.from_dsn(dsn, pool_size=1, max_overflow=0) as store:
        assert (
            store.try_record_plan_eval_sample(
                planner_mode="ai_planner", adaptive_execution=True, plan_run_id=1, totals={}, empire={}, colonies=[]
            )
            is False
        )
        assert store.try_record_runtime_event("api_boot") is False
        assert store.try_record_runtime_event("  ") is False


def test_gateway_stores_and_returns_samples_events_and_action_details(pg_dsn: str) -> None:
    gw = RuntimeDatabaseGateway.from_dsn(pg_dsn, pool_size=2, max_overflow=0, ensure_ready=True)
    try:
        sample = {"totals": TOTALS, "empire": EMPIRE, "colonies": [*COLONIES, "not a row"]}
        token_before = gw.change_token()
        assert gw.record_plan_eval_sample(
            sample, planner_mode="ai_planner", adaptive_execution=True, plan_run_id=36, ts=T0
        )
        assert gw.record_plan_eval_sample(sample, planner_mode="ai_planner", ts=T0 + 1.0) is False
        assert gw.record_plan_eval_sample({"totals": "broken", "empire": None, "colonies": 5}, ts=T0 + 600.0)
        assert gw.change_token() != token_before

        rows = gw.get_plan_eval_samples()
        assert len(rows) == 2
        assert rows[0]["planner_mode"] == "ai_planner" and rows[0]["adaptive_execution"] is True
        assert (rows[0]["plan_run_id"], rows[0]["active_builders"], rows[0]["lost_per_hour"]) == (36, 3, 12_345.6)
        assert rows[0]["empire"] == EMPIRE and rows[0]["colonies"] == COLONIES
        assert (rows[1]["empire"], rows[1]["colonies"], rows[1]["plan_run_id"]) == ({}, [], None)
        assert [r["ts"] for r in gw.get_plan_eval_samples(since_ts=T0 + 300.0)] == [T0 + 600.0]

        assert gw.record_runtime_event("api_boot", details={"boot_id": "ab12cd34", "silent_s": 412.5}, ts=T0)
        assert gw.record_runtime_event("gate_detected", message="CAPTCHA", plan_run_id=36, ts=T0 + 5.0)
        events = gw.get_runtime_events()
        assert [(e["kind"], e["source"], e["plan_run_id"]) for e in events] == [
            ("api_boot", "bridge", None),
            ("gate_detected", "bridge", 36),
        ]
        assert events[0]["details"] == {"boot_id": "ab12cd34", "silent_s": 412.5}
        assert [e["kind"] for e in gw.get_runtime_events(kinds=["gate_detected"])] == ["gate_detected"]

        gw.record_action(
            source="api", command="build", executed=True, message="Built", details={"plan": {"tag": "loan"}}
        )
        gw.record_action(source="api", command="build", executed=True, message="Built")
        summary = gw.summary()
        counts = summary["counts"]
        assert isinstance(counts, dict)
        assert (counts["plan_eval_samples"], counts["runtime_events"], counts["action_history"]) == (2, 2, 2)
    finally:
        gw.close()
