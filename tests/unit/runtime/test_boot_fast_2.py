"""Hermetic tests for `boot-fast-2` (#1768) and stale published plan self-refresh (#1798)."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext
from pathlib import Path
import time

import psycopg
import pytest

from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    TutorialStatus,
)
from backend.parsing.models import SpyReport
from backend.db import store as db_store_mod
from backend.db.migrations import (
    NO_BACKUP,
    SCHEMA_CACHE_DIR_ENV,
    SCHEMA_CACHE_SESSION_ENV,
    SCHEMA_DB_ROOT_ENV,
)
from backend.db.queries import SPY_TARGETS_REPAIR_META_KEY, repair_spy_targets_sql
from backend.db.repos import GalaxySlotInput, SpyReportInput
from backend.db.store import DatabaseStore
from backend.runtime.bridge import GameApiBridge
from backend.session.client import PageViewLimiter
from tests.pg_harness import get_shared_pg_harness


def _make_state(now_ts: float, *, with_hostile: bool = False) -> GameState:
    planets = (
        PlanetState(
            planet_id=20001,
            name="Hub",
            coords="02:380:12",
            planet_type="normal",
            temperature=25,
            fields_used=60,
            fields_max=280,
            resources=Resources(pig_iron=200_000, metal=120_000, kryptonite=150_000, spice=90_000),
            storage=Resources(pig_iron=800_000, metal=800_000, kryptonite=800_000, spice=800_000),
            energy=EnergyBalance(produced=6000, used=2000),
            buildings={"b1": 16, "b2": 10, "b3": 14, "b4": 12, "b5": 10, "b6": 14, "b7": 10, "b8": 8, "b9": 8},
            ships={"s16": 25, "s3": 40, "s4": 10},
        ),
        PlanetState(
            planet_id=20002,
            name="Colony-1",
            coords="02:380:06",
            planet_type="normal",
            temperature=15,
            fields_used=45,
            fields_max=250,
            resources=Resources(pig_iron=120_000, metal=80_000, kryptonite=90_000, spice=50_000),
            storage=Resources(pig_iron=600_000, metal=600_000, kryptonite=600_000, spice=600_000),
            energy=EnergyBalance(produced=4000, used=1500),
            buildings={"b1": 14, "b2": 8, "b3": 12, "b4": 10, "b5": 8, "b6": 12, "b7": 8, "b9": 6},
            ships={"s3": 15},
        ),
    )
    alerts = (
        (
            FleetAlert(
                mission="attack",
                hostile=True,
                summary="Hostile attack on Hub",
                origin_coords="02:399:05",
                target_coords="02:380:12",
                remaining_seconds=120.0,
                arrival_ts=now_ts + 120.0,
            ),
        )
        if with_hostile
        else ()
    )
    return GameState(
        universe_id=31,
        user_id=901,
        nickname="Operator",
        timestamp=now_ts,
        planets=planets,
        active_planet_id=20001,
        researches={"r1": 10, "r2": 8, "r3": 6},
        fleet_alerts=alerts,
        raid_targets=(
            {
                "coords": "02:381:04",
                "owner": "Spacia",
                "planet_name": "PersistedTarget",
                "status_color": "yellow",
                "is_spacia": True,
                "is_inactive": True,
                "pig_iron": 300_000,
                "metal": 200_000,
                "kryptonite": 250_000,
                "spice": 100_000,
                "last_spied_ts": now_ts - 600.0,
                "last_scanned_ts": now_ts - 600.0,
            },
        ),
    )


class _StubClient:
    """Minimal hermetic client stub for dry-run command dispatch (never touches Chrome :9222)."""

    driver = None


def _make_bridge(dsn: str, *, defer_initial_snapshot: bool = False) -> GameApiBridge:
    return GameApiBridge(
        db_path=dsn,
        log_dir=None,
        ensure_session_fn=lambda: None,
        client_factory=lambda _port: nullcontext(_StubClient()),  # type: ignore[arg-type,return-value]
        page_limiter=PageViewLimiter(max_views_per_minute=600, min_delay_range=(0.0, 0.0)),
        defer_initial_snapshot=defer_initial_snapshot,
    )


def test_schema_verify_skips_unchanged_hot_reload_and_forces_on_model_edit_or_cold_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hot reload skips schema check only when models+migrations digest matches; model edits & cold starts force it."""
    dsn = get_shared_pg_harness().create_database(prefix="bf2_schema_cache", from_template=True)
    db_root = tmp_path / "db_root"
    models_dir = db_root / "models"
    migrations_dir = db_root / "migrations"
    models_dir.mkdir(parents=True)
    migrations_dir.mkdir(parents=True)
    model_file = models_dir / "sample_model.py"
    mig_file = migrations_dir / "sample_mig.py"
    model_file.write_text("# v1 model\n", encoding="utf-8")
    mig_file.write_text("# v1 migration\n", encoding="utf-8")
    cache_dir = tmp_path / "schema_cache"

    monkeypatch.setenv(SCHEMA_DB_ROOT_ENV, str(db_root))
    monkeypatch.setenv(SCHEMA_CACHE_DIR_ENV, str(cache_dir))
    monkeypatch.setenv(SCHEMA_CACHE_SESSION_ENV, "reloader-session-1")

    verify_calls = 0
    orig_verify = db_store_mod.verify_models_match_migrations

    def _spy_verify(engine: object) -> list[object]:
        nonlocal verify_calls
        verify_calls += 1
        return list(orig_verify(engine))  # type: ignore[arg-type]

    monkeypatch.setattr(db_store_mod, "verify_models_match_migrations", _spy_verify)

    store = DatabaseStore.from_dsn(dsn)
    try:
        # Cold start (SPACEINVASION_RELOAD_CHILD unset): ALWAYS runs schema verify on every call.
        monkeypatch.delenv("SPACEINVASION_RELOAD_CHILD", raising=False)
        store.ensure_ready(backup_fn=NO_BACKUP, verify_schema=True)
        store.ensure_ready(backup_fn=NO_BACKUP, verify_schema=True)
        assert verify_calls == 2

        # Hot reload #1 in session-1: cold cache -> runs once and persists verified digest.
        monkeypatch.setenv("SPACEINVASION_RELOAD_CHILD", "1")
        store.ensure_ready(backup_fn=NO_BACKUP, verify_schema=True)
        assert verify_calls == 3

        # Hot reload #2 in session-1 with unchanged models+migrations: SKIPPED!
        store.ensure_ready(backup_fn=NO_BACKUP, verify_schema=True)
        assert verify_calls == 3

        # Edit a model file -> digest changes -> FORCES verify_models_match_migrations on hot reload!
        model_file.write_text("# v2 model with added column\n", encoding="utf-8")
        store.ensure_ready(backup_fn=NO_BACKUP, verify_schema=True)
        assert verify_calls == 4

        # Next reload with the new model file unchanged: skipped again.
        store.ensure_ready(backup_fn=NO_BACKUP, verify_schema=True)
        assert verify_calls == 4

        # Edit a migration file -> digest changes -> FORCES verify on hot reload!
        mig_file.write_text("# v2 migration\n", encoding="utf-8")
        store.ensure_ready(backup_fn=NO_BACKUP, verify_schema=True)
        assert verify_calls == 5

        # New container/reloader session (cold container start with unchanged files): FORCES verify!
        monkeypatch.setenv(SCHEMA_CACHE_SESSION_ENV, "reloader-session-2")
        store.ensure_ready(backup_fn=NO_BACKUP, verify_schema=True)
        assert verify_calls == 6
    finally:
        store.close()


def test_repair_spy_targets_watermark_skips_clean_reload_and_catches_new_poison_report() -> None:
    """`repair_spy_targets_sql` writes 0 meta rows on empty DB, skips steady reloads, and catches new poison reports."""
    dsn = get_shared_pg_harness().create_database(prefix="bf2_repair_wm", from_template=True)
    store = DatabaseStore.from_dsn(dsn)
    try:
        # 1. Empty DB: returns 0 and leaves meta free of spy_targets_repair_v1 (golden parity).
        with store.session() as s:
            assert repair_spy_targets_sql(s, is_non_spy_fn=lambda txt: "fleet return" in txt.lower(), ts=1000.0) == 0
        with psycopg.connect(dsn, autocommit=True) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = %s", (SPY_TARGETS_REPAIR_META_KEY,)).fetchone()
            assert row is None

        # 2. Seed two targets + one poisoned spy_report, then run repair -> repairs target & stamps watermark.
        with store.repositories() as repos:
            repos.galaxy.record_galaxy_slots(
                [
                    GalaxySlotInput(coords="02:381:01", position=1, owner="", planet_name="", status_color="free"),
                    GalaxySlotInput(coords="02:381:02", position=2, owner="", planet_name="", status_color="free"),
                ],
                ts=1000.0,
            )
            repos.intel.record_spy_report(
                SpyReportInput(
                    target_coords="02:381:01",
                    owner="Spacia",
                    planet_name="Poison1",
                    is_spacia=True,
                    pig_iron=100_000,
                    raw_text="Espionage normal",
                ),
                ts=1100.0,
            )
            repos.intel.record_spy_report(
                SpyReportInput(
                    target_coords="02:381:02",
                    owner="Spacia",
                    planet_name="Poison2",
                    is_spacia=True,
                    pig_iron=50_000,
                    raw_text="Espionage normal 2",
                ),
                ts=1110.0,
            )
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO spy_reports (ts, target_coords, owner, planet_name, is_spacia, pig_iron, raw_text) "
                "VALUES (1150.0, '02:381:01', 'Spacia', 'Poison1', 1, 100000, 'Fleet return: ships were unloaded')"
            )

        with store.session() as s:
            repaired_1 = repair_spy_targets_sql(s, is_non_spy_fn=lambda txt: "fleet return" in txt.lower(), ts=1200.0)
            assert repaired_1 >= 1

        # 3. Clean reload with no new rows: returns 0 via watermark fast-path.
        with store.session() as s:
            repaired_2 = repair_spy_targets_sql(s, is_non_spy_fn=lambda txt: "fleet return" in txt.lower(), ts=1250.0)
            assert repaired_2 == 0

        # 4. New poisoned spy_report (id > prev watermark) for second target -> caught incrementally!
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(
                "UPDATE spy_targets SET owner='Spacia', planet_name='Poison2', status_color='yellow', is_spacia=1 "
                "WHERE coords='02:381:02'"
            )
            conn.execute(
                "INSERT INTO spy_reports (ts, target_coords, owner, planet_name, is_spacia, pig_iron, raw_text) "
                "VALUES (1300.0, '02:381:02', 'Spacia', 'Poison2', 1, 50000, 'Returning from duty - fleet return')"
            )

        with store.session() as s:
            repaired_3 = repair_spy_targets_sql(s, is_non_spy_fn=lambda txt: "fleet return" in txt.lower(), ts=1350.0)
            assert repaired_3 >= 1
        with psycopg.connect(dsn, autocommit=True) as conn:
            st_row = conn.execute(
                "SELECT status_color, owner, is_spacia FROM spy_targets WHERE coords = '02:381:02'"
            ).fetchone()
            assert st_row == ("free", "", 0)
    finally:
        store.close()


def test_deferred_boot_window_serves_bot_status_p0_escape_and_hydrates_first_plan_on_demand() -> None:
    """In the window before post-Listening warm-up finishes, /bot_status, P0 escape, and first plan stay complete."""
    dsn = get_shared_pg_harness().create_database(prefix="bf2_window", from_template=True)
    now_ts = time.time()
    state = _make_state(now_ts, with_hostile=True)

    with _make_bridge(dsn, defer_initial_snapshot=False) as seed_b:
        seed_b.ctx.last_state = state
        seed_b.state_cache.record_state(state, fetched_home=False)
        assert seed_b.ctx.db is not None
        seed_b.ctx.db.record_colony_attempt(
            target_coords="02:380:06",
            event_type="kept",
            planet_id=20002,
            fields_rolled=250,
            min_fields_target=200,
            ts=now_ts - 120.0,
        )
        # Insert a fresh PG spy_target AFTER latest_game_state was saved so on-demand hydration is observable.
        seed_b.ctx.db.record_spy_report(
            SpyReport(
                target_coords="02:382:09",
                owner="Spacia",
                planet_name="FreshDbTarget",
                is_spacia=True,
                resources=Resources(pig_iron=500_000, metal=400_000, kryptonite=400_000, spice=200_000),
                raw_text="Espionage report clean",
            ),
            is_inactive=True,
            status_color="yellow",
            ts=now_ts - 30.0,
        )
        seed_b.lifecycle.persist_runtime_state()

    with psycopg.connect(dsn, autocommit=True) as conn:
        boot_events_before = int(
            conn.execute("SELECT count(*) FROM runtime_events WHERE kind = 'api_boot'").fetchone()[0]  # type: ignore[index]
        )

    # Boot in deferred Listening mode WITHOUT yet triggering schedule_initial_snapshot_rebuild().
    with _make_bridge(dsn, defer_initial_snapshot=True) as b:
        # 1. api_boot event was deferred off pre-Listening path.
        with psycopg.connect(dsn, autocommit=True) as conn:
            boot_events_pre = int(
                conn.execute("SELECT count(*) FROM runtime_events WHERE kind = 'api_boot'").fetchone()[0]  # type: ignore[index]
            )
        assert boot_events_pre == boot_events_before

        # 2. /bot_status and /health are complete immediately at Listening (0 empty decision state).
        bc = b.get_bot_control()
        assert bc["ok"] is True
        gp = bc.get("gate_probation")
        assert isinstance(gp, Mapping) and gp.get("boot_active") is True
        assert isinstance(bc.get("api_boot_ts"), (int, float)) and float(bc["api_boot_ts"]) > 0.0
        assert b.ctx.last_state is not None and len(b.ctx.last_state.planets) == 2
        # `latest_game_state` strips `raid_targets` on save, so pre-Listening skips the 1.4s target scan.
        assert b.ctx.raid_targets == ()

        # 3. P0 escape executes cleanly WITHOUT waiting for raid-target scan, colony scan, or api_boot event.
        assert b.ctx.last_state is not None
        seen_during_p0: list[tuple[int, int]] = []
        orig_exec = b.ctx.dry_executor.execute_action

        def _spy_p0_exec(*args: object, **kwargs: object) -> object:
            seen_during_p0.append((len(b.ctx.raid_targets), len(b.ctx.colony_attempt_seen)))
            return orig_exec(*args, **kwargs)  # type: ignore[arg-type]

        b.ctx.dry_executor.execute_action = _spy_p0_exec  # type: ignore[method-assign]
        try:
            p0_action = PlannedAction(
                priority="P0",
                kind="ESCAPE_FLIGHT",
                planet_id=20001,
                planet_coords="02:380:12",
                target_name="Save -> 02:380:06",
                target_level=10,
                reason="Hostile attack incoming on Hub",
                executable_now=True,
            )
            p0_res = b.execution.execute_and_summarize(
                "escape_flight",
                None,
                b.ctx.last_state,
                p0_action,
                dry_run=True,
            )
        finally:
            b.ctx.dry_executor.execute_action = orig_exec  # type: ignore[method-assign]
        assert p0_res["ok"] is True
        # During P0 escape execution itself, neither raid_targets nor colony_attempt_seen blocked dispatch.
        assert seen_during_p0 == [(0, 0)]

        # 4. Planning (including post-action `next_action` or direct `plan_with_summary`) hydrates fresh PG caches.
        actions, _ = b.plan_assembly.plan_with_summary(b.ctx.last_state)
        assert isinstance(actions, list)
        assert any(r.get("coords") == "02:382:09" for r in b.ctx.raid_targets)
        assert (20002, "02:380:06") in b.ctx.colony_attempt_seen

        # 5. Post-Listening background warm-up finishes rank_watch, api_boot event, and initial snapshot.
        assert b.schedule_initial_snapshot_rebuild() is True
        assert b.wait_for_snapshot_rebuild(timeout_s=15.0) is True
        assert b.ctx.snapshot_publisher.current() is not None
        with psycopg.connect(dsn, autocommit=True) as conn:
            boot_events_post = int(
                conn.execute("SELECT count(*) FROM runtime_events WHERE kind = 'api_boot'").fetchone()[0]  # type: ignore[index]
            )
        assert boot_events_post == boot_events_before + 1

    # 6. Verify direct first `plan_with_summary` and `scanned_sectors` each hydrate on demand in deferred window.
    with _make_bridge(dsn, defer_initial_snapshot=True) as b2:
        assert b2.ctx.raid_targets == ()
        assert b2.ctx.colony_attempt_seen == set()
        assert b2.ctx.last_state is not None
        b2.plan_assembly.plan_with_summary(b2.ctx.last_state)
        assert any(r.get("coords") == "02:382:09" for r in b2.ctx.raid_targets)
        assert (20002, "02:380:06") in b2.ctx.colony_attempt_seen

    with _make_bridge(dsn, defer_initial_snapshot=True) as b3:
        assert b3.ctx.raid_targets == ()
        sec_res = b3.handle_command({"command": "scanned_sectors", "limit": 5})
        assert sec_res["ok"] is True
        assert any(r.get("coords") == "02:382:09" for r in b3.ctx.raid_targets)


def test_stale_published_plan_annotates_plan_stale_and_auto_refreshes_on_hold_expiry() -> None:
    """#1798: dirty /dashboard & /dashboard/delta report plan_stale+plan_age_seconds; expired holds self-refresh."""
    dsn = get_shared_pg_harness().create_database(prefix="bf2_stale_plan", from_template=True)
    now_ts = time.time()
    state = _make_state(now_ts)

    with _make_bridge(dsn, defer_initial_snapshot=False) as b:
        b.ctx.last_state = state
        b.state_cache.record_state(state, fetched_home=True)

        # Part A: Clean snapshot has no plan_stale; dirty snapshot reports plan_stale=True + plan_age_seconds.
        b.configure_snapshot_rebuild_interval(30.0)
        b.views.publish_snapshot(record_cooldown=True)
        dash_clean = b.dashboard(refresh=False)
        assert not dash_clean.get("plan_stale")

        b.ctx.invalidate_dashboard_cache()
        dash_stale = b.dashboard(refresh=False)
        assert dash_stale.get("plan_stale") is True
        assert isinstance(dash_stale.get("plan_age_seconds"), (int, float))
        assert float(dash_stale["plan_age_seconds"]) >= 0.0

        delta_stale = b.dashboard_delta()
        assert delta_stale.get("plan_stale") is True
        assert isinstance(delta_stale.get("plan_age_seconds"), (int, float))

        # Part B: Clock-bounded hold expiry automatically triggers a background rebuild with ZERO /dashboard reads.
        b.configure_snapshot_rebuild_interval(0.05)
        assert b.wait_for_snapshot_rebuild(timeout_s=10.0) is True
        # Arm a short 0.35s fleet-slot cooldown hold and publish a clean snapshot carrying it.
        with b.ctx.state_lock:
            b.ctx.fleet_slot_cooldown_until[20001] = time.monotonic() + 0.35
        b.views.publish_snapshot(record_cooldown=False)
        stats_armed = b.get_snapshot_rebuild_stats()
        assert float(stats_armed["next_hold_expiry_wall"]) > 0.0  # type: ignore[arg-type]
        fires_before = int(stats_armed["hold_expiry_fires"])  # type: ignore[arg-type]
        rebuilds_before = int(stats_armed["rebuild_count"])  # type: ignore[arg-type]

        # Wait for the hold-expiry timer to fire and rebuild automatically without touching /dashboard!
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur_stats = b.get_snapshot_rebuild_stats()
            if (
                int(cur_stats["hold_expiry_fires"]) > fires_before  # type: ignore[arg-type]
                and int(cur_stats["rebuild_count"]) > rebuilds_before  # type: ignore[arg-type]
                and not bool(cur_stats["inflight"])
            ):
                break
            time.sleep(0.05)
        final_stats = b.get_snapshot_rebuild_stats()
        assert int(final_stats["hold_expiry_fires"]) > fires_before  # type: ignore[arg-type]
        assert int(final_stats["rebuild_count"]) > rebuilds_before  # type: ignore[arg-type]

        # Part C: After schedule_initial_snapshot_rebuild() arms auto-rebuild (live game_api mode),
        # dirtying state refreshes the published snapshot automatically without any /dashboard read.
        b.schedule_initial_snapshot_rebuild()
        assert b.wait_for_snapshot_rebuild(timeout_s=10.0) is True
        rebuilds_c0 = int(b.get_snapshot_rebuild_stats()["rebuild_count"])  # type: ignore[arg-type]
        b.ctx.invalidate_dashboard_cache()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur_stats = b.get_snapshot_rebuild_stats()
            if int(cur_stats["rebuild_count"]) > rebuilds_c0 and not bool(cur_stats["inflight"]):  # type: ignore[arg-type]
                break
            time.sleep(0.05)
        assert int(b.get_snapshot_rebuild_stats()["rebuild_count"]) > rebuilds_c0  # type: ignore[arg-type]
        assert not b.dashboard(refresh=False).get("plan_stale")


def test_deferred_warmup_preserves_recorded_state_identity_and_retries_transient_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1838: deferred warm-up preserves `last_recorded_state_obj` (`is_home_fresh` stays False) and retries on error."""
    dsn = get_shared_pg_harness().create_database(prefix="bf2_rec_id", from_template=True)
    now_ts = time.time()
    base = _make_state(now_ts)
    state = GameState(
        universe_id=base.universe_id,
        user_id=base.user_id,
        nickname=base.nickname,
        timestamp=base.timestamp,
        planets=base.planets,
        active_planet_id=base.active_planet_id,
        researches=base.researches,
        tutorial=TutorialStatus(step=1, total_steps=10),
    )

    with _make_bridge(dsn, defer_initial_snapshot=False) as seed_b:
        seed_b.ctx.last_state = state
        seed_b.state_cache.record_state(state, fetched_home=False)
        assert seed_b.ctx.db is not None
        seed_b.ctx.db.record_colony_attempt(
            target_coords="02:380:06",
            event_type="kept",
            planet_id=20002,
            fields_rolled=250,
            min_fields_target=200,
            ts=now_ts - 60.0,
        )
        seed_b.ctx.db.record_spy_report(
            SpyReport(
                target_coords="02:383:11",
                owner="Spacia",
                planet_name="IdentityTarget",
                is_spacia=True,
                resources=Resources(pig_iron=400_000, metal=300_000, kryptonite=300_000, spice=100_000),
                raw_text="Espionage report clean",
            ),
            is_inactive=True,
            status_color="yellow",
            ts=now_ts - 20.0,
        )
        seed_b.lifecycle.persist_runtime_state()

    # 1. Verify `last_recorded_state_obj` identity and `is_home_fresh == False` across deferred warm-up.
    with _make_bridge(dsn, defer_initial_snapshot=True) as b:
        assert b.ctx.last_state is not None
        assert b.ctx.last_state is b.ctx.last_recorded_state_obj
        assert b.ctx.last_home_at is None
        assert b.state_cache.is_home_fresh(100.0) is False

        b.plan_assembly.plan_with_summary(b.ctx.last_state)
        assert any(r.get("coords") == "02:383:11" for r in b.ctx.raid_targets)
        assert b.ctx.last_state is b.ctx.last_recorded_state_obj
        assert b.ctx.last_home_at is None
        assert b.state_cache.is_home_fresh(100.0) is False

    # 2. Verify transient PG error leaves raid_targets_pending & colony_seen_pending armed for retry.
    with _make_bridge(dsn, defer_initial_snapshot=True) as b2:
        assert b2.ctx.db is not None
        rt_attempts = 0
        col_attempts = 0
        orig_get_rt = b2.ctx.db.get_planner_raid_targets
        orig_get_col = b2.ctx.db.get_colony_attempts

        def _flaky_rt(*args: object, **kwargs: object) -> object:
            nonlocal rt_attempts
            rt_attempts += 1
            if rt_attempts == 1:
                raise RuntimeError("transient PG hiccup on raid targets")
            return orig_get_rt(*args, **kwargs)  # type: ignore[arg-type]

        def _flaky_col(*args: object, **kwargs: object) -> object:
            nonlocal col_attempts
            col_attempts += 1
            if col_attempts == 1:
                raise RuntimeError("transient PG hiccup on colony attempts")
            return orig_get_col(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(b2.ctx.db, "get_planner_raid_targets", _flaky_rt)
        monkeypatch.setattr(b2.ctx.db, "get_colony_attempts", _flaky_col)

        assert b2.ctx.last_state is not None
        b2.plan_assembly.plan_with_summary(b2.ctx.last_state)
        assert rt_attempts == 1 and col_attempts == 1
        assert b2.ctx.raid_targets == ()
        assert b2.ctx.colony_attempt_seen == set()

        # Next call retries and succeeds cleanly.
        b2.plan_assembly.plan_with_summary(b2.ctx.last_state)
        assert rt_attempts == 2 and col_attempts == 2
        assert any(r.get("coords") == "02:383:11" for r in b2.ctx.raid_targets)
        assert (20002, "02:380:06") in b2.ctx.colony_attempt_seen
        assert b2.ctx.last_state is b2.ctx.last_recorded_state_obj
        assert b2.state_cache.is_home_fresh(100.0) is False
