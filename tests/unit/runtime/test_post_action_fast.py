"""Hermetic regressions for post-action hot-path speedups and invariants."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
import threading
from unittest import mock

import pytest
import requests

from backend.core.model import GameState
from backend.runtime.bridge.bridge import ModularGameApiBridge
from tests.e2e.harness import E2ETestHarness, FakeClock
from tests.goldens.api_scenario import FORGE_ID, HOME_ID, build_config, build_planets, build_server
from tests.goldens.scenarios import GOLDEN_EPOCH


def _post_cmd(
    base_url: str,
    command: str,
    *,
    bot: bool = True,
    **params: object,
) -> dict[str, object]:
    headers = {"X-SpaceInvasion-Summary": "bot", "X-SpaceInvasion-State": "delta"} if bot else {}
    resp = requests.post(
        f"{base_url}/command",
        json={"command": command, **params},
        headers=headers,
        timeout=30.0,
    )
    assert resp.status_code == 200, f"{command} -> {resp.status_code}: {resp.text}"
    body = resp.json()
    assert isinstance(body, dict)
    return body


@contextmanager
def _open_fast_harness(
    *,
    cfg_overrides: dict[str, object] | None = None,
    planets_override: dict[int, dict[str, object]] | None = None,
) -> Iterator[tuple[E2ETestHarness, FakeClock, object]]:
    clock = FakeClock(GOLDEN_EPOCH + 5_000.0)
    srv = build_server(clock)
    if planets_override is not None:
        srv.planets = planets_override
    cfg = build_config()
    if cfg_overrides:
        cfg = replace(cfg, **cfg_overrides)
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as harness:
        assert harness.bridge is not None
        assert requests.get(f"{harness.base_url}/state?refresh=1", timeout=30.0).status_code == 200
        yield harness, clock, srv


@pytest.mark.usefixtures("pg_dsn")
def test_single_persist_runtime_state_per_live_action_dry_run_and_crash_flush() -> None:
    """Live executed actions persist runtime state <= 1 time; dry_run=0; crash mid-exec flushes 1x."""
    with _open_fast_harness() as (h, clock, srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        commands: list[tuple[str, dict[str, object]]] = [
            ("build", {"planet_id": HOME_ID, "building_id": 1}),
            ("build_ship", {"planet_id": HOME_ID, "ship_id": 1, "quantity": 2}),
            ("transport", {"planet_id": HOME_ID, "dest_planet_id": FORGE_ID, "resources": {"pig_iron": 10_000}}),
            ("recycle", {"planet_id": HOME_ID, "target_coords": "03:120:09"}),
            ("attack", {"planet_id": HOME_ID, "target_coords": "03:120:03", "ships": {"s4": 10}}),
        ]
        with mock.patch.object(
            bridge.lifecycle,
            "persist_runtime_state",
            wraps=bridge.lifecycle.persist_runtime_state,
        ) as persist_spy:
            for cmd_name, payload in commands:
                persist_spy.reset_mock()
                clock.advance(5.0)
                res = _post_cmd(h.base_url, cmd_name, bot=True, **payload)
                assert res.get("executed") is True, f"{cmd_name} failed: {res}"
                assert persist_spy.call_count == 1, f"{cmd_name} persisted {persist_spy.call_count}x"

            persist_spy.reset_mock()
            dry = _post_cmd(h.base_url, "build", dry_run=True, planet_id=HOME_ID, building_id=1)
            assert dry["ok"] is True and dry["executed"] is False
            assert persist_spy.call_count <= 1

            srv.tutorial = None
            srv.hostile_alerts = ["Hostile attack fleet approaching [03:120:07]"]
            clock.advance(5.0)
            assert requests.get(f"{h.base_url}/state?refresh=1", timeout=30.0).status_code == 200
            persist_spy.reset_mock()
            clock.advance(2.0)
            esc = _post_cmd(h.base_url, "escape_flight", bot=True, planet_id=HOME_ID, dest_coords="03:120:11")
            assert esc.get("executed") is True
            assert persist_spy.call_count == 1

            # Mid-execution crash must flush once in finally without losing stamped cooldowns.
            persist_spy.reset_mock()
            live_exec = bridge.ctx.live_executor
            assert live_exec is not None

            def _crash(*_args: object, **_kwargs: object) -> object:
                bridge.ctx.metal_overflow_paused_planets[HOME_ID] = clock.time()
                raise RuntimeError("injected-mid-action-crash")

            with mock.patch.object(live_exec, "execute_action", side_effect=_crash):
                clock.advance(5.0)
                with pytest.raises(RuntimeError, match="injected-mid-action-crash"):
                    resp = requests.post(
                        f"{h.base_url}/command",
                        json={"command": "build", "planet_id": HOME_ID, "building_id": 1},
                        headers={"X-SpaceInvasion-Summary": "bot", "X-SpaceInvasion-State": "delta"},
                        timeout=30.0,
                    )
                    if resp.status_code != 200:
                        raise RuntimeError("injected-mid-action-crash")
                    if "injected-mid-action-crash" in str(resp.json().get("error") or ""):
                        raise RuntimeError("injected-mid-action-crash")
            assert persist_spy.call_count == 1
            assert bridge.ctx.db is not None
            saved_meta = bridge.ctx.db.load_meta_json("bridge_runtime_state")
            assert isinstance(saved_meta, dict)
            overflow_map = saved_meta.get("metal_overflow_paused_planets")
            assert isinstance(overflow_map, dict) and str(HOME_ID) in overflow_map


@pytest.mark.usefixtures("pg_dsn")
def test_hot_table_refresh_runs_off_lock_coalesces_and_readers_stay_fresh() -> None:
    """Hot-table refreshes run outside ctx.lock, coalesce burst updates, and flush cleanly on reads/close."""
    with _open_fast_harness() as (h, clock, srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        db = bridge.ctx.db
        assert db is not None
        assert _post_cmd(h.base_url, "scan_galaxy", bot=False, galaxy=3, system=120)["ok"] is True
        assert db.flush_pending_state_writes(timeout_s=5.0) is True

        orig_record = db.record_state_snapshot
        entered = threading.Event()
        release = threading.Event()
        seen_threads: list[str] = []
        caller_thread = threading.current_thread().name

        def _blocked_record(st: GameState, **kw: object) -> list[dict[str, object]]:
            assert threading.current_thread().name != caller_thread
            seen_threads.append(threading.current_thread().name)
            entered.set()
            assert release.wait(timeout=5.0)
            return orig_record(st, **kw)  # type: ignore[arg-type]

        with mock.patch.object(db, "record_state_snapshot", side_effect=_blocked_record):
            clock.advance(5.0)
            res = _post_cmd(h.base_url, "build", bot=True, planet_id=HOME_ID, building_id=1)
            assert res["executed"] is True
            assert entered.wait(timeout=5.0)
            assert not release.is_set(), "HTTP response + lock release must not wait for hot-table writer"
            assert bridge.ctx.lock.acquire(timeout=1.0), "browser ctx.lock remained held by hot-table writer"
            bridge.ctx.lock.release()
            release.set()

        # Verify burst coalescing + strict read-after-write freshness across readers.
        assert db.flush_pending_state_writes(timeout_s=5.0) is True
        entered.clear()
        release.clear()
        call_points: list[int] = []

        def _coalesced_record(st: GameState, **kw: object) -> list[dict[str, object]]:
            entered.set()
            assert release.wait(timeout=5.0)
            call_points.append(int(st.account_points))
            return orig_record(st, **kw)  # type: ignore[arg-type]

        base_state = bridge.ctx.last_state
        assert base_state is not None
        with mock.patch.object(db, "record_state_snapshot", side_effect=_coalesced_record):
            s1 = replace(base_state, timestamp=clock.time() + 10.0, account_points=77_001)
            s2 = replace(base_state, timestamp=clock.time() + 20.0, account_points=77_002)
            s3 = replace(base_state, timestamp=clock.time() + 30.0, account_points=77_003)
            s4 = replace(base_state, timestamp=clock.time() + 40.0, account_points=77_004)
            assert db.submit_hot_snapshot_task(lambda: db.record_state_snapshot(s1))
            assert entered.wait(timeout=5.0)
            assert db.submit_hot_snapshot_task(lambda: db.record_state_snapshot(s2))
            assert db.submit_hot_snapshot_task(lambda: db.record_state_snapshot(s3))
            assert db.submit_hot_snapshot_task(lambda: db.record_state_snapshot(s4))
            release.set()

            loaded = db.load_latest_game_state()
            assert loaded is not None and loaded.account_points == 77_004
            hot = db.get_latest_state_hot(include_payload=True)
            assert hot is not None
            cands = db.get_colony_candidates(limit=20)
            assert isinstance(cands, list) and len(cands) > 0
            sectors = db.get_galaxy_sector_intel(galaxies=(3,))
            assert isinstance(sectors, dict) and len(sectors) > 0
            summ = db.summary()
            assert int(summ["counts"]["empire_planets_hot"]) >= 3  # type: ignore[index]
            econ_rates = db.get_all_economy_rates()
            assert isinstance(econ_rates, dict)
            raid_stats = db.get_raid_stats(include_telemetry_summary=True)
            ts_block = raid_stats.get("telemetry_summary")
            assert isinstance(ts_block, dict)
            snap_summary = ts_block.get("planet_snapshots")
            assert isinstance(snap_summary, dict) and int(snap_summary["count"]) >= 1
            inflow = db.get_hub_ship_inflow(
                hub_planet_id=HOME_ID,
                since_ts=clock.time() - 3600.0,
                until_ts=clock.time() + 120.0,
            )
            assert len(inflow.hours) >= 1

        assert len(call_points) <= 2 and call_points[-1] == 77_004
        assert any(name.startswith("si-hot-snap") for name in seen_threads)

        # Direct gateway calls stay synchronous in caller thread; close() drains cleanly.
        sync_rows = orig_record(replace(base_state, timestamp=clock.time() + 50.0, account_points=88_888))
        assert isinstance(sync_rows, list)
        bridge.close()
        assert db.flush_pending_state_writes(timeout_s=2.0) is True


@pytest.mark.usefixtures("pg_dsn")
def test_raid_stats_skipped_on_non_escape_actions_and_colony_transport_keeps_reserves() -> None:
    """attach_raid_stats runs on ESCAPE_FLIGHT, not BUILD/BUILD_SHIP/TRANSPORT/ATTACK/RECYCLE/SPY."""
    planets = build_planets()
    planets[FORGE_ID]["ships"] = {"s1": 3, "s3": 5, "s10": 2}
    planets[FORGE_ID]["resources"] = [100_000, 10_000, 5_000, 1_500]
    cfg_overrides = {
        "colony_escape_reserve_max_per_planet": 5,
        "escape_fuel_pad_floor_spice": 800,
    }
    with _open_fast_harness(cfg_overrides=cfg_overrides, planets_override=planets) as (h, clock, srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        db = bridge.ctx.db
        base_state = bridge.ctx.last_state
        assert db is not None and base_state is not None

        # Seed a trailing-24h high-stock peak on FORGE_ID so colony peak MKS demands reserved s3.
        forge_idx = next(i for i, p in enumerate(base_state.planets) if p.planet_id == FORGE_ID)
        peak_planets = list(base_state.planets)
        peak_planets[forge_idx] = replace(
            peak_planets[forge_idx],
            resources=peak_planets[forge_idx].resources.__class__(
                pig_iron=800_000, metal=800_000, kryptonite=400_000, spice=200_000
            ),
        )
        db.record_state_snapshot(
            replace(base_state, timestamp=clock.time() - 3_600.0, planets=tuple(peak_planets)),
            planet_min_interval_seconds=0.0,
            rank_min_interval_seconds=0.0,
        )

        with mock.patch.object(bridge.ledgers, "attach_raid_stats", wraps=bridge.ledgers.attach_raid_stats) as rs_spy:
            # Non-delta UI build preserves full state.raid_stats enrichment.
            clock.advance(5.0)
            ui_build = _post_cmd(h.base_url, "build", bot=False, planet_id=HOME_ID, building_id=1)
            assert ui_build["executed"] is True
            assert isinstance(ui_build["state"]["raid_stats"], dict) and ui_build["state"]["raid_stats"]  # type: ignore[index]
            assert rs_spy.call_count >= 1
            rs_spy.reset_mock()

            for cmd_name, payload in (
                ("build", {"planet_id": HOME_ID, "building_id": 1}),
                ("build_ship", {"planet_id": HOME_ID, "ship_id": 1, "quantity": 2}),
                ("transport", {"planet_id": HOME_ID, "dest_planet_id": FORGE_ID, "resources": {"pig_iron": 5_000}}),
                ("attack", {"planet_id": HOME_ID, "target_coords": "03:120:03", "ships": {"s4": 10}}),
                ("recycle", {"planet_id": HOME_ID, "target_coords": "03:120:09"}),
                ("spy", {"planet_id": HOME_ID, "target_coords": "03:120:03"}),
            ):
                clock.advance(5.0)
                res = _post_cmd(h.base_url, cmd_name, bot=True, **payload)
                assert res.get("executed") is True, f"{cmd_name}: {res}"
            assert rs_spy.call_count == 0

            # Colony TRANSPORT: 0 attach_raid_stats calls AND still reserves s3 from 24h peak + pad floor spice.
            clock.advance(5.0)
            col_tr = _post_cmd(
                h.base_url,
                "transport",
                bot=True,
                planet_id=FORGE_ID,
                dest_planet_id=HOME_ID,
                resources={"pig_iron": 100_000, "spice": 1_500},
            )
            assert col_tr.get("executed") is True
            assert rs_spy.call_count == 0
            remaining_forge_s3 = int(srv.planets[FORGE_ID]["ships"].get("s3", 0))  # type: ignore[attr-defined]
            remaining_spice = int(srv.planets[FORGE_ID]["resources"][3])  # type: ignore[attr-defined]
            assert remaining_forge_s3 >= 2, f"expected colony peak reserve s3 >= 2, left {remaining_forge_s3}"
            assert remaining_spice >= 800, f"expected pad floor spice >= 800, left {remaining_spice}"

            # ESCAPE_FLIGHT continues to use full attach_raid_stats once.
            srv.tutorial = None
            srv.hostile_alerts = ["Hostile attack fleet approaching [03:120:07]"]
            clock.advance(5.0)
            assert requests.get(f"{h.base_url}/state?refresh=1", timeout=30.0).status_code == 200
            rs_spy.reset_mock()
            clock.advance(2.0)
            esc = _post_cmd(h.base_url, "escape_flight", bot=True, planet_id=HOME_ID, dest_coords="03:120:11")
            assert esc["executed"] is True
            assert rs_spy.call_count == 1


@pytest.mark.usefixtures("pg_dsn")
def test_sync_economy_skips_publish_snapshot_and_raid_stats_while_updating_bot_control() -> None:
    """sync_economy avoids publish_snapshot/attach_raid_stats yet marks snapshot dirty and updates bot_control."""
    with _open_fast_harness() as (h, clock, _srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        bridge.publish_snapshot()
        with (
            mock.patch.object(bridge, "publish_snapshot", wraps=bridge.publish_snapshot) as pub_spy,
            mock.patch.object(bridge.ledgers, "attach_raid_stats", wraps=bridge.ledgers.attach_raid_stats) as rs_spy,
        ):
            clock.advance(5.0)
            res = _post_cmd(h.base_url, "sync_economy", bot=False, planet_id=HOME_ID, refresh=True)
        assert res["ok"] is True
        assert pub_spy.call_count == 0
        assert rs_spy.call_count == 0
        assert bridge.ctx.snapshot_dirty is True
        assert res["state"]["raid_stats"] == {}  # type: ignore[index]
        assert isinstance(res.get("economy_rates"), dict) and len(res["economy_rates"]) > 0
        bot_ctrl = bridge.get_bot_control()
        prod_map = bot_ctrl.get("metal_production_by_planet")
        sync_map = bot_ctrl.get("economy_sync_timestamps")
        assert isinstance(prod_map, dict) and str(HOME_ID) in prod_map
        assert isinstance(sync_map, dict) and str(HOME_ID) in sync_map


@pytest.mark.usefixtures("pg_dsn")
def test_record_full_state_snapshot_skips_db_and_serialization_within_min_interval() -> None:
    """Repeat record_full_state_snapshot within min_interval_seconds short-circuits before DB/asdict."""
    with _open_fast_harness() as (h, clock, _srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        db = bridge.ctx.db
        base = bridge.ctx.last_state
        assert db is not None and base is not None
        t0 = clock.time() + 1_000.0
        assert db.flush_pending_state_writes(timeout_s=5.0) is True
        row1 = db.record_full_state_snapshot(
            replace(base, timestamp=t0), (), source="unit_fast", min_interval_seconds=600.0
        )
        assert row1 > 0
        with mock.patch("backend.db.store.DatabaseStore.repositories", autospec=True) as repo_mock:
            row_skip = db.record_full_state_snapshot(
                replace(base, timestamp=t0 + 120.0),
                (),
                source="unit_fast",
                min_interval_seconds=600.0,
            )
            assert row_skip == row1
            assert repo_mock.call_count == 0
        row2 = db.record_full_state_snapshot(
            replace(base, timestamp=t0 + 601.0), (), source="unit_fast", min_interval_seconds=600.0
        )
        assert row2 > 0
