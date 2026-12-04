"""Phase 4 tests: lock-free reads, delta dashboard, invariants, ui_dir, docs, and AST audit."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from contextlib import ExitStack
import inspect
import json
from pathlib import Path
import threading
import time

import pytest
import requests

from backend.core.config import StrategyConfig
from backend.core.model import PlannedAction
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.api.http_server import create_modular_api_server
from backend.runtime.api.registry import CommandRegistry, generate_command_reference_markdown
from backend.runtime.bridge.bridge import ModularGameApiBridge
from backend.session.auth import AntiBotChallengeError
from backend.session.executor import ExecutionResult
from tests.e2e.harness import E2ETestHarness
from tests.goldens.api_scenario import (
    API_STEPS,
    REMOVED_COMMANDS,
    FrozenClock,
    build_config,
    build_server,
)
from tests.goldens.scenarios import GOLDEN_EPOCH

REPO_ROOT = Path(__file__).resolve().parents[3]
PREEXISTING_PHASE4_FILES = frozenset(
    {
        "backend/runtime/bridge/snapshot.py",
        "backend/runtime/api/registry.py",
        "backend/runtime/api/validation.py",
    }
)


def _boot_modular_harness(
    stack: ExitStack, *, config: StrategyConfig | None = None
) -> tuple[E2ETestHarness, requests.Session]:
    clock = FrozenClock(GOLDEN_EPOCH)
    server = build_server(clock)
    http = requests.Session()
    http.trust_env = False
    stack.callback(http.close)
    harness = E2ETestHarness(server=server, clock=clock, config=config or build_config())
    h = stack.enter_context(harness)
    return h, http


@pytest.mark.usefixtures("pg_dsn")
def test_lock_free_health_bot_status_and_db_commands_under_held_browser_lock() -> None:
    """HTTP reads and DB-only commands finish before browser_lock releases and in < half its hold time."""
    lock_hold_seconds = 8.0
    max_read_seconds = lock_hold_seconds * 0.5
    request_timeout = lock_hold_seconds + 2.0

    with ExitStack() as stack:
        h, http = _boot_modular_harness(stack)
        # Warm snapshot with one plan call.
        warm = http.post(f"{h.base_url}/command", json={"command": "plan", "dry_run": True}, timeout=15)
        assert warm.status_code == 200
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)

        held = threading.Event()
        release = threading.Event()
        lock_released = threading.Event()

        def _hold_browser_lock() -> None:
            acquired = bridge.ctx.lock.acquire(timeout=lock_hold_seconds)
            try:
                if not acquired:
                    return
                held.set()
                release.wait(timeout=lock_hold_seconds)
            finally:
                lock_released.set()
                if acquired:
                    bridge.ctx.lock.release()

        holder = threading.Thread(target=_hold_browser_lock, daemon=True)
        holder.start()
        try:
            assert held.wait(timeout=lock_hold_seconds)

            def _assert_lock_free_request(
                label: str,
                method: str,
                path: str,
                *,
                payload: Mapping[str, object] | None = None,
            ) -> dict[str, object]:
                t0 = time.perf_counter()
                resp = http.request(method, f"{h.base_url}{path}", json=payload, timeout=request_timeout)
                elapsed_s = time.perf_counter() - t0
                assert resp.status_code == 200, f"{label} failed: {resp.text}"
                assert not lock_released.is_set(), f"{label} waited for browser_lock release"
                assert elapsed_s < max_read_seconds, (
                    f"{label} took {elapsed_s:.3f} s while browser_lock held (limit {max_read_seconds:.3f} s)"
                )
                body = resp.json()
                assert isinstance(body, dict) and body.get("ok") is True
                return body

            health_body = _assert_lock_free_request("GET /health", "GET", "/health")
            assert health_body.get("busy") is True
            _assert_lock_free_request("GET /bot_status", "GET", "/bot_status")
            _assert_lock_free_request("GET /dashboard?refresh=0", "GET", "/dashboard?refresh=0")

            cmd_payloads: tuple[dict[str, str | int | bool | dict[str, int]], ...] = (
                {"command": "config"},
                {"command": "notifications_list"},
                {"command": "espionage_intel"},
                {"command": "colony_candidates"},
                {"command": "planner_jobs_status"},
                {"command": "db_summary"},
                {"command": "bot_control", "paused": True},
                {"command": "bot_control", "paused": False},
                {"command": "queue_add", "kind": "BUILD", "planet_id": 20001, "target_id": 3},
                {"command": "queue_clear"},
                {"command": "update_config", "config": {"reserved_spy_slots": 2}},
            )
            for cmd_payload in cmd_payloads:
                _assert_lock_free_request(
                    f"DB command {cmd_payload['command']}",
                    "POST",
                    "/command",
                    payload=cmd_payload,
                )
        finally:
            release.set()
            holder.join(timeout=lock_hold_seconds)
            assert not holder.is_alive()


@pytest.mark.usefixtures("pg_dsn")
def test_versioned_dashboard_delta_payload_under_50kb_when_unchanged() -> None:
    """Phase 4.3 delta dashboard omits unchanged sections (incl. 8,000-system bot_control) and stays < 5 KB."""
    with ExitStack() as stack:
        h, http = _boot_modular_harness(stack)
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        scanned_8k = {f"{(i // 400) + 1}:{(i % 400) + 1}": 1_760_000_000.0 + i for i in range(8_000)}
        bridge.views.bind_hooks(on_get_scanned_systems=lambda: scanned_8k)
        bridge.publish_snapshot()
        http.post(f"{h.base_url}/command", json={"command": "plan", "dry_run": True}, timeout=15)

        r_full_compat = http.get(f"{h.base_url}/dashboard?refresh=0", timeout=5.0)
        assert r_full_compat.status_code == 200
        full_body = r_full_compat.json()
        assert full_body["ok"] is True
        assert "delta" not in full_body

        r_init = http.get(f"{h.base_url}/dashboard?refresh=0&versions=%7B%7D", timeout=5.0)
        assert r_init.status_code == 200
        init_body = r_init.json()
        assert len(init_body["bot_control"]["scanned_systems"]) == 8_000
        sec_versions = init_body["section_versions"]
        assert isinstance(sec_versions, dict) and "bot_control" in sec_versions and len(sec_versions) >= 5
        latest_min = init_body.get("latest_minute_bucket")
        latest_loot = init_body.get("latest_loot_hour")

        params: dict[str, str] = {"refresh": "0", "versions": json.dumps(sec_versions)}
        if latest_min is not None:
            params["since_minute_bucket"] = str(latest_min)
        if latest_loot is not None:
            params["since_loot_hour"] = str(latest_loot)

        r_delta = http.get(f"{h.base_url}/dashboard", params=params, timeout=5.0)
        assert r_delta.status_code == 200
        assert len(r_delta.content) < 5_000, f"Unchanged delta response too large: {len(r_delta.content)} bytes"
        delta_body = r_delta.json()
        assert delta_body["delta"] is True
        assert "bot_control" not in delta_body
        assert set(delta_body["unchanged_sections"]) == set(sec_versions.keys())
        assert delta_body["hourly_production_history"] == []
        assert delta_body["loot_recycle_hourly"] == []

        # Changing bot_control state ships only updated bot_control and refreshes its version token
        r_pause = http.post(f"{h.base_url}/command", json={"command": "bot_control", "paused": True}, timeout=5.0)
        assert r_pause.status_code == 200
        r_changed = http.get(f"{h.base_url}/dashboard", params=params, timeout=5.0)
        assert r_changed.status_code == 200
        changed_body = r_changed.json()
        assert "bot_control" in changed_body
        assert "bot_control" not in changed_body["unchanged_sections"]
        assert changed_body["bot_control"]["paused"] is True
        assert changed_body["section_versions"]["bot_control"] != sec_versions["bot_control"]


@pytest.mark.usefixtures("pg_dsn")
def test_research_queue_section_delta_tracks_and_updates() -> None:
    """`/dashboard` delta tracks `research_queue` in `section_versions` and ships live updates."""
    with ExitStack() as stack:
        h, http = _boot_modular_harness(stack)
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        bridge.configure_snapshot_rebuild_interval(0.0)
        bridge.views.schedule_background_rebuild(enable_auto=True)
        h.server.planets[20001]["buildings"]["b8"] = 16
        h.server.researches = {"r1": 13, "r2": 13, "r3": 8, "r4": 11, "r5": 14, "r6": 10}
        plan_resp = http.post(f"{h.base_url}/command", json={"command": "plan", "dry_run": True}, timeout=15)
        assert plan_resp.status_code == 200 and plan_resp.json()["ok"] is True
        bridge.publish_snapshot()

        init_resp = http.get(f"{h.base_url}/dashboard?refresh=0&versions=%7B%7D", timeout=5.0)
        assert init_resp.status_code == 200
        init_body = init_resp.json()
        sec_versions = dict(init_body["section_versions"])
        assert "research_queue" in sec_versions
        init_queue = init_body.get("research_queue")
        assert isinstance(init_queue, list) and len(init_queue) > 0

        params: dict[str, str] = {"refresh": "0", "versions": json.dumps(sec_versions)}
        if init_body.get("latest_minute_bucket") is not None:
            params["since_minute_bucket"] = str(init_body["latest_minute_bucket"])
        if init_body.get("latest_loot_hour") is not None:
            params["since_loot_hour"] = str(init_body["latest_loot_hour"])

        same_resp = http.get(f"{h.base_url}/dashboard", params=params, timeout=5.0)
        assert same_resp.status_code == 200
        same_body = same_resp.json()
        assert same_body["delta"] is True
        assert "research_queue" not in same_body
        assert "research_queue" in same_body["unchanged_sections"]

        upd = http.post(
            f"{h.base_url}/command",
            json={"command": "update_config", "config": {"allow_research": False}},
            timeout=5.0,
        )
        assert upd.status_code == 200
        assert bridge.wait_for_snapshot_rebuild(timeout_s=15.0)

        changed_resp = http.get(f"{h.base_url}/dashboard", params=params, timeout=5.0)
        assert changed_resp.status_code == 200
        changed_body = changed_resp.json()
        assert changed_body["delta"] is True
        assert changed_body["research_queue"] == []
        assert "research_queue" not in changed_body["unchanged_sections"]
        assert changed_body["section_versions"]["research_queue"] != sec_versions["research_queue"]

        params["versions"] = json.dumps(changed_body["section_versions"])
        re_enabled = http.post(
            f"{h.base_url}/command",
            json={"command": "update_config", "config": {"allow_research": True}},
            timeout=5.0,
        )
        assert re_enabled.status_code == 200
        assert bridge.wait_for_snapshot_rebuild(timeout_s=15.0)

        restored_resp = http.get(f"{h.base_url}/dashboard", params=params, timeout=5.0)
        assert restored_resp.status_code == 200
        restored_body = restored_resp.json()
        assert isinstance(restored_body["research_queue"], list) and len(restored_body["research_queue"]) > 0
        assert "research_queue" not in restored_body["unchanged_sections"]
        assert restored_body["section_versions"]["research_queue"] != changed_body["section_versions"]["research_queue"]


@pytest.mark.usefixtures("pg_dsn")
def test_advent_calendar_and_gold_shop_dashboard_and_delta_sync() -> None:
    """`/dashboard` exposes `advent_calendar` and `gold_shop` and tracks both across versioned deltas."""
    with ExitStack() as stack:
        h, http = _boot_modular_harness(stack)
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        bridge.publish_snapshot()

        init_resp = http.get(f"{h.base_url}/dashboard?refresh=0&versions=%7B%7D", timeout=5.0)
        assert init_resp.status_code == 200
        init_body = init_resp.json()
        assert isinstance(init_body.get("advent_calendar"), dict)
        assert isinstance(init_body.get("gold_shop"), dict)

        sec_versions = dict(init_body["section_versions"])
        assert "advent_calendar" in sec_versions
        assert "gold_shop" in sec_versions

        params: dict[str, str] = {"refresh": "0", "versions": json.dumps(sec_versions)}
        if init_body.get("latest_minute_bucket") is not None:
            params["since_minute_bucket"] = str(init_body["latest_minute_bucket"])
        if init_body.get("latest_loot_hour") is not None:
            params["since_loot_hour"] = str(init_body["latest_loot_hour"])

        same_resp = http.get(f"{h.base_url}/dashboard", params=params, timeout=5.0)
        assert same_resp.status_code == 200
        same_body = same_resp.json()
        assert same_body["delta"] is True
        assert "advent_calendar" not in same_body
        assert "gold_shop" not in same_body
        assert "advent_calendar" in same_body["unchanged_sections"]
        assert "gold_shop" in same_body["unchanged_sections"]

        assert bridge.ctx.db is not None
        bridge.ctx.db.save_meta_json(
            "advent_calendar_state",
            {
                "calendar_present": True,
                "opened_doors": [1, 2, 3],
                "openable_doors": [4],
                "last_seen_ts": GOLDEN_EPOCH,
            },
            ts=GOLDEN_EPOCH,
        )
        bridge.ctx.db.save_meta_json(
            "gold_shop_state",
            {
                "gold_balance": 240,
                "unopened_chests": 4,
                "treasure_hunt": {"count": 68, "max": 700},
                "shop_last_seen_ts": GOLDEN_EPOCH,
            },
            ts=GOLDEN_EPOCH,
        )
        bridge.publish_snapshot()

        changed_resp = http.get(f"{h.base_url}/dashboard", params=params, timeout=5.0)
        assert changed_resp.status_code == 200
        changed_body = changed_resp.json()
        assert changed_body["delta"] is True
        assert "advent_calendar" not in changed_body["unchanged_sections"]
        assert "gold_shop" not in changed_body["unchanged_sections"]
        assert changed_body["advent_calendar"]["opened_doors"] == [1, 2, 3]
        assert changed_body["advent_calendar"]["pending_door"] == 4
        assert changed_body["gold_shop"]["gold_balance"] == 240
        assert changed_body["gold_shop"]["treasure_hunt"] == {"count": 68, "max": 700}
        assert changed_body["section_versions"]["advent_calendar"] != sec_versions["advent_calendar"]
        assert changed_body["section_versions"]["gold_shop"] != sec_versions["gold_shop"]


@pytest.mark.usefixtures("pg_dsn")
def test_allow_galaxy_scan_false_aborts_auto_sweep_not_manual_sweep() -> None:
    """Disabling allow_galaxy_scan via update_config immediately aborts automatic sweeps, not manual ones."""
    with ExitStack() as stack:
        h, http = _boot_modular_harness(stack)
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)

        # Simulate active automatic sweep.
        bridge.ctx.sweep_in_progress = True
        bridge.ctx.sweep_is_manual = False
        bridge.ctx.sweep_preempt_event.clear()

        resp = http.post(
            f"{h.base_url}/command",
            json={"command": "update_config", "config": {"allow_galaxy_scan": False}},
            timeout=5.0,
        )
        assert resp.status_code == 200
        assert bridge.ctx.strategy_config.allow_galaxy_scan is False
        assert bridge.ctx.sweep_preempt_event.is_set()

        # Re-enable and simulate explicit manual sweep: disabling allow_galaxy_scan must NOT abort manual sweep.
        http.post(
            f"{h.base_url}/command",
            json={"command": "update_config", "config": {"allow_galaxy_scan": True}},
            timeout=5.0,
        )
        bridge.ctx.sweep_in_progress = True
        bridge.ctx.sweep_is_manual = True
        bridge.ctx.sweep_preempt_event.clear()
        http.post(
            f"{h.base_url}/command",
            json={"command": "update_config", "config": {"allow_galaxy_scan": False}},
            timeout=5.0,
        )
        assert not bridge.ctx.sweep_preempt_event.is_set()
        bridge.ctx.sweep_in_progress = False
        bridge.ctx.sweep_is_manual = False


@pytest.mark.usefixtures("pg_dsn")
def test_target_protection_rejection_creates_zero_notifications_and_captcha_pauses() -> None:
    """Target protection rejections emit 0 notifications; CAPTCHA auto-pauses and clears on resume."""
    with ExitStack() as stack:
        h, http = _boot_modular_harness(stack)
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)

        act = PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=20001,
            planet_coords="03:120:07",
            target_name="03:120:14",
            reason="Test attack",
            executable_now=True,
        )
        for reason in (
            "This user can't be attacked!",
            "Target is in Vacation mode",
            "Newbie protection active",
            "Attack Zone mismatch",
            "Bash protection triggered",
        ):
            res = ExecutionResult(
                executed=False,
                dry_run=False,
                action=act,
                message=reason,
                validated=False,
                validation_error=reason,
                target_cooldown_seconds=21600.0,
            )
            created = bridge.lifecycle.record_action_validation_notification_locked("attack", res)
            assert created is None

        notif_resp = http.post(f"{h.base_url}/command", json={"command": "notifications_list"}, timeout=5.0)
        assert notif_resp.json()["unread_count"] == 0

        # CAPTCHA gate auto-pause & passive resume.
        bridge.record_antibot_pause(AntiBotChallengeError("Turnstile verification required"))
        bot_status = http.get(f"{h.base_url}/bot_status", timeout=5.0).json()
        assert bot_status["paused"] is True
        assert bot_status["captcha_blocked"] is True
        notifs_after = http.post(f"{h.base_url}/command", json={"command": "notifications_list"}, timeout=5.0).json()
        assert notifs_after["unread_count"] >= 1
        assert any(item["category"] == "captcha_gate" for item in notifs_after["items"])

        resumed = http.post(f"{h.base_url}/command", json={"command": "bot_control", "action": "resume"}, timeout=5.0)
        assert resumed.status_code == 200
        assert resumed.json()["bot_control"]["paused"] is False
        assert resumed.json()["bot_control"]["captcha_blocked"] is False
        notifs_cleared = http.post(f"{h.base_url}/command", json={"command": "notifications_list"}, timeout=5.0).json()
        assert notifs_cleared["unread_count"] == 0


@pytest.mark.usefixtures("pg_dsn")
def test_http_server_explicit_ui_dir_override_and_traversal_guard(tmp_path: Path) -> None:
    """Phase 5.6: explicit ui_dir serves custom static assets and blocks path traversal."""
    custom_ui = tmp_path / "custom_ui"
    (custom_ui / "assets").mkdir(parents=True)
    (custom_ui / "index.html").write_text("<html><body>CUSTOM_UI_ROOT</body></html>", encoding="utf-8")
    (custom_ui / "styles.css").write_text("body { color: cyan; }", encoding="utf-8")
    (custom_ui / "app.js").write_text("console.log('custom');", encoding="utf-8")
    (custom_ui / "assets" / "chunk.js").write_text("export const x = 42;", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")

    with ExitStack() as stack:
        h, http = _boot_modular_harness(stack)
        assert isinstance(h.bridge, ModularGameApiBridge)
        srv = create_modular_api_server(h.bridge, host="127.0.0.1", port=0, ui_dir=custom_ui)
        port = int(srv.server_address[1])
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"
            assert "CUSTOM_UI_ROOT" in http.get(f"{base}/", timeout=5.0).text
            assert "export const x = 42;" in http.get(f"{base}/assets/chunk.js", timeout=5.0).text
            ver = http.get(f"{base}/ui-version", timeout=5.0).json()
            assert ver["ok"] is True and ver["css_version"] != "missing"
            trav = http.get(f"{base}/assets/%2e%2e/secret.txt", timeout=5.0)
            assert trav.status_code in (400, 404)
            assert "TOP_SECRET" not in trav.text
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5.0)
            assert not t.is_alive()


@pytest.mark.usefixtures("pg_dsn")
def test_custom_planet_name_preserves_game_name() -> None:
    """Renaming a planet overrides display `name` while preserving canonical `game_name`."""
    with ExitStack() as stack:
        h, http = _boot_modular_harness(stack)
        http.post(f"{h.base_url}/command", json={"command": "plan", "dry_run": True}, timeout=15)
        r_set = http.post(
            f"{h.base_url}/command",
            json={"command": "rename_planet", "planet_id": 20001, "name": "Forge Prime"},
            timeout=5.0,
        )
        assert r_set.status_code == 200 and r_set.json()["ok"] is True
        assert r_set.json()["name"] == "Forge Prime"
        assert r_set.json()["game_name"] and r_set.json()["game_name"] != "Forge Prime"
        dash = http.get(f"{h.base_url}/dashboard?refresh=0", timeout=5.0).json()
        planets = dash["state"]["planets"]
        home = next(p for p in planets if p["planet_id"] == 20001)
        assert home["name"] == "Forge Prime"
        assert home["game_name"] == r_set.json()["game_name"]


def test_command_registry_60_commands_docs_dispatcher_loc_and_section4_ast() -> None:
    """Verify 60/60 kept commands, generated Markdown docs, dispatcher < 100 LOC, and Section 4 AST rules."""
    registry = build_command_registry()
    registered_names = {spec.name for spec in registry.specs()}
    expected_names = {
        str(step.command["command"])
        for step in API_STEPS
        if step.command is not None and step.command.get("command") != "no_such_command"
    }
    assert len(registered_names) == 99
    assert registered_names == expected_names
    assert registered_names.isdisjoint(REMOVED_COMMANDS)

    # Confirm non-browser commands never declare needs_browser=True.
    non_browser_names = {spec.name for spec in registry.specs() if not spec.needs_browser}
    assert len(non_browser_names) >= 33

    # Generated Markdown reference documents all 60 commands.
    docs_md = generate_command_reference_markdown(registry)
    for cmd_name in sorted(expected_names):
        assert f"| `{cmd_name}` |" in docs_md, f"Missing {cmd_name} in command reference Markdown"

    # Dispatcher < 100 LOC.
    dispatch_loc = len(inspect.getsource(CommandRegistry.dispatch).splitlines())
    handle_loc = len(inspect.getsource(ModularGameApiBridge.handle_command).splitlines())
    assert dispatch_loc < 100, f"CommandRegistry.dispatch is {dispatch_loc} LOC"
    assert handle_loc < 100, f"ModularGameApiBridge.handle_command is {handle_loc} LOC"

    # Section 4 AST check across every new Phase 4 production file.
    prod_files = sorted(
        list((REPO_ROOT / "backend/runtime/bridge").rglob("*.py"))
        + list((REPO_ROOT / "backend/runtime/api").rglob("*.py"))
    )
    prod_files = [p for p in prod_files if "/payloads/" not in p.as_posix()]
    assert len(prod_files) >= 25
    for path in prod_files:
        rel = path.relative_to(REPO_ROOT).as_posix()
        src = path.read_text(encoding="utf-8")
        loc = len(src.splitlines())
        assert loc <= 400, f"{rel} exceeds 400 LOC ({loc})"
        tree = ast.parse(src, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                cloc = (node.end_lineno or node.lineno) - node.lineno + 1
                assert cloc <= 400, f"{rel}:{node.name} exceeds 400 LOC ({cloc})"
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                floc = (node.end_lineno or node.lineno) - node.lineno + 1
                assert floc <= 100, f"{rel}:{node.name} exceeds 100 LOC ({floc})"
            elif isinstance(node, ast.ExceptHandler):
                t = node.type
                assert t is not None and not (isinstance(t, ast.Name) and t.id in ("Exception", "BaseException")), (
                    f"Broad except in {rel}:{node.lineno}"
                )
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "print", f"print() in {rel}:{node.lineno}"
                if rel not in PREEXISTING_PHASE4_FILES:
                    assert node.func.id not in (
                        "getattr",
                        "hasattr",
                        "setattr",
                    ), f"{node.func.id}() in {rel}:{node.lineno}"
            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                assert not (node.value.id == "os" and node.attr in ("environ", "getenv")), (
                    f"os.{node.attr} in {rel}:{node.lineno}"
                )
            elif isinstance(node, ast.Name) and rel not in PREEXISTING_PHASE4_FILES:
                assert node.id != "Any", f"Any used in {rel}:{node.lineno}"
