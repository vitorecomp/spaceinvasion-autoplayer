"""Tests for out-of-lock deferred PG persistence, flush barrier, and post-crash rebuild during P0 escapes."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import threading

from backend.core.config import StrategyConfig
from backend.runtime.bridge import GameApiBridge
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _build_hostile_server(
    clock: FakeClock,
    *,
    hub_ships: dict[str, int] | None = None,
    colony_ships: dict[str, int] | None = None,
    hostile_target: tuple[str, str] = ("02:379:06", "#TG"),
) -> FakeSpaceInvasionServer:
    planets: dict[int, dict[str, object]] = {
        101: {
            "planet_id": 101,
            "name": "StarHub",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 22,
            "fields_used": 90,
            "fields_max": 310,
            "resources": [1_000_000, 1_000_000, 1_000_000, 300_000],
            "storage": [50_000_000, 50_000_000, 50_000_000, 50_000_000],
            "energy": {"produced": 600, "used": 300},
            "buildings": {"b1": 20, "b2": 18, "b3": 16, "b4": 16, "b5": 8, "b8": 10, "b9": 12, "b10": 10},
            "ships": dict(hub_ships if hub_ships is not None else {"s9": 40}),
            "defense": {},
        },
        102: {
            "planet_id": 102,
            "name": "#TG",
            "coords": "02:379:06",
            "planet_type": "normal",
            "temperature": 18,
            "fields_used": 60,
            "fields_max": 280,
            "resources": [900_000, 700_000, 500_000, 200_000],
            "storage": [20_000_000, 20_000_000, 20_000_000, 20_000_000],
            "energy": {"produced": 400, "used": 200},
            "buildings": {"b1": 18, "b2": 16, "b3": 14, "b4": 14, "b5": 6, "b8": 4, "b9": 6, "b10": 5},
            "ships": dict(colony_ships if colony_ships is not None else {}),
            "defense": {},
        },
    }
    srv = FakeSpaceInvasionServer(
        planets=planets,
        active_planet_id=101,
        researches={"r2": 10, "r3": 10, "r6": 10, "r7": 8, "r13": 10, "r14": 6, "r15": 2},
        clock=clock,
        include_planet_switcher=True,
        deduct_dispatched_ships=True,
        newbie_protection=False,
    )
    srv.fleet_step2_speed_select = True
    srv.enemy_fadata_rows = [
        json.dumps(
            {
                "id": 9901,
                "t": 900,
                "a": "ATTACK",
                "start": "[02:378:01] EnemyBase",
                "dest": f"[{hostile_target[0]}] {hostile_target[1]}",
                "user": [9001, "EnemyOne"],
                "tt": "100x Battleship",
            }
        )
    ]
    return srv


def test_p0_deferred_persist_sync_events_in_lock_out_of_lock_and_flush_barrier() -> None:
    """action_history + escape_left_behind commit inside browser_lock; heavy PG writes defer and barrier blocks."""
    clock = FakeClock(initial=datetime(2026, 11, 26, 16, 0, 0, tzinfo=timezone.utc).timestamp())
    srv = _build_hostile_server(clock, hub_ships={"s4": 1, "s9": 40}, hostile_target=("02:380:12", "StarHub"))
    cfg = StrategyConfig(allow_fleetsave=True, allow_multi_planet=True, planner_mode="priority")
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        h.api.get_state(include_buildings=True)
        assert h.bridge is not None and h.bridge.ctx.db is not None
        ctx, db = h.bridge.ctx, h.bridge.ctx.db
        lock_states: list[tuple[str, bool, str]] = []
        persist_entered = threading.Event()
        persist_gate = threading.Event()

        orig_action = db.record_action
        orig_event = db.record_runtime_event
        orig_snap = db.record_state_snapshot
        orig_save_rt = db.save_runtime_state

        def _wrap_action(*args: object, **kwargs: object) -> object:
            lock_states.append(("record_action", ctx.lock.locked(), threading.current_thread().name))
            return orig_action(*args, **kwargs)  # type: ignore[arg-type]

        def _wrap_event(*args: object, **kwargs: object) -> object:
            ev_kind = str(kwargs.get("kind") if "kind" in kwargs else (args[0] if args else ""))
            lock_states.append((f"event:{ev_kind}", ctx.lock.locked(), threading.current_thread().name))
            return orig_event(*args, **kwargs)  # type: ignore[arg-type]

        def _wrap_snap(*args: object, **kwargs: object) -> object:
            lock_states.append(("record_state_snapshot", ctx.lock.locked(), threading.current_thread().name))
            persist_entered.set()
            persist_gate.wait(timeout=5.0)
            return orig_snap(*args, **kwargs)  # type: ignore[arg-type]

        def _other_thread_can_acquire_state_lock() -> bool:
            acquired_res = [False]

            def _probe() -> None:
                got = ctx.state_lock.acquire(blocking=False)
                if got:
                    ctx.state_lock.release()
                acquired_res[0] = got

            probe_t = threading.Thread(target=_probe, daemon=True)
            probe_t.start()
            probe_t.join(timeout=2.0)
            return acquired_res[0]

        prune_orig = h.bridge.lifecycle._prune_ledgers_fn
        prune_state_lock_busy: list[bool] = []

        def _wrap_prune(now_wall: float) -> None:
            prune_state_lock_busy.append(not _other_thread_can_acquire_state_lock())
            if prune_orig is not None:
                prune_orig(now_wall)

        h.bridge.lifecycle._prune_ledgers_fn = _wrap_prune  # type: ignore[method-assign]

        def _wrap_save_rt(*args: object, **kwargs: object) -> object:
            lock_states.append(("save_runtime_state", ctx.lock.locked(), threading.current_thread().name))
            lock_states.append(("save_runtime_state_state_lock", not _other_thread_can_acquire_state_lock(), "probe"))
            return orig_save_rt(*args, **kwargs)  # type: ignore[arg-type]

        db.record_action = _wrap_action  # type: ignore[method-assign]
        db.record_runtime_event = _wrap_event  # type: ignore[method-assign]
        db.record_state_snapshot = _wrap_snap  # type: ignore[method-assign]
        db.save_runtime_state = _wrap_save_rt  # type: ignore[method-assign]

        res = h.api.send_command(
            {
                "command": "escape_flight",
                "planet_id": 101,
                "target_coords": "02:379:06",
                "speed_pct": 100,
                "reason": "Hostile attack inbound (urgent escape)",
            }
        )
        assert res["executed"] is True
        assert any(kind == "record_action" and locked is True for kind, locked, _th in lock_states), lock_states
        assert any(kind == "event:escape_left_behind" and locked is True for kind, locked, _th in lock_states), (
            lock_states
        )
        assert len(db.get_runtime_events(kinds=("escape_left_behind",), limit=5)) >= 1
        assert db.get_recent_actions(limit=5)[0]["kind"] == "ESCAPE_FLIGHT"

        assert persist_entered.wait(timeout=3.0), "Deferred PG persist did not start after lock release"
        reader_done = threading.Event()

        def _reader() -> None:
            assert h.bridge is not None
            h.bridge.get_state(include_buildings=False)
            lock_states.append(("next_reader_end", ctx.lock.locked(), threading.current_thread().name))
            reader_done.set()

        th = threading.Thread(target=_reader, daemon=True)
        th.start()
        threading.Event().wait(0.08)
        assert not reader_done.is_set(), f"Flush barrier must block next reader; lock_states={lock_states}"

        persist_gate.set()
        th.join(timeout=5.0)
        assert reader_done.is_set()
        snap_idx = next(i for i, (k, _, _) in enumerate(lock_states) if k == "record_state_snapshot")
        save_idx = next(i for i, (k, _, _) in enumerate(lock_states) if k == "save_runtime_state")
        read_end_idx = next(i for i, (k, _, _) in enumerate(lock_states) if k == "next_reader_end")
        assert lock_states[snap_idx][1] is False, f"lock_states={lock_states}"
        assert lock_states[save_idx][1] is False, f"lock_states={lock_states}"
        assert prune_state_lock_busy and all(prune_state_lock_busy)
        state_lock_idx = next(i for i, (k, _, _) in enumerate(lock_states) if k == "save_runtime_state_state_lock")
        assert lock_states[state_lock_idx][1] is False, "state_lock must be released before save_runtime_state DB I/O"
        assert snap_idx < read_end_idx and save_idx < read_end_idx


def test_p0_post_crash_recovery_before_deferred_flush_rebuilds_cleanly() -> None:
    """If process dies after synchronous action/event commit before deferred flush, cold boot reconciles cleanly."""
    clock = FakeClock(initial=datetime(2026, 11, 26, 16, 0, 0, tzinfo=timezone.utc).timestamp())
    srv = _build_hostile_server(
        clock,
        hub_ships={"s4": 2, "s9": 40},
        colony_ships={"s1": 30, "s4": 10},
        hostile_target=("02:380:12", "StarHub"),
    )
    cfg = StrategyConfig(allow_fleetsave=True, allow_multi_planet=True, planner_mode="priority")
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        assert h.bridge is not None and h.bridge.ctx.db is not None
        h.api.get_state(include_buildings=True)
        pre_snap = h.bridge.ctx.db.load_latest_game_state()
        assert pre_snap is not None
        pre_p101 = next(p for p in pre_snap.planets if p.planet_id == 101)
        assert pre_p101.ships == {"s4": 2, "s9": 40}

        def _crash_on_deferred(*_args: object, **_kwargs: object) -> object:
            raise RuntimeError("Simulated process death before deferred snapshot commit")

        h.bridge.ctx.db.record_state_snapshot = _crash_on_deferred  # type: ignore[method-assign]
        h.bridge.ctx.db.save_runtime_state = _crash_on_deferred  # type: ignore[method-assign]

        clock.advance(5.0)
        res = h.api.send_command(
            {
                "command": "escape_flight",
                "planet_id": 101,
                "target_coords": "02:379:06",
                "speed_pct": 100,
                "reason": "Hostile attack inbound (urgent escape)",
            }
        )
        assert res["executed"] is True
        threading.Event().wait(0.08)
        stale_snap = h.bridge.ctx.db.load_latest_game_state()
        assert stale_snap is not None
        assert next(p for p in stale_snap.planets if p.planet_id == 101).ships == {"s4": 2, "s9": 40}

        assert h.http_server is not None
        h.http_server.shutdown()
        h.http_server.server_close()
        h.http_server = None
        h.bridge.ctx.db_closed = True
        h.bridge.ctx.db.close()
        h.bridge = None

        bridge2 = GameApiBridge(
            debug_port=0,
            env_file=h.env_file,  # type: ignore[arg-type]
            account="e2e_test",
            config_path=h.config_path,
            log_dir=h.log_dir,
            db_path=h.db_path,
            client_factory=h._make_client,
            ensure_session_fn=h._ensure_session,
        )
        try:
            assert bridge2.ctx.last_state is not None
            rebuilt_p = next(p for p in bridge2.ctx.last_state.planets if p.planet_id == 101)
            assert rebuilt_p.ships == {"s9": 40}
            assert bridge2.ctx.last_snapshot_at < 0.0
            assert bridge2.ctx.last_home_fetched is False
            assert bridge2.ctx.db is not None
            assert bridge2.ctx.db.get_recent_actions(limit=5)[0]["kind"] == "ESCAPE_FLIGHT"
            assert len(bridge2.ctx.db.get_runtime_events(kinds=("escape_left_behind",), limit=5)) >= 1
            assert isinstance(bridge2.ctx.db.load_meta_json("escape_recall_ledger"), dict)

            fresh = bridge2.get_state(include_buildings=False)
            fresh_p101 = next(p for p in fresh["planets"] if p["planet_id"] == 101)  # type: ignore[index,attr-defined]
            assert {k: v for k, v in fresh_p101["ships"].items() if v > 0} == {"s9": 40}
        finally:
            bridge2.close()


def test_p0_post_crash_recovery_uses_list_ledger_without_message_ships() -> None:
    """When action_history.message lacks ship counts, cold boot reads exact ships from list `escape_recall_ledger`."""
    clock = FakeClock(initial=datetime(2026, 11, 26, 16, 0, 0, tzinfo=timezone.utc).timestamp())
    srv = _build_hostile_server(
        clock,
        hub_ships={"s1": 15, "s4": 3, "s9": 40},
        colony_ships={"s1": 20},
        hostile_target=("02:380:12", "StarHub"),
    )
    cfg = StrategyConfig(allow_fleetsave=True, allow_multi_planet=True, planner_mode="priority")
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        assert h.bridge is not None and h.bridge.ctx.db is not None
        h.api.get_state(include_buildings=True)
        orig_record_action = h.bridge.ctx.db.record_action

        def _record_action_without_ships(*args: object, **kwargs: object) -> object:
            cleaned_kw = dict(kwargs)
            cleaned_kw["message"] = "Launched P0 escape flight cleanly"
            return orig_record_action(*args, **cleaned_kw)  # type: ignore[arg-type]

        def _crash_on_deferred(*_args: object, **_kwargs: object) -> object:
            raise RuntimeError("Simulated crash before snapshot commit")

        h.bridge.ctx.db.record_action = _record_action_without_ships  # type: ignore[method-assign]
        h.bridge.ctx.db.record_state_snapshot = _crash_on_deferred  # type: ignore[method-assign]
        h.bridge.ctx.db.save_runtime_state = _crash_on_deferred  # type: ignore[method-assign]

        clock.advance(5.0)
        res = h.api.send_command(
            {
                "command": "escape_flight",
                "planet_id": 101,
                "target_coords": "02:379:06",
                "speed_pct": 100,
                "reason": "Hostile attack inbound (urgent escape)",
            }
        )
        assert res["executed"] is True
        threading.Event().wait(0.08)
        ledger = h.bridge.ctx.db.load_meta_json("escape_recall_ledger")
        assert isinstance(ledger, dict) and isinstance(ledger.get("entries"), list) and len(ledger["entries"]) >= 1

        assert h.http_server is not None
        h.http_server.shutdown()
        h.http_server.server_close()
        h.http_server = None
        h.bridge.ctx.db_closed = True
        h.bridge.ctx.db.close()
        h.bridge = None

        bridge2 = GameApiBridge(
            debug_port=0,
            env_file=h.env_file,  # type: ignore[arg-type]
            account="e2e_test",
            config_path=h.config_path,
            log_dir=h.log_dir,
            db_path=h.db_path,
            client_factory=h._make_client,
            ensure_session_fn=h._ensure_session,
        )
        try:
            assert bridge2.ctx.last_state is not None
            rebuilt_p = next(p for p in bridge2.ctx.last_state.planets if p.planet_id == 101)
            assert rebuilt_p.ships == {"s9": 40}
            assert bridge2.ctx.last_snapshot_at < 0.0
        finally:
            bridge2.close()


def test_p0_no_double_deduction_after_snapshot_commit_and_clean_restart() -> None:
    """Escapes already persisted in `latest_game_state` never deduct twice across snapshot-crash or clean reboot."""
    clock = FakeClock(initial=datetime(2026, 11, 26, 16, 0, 0, tzinfo=timezone.utc).timestamp())
    srv = _build_hostile_server(
        clock,
        hub_ships={"s16": 50, "s9": 40},
        colony_ships={"s1": 20},
        hostile_target=("02:380:12", "StarHub"),
    )
    cfg = StrategyConfig(allow_fleetsave=True, allow_multi_planet=True, planner_mode="priority")
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        assert h.bridge is not None and h.bridge.ctx.db is not None
        h.api.get_state(include_buildings=True)
        orig_record_action = h.bridge.ctx.db.record_action
        snap_committed = threading.Event()

        def _action_after_state_ts(*args: object, **kwargs: object) -> object:
            # Force action_history.ts slightly ahead of updated_state.timestamp (and round(snap_wall, 3))
            clock.advance(0.02)
            cleaned_kw = dict(kwargs)
            cleaned_kw["ts"] = clock.time()
            return orig_record_action(*args, **cleaned_kw)  # type: ignore[arg-type]

        orig_snap = h.bridge.ctx.db.record_state_snapshot

        def _snap_then_crash_before_rt(*args: object, **kwargs: object) -> object:
            res_s = orig_snap(*args, **kwargs)  # type: ignore[arg-type]
            snap_committed.set()
            return res_s

        def _crash_on_runtime_state(*_args: object, **_kwargs: object) -> object:
            raise RuntimeError("Simulated crash between record_state_snapshot and save_runtime_state")

        h.bridge.ctx.db.record_action = _action_after_state_ts  # type: ignore[method-assign]
        h.bridge.ctx.db.record_state_snapshot = _snap_then_crash_before_rt  # type: ignore[method-assign]
        h.bridge.ctx.db.save_runtime_state = _crash_on_runtime_state  # type: ignore[method-assign]

        clock.advance(5.0)
        res = h.api.send_command(
            {
                "command": "escape_flight",
                "planet_id": 101,
                "target_coords": "02:379:06",
                "speed_pct": 100,
                "reason": "Hostile attack inbound (urgent escape)",
            }
        )
        assert res["executed"] is True
        assert snap_committed.wait(timeout=3.0)
        threading.Event().wait(0.08)

        persisted_after_snap = h.bridge.ctx.db.load_latest_game_state()
        assert persisted_after_snap is not None
        expected_p101_ships = dict(next(p for p in persisted_after_snap.planets if p.planet_id == 101).ships)
        launched_s16 = sum(int(f["ships"].get("s16", 0)) for f in srv.launched_fleets)
        assert launched_s16 > 0
        assert expected_p101_ships.get("s16", 0) == 50 - launched_s16

        assert h.http_server is not None
        h.http_server.shutdown()
        h.http_server.server_close()
        h.http_server = None
        h.bridge.ctx.db_closed = True
        h.bridge.ctx.db.close()
        h.bridge = None

        # Part A: Reboot after crash between record_state_snapshot and save_runtime_state -> 0 double deduction.
        bridge2 = GameApiBridge(
            debug_port=0,
            env_file=h.env_file,  # type: ignore[arg-type]
            account="e2e_test",
            config_path=h.config_path,
            log_dir=h.log_dir,
            db_path=h.db_path,
            client_factory=h._make_client,
            ensure_session_fn=h._ensure_session,
        )
        try:
            assert bridge2.ctx.last_state is not None
            hyd_p101 = next(p for p in bridge2.ctx.last_state.planets if p.planet_id == 101)
            assert dict(hyd_p101.ships) == expected_p101_ships
            # Part B: Clean save + shutdown -> subsequent clean reboot ALSO keeps exact remaining ships.
            bridge2.lifecycle.persist_runtime_state()
        finally:
            bridge2.close()

        bridge3 = GameApiBridge(
            debug_port=0,
            env_file=h.env_file,  # type: ignore[arg-type]
            account="e2e_test",
            config_path=h.config_path,
            log_dir=h.log_dir,
            db_path=h.db_path,
            client_factory=h._make_client,
            ensure_session_fn=h._ensure_session,
        )
        try:
            assert bridge3.ctx.last_state is not None
            clean_p101 = next(p for p in bridge3.ctx.last_state.planets if p.planet_id == 101)
            assert dict(clean_p101.ships) == expected_p101_ships
        finally:
            bridge3.close()
