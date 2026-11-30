"""Unit and PostgreSQL integration tests for the 3-Mode Galaxy Scanner & Bonus 16-Slot Preflight."""

from __future__ import annotations

import json
from pathlib import Path

from backend.combat.scanner import (
    build_home_galaxy_sweep_targets,
    build_universe_serpentine_targets,
    resolve_home_galaxy,
    select_strategic_spacia_sectors,
    serpentine_coord_at,
    serpentine_index_of,
)
from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    TutorialStatus,
    TutorialTask,
)
from backend.parsing.models import GalaxySlot
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge import GameApiBridge
from backend.session.executor import ExecutionResult


def _make_planet(pid: int, name: str, coords: str, *, ships: dict[str, int] | None = None) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=30,
        fields_used=40,
        fields_max=320,
        resources=Resources(50_000, 40_000, 30_000, 20_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(500, 200),
        buildings={"b1": 18, "b2": 14, "b3": 16, "b4": 12, "b5": 16, "b9": 6, "b10": 4},
        ships=ships if ships is not None else {"s1": 25, "s2": 10, "s10": 8, "s11": 5},
    )


def _render_2d_galaxy_html(galaxy: int, system: int, planets_json: dict[str, dict[str, object]]) -> str:
    full_planets: dict[str, dict[str, object]] = {
        str(pos): {
            "pla": pos,
            "uid": 0,
            "name": "",
            "uname": "",
            "temperature": 25,
            "colonize": [130, 320, 0],
        }
        for pos in range(1, 17)
    }
    full_planets.update(planets_json)
    payload = json.dumps({"position": {"galaxy": galaxy, "system": system}, "planets": full_planets})
    return f'<html><body><textarea id="json-element">{payload}</textarea></body></html>'


def test_home_sweep_targets_and_resolve_home_galaxy() -> None:
    p_remote = _make_planet(202, "Outpost", "05:120:08")
    p_home = _make_planet(101, "Homeworld", "02:380:12")
    st = GameState(
        universe_id=31,
        user_id=7,
        nickname="cmdr",
        timestamp=1_760_000_000.0,
        planets=(p_remote, p_home),
        active_planet_id=202,
    )
    assert resolve_home_galaxy(st) == 2

    targets = build_home_galaxy_sweep_targets(2)
    assert len(targets) == 400
    assert targets[0] == (2, 1)
    assert targets[-1] == (2, 400)
    assert all(g == 2 for g, _ in targets)
    assert [s for _, s in targets] == list(range(1, 401))


def test_universe_serpentine_pure_arrow_sequence_5600_pages() -> None:
    seq = build_universe_serpentine_targets(start_galaxy=1, start_system=1, max_galaxies=14, systems_per_galaxy=400)
    assert len(seq) == 5600
    assert len(set(seq)) == 5600
    assert seq[0] == (1, 1)
    assert seq[399] == (1, 400)
    assert seq[400] == (2, 400)
    assert seq[799] == (2, 1)
    assert seq[800] == (3, 1)
    assert seq[-1] == (14, 1)

    for idx in (0, 1, 399, 400, 799, 800, 2799, 5599):
        g, s = seq[idx]
        assert serpentine_index_of(g, s) == idx
        assert serpentine_coord_at(idx) == (g, s)

    # Every single one of the 5,599 transitions must be a 1-click system arrow OR 1-click galaxy arrow
    for (g1, s1), (g2, s2) in zip(seq, seq[1:]):
        same_gal_arrow = g1 == g2 and abs(s2 - s1) == 1
        adj_gal_arrow = s1 == s2 and (g2 - g1) == 1 and s1 in (1, 400)
        assert same_gal_arrow or adj_gal_arrow, f"Non-arrow step {(g1, s1)} -> {(g2, s2)}"


def test_strategic_spacia_selection_budget_staleness_and_home_exclusion() -> None:
    now = 1_760_000_000.0
    intel = {
        "sectors": {
            "02:100": {"galaxy": 2, "system": 100, "spacia_count": 6, "last_scanned_ts": now - 9000.0},  # home excluded
            "03:050": {"galaxy": 3, "system": 50, "spacia_count": 1, "last_scanned_ts": now - 9000.0},  # < min_spacia
            "03:060": {"galaxy": 3, "system": 60, "spacia_count": 4, "last_scanned_ts": now - 1200.0},  # too fresh
            "03:080": {"galaxy": 3, "system": 80, "spacia_count": 4, "last_scanned_ts": now - 7200.0},  # score 8.0
            "04:200": {"galaxy": 4, "system": 200, "spacia_count": 3, "last_scanned_ts": now - 10800.0},  # score 9.0
            "05:010": {"galaxy": 5, "system": 10, "spacia_count": 2, "last_scanned_ts": now - 3700.0},  # score 2.06
        }
    }
    plan = select_strategic_spacia_sectors(
        home_galaxy=2,
        sector_intel=intel,
        budget=2,
        min_interval_seconds=3600.0,
        min_spacia=2,
        smooth_walk=False,
        now_ts=now,
    )
    assert plan["eligible_count"] == 4  # 03:060, 03:080, 04:200, 05:010
    assert plan["due_count"] == 3  # 04:200, 03:080, 05:010
    picked = [it["sector"] for it in plan["selected_sectors"]]
    assert picked == ["04:200", "03:080"]


def test_commander_retires_regular_spiral_scan_while_preserving_tutorial_bootstrap() -> None:
    p_home = _make_planet(101, "Homeworld", "02:380:12", ships={"s1": 15, "s8": 1, "s10": 5})
    cfg = StrategyConfig(allow_galaxy_scan=True, allow_colonize=True, allow_raids=True, max_planets=11)
    normal_state = GameState(
        universe_id=31,
        user_id=7,
        nickname="cmdr",
        timestamp=1_760_000_000.0,
        planets=(p_home,),
        active_planet_id=101,
    )
    actions_normal = plan_actions(normal_state, config=cfg, scanned_systems={}, now_ts=1_760_000_000.0)
    assert all(a.kind != "SCAN_GALAXY" for a in actions_normal)

    tut_state = GameState(
        universe_id=31,
        user_id=7,
        nickname="cmdr",
        timestamp=1_760_000_000.0,
        planets=(p_home,),
        active_planet_id=101,
        tutorial=TutorialStatus(
            step=8,
            total_steps=11,
            can_complete=False,
            tasks=(
                TutorialTask(
                    building_name="",
                    description="Spy an inactive planet 0 / 1",
                    current=0,
                    target=1,
                    category="milestone",
                ),
            ),
        ),
    )
    actions_tut = plan_actions(tut_state, config=cfg, scanned_systems={}, now_ts=1_760_000_000.0)
    assert any(a.kind == "SCAN_GALAXY" for a in actions_tut)


def test_bridge_three_modes_universe_resume_reset_and_strategic_queue(pg_dsn: str, tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(
        StrategyConfig(
            allow_galaxy_scan=True,
            galaxy_scan_block_other_actions=True,
            home_galaxy_sweeps_per_day=3,
            home_galaxy_min_page_delay_seconds=0.0,
            strategic_sweep_budget=10,
            strategic_sweep_min_interval_minutes=60,
            strategic_sweep_min_spacia=2,
            targeted_spacia_max_galaxy_delta=13,
        ),
        cfg_path,
    )
    visited: list[tuple[int, int]] = []
    factory_opens: list[int] = []

    class _FakeSweepClient:
        last_galaxy_nav_method = "arrow"
        last_galaxy_max_galaxies = 14

        def __enter__(self) -> _FakeSweepClient:
            factory_opens.append(1)
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def ensure_in_game(self, priority: str = "normal") -> None:
            return None

        def step_galaxy_system(
            self,
            *,
            galaxy: int,
            system: int,
            pace: bool = False,
            priority: str = "normal",
            max_arrow_distance: int = 5,
            on_intermediate_page: object = None,
        ) -> tuple[str, int, int]:
            _ = (pace, priority, max_arrow_distance, on_intermediate_page)
            visited.append((int(galaxy), int(system)))
            html = _render_2d_galaxy_html(
                int(galaxy),
                int(system),
                {"1": {"pla": 1, "uid": 2, "name": "Spacia Planet", "uname": "Spacia"}},
            )
            return html, int(galaxy), int(system)

    bridge = GameApiBridge(
        debug_port=9222,
        config_path=cfg_path,
        db_path=pg_dsn,
        log_dir=None,
        client_factory=lambda _port: _FakeSweepClient(),
        ensure_session_fn=lambda: None,
    )
    try:
        p_home = _make_planet(101, "Homeworld", "02:200:08")
        bridge.ctx.last_state = GameState(31, 7, "cmdr", 1_760_000_000.0, (p_home,), active_planet_id=101)
        assert bridge.ctx.db is not None

        # Seed out-of-galaxy Spacia sectors in G3 & G4 (stale by 2 hours)
        old_ts = 1_760_000_000.0 - 7200.0
        for g_seed, s_seed in ((3, 40), (4, 15)):
            slots_seed = [
                GalaxySlot(
                    coords=f"{g_seed:02d}:{s_seed:03d}:0{pos}",
                    position=pos,
                    name="Spacia Planet",
                    owner="Spacia",
                    status_color="yellow",
                    is_spacia=True,
                )
                for pos in (1, 2, 3)
            ]
            bridge.ctx.db.record_galaxy_scan(g_seed, s_seed, slots_seed, ts=old_ts)
            bridge.ctx.db.record_galaxy_slots(slots_seed, ts=old_ts)

        # 1. Strategic queue preview on scanned_sectors
        sec_resp = bridge.handle_command({"command": "scanned_sectors", "queue_mode": "strategic"})
        assert sec_resp["ok"] is True
        assert sec_resp["summary"]["home_galaxy"] == 2
        assert sec_resp["summary"]["strategic_due_count"] == 2
        assert {q["sector"] for q in sec_resp["scan_queue"]} == {"03:040", "04:015"}

        # 2. Run Type 2 Strategic Sweep -> visits only the 2 due out-of-galaxy Spacia sectors
        visited.clear()
        res_strat = bridge.run_galaxy_sweep(mode="strategic", delay_range=(0.0, 0.0), manual=True)
        assert res_strat["executed"] is True
        assert res_strat["pages_scanned"] == 2
        assert set(visited) == {(3, 40), (4, 15)}
        assert res_strat["galaxy_sweep"]["last_strategic_sweep_ts"] > 0.0

        # Immediately running Type 2 again finds 0 due sectors (per-sector 60m cooldown enforced!)
        visited.clear()
        res_strat_cool = bridge.run_galaxy_sweep(mode="strategic", delay_range=(0.0, 0.0), manual=True)
        assert res_strat_cool["executed"] is False
        assert res_strat_cool["pages_scanned"] == 0
        assert visited == []

        # 3. Run Type 1 Home Sweep (5 pages slice) -> sweeps G2 sequentially from 1..5 using a SINGLE attached client!
        visited.clear()
        factory_opens.clear()
        res_home = bridge.run_galaxy_sweep(mode="home", pages=5, manual=True)
        assert res_home["executed"] is True
        assert visited == [(2, 1), (2, 2), (2, 3), (2, 4), (2, 5)]
        assert len(factory_opens) == 1
        assert res_home["click_delay_seconds"] == 0.0
        sw_home = res_home["galaxy_sweep"]
        assert abs((sw_home["next_home_sweep_due_ts"] - sw_home["last_sweep_started_ts"]) - 28800.0) < 5.0

        # 4. Run Type 3 Full Universe Scan across G1->G2 boundary (start 01:399, 4 pages -> 01:399, 01:400, 02:400, 02:399)
        bridge.handle_command(
            {"command": "galaxy_sweep", "action": "reset", "mode": "universe", "galaxy": 1, "system": 399}
        )
        visited.clear()
        res_uni1 = bridge.run_galaxy_sweep(mode="universe", pages=4, delay_range=(0.0, 0.0), manual=True)
        assert res_uni1["executed"] is True
        assert visited == [(1, 399), (1, 400), (2, 400), (2, 399)]
        sw_u1 = res_uni1["galaxy_sweep"]
        assert (sw_u1["universe_cursor_galaxy"], sw_u1["universe_cursor_system"]) == (2, 398)
        assert sw_u1["universe_pages_done"] == 402

        # Resume Type 3 without explicit coords -> picks up at (2, 398) going backward!
        visited.clear()
        res_uni2 = bridge.run_galaxy_sweep(mode="universe", pages=2, delay_range=(0.0, 0.0), manual=True)
        assert visited == [(2, 398), (2, 397)]
        assert res_uni2["galaxy_sweep"]["universe_pages_done"] == 404

        # Reset Universe cursor back to 01:001 -> 0 / 5,600
        rst = bridge.handle_command({"command": "galaxy_sweep", "action": "reset", "mode": "universe"})
        assert rst["galaxy_sweep"]["universe_cursor_galaxy"] == 1
        assert rst["galaxy_sweep"]["universe_cursor_system"] == 1
        assert rst["galaxy_sweep"]["universe_pages_done"] == 0
    finally:
        bridge.close()


def test_bonus_preflight_refreshes_all_16_slots_and_aborts_on_owner_or_protection_change(
    pg_dsn: str, tmp_path: Path
) -> None:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(allow_raids=True, allow_pvp_in_az=False), cfg_path)
    p_home = _make_planet(101, "Homeworld", "02:380:12")
    st = GameState(31, 7, "cmdr", 1_760_000_000.0, (p_home,), active_planet_id=101)

    live_system_planets: dict[str, dict[str, object]] = {
        "4": {"pla": 4, "uid": 99, "name": "SharkColony", "uname": "ActiveShark", "vacation": 0},
        "9": {
            "pla": 9,
            "uid": 2,
            "name": "Spacia Hub",
            "uname": "Spacia",
            "rubblefield1": [15000, 10000, 5000, 2000, 1],
        },
    }

    class _FakeLiveClient:
        def __init__(self) -> None:
            self.open_calls: list[tuple[int, int]] = []

        def __enter__(self) -> _FakeLiveClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def open_galaxy(
            self, *, galaxy: int | None = None, system: int | None = None, priority: str = "interactive"
        ) -> str:
            _ = priority
            self.open_calls.append((int(galaxy or 1), int(system or 1)))
            return _render_2d_galaxy_html(int(galaxy or 1), int(system or 1), live_system_planets)

        def read_full_snapshot(self, *args: object, **kwargs: object) -> GameState:
            _ = (args, kwargs)
            return st

    dispatched: list[PlannedAction] = []

    class _FakeExec:
        last_observed_active_planet_id = 101
        last_observed_active_planet_confirmed = True

        def execute_action(
            self,
            client: object,
            state: GameState,
            action: PlannedAction,
            active_planet_confirmed: bool | None = None,
        ) -> ExecutionResult:
            _ = (client, state, active_planet_confirmed)
            dispatched.append(action)
            return ExecutionResult(action=action, executed=True, dry_run=False, message="Dispatched")

    fake_client = _FakeLiveClient()
    bridge = GameApiBridge(
        debug_port=9222,
        config_path=cfg_path,
        db_path=pg_dsn,
        log_dir=None,
        client_factory=lambda _port: fake_client,
        ensure_session_fn=lambda: None,
    )
    try:
        assert bridge.ctx.db is not None
        bridge.ctx.last_state = st
        bridge.ctx.live_executor = _FakeExec()  # type: ignore[assignment]
        bridge.ctx.db.record_galaxy_slots(
            [
                GalaxySlot(
                    coords="03:120:04",
                    position=4,
                    name="OldIdle",
                    owner="SleepyIdle",
                    status_color="yellow",
                )
            ],
            ts=100.0,
        )

        # 1. Cached owner was SleepyIdle, but live galaxy has ActiveShark -> ATTACK aborts & refreshes ALL 16 slots!
        atk_owner_changed = PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=101,
            planet_coords=p_home.coords,
            target_id=1,
            target_level=10,
            target_name="Raid -> 03:120:04",
            reason="Raid cached inactive",
            executable_now=True,
        )
        res_abort = bridge.execution.execute_and_summarize("step", fake_client, st, atk_owner_changed, dry_run=False)
        assert res_abort["executed"] is False
        assert "owner change" in str(res_abort["message"]).lower()
        assert len(dispatched) == 0

        # Verify ALL 16 slots of 03:120 were persisted (including neighbor 03:120:09 Spacia + debris & 14 free slots!)
        slots_db = bridge.ctx.db.get_galaxy_slots(galaxy=3, system=120, limit=20)
        assert len(slots_db) == 16
        slot_9 = next(r for r in slots_db if r["position"] == 9)
        assert slot_9["is_spacia"] is True
        assert slot_9["has_debris"] is True
        assert bridge.ctx.galaxy_debris_amounts["03:120:09"]["pig_iron"] == 15000

        # 2. Target enters vacation mode (blue) -> explicit 2D SPY (spy_via_galaxy_bar=True) aborts before fleet UI
        bridge.handle_command({"command": "update_config", "config": {"spy_via_galaxy_bar": True}})
        live_system_planets["4"] = {"pla": 4, "uid": 99, "name": "SharkColony", "uname": "ActiveShark", "vacation": 1}
        spy_vac = PlannedAction(
            priority="P2",
            kind="SPY",
            planet_id=101,
            planet_coords=p_home.coords,
            target_id=10,
            target_level=1,
            target_name="03:120:04",
            reason="Refresh intel",
            executable_now=True,
        )
        res_vac = bridge.execution.execute_and_summarize("step", fake_client, st, spy_vac, dry_run=False)
        assert res_vac["executed"] is False
        assert "protected" in str(res_vac["message"]).lower()
        assert len(dispatched) == 0

        # 3. Valid Spacia target 03:120:09 -> preflight confirms & dispatches cleanly
        atk_spacia = PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=101,
            planet_coords=p_home.coords,
            target_id=1,
            target_level=10,
            target_name="Raid -> 03:120:09",
            reason="Farm Spacia",
            executable_now=True,
        )
        res_ok = bridge.execution.execute_and_summarize("step", fake_client, st, atk_spacia, dry_run=False)
        assert res_ok["executed"] is True
        assert len(dispatched) == 1
    finally:
        bridge.close()


def test_home_galaxy_sweep_runs_in_blocks_of_x_with_interval_y_minutes(pg_dsn: str, tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(
        StrategyConfig(
            allow_galaxy_scan=False,
            galaxy_scan_block_other_actions=True,
            home_galaxy_sweeps_per_day=2,
            home_galaxy_block_size=150,
            home_galaxy_block_interval_minutes=5.0,
            home_galaxy_min_page_delay_seconds=0.0,
        ),
        cfg_path,
    )
    visited: list[tuple[int, int]] = []

    class _BlockClient:
        last_galaxy_nav_method = "arrow"
        last_galaxy_max_galaxies = 14

        def __enter__(self) -> _BlockClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def ensure_in_game(self, priority: str = "normal") -> None:
            return None

        def step_galaxy_system(
            self,
            *,
            galaxy: int,
            system: int,
            pace: bool = False,
            priority: str = "normal",
            max_arrow_distance: int = 5,
            on_intermediate_page: object = None,
        ) -> tuple[str, int, int]:
            _ = (pace, priority, max_arrow_distance, on_intermediate_page)
            visited.append((int(galaxy), int(system)))
            return _render_2d_galaxy_html(int(galaxy), int(system), {}), int(galaxy), int(system)

    bridge = GameApiBridge(
        debug_port=9222,
        config_path=cfg_path,
        db_path=pg_dsn,
        log_dir=None,
        client_factory=lambda _port: _BlockClient(),
        ensure_session_fn=lambda: None,
    )
    try:
        p_home = _make_planet(101, "Homeworld", "02:200:08")
        bridge.ctx.last_state = GameState(31, 7, "cmdr", 1_760_000_000.0, (p_home,), active_planet_id=101)

        # Block 1: scans 150 systems (02:001 .. 02:150), pauses for 5 min (300s), keeps home_manual_active=True
        res1 = bridge.run_galaxy_sweep(mode="home", manual=True)
        assert res1["pages_scanned"] == 150
        assert visited[0] == (2, 1) and visited[-1] == (2, 150)
        sw1 = res1["galaxy_sweep"]
        assert sw1["home_cursor_system"] == 151
        assert sw1["home_pages_done"] == 150
        assert sw1["home_manual_active"] is True
        assert abs((sw1["next_home_sweep_due_ts"] - sw1["last_sweep_completed_ts"]) - 300.0) < 2.0

        # Block 2: resumes at 02:151 .. 02:300 (150 systems)
        visited.clear()
        res2 = bridge.run_galaxy_sweep(mode="home", manual=True)
        assert res2["pages_scanned"] == 150
        assert visited[0] == (2, 151) and visited[-1] == (2, 300)
        sw2 = res2["galaxy_sweep"]
        assert sw2["home_cursor_system"] == 301
        assert sw2["home_pages_done"] == 300
        assert sw2["home_manual_active"] is True

        # Block 3: scans final 100 systems (02:301 .. 02:400) -> completes 400-system cycle & resets cursor to 1
        visited.clear()
        res3 = bridge.run_galaxy_sweep(mode="home", manual=True)
        assert res3["pages_scanned"] == 100
        assert visited[0] == (2, 301) and visited[-1] == (2, 400)
        sw3 = res3["galaxy_sweep"]
        assert sw3["home_cursor_system"] == 1
        assert sw3["home_pages_done"] == 0
        assert sw3["home_manual_active"] is False
        assert sw3["last_home_sweep_ts"] > 0.0
        assert (sw3["next_home_sweep_due_ts"] - sw3["last_home_sweep_ts"]) > 40_000.0

        # Verify Stop cancels a pending manual cycle while resting between blocks
        bridge.run_galaxy_sweep(mode="home", manual=True)
        stop_res = bridge.handle_command({"command": "galaxy_sweep", "action": "stop"})
        assert stop_res["stopped"] is True
        assert stop_res["galaxy_sweep"]["home_manual_active"] is False
    finally:
        bridge.close()
