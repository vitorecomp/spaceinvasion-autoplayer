"""End-to-end verification of `escape-fast` Package 1 (batch counts, interactive fallback, 14-planet <25s latency)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import json
import logging

import pytest
from selenium.common.exceptions import NoSuchElementException

from backend.core.config import StrategyConfig
from backend.core.hostile_fast import is_p0_escape_fast_active, is_p0_warm_session_active
from backend.runtime.commander import run_commander_tick
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _enemy_row(target_coords: str, target_name: str, *, rem_s: int = 900) -> str:
    return json.dumps(
        {
            "id": 9901,
            "t": rem_s,
            "a": "ATTACK",
            "start": "[02:378:01] EnemyBase",
            "dest": f"[{target_coords}] {target_name}",
            "user": [9001, "EnemyOne"],
            "tt": "100x Battleship",
        }
    )


def _build_14_planet_server(
    clock: FakeClock,
    *,
    attacked_ships: Mapping[str, int] | None = None,
    fleet_step2_speed_select: bool = True,
    async_nav_polls: int = 0,
    async_intermediate_ready_state: str = "loading",
) -> tuple[FakeSpaceInvasionServer, list[tuple[str, str]]]:
    visited: list[tuple[str, str]] = []
    default_12_ships = {
        "s1": 50,
        "s2": 40,
        "s3": 100,
        "s4": 25,
        "s5": 15,
        "s6": 12,
        "s7": 10,
        "s8": 8,
        "s10": 6,
        "s11": 12,
        "s12": 4,
        "s13": 5,
    }
    planets: dict[int, dict[str, object]] = {
        101: {
            "planet_id": 101,
            "name": "StarHub",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 22,
            "fields_used": 95,
            "fields_max": 310,
            "resources": [1_000_000, 1_000_000, 1_000_000, 300_000],
            "storage": [50_000_000, 50_000_000, 50_000_000, 50_000_000],
            "energy": {"produced": 600, "used": 300},
            "buildings": {"b1": 22, "b2": 20, "b3": 18, "b4": 18, "b5": 8, "b8": 10, "b9": 12, "b10": 10},
            "ships": {"s9": 40},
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
            "resources": [450_000, 350_000, 250_000, 150_000],
            "storage": [20_000_000, 20_000_000, 20_000_000, 20_000_000],
            "energy": {"produced": 400, "used": 200},
            "buildings": {"b1": 18, "b2": 16, "b3": 14, "b4": 14, "b5": 6, "b8": 4, "b9": 6, "b10": 5},
            "ships": dict(attacked_ships if attacked_ships is not None else default_12_ships),
            "defense": {},
        },
    }
    for idx in range(3, 15):
        pid = 100 + idx
        planets[pid] = {
            "planet_id": pid,
            "name": f"Col{idx:02d}",
            "coords": f"02:{380 + idx}:0{((idx - 1) % 9) + 1}",
            "planet_type": "normal",
            "temperature": 20,
            "fields_used": 45,
            "fields_max": 250,
            "resources": [120_000, 100_000, 80_000, 40_000],
            "storage": [10_000_000, 10_000_000, 10_000_000, 10_000_000],
            "energy": {"produced": 300, "used": 120},
            "buildings": {"b1": 12, "b2": 10, "b3": 10, "b4": 10, "b5": 4, "b8": 2, "b9": 4, "b10": 3},
            "ships": {},
            "defense": {},
        }
    srv = FakeSpaceInvasionServer(
        planets=planets,
        active_planet_id=101,
        researches={"r2": 10, "r3": 10, "r6": 10, "r7": 8, "r13": 10, "r14": 6, "r15": 2},
        clock=clock,
        include_planet_switcher=True,
        deduct_dispatched_ships=True,
        newbie_protection=False,
        async_nav_polls=async_nav_polls,
    )
    srv.fleet_step2_speed_select = fleet_step2_speed_select
    srv.async_intermediate_ready_state = async_intermediate_ready_state
    orig_render = srv.render_frame

    def _rec_render(frame_id: str, url: str, form_data: dict[str, str] | None = None) -> tuple[str, str]:
        visited.append((frame_id, url))
        return orig_render(frame_id, url, form_data=form_data)

    srv.render_frame = _rec_render  # type: ignore[method-assign]
    return srv, visited


def _instrument_driver_ipc(harness: E2ETestHarness, clock: FakeClock, *, per_call_s: float) -> list[str]:
    calls: list[str] = []
    drv = harness.driver
    for meth in (
        "execute_script",
        "find_element",
        "find_elements",
        "get_attribute",
        "is_selected",
        "click",
        "clear",
        "send_keys",
    ):
        orig_fn = getattr(drv, meth, None)
        if callable(orig_fn):

            def _make_wrapped(name: str, fn: object):  # type: ignore[no-untyped-def]
                def _wrapped(*args: object, **kwargs: object) -> object:
                    calls.append(name)
                    clock.advance(per_call_s)
                    return fn(*args, **kwargs)  # type: ignore[operator]

                return _wrapped

            setattr(drv, meth, _make_wrapped(meth, orig_fn))
    return calls


def test_e2e_p0_escape_batched_counts_and_zero_extra_navi_overhead() -> None:
    """Warm P0 commander escape batches Step 1 + Step 2 once each with zero extra page views or F_Navi reads."""
    clock = FakeClock(initial=datetime(2026, 11, 26, 16, 0, 0, tzinfo=timezone.utc).timestamp())
    srv, visited = _build_14_planet_server(clock)
    js_counts: dict[str, int] = {}

    def _count_js(tag: str, _spec: object, _frame: object, out: dict[str, object] | None) -> dict[str, object] | None:
        js_counts[tag] = js_counts.get(tag, 0) + 1
        return out

    srv.p0_fast_batch_js_hook = _count_js
    cfg = StrategyConfig(allow_fleetsave=True, allow_multi_planet=True, planner_mode="priority")
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        h.api.get_state(include_buildings=True)
        srv.enemy_fadata_rows = [_enemy_row("02:379:06", "#TG", rem_s=900)]
        clock.advance(605.0)
        visited.clear()
        ensure_before = len(h.ensure_session_calls)

        tick_res = run_commander_tick(h.api, live=True, max_actions=2, config=cfg, include_buildings=True)
        assert len(srv.launched_fleets) == 1, f"tick={tick_res} fleets={srv.launched_fleets}"
        launched = srv.launched_fleets[0]
        assert launched["origin_planet_id"] == 102
        assert launched["target_coords"] == "02:380:12"
        assert launched["mission"] in ("5", "ESCAPE")
        assert set(launched["ships"].keys()) == {
            "s1",
            "s2",
            "s3",
            "s4",
            "s5",
            "s6",
            "s7",
            "s8",
            "s10",
            "s11",
            "s12",
            "s13",
        }
        assert sum(launched.get("cargo", {}).values()) > 0
        assert js_counts == {
            "__SI_P0_STEP1_FILL__": 1,
            "__SI_P0_STEP1_READBACK__": 1,
            "__SI_P0_STEP2_FILL__": 1,
            "__SI_P0_STEP2_READBACK__": 1,
        }
        # Warm path must not re-read internalMenu / F_Navi once on-escape; ensure_session must not be re-invoked.
        assert not any(fid == "F_Navi" and "action=internalMenu" in u for fid, u in visited)
        assert len(h.ensure_session_calls) == ensure_before
        fleet_steps = [u for fid, u in visited if fid == "F_Hauptframe" and "internalFleet" in u]
        send_steps = [u for fid, u in visited if fid == "F_Hauptframe" and "internalSendFleet" in u]
        assert len(fleet_steps) == 1  # direct internalFleet&newPlanet=102 open (0 extra reloads)
        assert "newPlanet=102" in fleet_steps[0]
        assert len(send_steps) == 2  # GET/POST Step 2 form + POST step=launch


def test_e2e_p0_escape_interactive_readystate_and_one_shot_fallbacks(caplog: pytest.LogCaptureFixture) -> None:
    """Interactive DOM is accepted directly; incomplete DOM or failed warm nav falls back once with 0 extra pages."""
    caplog.set_level(logging.WARNING)
    # Part A: Complete "interactive" DOM skips loading polls immediately.
    clock_a = FakeClock(initial=datetime(2026, 11, 26, 16, 0, 0, tzinfo=timezone.utc).timestamp())
    srv_a, visited_a = _build_14_planet_server(clock_a, async_nav_polls=3, async_intermediate_ready_state="interactive")
    srv_a.enemy_fadata_rows = [_enemy_row("02:379:06", "#TG", rem_s=900)]
    ready_polls_a: list[str] = []
    batch_execs_a: list[str] = []
    cfg = StrategyConfig(allow_fleetsave=True, allow_multi_planet=True, planner_mode="priority")
    with E2ETestHarness(server=srv_a, clock=clock_a, config=cfg) as h_a:
        st_a = h_a.api.get_state(include_buildings=True)
        assert st_a.fleet_alerts
        visited_a.clear()
        orig_exec = h_a.driver.execute_script

        def _spy_exec_a(script: str, *args: object) -> object:
            res = orig_exec(script, *args)
            text = str(script)
            if "document.readyState" in text:
                ready_val = res.get("ready") if isinstance(res, dict) else res
                ready_polls_a.append(str(ready_val))
            if "document.querySelector" in text or "elements" in text or "cargo" in text:
                batch_execs_a.append(text)
            return res

        h_a.driver.execute_script = _spy_exec_a  # type: ignore[method-assign]
        res_a = h_a.api.send_command(
            {
                "command": "escape_flight",
                "planet_id": 102,
                "target_coords": "02:380:12",
                "speed_pct": 100,
                "reason": "Hostile attack inbound (urgent escape)",
            }
        )
        assert res_a["executed"] is True
        assert "interactive" in ready_polls_a
        assert len(batch_execs_a) >= 2
        assert "falling back" not in caplog.text
        caplog.clear()
        views_a = sum(1 for fid, _u in visited_a if fid == "F_Hauptframe")

    # Part B: Incomplete "interactive" Step 1 DOM falls back ONCE to "complete" on the same frame (0 extra page views).
    clock_b = FakeClock(initial=datetime(2026, 11, 26, 16, 0, 0, tzinfo=timezone.utc).timestamp())
    srv_b, visited_b = _build_14_planet_server(clock_b, async_nav_polls=0, async_intermediate_ready_state="interactive")
    srv_b.enemy_fadata_rows = [_enemy_row("02:379:06", "#TG", rem_s=900)]
    with E2ETestHarness(server=srv_b, clock=clock_b, config=cfg) as h_b:
        st_b = h_b.api.get_state(include_buildings=True)
        assert st_b.fleet_alerts
        srv_b.async_nav_polls = 2
        srv_b.async_interactive_html_transform = lambda url, html: (
            html.replace('name="pla"', 'data-stripped-pla="1"') if "internalFleet" in url else html
        )
        visited_b.clear()
        ready_polls_b: list[str] = []
        orig_exec_b = h_b.driver.execute_script

        def _spy_exec_b(script: str, *args: object) -> object:
            res = orig_exec_b(script, *args)
            if "document.readyState" in str(script):
                ready_val = res.get("ready") if isinstance(res, dict) else res
                ready_polls_b.append(str(ready_val))
            return res

        h_b.driver.execute_script = _spy_exec_b  # type: ignore[method-assign]
        res_b = h_b.api.send_command(
            {
                "command": "escape_flight",
                "planet_id": 102,
                "target_coords": "02:380:12",
                "speed_pct": 100,
                "reason": "Hostile attack inbound (urgent escape)",
            }
        )
        assert res_b["executed"] is True
        assert len(srv_b.launched_fleets) == 1
        assert "interactive" in ready_polls_b and "complete" in ready_polls_b
        assert caplog.text.count("P0 Step 1 fast path unavailable") == 1
        assert sum(1 for fid, _u in visited_b if fid == "F_Hauptframe") == views_a

    # Part C: Warm F_Navi click failure falls back once to ensure_in_game() + standard navigation cleanly.
    caplog.clear()
    clock_c = FakeClock(initial=datetime(2026, 11, 26, 16, 0, 0, tzinfo=timezone.utc).timestamp())
    srv_c, _ = _build_14_planet_server(clock_c)
    srv_c.enemy_fadata_rows = [_enemy_row("02:379:06", "#TG", rem_s=900)]
    cfg_c = StrategyConfig(
        allow_fleetsave=True,
        allow_multi_planet=True,
        planner_mode="priority",
        fleet_direct_planet_open=False,
    )
    with E2ETestHarness(server=srv_c, clock=clock_c, config=cfg_c) as h_c:
        st_c = h_c.api.get_state(include_buildings=True)
        assert st_c.fleet_alerts, f"Expected fleet_alerts populated, got {st_c.fleet_alerts}"
        assert h_c.bridge is not None and h_c.bridge.ctx.last_snapshot_at > 0.0
        orig_find = h_c.driver.find_element
        orig_finds = h_c.driver.find_elements
        orig_default = h_c.driver.switch_to.default_content
        fail_state: dict[str, object] = {"done": False, "def_after_fail": 0}

        def _fail_warm_navi(by: str, value: str) -> object:
            if not fail_state["done"] and h_c.driver._current_frame == "F_Navi" and "internalFleet" in value:
                fail_state["done"] = True
                fail_state["p0_active"] = is_p0_escape_fast_active()
                fail_state["p0_warm"] = is_p0_warm_session_active()
                raise NoSuchElementException(
                    f"simulated warm navi loss (fast={fail_state['p0_active']} warm={fail_state['p0_warm']})"
                )
            return orig_find(by, value)

        def _empty_warm_finds(by: str, value: str) -> list[object]:
            if not fail_state["done"] and h_c.driver._current_frame == "F_Navi" and "internalFleet" in value:
                return []
            return orig_finds(by, value)

        def _spy_default_content() -> None:
            if fail_state["done"]:
                fail_state["def_after_fail"] = int(fail_state["def_after_fail"]) + 1  # type: ignore[arg-type]
            orig_default()

        h_c.driver.find_element = _fail_warm_navi  # type: ignore[method-assign]
        h_c.driver.find_elements = _empty_warm_finds  # type: ignore[method-assign]
        h_c.driver.switch_to.default_content = _spy_default_content  # type: ignore[method-assign]
        res_c = h_c.api.send_command(
            {
                "command": "escape_flight",
                "planet_id": 102,
                "target_coords": "02:380:12",
                "speed_pct": 100,
                "reason": "Hostile attack inbound (urgent escape)",
            }
        )
        assert fail_state["done"] is True
        assert fail_state["p0_active"] is True
        assert fail_state["p0_warm"] is True
        assert int(fail_state["def_after_fail"]) >= 1  # type: ignore[arg-type]
        assert caplog.text.count("P0 warm fleet navigation failed") == 1
        assert res_c["executed"] is True
        assert len(srv_c.launched_fleets) == 1


def test_e2e_p0_escape_14_planets_12_ship_classes_under_25s_detection_to_launch() -> None:
    """At live 14-planet + 12-ship-class scale with realistic IPC and DB latency, detection-to-launch stays < 25s."""
    clock = FakeClock(initial=datetime(2026, 11, 26, 16, 0, 0, tzinfo=timezone.utc).timestamp())
    srv, _ = _build_14_planet_server(clock)
    srv.render_yield_s = 0.25
    cfg = StrategyConfig(allow_fleetsave=True, allow_multi_planet=True, planner_mode="priority")
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        assert h.bridge is not None and h.bridge.ctx.db is not None
        h.api.get_state(include_buildings=True)
        h.bridge.ctx.live_executor.action_delay_range = (0.6, 0.8)
        orig_snap = h.bridge.ctx.db.record_state_snapshot

        def _slow_snap(*args: object, **kwargs: object) -> object:
            clock.advance(0.6)
            return orig_snap(*args, **kwargs)  # type: ignore[arg-type]

        h.bridge.ctx.db.record_state_snapshot = _slow_snap  # type: ignore[method-assign]
        ipc_calls = _instrument_driver_ipc(h, clock, per_call_s=0.06)

        srv.enemy_fadata_rows = [_enemy_row("02:379:06", "#TG", rem_s=900)]
        clock.advance(605.0)
        ipc_calls.clear()
        detect_ts = clock.time()

        tick_res = run_commander_tick(h.api, live=True, max_actions=2, config=cfg, include_buildings=True)
        assert len(srv.launched_fleets) == 1, f"tick={tick_res} fleets={srv.launched_fleets}"
        elapsed_s = float(srv.launched_fleets[0]["ts"]) - detect_ts
        assert elapsed_s < 25.0, f"Expected live-size P0 escape < 25s, measured {elapsed_s:.2f}s"
        assert set(srv.launched_fleets[0]["ships"].keys()) == {
            "s1",
            "s2",
            "s3",
            "s4",
            "s5",
            "s6",
            "s7",
            "s8",
            "s10",
            "s11",
            "s12",
            "s13",
        }
