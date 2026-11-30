"""Regression tests for `config-fast` (#1543): section publish, single-plan AG, telemetry cache token, and static state cache."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
import threading
import time

import psycopg
import pytest
import requests

from backend.core.catalog.json_sanitize import PreSanitizedJsonDict
from backend.core.model import QueueJob
from backend.runtime.bridge.bridge import ModularGameApiBridge
from tests.e2e.harness import E2ETestHarness
from tests.goldens.api_scenario import FrozenClock, build_config, build_server
from tests.goldens.scenarios import GOLDEN_EPOCH


@contextmanager
def _boot_bridge() -> Iterator[tuple[E2ETestHarness, ModularGameApiBridge, requests.Session]]:
    with ExitStack() as stack:
        clock = FrozenClock(GOLDEN_EPOCH)
        server = build_server(clock)
        http = requests.Session()
        http.trust_env = False
        stack.callback(http.close)
        h = stack.enter_context(E2ETestHarness(server=server, clock=clock, config=build_config()))
        h.api.get_state(include_buildings=True)
        assert isinstance(h.bridge, ModularGameApiBridge)
        h.bridge.publish_snapshot()
        yield h, h.bridge, http


@pytest.mark.usefixtures("pg_dsn")
def test_config_updates_and_rename_skip_full_snapshot_and_build_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """`update_config`, `apply_profile`, and `rename_planet` publish sections without `publish_snapshot()` or `build_lock`."""
    with _boot_bridge() as (h, bridge, http):
        pub_calls = 0
        orig_pub = bridge.views.publish_snapshot

        def _spy_publish(*args: object, **kwargs: object) -> object:
            nonlocal pub_calls
            pub_calls += 1
            return orig_pub(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(bridge.views, "publish_snapshot", _spy_publish)

        # 1) update_config (mode + economy_focus + normal field) -> 0 publish_snapshot calls, visible immediately.
        stats0 = bridge.get_snapshot_rebuild_stats()
        r_upd = http.post(
            f"{h.base_url}/command",
            json={
                "command": "update_config",
                "config": {"reserved_spy_slots": 3, "planner_mode": "ai_planner", "economy_focus": "growth"},
            },
            timeout=10.0,
        )
        assert r_upd.status_code == 200 and r_upd.json()["ok"] is True
        assert pub_calls == 0
        assert bridge.ctx.snapshot_dirty is True
        assert int(bridge.get_snapshot_rebuild_stats()["dirty_seq"]) > int(stats0["dirty_seq"])  # type: ignore[arg-type]

        snap = bridge.ctx.snapshot_publisher.current()
        assert snap is not None
        assert snap.full_payload["planner_mode"] == "ai_planner"
        assert snap.sections["config"]["reserved_spy_slots"] == 3  # type: ignore[index]
        assert snap.sections["config"]["economy_focus"] == "growth"  # type: ignore[index]
        bs = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert bs["strategy_config"]["reserved_spy_slots"] == 3
        assert bs["strategy_config"]["economy_focus"] == "growth"

        # 2) apply_profile -> 0 publish_snapshot calls, visible immediately.
        r_prof = http.post(
            f"{h.base_url}/command",
            json={"command": "apply_profile", "profile": "safe"},
            timeout=10.0,
        )
        assert r_prof.status_code == 200 and r_prof.json()["ok"] is True
        assert pub_calls == 0
        snap_prof = bridge.ctx.snapshot_publisher.current()
        assert snap_prof is not None
        assert snap_prof.sections["config"]["autonomy_profile"] == "safe"  # type: ignore[index]

        # 3) rename_planet (single, batch, and clear) -> 0 publish_snapshot calls, visible immediately in snap.state.
        r_ren = http.post(
            f"{h.base_url}/command",
            json={"command": "rename_planet", "planet_id": 20001, "name": "Forge Prime"},
            timeout=10.0,
        )
        assert r_ren.status_code == 200 and r_ren.json()["ok"] is True
        assert pub_calls == 0
        orig_game_name = str(r_ren.json()["game_name"])
        snap_ren = bridge.ctx.snapshot_publisher.current()
        assert snap_ren is not None
        home = next(p for p in snap_ren.state["planets"] if p["planet_id"] == 20001)  # type: ignore[index]
        assert home["name"] == "Forge Prime"
        assert home["game_name"] == orig_game_name
        assert home["custom_name"] == "Forge Prime"
        assert snap_ren.sections["custom_planet_names"] == {"20001": "Forge Prime"}

        r_clr = http.post(
            f"{h.base_url}/command",
            json={"command": "rename_planet", "planet_id": 20001, "name": ""},
            timeout=10.0,
        )
        assert r_clr.status_code == 200 and r_clr.json()["ok"] is True
        assert pub_calls == 0
        snap_clr = bridge.ctx.snapshot_publisher.current()
        assert snap_clr is not None
        home_clr = next(p for p in snap_clr.state["planets"] if p["planet_id"] == 20001)  # type: ignore[index]
        assert home_clr["name"] == orig_game_name
        assert home_clr["custom_name"] is None

        # 4) Contended coord.build_lock: while a full publish_snapshot() is blocked inside planning,
        # update_config / apply_profile / rename_planet still finish immediately without waiting on build_lock.
        monkeypatch.setattr(bridge.views, "publish_snapshot", orig_pub)
        in_plan = threading.Event()
        release_plan = threading.Event()
        orig_plan = bridge.plan_assembly.plan_with_summary

        def _blocking_plan(*args: object, **kwargs: object) -> object:
            in_plan.set()
            release_plan.wait(timeout=10.0)
            return orig_plan(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(bridge.plan_assembly, "plan_with_summary", _blocking_plan)
        bg_thread = threading.Thread(target=bridge.publish_snapshot, daemon=True)
        bg_thread.start()
        try:
            assert in_plan.wait(timeout=5.0), "Background publish_snapshot did not enter planning"
            t0 = time.perf_counter()
            r1 = http.post(
                f"{h.base_url}/command",
                json={"command": "update_config", "config": {"reserved_spy_slots": 2}},
                timeout=5.0,
            )
            r2 = http.post(
                f"{h.base_url}/command",
                json={"command": "apply_profile", "profile": "autonomous"},
                timeout=5.0,
            )
            r3 = http.post(
                f"{h.base_url}/command",
                json={"command": "rename_planet", "planet_id": 20001, "name": "Fast Hub"},
                timeout=5.0,
            )
            elapsed = time.perf_counter() - t0
            assert r1.status_code == 200 and r1.json()["ok"] is True
            assert r2.status_code == 200 and r2.json()["ok"] is True
            assert r3.status_code == 200 and r3.json()["ok"] is True
            assert elapsed < 3.0, f"Contended config/profile/rename blocked on build_lock ({elapsed:.2f}s)"
        finally:
            release_plan.set()
            bg_thread.join(timeout=10.0)


@pytest.mark.usefixtures("pg_dsn")
def test_include_action_graph_runs_plan_once_and_never_holds_state_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """`include_action_graph=True` builds the plan once (not twice) and keeps `ctx.state_lock` free during planning."""
    with _boot_bridge() as (h, bridge, http):
        plan_calls = 0
        lock_free_during_plan: list[bool] = []
        orig_plan = bridge.plan_assembly.plan_with_summary

        def _spy_plan(*args: object, **kwargs: object) -> object:
            nonlocal plan_calls
            plan_calls += 1
            got = bridge.ctx.state_lock.acquire(blocking=False)
            lock_free_during_plan.append(got)
            if got:
                bridge.ctx.state_lock.release()
            return orig_plan(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(bridge.plan_assembly, "plan_with_summary", _spy_plan)

        r_upd = http.post(
            f"{h.base_url}/command",
            json={"command": "update_config", "config": {"reserved_spy_slots": 4}, "include_action_graph": True},
            timeout=15.0,
        )
        assert r_upd.status_code == 200
        body_upd = r_upd.json()
        assert body_upd["ok"] is True and isinstance(body_upd.get("action_graph"), dict)
        assert plan_calls == 1
        assert lock_free_during_plan == [True]

        r_prof = http.post(
            f"{h.base_url}/command",
            json={"command": "apply_profile", "profile": "safe", "include_action_graph": True},
            timeout=15.0,
        )
        assert r_prof.status_code == 200
        body_prof = r_prof.json()
        assert body_prof["ok"] is True and isinstance(body_prof.get("action_graph"), dict)
        assert plan_calls == 2
        assert lock_free_during_plan == [True, True]


def test_telemetry_caches_survive_config_meta_writes_and_invalidate_on_telemetry_or_external_pg(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Telemetry caches stay warm across config/meta writes and invalidate on telemetry writes or external PG commits."""
    with _boot_bridge() as (h, bridge, http):
        db = bridge.ctx.db
        assert db is not None
        db_hits: list[str] = []
        for method_name, orig in (
            ("get_raid_stats", db.get_raid_stats),
            ("summary", db.summary),
            ("get_hourly_production_history", db.get_hourly_production_history),
            ("get_loot_recycle_hourly", db.get_loot_recycle_hourly),
        ):

            def _make_spy(fn: object, name: str) -> object:
                def _wrapped(*args: object, **kwargs: object) -> object:
                    db_hits.append(name)
                    return fn(*args, **kwargs)  # type: ignore[operator]

                return _wrapped

            monkeypatch.setattr(db, method_name, _make_spy(orig, method_name))

        # Warm all 4 telemetry caches (with spies installed so bound-method cache keys match).
        bridge.ledgers.get_raid_stats_cached()
        bridge.ledgers.get_db_summary_cached_locked()
        bridge.ledgers.get_hourly_production_history_locked(limit=60)
        bridge.ledgers.get_loot_recycle_hourly_locked(hours=24)
        db_hits.clear()

        tok0 = bridge.ctx.db_telemetry_changes_token()
        assert tok0 is not None

        # Local non-telemetry writes (config, profile, rename, runtime state, lock_hold_stats) must NOT bump token.
        assert (
            http.post(
                f"{h.base_url}/command",
                json={"command": "update_config", "config": {"reserved_spy_slots": 3}},
                timeout=10.0,
            ).status_code
            == 200
        )
        assert (
            http.post(
                f"{h.base_url}/command",
                json={"command": "apply_profile", "profile": "safe"},
                timeout=10.0,
            ).status_code
            == 200
        )
        assert (
            http.post(
                f"{h.base_url}/command",
                json={"command": "rename_planet", "planet_id": 20001, "name": "Warm Hub"},
                timeout=10.0,
            ).status_code
            == 200
        )
        bridge.lifecycle.persist_runtime_state()
        db.save_meta_json("lock_hold_stats", {"probe": 1})
        db.save_meta_json("runtime_stats", {"probe": 1})

        assert bridge.ctx.db_telemetry_changes_token() == tok0
        bridge.ledgers.get_raid_stats_cached()
        bridge.ledgers.get_db_summary_cached_locked()
        bridge.ledgers.get_hourly_production_history_locked(limit=60)
        bridge.ledgers.get_loot_recycle_hourly_locked(hours=24)
        assert db_hits == [], f"Config/meta writes unexpectedly invalidated telemetry caches: {db_hits}"

        # Telemetry write (record_raid) MUST bump token and refresh caches.
        db.record_raid("03:120:03", attacked_ts=float(GOLDEN_EPOCH), outcome="win")
        tok1 = bridge.ctx.db_telemetry_changes_token()
        assert tok1 != tok0
        bridge.ledgers.get_raid_stats_cached()
        bridge.ledgers.get_db_summary_cached_locked()
        bridge.ledgers.get_hourly_production_history_locked(limit=60)
        bridge.ledgers.get_loot_recycle_hourly_locked(hours=24)
        assert sorted(db_hits) == [
            "get_hourly_production_history",
            "get_loot_recycle_hourly",
            "get_raid_stats",
            "summary",
        ]
        db_hits.clear()

        # Discarded colony meta write MUST still bump telemetry token.
        db.save_meta_json("discarded_colony_coords", ["03:120:02"])
        tok2 = bridge.ctx.db_telemetry_changes_token()
        assert tok2 != tok1

        # External cross-connection PG write MUST bump telemetry token via xid8 tracking.
        with psycopg.connect(db.postgres_url) as ext_conn:
            with ext_conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO raid_history (target_coords, attacked_ts, is_exempt, outcome, loot_json) "
                    "VALUES (%s, %s, 0, 'win', '{}')",
                    ("03:120:04", float(GOLDEN_EPOCH) + 10.0),
                )
            ext_conn.commit()
        tok3 = bridge.ctx.db_telemetry_changes_token()
        assert tok3 != tok2

        # Subsequent local config write after external commit stays cache-warm again.
        assert (
            http.post(
                f"{h.base_url}/command",
                json={"command": "update_config", "config": {"reserved_spy_slots": 2}},
                timeout=10.0,
            ).status_code
            == 200
        )
        assert bridge.ctx.db_telemetry_changes_token() == tok3


@pytest.mark.usefixtures("pg_dsn")
def test_static_cache_avoids_state_json_roundtrip_and_preserves_state_on_config_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Heavy `state` stays cached as `PreSanitizedJsonDict` across config updates without `json.dumps`/`loads`."""
    with _boot_bridge() as (h, bridge, http):
        # Settle initial boot-only telemetry sample (`slot_saturation`) before asserting config-only cache reuse.
        bridge.publish_snapshot()
        assert bridge.ctx.dash_static_state_val is not None
        cached_state_obj = bridge.ctx.dash_static_state_val
        assert isinstance(cached_state_obj, PreSanitizedJsonDict)
        assert bridge.ctx.dash_static_state_ver
        # `dash_static_cache_json` holds only lightweight telemetry/combat, NOT the heavy `state` dict.
        assert bridge.ctx.dash_static_cache_json is not None
        assert "raid_targets" not in bridge.ctx.dash_static_cache_json

        # Config-only update keeps `dash_static_state_val` warm while invalidating plan & combat caches.
        r_upd = http.post(
            f"{h.base_url}/command",
            json={"command": "update_config", "config": {"reserved_spy_slots": 3}},
            timeout=10.0,
        )
        assert r_upd.status_code == 200 and r_upd.json()["ok"] is True
        assert bridge.ctx.dash_static_state_val is cached_state_obj
        assert bridge.ctx.dash_static_cache_json is None
        assert bridge.ctx.dash_plan_cache_val is None

        # Next full publish_snapshot reuses cached `state` without calling `serialize_state_with_custom_names`.
        ser_calls = 0
        orig_ser = bridge.names.serialize_state_with_custom_names

        def _spy_ser(*args: object, **kwargs: object) -> dict[str, object]:
            nonlocal ser_calls
            ser_calls += 1
            return orig_ser(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(bridge.names, "serialize_state_with_custom_names", _spy_ser)
        snap_after = bridge.publish_snapshot()
        assert ser_calls == 0
        assert snap_after.sections["config"]["reserved_spy_slots"] == 3  # type: ignore[index]

        # Rename DOES invalidate `dash_static_state_val` so next full rebuild re-serializes planet names.
        r_ren = http.post(
            f"{h.base_url}/command",
            json={"command": "rename_planet", "planet_id": 20001, "name": "New Citadel"},
            timeout=10.0,
        )
        assert r_ren.status_code == 200 and r_ren.json()["ok"] is True
        assert bridge.ctx.dash_static_state_val is None
        snap_ren_full = bridge.publish_snapshot()
        assert ser_calls == 1
        home = next(p for p in snap_ren_full.state["planets"] if p["planet_id"] == 20001)  # type: ignore[index]
        assert home["name"] == "New Citadel"


@pytest.mark.usefixtures("pg_dsn")
def test_plan_stale_and_action_graph_dirty_until_rebuilt_plus_starbases_and_economy_focus() -> None:
    """Published plan/action_graph are marked stale until rebuilt, starbases patch immediately, and economy_focus updates bell & replan timer."""
    with _boot_bridge() as (h, bridge, http):
        bridge.configure_snapshot_rebuild_interval(0.0)
        bridge.ctx.last_auto_ai_replan_ts = float(GOLDEN_EPOCH)
        bridge.ctx.last_drift_check_mono = 1234.0
        snap0 = bridge.ctx.snapshot_publisher.current()
        assert snap0 is not None
        prev_playstyle = str(snap0.sections["config"]["playstyle"])  # type: ignore[index]
        next_playstyle = "miner" if prev_playstyle != "miner" else "fleeter"

        r_upd = http.post(
            f"{h.base_url}/command",
            json={"command": "update_config", "config": {"playstyle": next_playstyle}},
            timeout=10.0,
        )
        assert r_upd.status_code == 200 and r_upd.json()["ok"] is True

        # Immediately after update_config, snapshot & delta mark plan/action_graph stale (never current on old settings).
        snap_mid = bridge.ctx.snapshot_publisher.current()
        assert snap_mid is not None
        assert snap_mid.full_payload.get("plan_stale") is True
        assert snap_mid.sections["planner_status"].get("plan_stale") is True  # type: ignore[union-attr]
        ag_mid = snap_mid.sections["action_graph"]
        assert isinstance(ag_mid, dict)
        assert ag_mid["is_dirty"] is True
        assert ag_mid["plan_stale"] is True
        assert "playstyle" in ag_mid["changed_keys"]
        assert ag_mid["active_config"]["playstyle"] == next_playstyle
        assert ag_mid["effective_config"]["playstyle"] == prev_playstyle

        delta_mid = bridge.dashboard_delta(client_section_versions=dict(snap0.section_versions))
        assert delta_mid.get("plan_stale") is True
        assert delta_mid["action_graph"]["is_dirty"] is True  # type: ignore[index]

        # Commander / `plan` immediately builds with live new_cfg.
        r_plan = http.post(f"{h.base_url}/command", json={"command": "plan"}, timeout=10.0)
        assert r_plan.status_code == 200 and bridge.ctx.strategy_config.playstyle == next_playstyle

        # After background rebuild finishes, staleness markers clear and effective_config matches new_cfg.
        assert bridge.wait_for_snapshot_rebuild(timeout_s=15.0)
        dash_clean = bridge.dashboard(refresh=False)
        assert not dash_clean.get("plan_stale")
        assert not dash_clean["planner_status"].get("plan_stale")  # type: ignore[union-attr]
        assert dash_clean["action_graph"]["is_dirty"] is False  # type: ignore[index]
        assert dash_clean["action_graph"]["changed_keys"] == []  # type: ignore[index]
        assert dash_clean["action_graph"]["effective_config"]["playstyle"] == next_playstyle  # type: ignore[index]

        # Starbases dashboard section and economy_focus notification + replan timer reset propagate immediately.
        r_ef = http.post(
            f"{h.base_url}/command",
            json={"command": "update_config", "config": {"economy_focus": "growth"}},
            timeout=10.0,
        )
        assert r_ef.status_code == 200 and r_ef.json()["ok"] is True
        assert bridge.ctx.last_auto_ai_replan_ts == 0.0
        assert bridge.ctx.last_drift_check_mono == 0.0
        snap_ef = bridge.ctx.snapshot_publisher.current()
        assert snap_ef is not None
        assert "starbases" in snap_ef.sections
        assert snap_ef.sections["starbases"] == snap_ef.bot_control["starbases"]
        notif_items = snap_ef.sections["notifications"]["items"]  # type: ignore[index]
        assert any("growth" in str(it.get("title", "")).lower() for it in notif_items)


@pytest.mark.usefixtures("pg_dsn")
def test_concurrent_inflight_publish_snapshot_does_not_revert_fast_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An in-flight `publish_snapshot()` built on older config must not overwrite newer fast-published config sections."""
    with _boot_bridge() as (h, bridge, http):
        entered = threading.Event()
        release = threading.Event()
        orig_plan = bridge.plan_assembly.plan_with_summary
        paused_once = False

        def _slow_plan(*args: object, **kwargs: object) -> tuple[list[object], dict[str, object] | None]:
            nonlocal paused_once
            if not paused_once:
                paused_once = True
                entered.set()
                release.wait(timeout=10.0)
            return orig_plan(*args, **kwargs)  # type: ignore[arg-type,return-value]

        monkeypatch.setattr(bridge.plan_assembly, "plan_with_summary", _slow_plan)
        bridge.ctx.invalidate_dashboard_cache()

        pub_err: list[BaseException] = []

        def _bg_pub() -> None:
            try:
                bridge.publish_snapshot()
            except BaseException as exc:
                pub_err.append(exc)

        th = threading.Thread(target=_bg_pub, daemon=True)
        th.start()
        assert entered.wait(timeout=5.0)

        # Update config while stale publish_snapshot is paused mid-build with older prev_cfg.
        r_upd = http.post(
            f"{h.base_url}/command",
            json={"command": "update_config", "config": {"reserved_spy_slots": 4}},
            timeout=10.0,
        )
        assert r_upd.status_code == 200 and r_upd.json()["ok"] is True
        snap_mid = bridge.ctx.snapshot_publisher.current()
        assert snap_mid is not None
        assert snap_mid.sections["config"]["reserved_spy_slots"] == 4  # type: ignore[index]

        release.set()
        th.join(timeout=10.0)
        assert not pub_err

        # Stale publish_snapshot finished: newer config + plan_stale + dirty action_graph MUST NOT revert!
        snap_after_stale = bridge.ctx.snapshot_publisher.current()
        assert snap_after_stale is not None
        assert snap_after_stale.sections["config"]["reserved_spy_slots"] == 4  # type: ignore[index]
        assert snap_after_stale.full_payload["config"]["reserved_spy_slots"] == 4  # type: ignore[index]
        assert snap_after_stale.full_payload.get("plan_stale") is True
        assert snap_after_stale.sections["action_graph"]["is_dirty"] is True  # type: ignore[index]
        assert bridge.ctx.snapshot_dirty is True

        # Next fresh publish_snapshot started after update_config supersedes and clears plan_stale cleanly.
        snap_fresh = bridge.publish_snapshot()
        assert snap_fresh.sections["config"]["reserved_spy_slots"] == 4  # type: ignore[index]
        assert not snap_fresh.full_payload.get("plan_stale")
        assert snap_fresh.sections["action_graph"]["is_dirty"] is False  # type: ignore[index]


def test_inflight_external_pg_tx_invalidates_on_commit_and_rename_rewrites_queues(
    pg_dsn: str,
) -> None:
    """In-flight external PG tx open during local `update_config` invalidates caches on commit; rename updates queues on A->B & clear."""
    with _boot_bridge() as (h, bridge, http):
        # 1. Warm hourly_production_history cache.
        hist_before = bridge.ledgers.get_hourly_production_history_locked(limit=60)
        base_len = len(hist_before)

        # Open external transaction (assigns xid=N) WITHOUT committing yet.
        assert bridge.ctx.db is not None
        ext_conn = psycopg.connect(bridge.ctx.db.postgres_url, autocommit=False)
        try:
            with ext_conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO hourly_production_history "
                    "(minute_bucket, recorded_at, pig_iron_per_hour, metal_per_hour, kryptonite_per_hour, spice_per_hour, "
                    " total_per_hour, speq_per_hour, planet_count, active_builders) "
                    "VALUES (%s, %s, 100.0, 200.0, 300.0, 50.0, 650.0, 500.0, 1, 0)",
                    (int(GOLDEN_EPOCH // 60) * 60 + 600, float(GOLDEN_EPOCH) + 600.0),
                )

            # Local update_config commits xid=N+1 while external xid=N is still open!
            r_upd = http.post(
                f"{h.base_url}/command",
                json={"command": "update_config", "config": {"reserved_spy_slots": 5}},
                timeout=10.0,
            )
            assert r_upd.status_code == 200
            tok_open = bridge.ctx.db_telemetry_changes_token()
            assert len(bridge.ledgers.get_hourly_production_history_locked(limit=60)) == base_len

            # External tx commits now (xmax does NOT advance, xmin DOES advance!).
            ext_conn.commit()
        finally:
            ext_conn.close()

        tok_committed = bridge.ctx.db_telemetry_changes_token()
        assert tok_committed != tok_open
        hist_after = bridge.ledgers.get_hourly_production_history_locked(limit=60)
        assert len(hist_after) == base_len + 1

        # 2. Rename rewrites fleet active_queues across game -> Custom A -> Custom B -> clear ("").
        assert bridge.ctx.last_state is not None
        home_p = next(p for p in bridge.ctx.last_state.planets if p.planet_id == 20001)
        orig_name = home_p.name
        fleet_q = QueueJob(
            category="fleet",
            name=f"Transport -> [{home_p.coords}] {orig_name}",
            remaining_seconds=300.0,
            finish_ts=float(GOLDEN_EPOCH) + 300.0,
            origin_coords=home_p.coords,
        )
        bridge.ctx.last_state = replace(bridge.ctx.last_state, active_queues=(fleet_q,))
        bridge.publish_snapshot()

        for next_nm, expected_label in (("Alpha Hub", "Alpha Hub"), ("Beta Hub", "Beta Hub"), ("", orig_name)):
            r_ren = http.post(
                f"{h.base_url}/command",
                json={"command": "rename_planet", "planet_id": 20001, "name": next_nm},
                timeout=10.0,
            )
            assert r_ren.status_code == 200 and r_ren.json()["ok"] is True
            snap_r = bridge.ctx.snapshot_publisher.current()
            assert snap_r is not None
            qs = snap_r.state["active_queues"]
            assert isinstance(qs, list) and qs[0]["name"].endswith(f"[{home_p.coords}] {expected_label}")
