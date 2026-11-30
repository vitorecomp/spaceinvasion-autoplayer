"""Regression tests for `status-fast`: 0-DB `/bot_status` & `/health`, exact-once redaction, freshness, and decision isolation."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
import json
import statistics
import threading
import time

import pytest
import requests

from backend.core.catalog.json_sanitize import PreSanitizedJsonDict
import backend.runtime.api.http_server as http_server_mod
import backend.runtime.bridge._helpers as bridge_helpers_mod
from backend.runtime.bridge.bridge import ModularGameApiBridge
from backend.runtime.bridge.browser_restart import build_browser_restart_status
from backend.runtime.bridge.merchant_status import record_merchant_activation
from backend.runtime.bridge.snapshot import SnapshotPublisher
from backend.runtime.bridge import views as views_mod
from tests.e2e.harness import E2ETestHarness
from tests.goldens.api_scenario import FrozenClock, build_config, build_merchant, build_server
from tests.goldens.scenarios import GOLDEN_EPOCH
from tests.unit.runtime.test_console_cost import _populate_live_scale_dashboard


@contextmanager
def _boot_bridge(*, live_scale: bool = True) -> Iterator[tuple[E2ETestHarness, ModularGameApiBridge, requests.Session]]:
    with ExitStack() as stack:
        clock = FrozenClock(GOLDEN_EPOCH)
        server = build_server(clock)
        http = requests.Session()
        http.trust_env = False
        stack.callback(http.close)
        h = stack.enter_context(E2ETestHarness(server=server, clock=clock, config=build_config()))
        h.api.get_state(include_buildings=True)
        assert isinstance(h.bridge, ModularGameApiBridge)
        if live_scale:
            _populate_live_scale_dashboard(h.bridge)
        h.bridge.publish_snapshot()
        yield h, h.bridge, http


def _install_db_read_counter(
    monkeypatch: pytest.MonkeyPatch,
    bridge: ModularGameApiBridge,
) -> list[str]:
    """Count any DB read invoked through `bridge.ctx.db` during status/health requests."""
    db = bridge.ctx.db
    assert db is not None
    calls: list[str] = []
    watched_methods = (
        "get_manual_queue",
        "get_last_throttle_timestamps",
        "load_meta_json",
        "get_latest_runtime_event",
        "count_galaxy_scans_since",
        "get_galaxy_debris_amounts",
        "get_latest_assistant_pack_claim_info",
        "get_scanned_systems",
        "get_latest_ai_planner_run",
        "get_transmitter_state",
        "get_building_upgrades_state",
        "get_synth_state",
        "get_galaxy_sweep_state",
    )
    for mname in watched_methods:
        orig = getattr(db, mname, None)
        if not callable(orig):
            continue

        def _make_spy(name: str, fn: object) -> object:
            def _wrapped(*args: object, **kwargs: object) -> object:
                calls.append(name)
                return fn(*args, **kwargs)  # type: ignore[operator]

            return _wrapped

        monkeypatch.setattr(db, mname, _make_spy(mname, orig))
    return calls


@pytest.mark.usefixtures("pg_dsn")
def test_bot_status_and_health_zero_db_and_fast_at_live_scale(monkeypatch: pytest.MonkeyPatch) -> None:
    """Warm `/bot_status` and `/health` perform 0 DB reads at live scale and report `busy` only when busy."""
    with _boot_bridge(live_scale=True) as (h, bridge, http):
        # Warm-up once so all in-memory mirrors are hot.
        assert http.get(f"{h.base_url}/bot_status", timeout=5.0).status_code == 200
        assert http.get(f"{h.base_url}/health", timeout=5.0).status_code == 200

        db_calls = _install_db_read_counter(monkeypatch, bridge)

        # 1) Idle `/bot_status` & `/health`: 0 DB reads, PreSanitizedJsonDict, `busy` omitted when idle.
        idle_bs_obj = bridge.get_bot_control()
        idle_h_obj = bridge.health()
        assert isinstance(idle_bs_obj, PreSanitizedJsonDict)
        assert isinstance(idle_h_obj, PreSanitizedJsonDict)
        assert "busy" not in idle_bs_obj
        assert "busy" not in idle_h_obj
        age_val = idle_bs_obj.get("status_snapshot_age_seconds")
        assert isinstance(age_val, (int, float)) and not isinstance(age_val, bool) and float(age_val) >= 0.0

        in_proc_ms: list[float] = []
        http_ms: list[float] = []
        for _ in range(5):
            t0 = time.perf_counter()
            payload = bridge.get_bot_control()
            json.dumps(payload, allow_nan=False)
            in_proc_ms.append((time.perf_counter() - t0) * 1000.0)

            t1 = time.perf_counter()
            resp = http.get(f"{h.base_url}/bot_status", timeout=5.0)
            http_ms.append((time.perf_counter() - t1) * 1000.0)
            assert resp.status_code == 200
            body = resp.json()
            assert body["ok"] is True
            assert "busy" not in body
            assert len(body["scanned_systems"]) == 8_000

        assert http.get(f"{h.base_url}/health", timeout=5.0).status_code == 200
        assert db_calls == [], f"Unexpected DB reads during idle /bot_status or /health: {db_calls}"
        assert statistics.median(in_proc_ms) < 25.0, f"In-proc live-scale /bot_status too slow: {in_proc_ms}"
        assert statistics.median(http_ms) < 50.0, f"HTTP live-scale /bot_status too slow: {http_ms}"

        # 2) Busy (`ctx.lock` held): 0 DB reads, `busy=True` present on both `/bot_status` and `/health`.
        held = threading.Event()
        release = threading.Event()

        def _hold_lock() -> None:
            with bridge.ctx.lock:
                held.set()
                release.wait(timeout=10.0)

        t = threading.Thread(target=_hold_lock, daemon=True)
        t.start()
        try:
            assert held.wait(timeout=5.0)
            bs_busy = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
            h_busy = http.get(f"{h.base_url}/health", timeout=5.0).json()
            assert bs_busy["ok"] is True and bs_busy.get("busy") is True
            assert h_busy["ok"] is True and h_busy.get("busy") is True
            assert len(bs_busy["scanned_systems"]) == 8_000
        finally:
            release.set()
            t.join(timeout=5.0)
        assert db_calls == [], f"Unexpected DB reads during busy /bot_status or /health: {db_calls}"

        # 3) Parity between fast `/bot_status` and published snapshot keys.
        snap = bridge.ctx.snapshot_publisher.current()
        assert snap is not None
        fast_body = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert set(fast_body.keys()) == set(snap.bot_control.keys())
        for key in ("scanned_systems", "manual_queue", "starbases", "space_pass_status", "teleporter", "alien_status"):
            assert fast_body[key] == snap.bot_control[key], f"Mismatch on published key {key}"


@pytest.mark.usefixtures("pg_dsn")
def test_status_fast_no_silent_staleness_on_mutating_commands() -> None:
    """Mutating commands (`queue_add`, `queue_cancel`, pause, resume, `update_config`, live build) show in next `/bot_status`."""
    with _boot_bridge(live_scale=False) as (h, bridge, http):
        assert bridge.ctx.last_state is not None
        pid = bridge.ctx.last_state.planets[0].planet_id

        # 1) queue_add -> immediately visible in `/bot_status`
        q_add = http.post(
            f"{h.base_url}/command",
            json={"command": "queue_add", "kind": "BUILD", "planet_id": pid, "target_id": 1, "priority": "P1"},
            timeout=15.0,
        ).json()
        assert q_add["ok"] is True
        qid = int(q_add["item"]["id"])
        bs_after_add = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert any(int(row["id"]) == qid for row in bs_after_add["manual_queue"])

        # 2) queue_cancel -> immediately removed from `/bot_status`
        q_cancel = http.post(
            f"{h.base_url}/command",
            json={"command": "queue_cancel", "queue_id": qid},
            timeout=15.0,
        ).json()
        assert q_cancel["ok"] is True
        bs_after_cancel = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert not any(int(row["id"]) == qid for row in bs_after_cancel["manual_queue"])

        # 3) pause & resume -> immediately reflected in `/bot_status`
        assert http.post(f"{h.base_url}/command", json={"command": "bot_control", "paused": True}, timeout=10.0).json()[
            "ok"
        ]
        assert http.get(f"{h.base_url}/bot_status", timeout=5.0).json()["paused"] is True

        assert http.post(
            f"{h.base_url}/command", json={"command": "bot_control", "paused": False}, timeout=10.0
        ).json()["ok"]
        assert http.get(f"{h.base_url}/bot_status", timeout=5.0).json()["paused"] is False

        # 4) update_config -> immediately reflected in `/bot_status`
        upd = http.post(
            f"{h.base_url}/command",
            json={"command": "update_config", "config": {"reserved_spy_slots": 3}},
            timeout=30.0,
        ).json()
        assert upd["ok"] is True
        bs_after_cfg = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert bs_after_cfg["strategy_config"]["reserved_spy_slots"] == 3


@pytest.mark.usefixtures("pg_dsn")
def test_status_fast_exact_once_sanitization_and_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    """`NaN` and `sid=` in BOTH live overlay and published snapshot are sanitized+redacted exactly once."""
    with _boot_bridge(live_scale=True) as (h, bridge, http):
        # Warm once so the frozen strategy_config dict cache is populated before spying on per-request walks.
        assert http.get(f"{h.base_url}/bot_status", timeout=5.0).status_code == 200
        snap = bridge.ctx.snapshot_publisher.current()
        assert snap is not None

        # Inject unsanitized NaN + sid secret into published bot_control (plain dict, NOT PreSanitizedJsonDict)
        poisoned_pub = dict(snap.bot_control)
        poisoned_pub["custom_pub_secret"] = "https://uni.example/indexGame.es?sid=LEAK_PUBLISHED_TOKEN"
        poisoned_pub["custom_pub_nan"] = float("nan")
        bridge.ctx.snapshot_publisher.publish(
            health=dict(snap.health),
            bot_control=poisoned_pub,
            state=dict(snap.state),
            sections=dict(snap.sections),
            full_payload=dict(snap.full_payload),
        )

        # Inject unsanitized NaN + sid secret into live overlay (`ctx.bot_control`)
        bridge.ctx.bot_control["captcha_message"] = "https://uni.example/indexGame.es?sid=LEAK_OVERLAY_TOKEN"
        bridge.ctx.bot_control["overlay_nan_probe"] = float("nan")

        # Count `sanitize_finite_json` calls during one HTTP GET /bot_status -> MUST be exact-once on overlay!
        walked_sizes: list[int] = []
        orig_sanitize = bridge_helpers_mod.sanitize_finite_json

        def _spy_sanitize(obj: object) -> object:
            if isinstance(obj, dict):
                walked_sizes.append(
                    len(obj.get("scanned_systems", {})) if isinstance(obj.get("scanned_systems"), dict) else 0
                )
            return orig_sanitize(obj)

        monkeypatch.setattr(bridge_helpers_mod, "sanitize_finite_json", _spy_sanitize)
        monkeypatch.setattr(http_server_mod, "sanitize_finite_json", _spy_sanitize)

        resp = http.get(f"{h.base_url}/bot_status", timeout=5.0)
        assert resp.status_code == 200
        raw_text = resp.text
        assert "LEAK_PUBLISHED_TOKEN" not in raw_text
        assert "LEAK_OVERLAY_TOKEN" not in raw_text
        body = json.loads(raw_text)
        assert body["custom_pub_nan"] == 0.0
        assert body["overlay_nan_probe"] == 0.0
        assert "REDACTED" in str(body["custom_pub_secret"])
        assert "REDACTED" in str(body["captcha_message"])
        json.dumps(body, allow_nan=False)

        # Exactly one sanitize call on the tiny overlay (0 scanned_systems walked, no second pass in http_server!)
        assert walked_sizes == [0], f"Expected exact-once overlay sanitization (0 scanned_systems), got {walked_sizes}"


@pytest.mark.usefixtures("pg_dsn")
def test_decisions_never_read_status_cache() -> None:
    """Browser restart readiness and P0 escape decisions read fresh state/DB, never the `/bot_status` cache."""
    with _boot_bridge(live_scale=False) as (h, bridge, http):
        assert bridge.ctx.db is not None
        assert bridge.ctx.last_state is not None
        bridge.handle_command({"command": "update_config", "config": {"allow_fleetsave": True}})
        # Warm status cache while manual_queue is empty.
        bs0 = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert bs0["p0_escape_flight_ready"] is False
        assert bs0["browser_restart"]["conditions"]["no_browser_work_or_sweep"] is True

        # Mutate DB directly WITHOUT republishing snapshot (simulates un-published DB state).
        pid = bridge.ctx.last_state.planets[0].planet_id
        coords = bridge.ctx.last_state.planets[0].coords
        bridge.ctx.db.enqueue_manual_command(
            kind="ESCAPE_FLIGHT",
            priority="P0",
            position="top",
            planet_id=pid,
            planet_coords=coords,
            target_id=None,
            target_name="Save -> 01:101:02",
            target_coords="01:101:02",
            target_level=10,
            note="Direct DB P0 escape",
            deduplicate_pending=False,
        )
        bridge.ctx.db.enqueue_manual_command(
            kind="BUILD",
            priority="P1",
            position="top",
            planet_id=pid,
            planet_coords=coords,
            target_id=1,
            target_name="Pig iron mine",
            target_coords=coords,
            target_level=None,
            note="Direct DB executable build",
            deduplicate_pending=False,
        )

        # Decisions MUST see the fresh DB rows immediately (never trusting the status cache!).
        p0_ready, _reason = bridge.plan_assembly.has_urgent_p0_escape_flight_locked()
        assert p0_ready is True

        br_decision = build_browser_restart_status(bridge.ctx)
        conds = br_decision["conditions"]
        assert isinstance(conds, dict)
        assert conds["no_browser_work_or_sweep"] is False


@pytest.mark.usefixtures("pg_dsn")
def test_publish_snapshot_does_not_roll_back_concurrent_bot_status_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `refresh_bot_control_status_snapshot()` during `publish_snapshot()` is never rolled back (#1579 #1)."""
    with _boot_bridge(live_scale=False) as (h, bridge, http):
        bridge.ledgers.record_synth_state_locked(points=10, used=9, free=1, active_ids=[1], energy=5)
        bridge.publish_snapshot()
        assert http.get(f"{h.base_url}/bot_status", timeout=5.0).json()["synth_status"]["free"] == 1

        orig_build = views_mod.build_dashboard_payload_from_state
        fired = False

        def _build_with_mid_mutation(*args: object, **kwargs: object) -> dict[str, object]:
            nonlocal fired
            res = orig_build(*args, **kwargs)  # type: ignore[arg-type]
            if not fired:
                fired = True
                bridge.ledgers.record_synth_state_locked(points=10, used=10, free=0, active_ids=[1, 2], energy=5)
                bridge.views.refresh_bot_control_status_snapshot()
            return res

        monkeypatch.setattr(views_mod, "build_dashboard_payload_from_state", _build_with_mid_mutation)
        bridge.publish_snapshot()
        assert fired is True
        bs_after = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert bs_after["synth_status"]["free"] == 0

        # Direct out-of-order seq guard on SnapshotPublisher: seq=1 publish cannot overwrite seq=2 bot_control.
        pub = SnapshotPublisher()
        pub.publish(health={"ok": True}, bot_control={"synth_status": {"free": 1}}, state={}, bot_control_seq=1)
        pub.publish_sections({"bot_control": {"synth_status": {"free": 0}}}, bot_control_seq=2)
        snap_ooo = pub.publish(
            health={"ok": True},
            bot_control={"synth_status": {"free": 1}},
            state={},
            bot_control_seq=1,
        )
        assert snap_ooo.bot_control["synth_status"] == {"free": 0}
        assert snap_ooo.bot_control_seq == 2


@pytest.mark.usefixtures("pg_dsn")
def test_merchant_status_wall_clock_expiry_and_nav_menu_refresh_in_bot_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`merchant_status` expires live by wall clock (0 DB) and `menu_refresh`/`navigate` refresh `/bot_status` (#1579 #2)."""
    with _boot_bridge(live_scale=False) as (h, bridge, http):
        now_t = float(GOLDEN_EPOCH)
        record_merchant_activation(
            bridge.ctx,
            source="space_pass",
            now_ts=now_t,
            started_ts=now_t - 100.0,
            duration_seconds=7200.0,
        )
        bridge.publish_snapshot()
        db_calls = _install_db_read_counter(monkeypatch, bridge)

        bs_active = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert bs_active["merchant_status"]["active"] is True
        assert db_calls == []

        # Advance wall clock past ends_ts_estimate without republishing snapshot -> expires live with 0 DB reads.
        future_t = now_t + 8000.0
        monkeypatch.setattr("backend.runtime.bridge.merchant_status.time.time", lambda: future_t)
        monkeypatch.setattr("backend.core.merchant_status.time.time", lambda: future_t)
        bs_expired = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert bs_expired["merchant_status"]["active"] is False
        assert db_calls == []

        monkeypatch.undo()

    # Mutating `menu_refresh` & `navigate` (`internalSynth`, `internalEconomy`, `internalGalaxy`) update `/bot_status`.
    with _boot_bridge(live_scale=False) as (h, bridge, http):
        assert h.server is not None
        h.server.merchant = build_merchant()
        r_menu = http.post(f"{h.base_url}/command", json={"command": "menu_refresh"}, timeout=15.0)
        assert r_menu.status_code == 200 and r_menu.json()["ok"] is True
        bs_menu = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert bs_menu["merchant_status"]["active"] is True

        r_synth = http.post(
            f"{h.base_url}/command", json={"command": "navigate", "action": "internalSynth"}, timeout=15.0
        )
        assert r_synth.status_code == 200 and r_synth.json()["ok"] is True
        bs_synth = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert bs_synth["synth_status"]["points"] is not None

        assert http.get(f"{h.base_url}/bot_status", timeout=5.0).json()["building_upgrades"]["buildings"] == {}
        monkeypatch.setattr(
            "backend.runtime.api.handlers._exec_nav_pages.parse_building_upgrades",
            lambda _html: {3: {"active": 0, "max": 5, "has_free_link": True}},
        )
        r_econ = http.post(
            f"{h.base_url}/command", json={"command": "navigate", "action": "internalEconomy"}, timeout=15.0
        )
        assert r_econ.status_code == 200 and r_econ.json()["ok"] is True
        bs_econ = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert bs_econ["building_upgrades"]["next_building_id"] == 3

        r_gal = http.post(
            f"{h.base_url}/command",
            json={"command": "navigate", "action": "internalGalaxy", "galaxy": 3, "system": 124},
            timeout=15.0,
        )
        assert r_gal.status_code == 200 and r_gal.json()["ok"] is True
        bs_gal = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert "03:124" in bs_gal["scanned_systems"]


@pytest.mark.usefixtures("pg_dsn")
def test_unrelated_section_publish_preserves_bot_control_age_and_redacts_sections() -> None:
    """Unrelated `publish_section_snapshot` keeps `bot_control` age (#1579 #3) and `publish()` redacts sections (#1579 #6)."""
    with _boot_bridge(live_scale=False) as (h, bridge, http):
        snap0 = bridge.ctx.snapshot_publisher.current()
        assert snap0 is not None
        now_t = float(GOLDEN_EPOCH)
        old_ts = now_t - 600.0
        bridge.ctx.snapshot_publisher.publish(
            health=dict(snap0.health),
            bot_control=dict(snap0.bot_control),
            state=dict(snap0.state),
            sections=dict(snap0.sections),
            full_payload=dict(snap0.full_payload),
            published_at=old_ts,
        )
        snap_notif = bridge.views.publish_section_snapshot({"notifications": {"unread_count": 0, "items": []}})
        assert snap_notif.published_at >= now_t - 1.0
        assert snap_notif.bot_control_published_at == pytest.approx(old_ts, abs=1.0)
        bs = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert float(bs["status_snapshot_age_seconds"]) >= 595.0

    # Fix #6: `SnapshotPublisher.publish()` redacts secrets in plain `sections` dicts.
    pub = SnapshotPublisher()
    snap_sec = pub.publish(
        health={"ok": True},
        bot_control={"ok": True},
        state={},
        sections={"custom": {"url": "https://uni.example/indexGame.es?sid=RAW_SECTION_SECRET_99"}},
    )
    assert "RAW_SECTION_SECRET_99" not in json.dumps(dict(snap_sec.sections))
    assert "RAW_SECTION_SECRET_99" not in json.dumps(dict(snap_sec.full_payload))
    assert "REDACTED" in str(snap_sec.sections["custom"])


@pytest.mark.usefixtures("pg_dsn")
def test_standing_save_status_cache_refreshes_across_ttl_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    """Idle `/bot_status` standing-save preview caches within a 30s bucket and refreshes across buckets (#1579 #5)."""
    with _boot_bridge(live_scale=False) as (_h, bridge, _http):
        calls = 0

        def _spy_standing(*args: object, **kwargs: object) -> list[object]:
            nonlocal calls
            calls += 1
            return []

        monkeypatch.setattr(
            "backend.runtime.bridge._browser_restart_status.plan_standing_starbase_save_actions",
            _spy_standing,
        )
        build_browser_restart_status(bridge.ctx, mem_only=True, use_cached_inputs=True, now_ts=1_760_000_010.0)
        build_browser_restart_status(bridge.ctx, mem_only=True, use_cached_inputs=True, now_ts=1_760_000_025.0)
        assert calls == 1
        build_browser_restart_status(bridge.ctx, mem_only=True, use_cached_inputs=True, now_ts=1_760_000_045.0)
        assert calls == 2
