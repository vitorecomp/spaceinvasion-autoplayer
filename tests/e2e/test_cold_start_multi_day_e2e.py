"""Multi-day hermetic cold-start E2E smoke tests (`20x` cold -> expansion, `20x` cap -> Starbase, `1x` 7-day + scaling gates)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
import threading
import time as _real_time
from typing import Any
from unittest.mock import patch

import pytest
import requests

from backend.combat.target_discovery import compute_unspied_loot_priors
from backend.core.config import StrategyConfig
from backend.core.galaxy_budget import resolve_recycle_galaxy_hit_price_res
from backend.core.model import GameState
from backend.core.night_save_flush import effective_night_save_windows
from backend.core.page_cost import evaluate_sweep_view_price_cadence
from backend.core.planet_limit import program_gate_planet_limit
from backend.runtime.api.http_server import create_api_server
from backend.runtime.bridge import GameApiBridge
from backend.runtime.commander import CommanderOptions, run_commander_loop
from backend.session.client import GameBrowserClient, PageViewLimiter
from tests.e2e._multi_day_sim import build_default_tutorial_script, earliest_pending_event_ts
from tests.e2e.harness import FakeClock, FakeDriver, FakeSpaceInvasionServer, patch_backend_clocks


def _build_seed_galaxy(
    home_gal: int,
    home_sys: int,
    *,
    num_systems: int = 20,
    yellow_loot: int = 25_000,
) -> tuple[dict[tuple[int, int], list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    systems: dict[tuple[int, int], list[dict[str, Any]]] = {}
    spy_reports: dict[str, dict[str, Any]] = {}
    for offset in range(num_systems):
        sys_num = home_sys + offset
        slots: list[dict[str, Any]] = []
        if offset == 0:
            slots.append(
                {
                    "position": 12,
                    "name": "Homeworld",
                    "owner": "newcmd",
                    "status_color": "green",
                    "uid": 103603,
                }
            )
            # Undersized slot to verify prime-belt >= 300 selection over low-field nearby slots.
            slots.append(
                {
                    "position": 3,
                    "name": "",
                    "owner": "",
                    "status_color": "free",
                    "colonize": [170, 210, 42],
                    "temperature": 42,
                }
            )
            sp_coords = f"{home_gal:02d}:{sys_num:03d}:05"
            slots.append(
                {
                    "position": 5,
                    "name": "Spacia Outpost",
                    "owner": "Spacia",
                    "status_color": "yellow",
                    "is_spacia": True,
                    "uid": 999901 + offset,
                    "has_debris": True,
                    "rubble": [6000, 4000, 2000, 1000],
                }
            )
            spy_reports[sp_coords] = {
                "owner": "Spacia",
                "is_spacia": True,
                "resources": {
                    "pig_iron": yellow_loot,
                    "metal": yellow_loot,
                    "kryptonite": yellow_loot // 2,
                    "spice": yellow_loot // 4,
                },
                "fleet": {},
                "defense": {},
                "dug_in": False,
            }
        # Populate 1 inactive yellow farm per nearby system + 2 prime-belt empty slots (pos 8 & 9).
        y_coords = f"{home_gal:02d}:{sys_num:03d}:04"
        if offset > 0:
            slots.append(
                {
                    "position": 4,
                    "name": f"Inactive {sys_num}",
                    "owner": f"iplayer_{sys_num}",
                    "status_color": "yellow",
                    "uid": 50000 + offset,
                    "has_debris": (offset % 2 == 0),
                    "rubble": [8000, 6000, 3000, 1000] if (offset % 2 == 0) else None,
                }
            )
            spy_reports[y_coords] = {
                "owner": f"iplayer_{sys_num}",
                "resources": {
                    "pig_iron": yellow_loot * 2,
                    "metal": yellow_loot,
                    "kryptonite": yellow_loot // 2,
                    "spice": yellow_loot // 4,
                },
                "fleet": {},
                "defense": {},
                "dug_in": False,
            }
        for p_empty in (8, 9):
            slots.append(
                {
                    "position": p_empty,
                    "name": "",
                    "owner": "",
                    "status_color": "free",
                    "colonize": [305, 325, 22],
                    "temperature": 22,
                }
            )
        systems[(home_gal, sys_num)] = slots
    return systems, spy_reports


def _make_cold_start_server(
    clock: FakeClock,
    *,
    universe_id: int,
    speedup_factor: float,
    planet_limit: int,
    max_systems: int,
    home_gal: int = 2,
    home_sys: int = 95,
    yellow_loot: int = 25_000,
    with_tutorial: bool = True,
) -> FakeSpaceInvasionServer:
    home_coords = f"{home_gal:02d}:{home_sys:03d}:12"
    starter_planets: dict[int, dict[str, Any]] = {
        12476: {
            "planet_id": 12476,
            "name": "Homeworld",
            "coords": home_coords,
            "planet_type": "normal",
            "temperature": 22,
            "fields_max": 230,
            "resources": [8_000, 5_000, 3_000, 1_500],
            "storage": [100_000, 100_000, 100_000, 100_000],
            "energy": {"produced": 80, "used": 20},
            "buildings": {"b1": 1, "b2": 0, "b3": 1, "b4": 0, "b5": 1},
            "ships": {},
            "defense": {},
            "economy_rates": {
                "resource1": 100,
                "resource2": 100,
                "resource3": 100,
                "resource4": 100,
                "resource5": 100,
            },
            "building_queue": [],
            "ship_queue": [],
            "building_offers": None,
            "ship_offers": None,
        }
    }
    gal_systems, spy_reps = _build_seed_galaxy(home_gal, home_sys, num_systems=25, yellow_loot=yellow_loot)
    tut = (
        {
            "step": 1,
            "total_steps": 11,
            "can_complete": True,
            "tasks": [],
            "reward_text": "5000 Pig iron",
            "script": build_default_tutorial_script(),
        }
        if with_tutorial
        else None
    )
    return FakeSpaceInvasionServer(
        clock=clock,
        universe_id=universe_id,
        nickname="newcmd",
        galaxy_layout="2d_map",
        speedup_factor=speedup_factor,
        newbie_protection=True,
        account_points=50,
        account_rank=2400,
        planets=starter_planets,
        researches={},
        tutorial=tut,
        galaxy_systems=gal_systems,
        spy_reports=spy_reps,
        instant_builds=False,
        catalog_timed_research=True,
        deduct_dispatched_ships=True,
        simulate_economy=True,
        planet_limit=planet_limit,
        max_galaxies=3,
        max_systems=max_systems,
        tutorial_auto_progress=with_tutorial,
    )


def _make_20x_pre_cap_starbase_server(
    clock: FakeClock,
    *,
    universe_id: int = 99,
    planet_limit: int = 11,
    max_systems: int = 250,
) -> FakeSpaceInvasionServer:
    """Create a 20x 10/11-planet post-expansion checkpoint right before planet cap and Starbase unlock."""
    home_gal, home_sys = 2, 95
    gal_systems, spy_reps = _build_seed_galaxy(home_gal, home_sys, num_systems=25, yellow_loot=80_000)
    gal_systems[(home_gal, home_sys)].append(
        {
            "position": 10,
            "name": "",
            "owner": "",
            "status_color": "free",
            "colonize": [310, 330, 22],
            "temperature": 22,
        }
    )
    colony_coords = [
        "02:095:08",
        "02:095:09",
        "02:096:08",
        "02:096:09",
        "02:097:08",
        "02:097:09",
        "02:098:08",
        "02:098:09",
        "02:099:08",
    ]
    planets: dict[int, dict[str, Any]] = {
        12476: {
            "planet_id": 12476,
            "name": "Homeworld",
            "coords": "02:095:12",
            "planet_type": "normal",
            "temperature": 22,
            "fields_max": 230,
            "resources": [800_000, 4_200_000, 3_600_000, 1_500_000],
            "storage": [6_400_000, 6_400_000, 6_400_000, 6_400_000],
            "energy": {"produced": 12_000, "used": 2_200},
            "buildings": {
                "b1": 20,
                "b2": 20,
                "b3": 20,
                "b4": 18,
                "b5": 30,
                "b7": 10,
                "b8": 12,
                "b9": 12,
                "b10": 5,
                "b11": 6,
                "b12": 6,
                "b13": 6,
                "b14": 6,
            },
            "ships": {"s8": 1, "s10": 5},
            "defense": {},
            "economy_rates": {f"resource{i}": 100 for i in range(1, 6)},
            "building_queue": [],
            "ship_queue": [],
            "building_offers": None,
            "ship_offers": None,
        }
    }
    for idx, c_str in enumerate(colony_coords, start=1):
        pid = 12500 + idx
        c_gal, c_sys, c_pos = (int(x) for x in c_str.split(":"))
        planets[pid] = {
            "planet_id": pid,
            "name": f"Colony-{idx}",
            "coords": c_str,
            "planet_type": "normal",
            "temperature": 22,
            "fields_max": 315,
            "resources": [5_000, 5_000, 5_000, 2_000],
            "storage": [6_400_000, 6_400_000, 6_400_000, 6_400_000],
            "energy": {"produced": 12_000, "used": 2_500},
            "buildings": {
                "b1": 22,
                "b2": 22,
                "b3": 22,
                "b4": 20,
                "b5": 30,
                "b7": 12,
                "b8": 12,
                "b9": 8,
                "b10": 4,
                "b11": 6,
                "b12": 6,
                "b13": 6,
                "b14": 6,
            },
            "ships": {},
            "defense": {},
            "economy_rates": {f"resource{i}": 100 for i in range(1, 6)},
            "building_queue": [],
            "ship_queue": [],
            "building_offers": None,
            "ship_offers": None,
        }
        sys_rows = gal_systems.get((c_gal, c_sys), [])
        for row in sys_rows:
            if int(row.get("position", 0)) == c_pos:
                row["name"] = f"Colony-{idx}"
                row["owner"] = "newcmd"
                row["status_color"] = "green"
                row["uid"] = 103603
                row.pop("colonize", None)
                break
    return FakeSpaceInvasionServer(
        clock=clock,
        universe_id=universe_id,
        nickname="newcmd",
        galaxy_layout="2d_map",
        speedup_factor=20.0,
        newbie_protection=False,
        account_points=85_000,
        account_rank=150,
        planets=planets,
        researches={"r1": 8, "r2": 8, "r3": 8, "r4": 8, "r5": 8, "r6": 10, "r7": 4, "r13": 10, "r15": 1},
        tutorial=None,
        galaxy_systems=gal_systems,
        spy_reports=spy_reps,
        instant_builds=False,
        catalog_timed_research=True,
        deduct_dispatched_ships=True,
        simulate_economy=True,
        planet_limit=planet_limit,
        max_galaxies=3,
        max_systems=max_systems,
        tutorial_auto_progress=False,
    )


class _MultiDayFakeDriver(FakeDriver):
    """FakeDriver supporting virtual CDP `Browser.close` port bounce during multi-day runs."""

    def __init__(self, server: FakeSpaceInvasionServer) -> None:
        super().__init__(server)
        self.pending_port_drops: int = 0
        self.cdp_gen: int = 1
        self.cdp_commands: list[tuple[str, dict[str, Any]]] = []

    def execute_cdp_cmd(self, cmd: str, cmd_args: dict[str, Any] | None = None) -> dict[str, Any]:
        self.cdp_commands.append((str(cmd), dict(cmd_args or {})))
        if cmd == "Browser.close":
            self.pending_port_drops = 1
            self.cdp_gen += 1
        return {}

    def is_port_open(self) -> bool:
        if self.pending_port_drops > 0:
            self.pending_port_drops -= 1
            return False
        return True

    def cdp_version_info(self, _port: int, _host: str, *, timeout: float = 1.5) -> dict[str, str]:
        _ = timeout
        return {"webSocketDebuggerUrl": f"ws://127.0.0.1/devtools/browser/{self.cdp_gen}"}


def _drive_multi_day_sim(
    server: FakeSpaceInvasionServer,
    clock: FakeClock,
    pg_dsn: str,
    tmp_path: Path,
    *,
    sim_hours: float,
    max_ticks: int = 80,
    max_actions_per_tick: int = 10,
    stop_fn: Callable[[FakeSpaceInvasionServer, dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Run commander closed-loop over `sim_hours` virtual time using event-driven clock jumps."""
    driver = _MultiDayFakeDriver(server)
    limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), clock=clock.monotonic, sleeper=clock.sleep)

    def _client_factory(_port: int) -> GameBrowserClient:
        return GameBrowserClient(
            driver,
            detach_on_close=True,
            min_nav_delay=(0.0, 0.0),
            timeout=5.0,
            page_limiter=limiter,
            max_limiter_wait=None,
        )

    start_ts = float(clock.time())
    end_ts = start_ts + float(sim_hours) * 3600.0
    milestones: dict[str, Any] = {
        "boot_dash": None,
        "first_colony_hours": None,
        "planet_cap_hours": None,
        "starbase_hours": None,
        "post_colony_combat_res_ids": [],
        "ticks_run": 0,
    }

    with (
        patch_backend_clocks(clock),
        patch("backend.runtime.bridge.browser_restart.read_cdp_version_info", side_effect=driver.cdp_version_info),
        patch("backend.session._browser_restart.read_cdp_version_info", side_effect=driver.cdp_version_info),
    ):
        bridge = GameApiBridge(
            debug_port=0,
            config_path=None,
            db_path=pg_dsn,
            log_dir=tmp_path / "logs",
            sessions_dir=tmp_path / "sessions",
            page_limiter=limiter,
            executor_max_limiter_wait=None,
            client_factory=_client_factory,
            ensure_session_fn=lambda: None,
        )
        bridge.ctx.live_executor.action_delay_range = (0.0, 0.0)
        bridge.ctx.dry_executor.action_delay_range = (0.0, 0.0)
        # Clear initial post-boot observation probation cleanly so virtual days proceed deterministically.
        clock.advance(605.0)
        server.step_simulation()

        http_server = create_api_server(bridge, host="127.0.0.1", port=0)
        port = int(http_server.server_address[1])
        base_url = f"http://127.0.0.1:{port}"
        srv_thread = threading.Thread(target=http_server.serve_forever, kwargs={"poll_interval": 0.002}, daemon=True)
        srv_thread.start()

        try:
            with patch.object(bridge.ctx, "is_browser_port_open", side_effect=driver.is_port_open):
                boot_resp = requests.get(f"{base_url}/dashboard?refresh=1", timeout=10.0)
                boot_resp.raise_for_status()
                milestones["boot_dash"] = boot_resp.json()

                last_action_count = len(server.action_log)
                last_fleet_count = len(server.launched_fleets)
                next_auto_sweep_ts = 0.0

                def _event_sleep(_dt: float) -> None:
                    nonlocal last_action_count, last_fleet_count, next_auto_sweep_ts
                    wait_deadline = _real_time.monotonic() + 5.0
                    while bridge.ctx.browser_restart.in_progress and _real_time.monotonic() < wait_deadline:
                        _real_time.sleep(0.01)
                    now_t = float(clock.time())
                    tut_raw = server.tutorial or {}
                    tut_scan_hold = bool(
                        tut_raw
                        and not tut_raw.get("can_complete")
                        and any(
                            str(t.get("category") or "").strip().lower() == "milestone"
                            and not t.get("completed")
                            and any(
                                w in str(t.get("description") or "").strip().lower()
                                for w in ("fight", "attack", "combat", "battle", "spy", "espionage")
                            )
                            for t in (tut_raw.get("tasks") or ())
                        )
                    )
                    if (
                        bridge.ctx.strategy_config.allow_galaxy_scan
                        and not tut_scan_hold
                        and not bridge.ctx.sweep_in_progress
                        and now_t >= next_auto_sweep_ts
                    ):
                        sw_res = bridge.run_galaxy_sweep(
                            mode="home",
                            pages=8,
                            delay_range=(0.0, 0.0),
                            automatic=True,
                        )
                        sw_map = sw_res.get("galaxy_sweep") if isinstance(sw_res, dict) else None
                        due_ts = float(sw_map.get("next_home_sweep_due_ts") or 0.0) if isinstance(sw_map, dict) else 0.0
                        next_auto_sweep_ts = max(now_t + 3600.0, due_ts)
                    milestones["ticks_run"] += 1
                    acted = len(server.action_log) > last_action_count or len(server.launched_fleets) > last_fleet_count
                    last_action_count = len(server.action_log)
                    last_fleet_count = len(server.launched_fleets)

                    normal_cnt = sum(
                        1 for p in server.planets.values() if str(p.get("planet_type", "normal")) == "normal"
                    )
                    if normal_cnt >= 2 and milestones["first_colony_hours"] is None:
                        milestones["first_colony_hours"] = round((now_t - start_ts) / 3600.0, 3)
                        milestones["col1_tick"] = milestones["ticks_run"]
                    if (
                        server.planet_limit
                        and normal_cnt >= server.planet_limit
                        and milestones["planet_cap_hours"] is None
                    ):
                        milestones["planet_cap_hours"] = round((now_t - start_ts) / 3600.0, 3)
                    total_s16 = sum(int((p.get("ships") or {}).get("s16", 0)) for p in server.planets.values())
                    if total_s16 >= 1 and milestones["starbase_hours"] is None:
                        milestones["starbase_hours"] = round((now_t - start_ts) / 3600.0, 3)

                    tut_step = int((server.tutorial or {}).get("step", 99)) if server.tutorial else 99
                    if float(server.speedup_factor) <= 1.5:
                        min_step = 7200.0 if tut_step <= 4 else 21600.0
                    elif tut_step <= 4:
                        min_step = 3600.0
                    elif tut_step <= 8:
                        min_step = 5400.0
                    else:
                        min_step = 7200.0

                    nxt_ev = earliest_pending_event_ts(server)
                    if acted:
                        step = min_step
                    elif nxt_ev is not None and nxt_ev > now_t:
                        step = min(14_400.0, max(min_step, (nxt_ev - now_t) + 2.0))
                    else:
                        step = max(min_step, 7_200.0)
                    if now_t + step > end_ts:
                        step = max(0.0, end_ts - now_t)
                    if step > 0.0:
                        clock.advance(step)
                    server.step_simulation()

                # Stop commander loop cleanly when virtual `end_ts` or `max_ticks` is reached.
                opts = CommanderOptions(
                    api_url=base_url,
                    live=True,
                    loop=True,
                    interval=60.0,
                    max_ticks=max_ticks,
                    max_actions=max_actions_per_tick,
                    config=None,
                    log_dir=tmp_path / "cmd_logs",
                )

                orig_sleep = _event_sleep

                def _bounded_sleep(dt: float) -> None:
                    orig_sleep(dt)
                    if stop_fn is not None and stop_fn(server, milestones):
                        raise StopIteration("sim_goal_reached")
                    if float(clock.time()) >= end_ts - 1.0:
                        raise StopIteration("sim_horizon_reached")

                try:
                    rc = run_commander_loop(
                        opts,
                        jitter_fn=lambda _a, _b: 0.0,
                        sleep_fn=_bounded_sleep,
                        monotonic_fn=clock.monotonic,
                    )
                    milestones["rc"] = rc
                except StopIteration:
                    milestones["rc"] = 0

                server.step_simulation()
                jobs_deadline = _real_time.monotonic() + 20.0
                while _real_time.monotonic() < jobs_deadline:
                    pj_resp = requests.get(f"{base_url}/dashboard?refresh=0", timeout=10.0)
                    pj_resp.raise_for_status()
                    pj_body = pj_resp.json().get("planner_jobs") or {}
                    co_st = str((pj_body.get("config_optimizer") or {}).get("status") or "")
                    ai_st = str((pj_body.get("ai_planner") or {}).get("status") or "")
                    if co_st != "running" and ai_st != "running":
                        break
                    _real_time.sleep(0.05)
                fin_resp = requests.get(f"{base_url}/dashboard?refresh=1", timeout=10.0)
                fin_resp.raise_for_status()
                milestones["final_dash"] = fin_resp.json()
                plan_resp = requests.post(
                    f"{base_url}/command",
                    json={"command": "plan", "refresh": False},
                    timeout=10.0,
                )
                plan_resp.raise_for_status()
                milestones["last_plan"] = [
                    {k: a.get(k) for k in ("priority", "kind", "target_name", "reason", "executable_now")}
                    for a in (plan_resp.json().get("actions") or [])[:8]
                ]
                milestones["meta"] = (
                    {
                        "universe_max_galaxies": bridge.ctx.db.load_meta_json("universe_max_galaxies"),
                        "universe_max_systems": bridge.ctx.db.load_meta_json("universe_max_systems"),
                        "program_phase_latched": bridge.ctx.db.load_meta_json("program_phase_latched"),
                    }
                    if bridge.ctx.db is not None
                    else {}
                )
        finally:
            http_server.shutdown()
            http_server.server_close()
            srv_thread.join(timeout=2.0)
            bridge.close()

    milestones["elapsed_sim_hours"] = round((float(clock.time()) - start_ts) / 3600.0, 3)
    milestones["normal_planets"] = sum(
        1 for p in server.planets.values() if str(p.get("planet_type", "normal")) == "normal"
    )
    milestones["total_s16"] = sum(int((p.get("ships") or {}).get("s16", 0)) for p in server.planets.values())
    milestones["researches"] = dict(server.researches)
    milestones["action_log"] = list(server.action_log)
    milestones["launched_fleets"] = list(server.launched_fleets)
    return milestones


def test_cold_start_20x_cold_to_expansion_e2e(pg_dsn: str, tmp_path: Path) -> None:
    """20x Day-0 1-planet, 0-ship account clears tutorial, colonizes >=300f worlds, and avoids pre-cap hull traps."""
    t0_wall = _real_time.monotonic()
    start_dt = datetime(2026, 12, 10, 14, 0, 0, tzinfo=timezone.utc).timestamp()
    clock = FakeClock(initial=start_dt)
    server = _make_cold_start_server(
        clock,
        universe_id=99,
        speedup_factor=20.0,
        planet_limit=11,
        max_systems=250,
        yellow_loot=35_000,
    )
    res = _drive_multi_day_sim(
        server,
        clock,
        pg_dsn,
        tmp_path,
        sim_hours=72.0,
        max_ticks=45,
        max_actions_per_tick=8,
        stop_fn=lambda srv, ms: (
            ms.get("col1_tick") is not None
            and ms["ticks_run"] >= int(ms["col1_tick"]) + 3
            and sum(1 for p in srv.planets.values() if str(p.get("planet_type", "normal")) == "normal") >= 2
        ),
    )
    wall_s = round(_real_time.monotonic() - t0_wall, 2)

    assert res["rc"] == 0, f"Commander exited non-zero ({res}) after {wall_s}s"
    boot_dash = res["boot_dash"]
    assert boot_dash["config"]["autonomy_profile"] == "autonomous"
    assert boot_dash["effective_planner_mode"] == "priority"
    assert boot_dash["live_ai_unlocked"] is False
    assert boot_dash["config"]["payback_window_days"] == pytest.approx(14.0)

    # Checkpoint 1: tutorial progression, newbie hygiene, Colony #1 within 48h, >=3 planets, >=300 fields only.
    actions_seen = [a["action"] for a in res["action_log"]]
    hw = server.planets[12476]
    act_cnts = dict(Counter(actions_seen))
    assert "claim_tutorial" in actions_seen, f"Expected tutorial progress ({wall_s}s): {actions_seen[:30]}"
    assert res["first_colony_hours"] is not None and res["first_colony_hours"] <= 48.0, (
        f"Expected Colony #1 within 2.0d on 20x (wall={wall_s}s, sim_h={res['elapsed_sim_hours']}, "
        f"ticks={res['ticks_run']}, planets={res['normal_planets']}, researches={res['researches']}, "
        f"hw_blds={hw['buildings']}, hw_ships={hw['ships']}, acts={act_cnts}, last_plan={res.get('last_plan')})"
    )
    assert res["normal_planets"] >= 2, (
        f"Expected Colony #1+ expansion >= 2 planets (got {res['normal_planets']}, wall={wall_s}s)"
    )
    for col in server.colonized_planets_history:
        assert int(col["fields_max"]) >= 300, f"Undersized colony kept: {col}"

    # Checkpoint 2: no combat-hull prerequisite or bomber/cruiser build leak before planet cap.
    early_post_col_rids = [
        a["rid"] for a in res["action_log"] if a["action"] == "research" and a["rid"] in (5, 8, 9, 10, 11, 12)
    ]
    assert not early_post_col_rids, (
        f"Pre-cap AUTONOMOUS_SHIPYARD_TARGETS research trap triggered combat-ship prereqs {early_post_col_rids}"
    )


def test_cold_start_20x_cap_to_starbase_and_ai_unlock_e2e(pg_dsn: str, tmp_path: Path) -> None:
    """20x 10/11-planet checkpoint reaches planet cap, unlocks AI, builds Starbase (s16), and switches 14d->30d."""
    t0_wall = _real_time.monotonic()
    start_dt = datetime(2026, 12, 15, 14, 0, 0, tzinfo=timezone.utc).timestamp()
    clock = FakeClock(initial=start_dt)
    server = _make_20x_pre_cap_starbase_server(clock, universe_id=99, planet_limit=11, max_systems=250)
    res = _drive_multi_day_sim(
        server,
        clock,
        pg_dsn,
        tmp_path,
        sim_hours=96.0,
        max_ticks=22,
        max_actions_per_tick=6,
        stop_fn=lambda srv, _ms: (
            sum(1 for p in srv.planets.values() if str(p.get("planet_type", "normal")) == "normal") >= 11
            and sum(int((p.get("ships") or {}).get("s16", 0)) for p in srv.planets.values()) >= 1
        ),
    )
    wall_s = round(_real_time.monotonic() - t0_wall, 2)

    assert res["rc"] == 0, f"Starbase stage exited non-zero after {wall_s}s"
    assert res["normal_planets"] == 11, (
        f"Expected expansion from 10 to 11 planets (got {res['normal_planets']}, wall={wall_s}s, "
        f"last_plan={res.get('last_plan')})"
    )
    assert int(res["researches"].get("r15", 0)) >= 2, (
        f"Expected Black hole research r15 >= 2 (got {res['researches']}, last_plan={res.get('last_plan')})"
    )
    assert res["total_s16"] >= 1, (
        f"Expected >= 1 Imperial starbase (s16) built (wall={wall_s}s, b9={server.planets[12476]['buildings'].get('b9')}, "
        f"res={res['researches']}, last_plan={res.get('last_plan')})"
    )
    fin_dash = res["final_dash"]
    assert fin_dash["live_ai_unlocked"] is True, f"Expected live_ai_unlocked=True at {fin_dash}"
    assert fin_dash["effective_planner_mode"] == "ai_planner"
    assert fin_dash["config"]["payback_window_days"] == pytest.approx(30.0), (
        f"Expected payback_window_days 14 -> 30 upon Starbase unlock (got {fin_dash['config']['payback_window_days']})"
    )


def test_cold_start_1x_7day_precolony_and_scaling_gates_e2e(pg_dsn: str, tmp_path: Path) -> None:
    """7-day 1x companion + 14-planet latch / non-400 systems / Day-1 priors / night window / deadline checks."""
    t0_wall = _real_time.monotonic()
    start_dt = datetime(2026, 12, 1, 1, 30, 0, tzinfo=timezone.utc).timestamp()
    clock = FakeClock(initial=start_dt)
    server = _make_cold_start_server(
        clock,
        universe_id=77,
        speedup_factor=1.0,
        planet_limit=14,
        max_systems=250,
        yellow_loot=15_000,
    )
    res = _drive_multi_day_sim(server, clock, pg_dsn, tmp_path, sim_hours=168.0, max_ticks=30)
    wall_s = round(_real_time.monotonic() - t0_wall, 2)

    assert res["rc"] == 0, f"1x commander exited non-zero after {wall_s}s"
    fin_dash = res["final_dash"]
    cfg = fin_dash["config"]
    hw_blds = server.planets[12476]["buildings"]
    actions_seen = res["action_log"]

    # Check 1: U31 transmitter hold deadline is cleared by default.
    assert cfg["transmitter_hold_deadline_utc"] == "", (
        f"Stale U31 default transmitter_hold_deadline_utc active on fresh DB: {cfg['transmitter_hold_deadline_utc']!r}"
    )
    # Check 2: 1x must NOT push 20x U31 opening table locks (`b7=6, b8=4, b10=4`).
    assert int(hw_blds.get("b10", 0)) < 4 and int(hw_blds.get("b7", 0)) < 6, (
        f"Opening table incorrectly pushed 20x U31 milestones on 1x (hw={hw_blds})"
    )
    # Check 3: universe max_systems must persist into meta alongside max_galaxies.
    meta = res.get("meta") or {}
    assert str(meta.get("universe_max_systems") or "") == "250", (
        f"Expected universe_max_systems='250' persisted in meta, got keys={sorted(meta.keys())}"
    )
    # Check 4: 14-planet universe must NOT be clamped to 11 by program_gate_planet_limit or planner_status.
    assert fin_dash["planner_status"]["max_planets"] == 14, (
        f"Expected planner_status max_planets=14, got {fin_dash['planner_status']}"
    )
    assert (
        program_gate_planet_limit(
            GameState(
                universe_id=77,
                user_id=1,
                nickname="newcmd",
                timestamp=start_dt,
                planets=(),
                raid_stats={"universe_status": {"planet_limit": 14}},
            ),
            StrategyConfig(max_planets=11, planet_limit_from_universe=True),
        )
        == 14
    ), "program_gate_planet_limit clamped universe planet_limit=14 to cfg.max_planets=11"
    # Check 5: Night save window derives from operator_quiet_hours_utc (`23:00-06:00` fallback only when unset).
    assert effective_night_save_windows("04:00-11:00") == ("04:00-11:00",), (
        f"Unexpected forced 23:00-06:00 union when operator_quiet_hours_utc='04:00-11:00': "
        f"{effective_night_save_windows('04:00-11:00')}"
    )
    assert effective_night_save_windows("") == ("23:00-06:00",)
    # Check 6: Cold Day-1 telemetry priors do not apply mature U31 150k night price / 10.9M unspied prior.
    _enabled, cold_night_price, _is_n = resolve_recycle_galaxy_hit_price_res(
        StrategyConfig(operator_quiet_hours_utc="01:00-07:00"),
        now_ts=start_dt,
        state_or_stats={"speedup_factor": 1.0},
    )
    assert cold_night_price < 50_000.0, f"Cold Day-1 night hit price kept mature U31 150k prior: {cold_night_price}"
    sweep_cold = evaluate_sweep_view_price_cadence({"speedup_factor": 1.0}, StrategyConfig())
    assert int(sweep_cold["expected_new_loot_res"]) < 1_000_000, (
        f"Cold sweep expected_new_loot kept mature U31 5M prior: {sweep_cold}"
    )
    spacia_prior, _yellow_prior = compute_unspied_loot_priors([], plunder_percent=50)
    assert spacia_prior < 2_000_000, f"Cold unspied Spacia prior kept mature U31 10.9M prior: {spacia_prior}"
    # Check 7: 1x 7-day progression reaches starter development without 20x opening lock stall.
    assert int(hw_blds.get("b1", 0)) >= 4 and "claim_tutorial" in [a["action"] for a in actions_seen], (
        f"Expected 1x starter progression within 7d (hw={hw_blds}, wall={wall_s}s)"
    )
