"""PostgreSQL + runtime bridge integration tests for Phase-0 safety & Stage-0 inactive refresh."""

from __future__ import annotations

from dataclasses import replace
import json
import time
from pathlib import Path

from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.page_purpose import PAGE_LEDGER, current_page_purpose, note_galaxy_views, note_page_views
from backend.core.target_blocks import is_attack_zone_reason
from backend.db.models import SpyReportRecord
from backend.db.queries import (
    query_inactive_refresh_pages_24h,
    query_stage0_inactive_systems,
    query_target_spy_intel_flags,
)
from backend.db.store import DatabaseStore
from backend.parsing.models import GalaxySlot, SpyReport
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._helpers import SERVER_BOOT_ID
from backend.runtime.bridge._sweep_need import has_overdue_auto_sweep_locked
from backend.runtime.bridge._sweep_stage0 import query_stage0_inactive_refresh_plan_for_ctx
from backend.runtime.bridge.galaxy_sweep import run_galaxy_sweep_worker_loop
from backend.session.executor import ExecutionResult


def _planet(
    pid: int,
    coords: str,
    *,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Colony{pid}",
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=60,
        fields_max=320,
        resources=Resources(50_000, 40_000, 30_000, 100_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(5_000, 2_000),
        buildings={"b1": 20, "b2": 15, "b3": 18, "b4": 14, "b5": 18, "b9": 8, "b10": 8},
        ships=ships if ships is not None else {"s3": 40, "s10": 15},
    )


def _galaxy_html(galaxy: int, system: int, planets_json: dict[str, dict[str, object]]) -> str:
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


def test_yellow_az_block_72h_persists_until_slot_change_or_free(pg_dsn: str, tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(allow_raids=True, allow_pvp_in_az=False), cfg_path)
    p_home = _planet(101, "02:380:12")
    st = GameState(31, 7, "cmdr", time.time(), (p_home,), active_planet_id=101, researches={"r1": 10, "r5": 14})

    class _AZFakeExec:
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
            return ExecutionResult(
                executed=False,
                dry_run=False,
                action=action,
                message="SPY blocked: This player is outside your attack zone.",
                target_cooldown_seconds=3600.0,
                target_block_reason="This player is outside your attack zone.",
                target_is_bash_block=False,
            )

    class _DummyClient:
        def __enter__(self) -> _DummyClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def open_galaxy(
            self, *, galaxy: int | None = None, system: int | None = None, priority: str = "interactive"
        ) -> str:
            _ = priority
            g, s = int(galaxy or 2), int(system or 121)
            return _galaxy_html(
                g,
                s,
                {
                    "3": {"pla": 3, "uid": 501, "name": "Icebox", "uname": "Frostedshot", "inactive": 1},
                    "4": {"pla": 4, "uid": 501, "name": "Icebox2", "uname": "Frostedshot", "inactive": 1},
                },
            )

        def read_full_snapshot(self, *args: object, **kwargs: object) -> GameState:
            _ = (args, kwargs)
            return st

    bridge = GameApiBridge(
        debug_port=9222,
        config_path=cfg_path,
        db_path=pg_dsn,
        log_dir=None,
        client_factory=lambda _p: _DummyClient(),
        ensure_session_fn=lambda: None,
    )
    try:
        assert bridge.ctx.db is not None
        bridge.ctx.last_state = st
        bridge.ctx.live_executor = _AZFakeExec()  # type: ignore[assignment]
        t0 = time.time() - 10.0
        bridge.ctx.db.record_galaxy_slots(
            [
                GalaxySlot(
                    coords="02:121:03",
                    position=3,
                    name="Icebox",
                    owner="Frostedshot",
                    status_color="yellow",
                ),
                GalaxySlot(
                    coords="02:121:04",
                    position=4,
                    name="Icebox2",
                    owner="Frostedshot",
                    status_color="yellow",
                ),
            ],
            ts=t0,
        )
        bridge.state_cache.refresh_raid_targets_locked(limit=100, state_override=st)

        spy_03 = PlannedAction(
            priority="P2",
            kind="SPY",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=10,
            target_level=1,
            target_name="02:121:03",
            reason="Inactive intel",
            executable_now=True,
        )
        res_az = bridge.execution.execute_and_summarize("step", _DummyClient(), st, spy_03, dry_run=False)
        assert res_az["executed"] is False

        # Yellow target outside attack zone must get 72h backoff in DB and bridge memory.
        now_after = time.time()
        rows = {r["coords"]: r for r in bridge.ctx.db.get_spy_targets(limit=100)}
        blk_03 = rows["02:121:03"]
        assert float(blk_03["blocked_until_ts"]) - now_after > 71.0 * 3600.0
        assert is_attack_zone_reason(str(blk_03["block_reason"]))
        assert bridge.ctx.target_blocks["02:121:03"][0] - now_after > 71.0 * 3600.0

        # Also block 02:121:04 with AZ reason.
        bridge.ctx.db.record_target_block(
            "02:121:04",
            blocked_until_ts=now_after + 72.0 * 3600.0,
            reason="This player is outside your attack zone.",
            is_bash=False,
            ts=now_after - 1.0,
        )
        bridge.ctx.target_blocks["02:121:04"] = (now_after + 72.0 * 3600.0, "This player is outside your attack zone.")

        # Ensure scan timestamp advances past block write timestamp.
        time.sleep(0.02)

        # Unchanged scan must keep the 72h AZ block intact on 02:121:03.
        bridge.intel_sync.persist_galaxy_slots(
            [
                GalaxySlot(
                    coords="02:121:03",
                    position=3,
                    name="Icebox",
                    owner="Frostedshot",
                    status_color="yellow",
                ),
            ],
            refresh_targets=True,
        )
        rows_same = {r["coords"]: r for r in bridge.ctx.db.get_spy_targets(limit=100)}
        assert float(rows_same["02:121:03"]["blocked_until_ts"]) - time.time() > 70.0 * 3600.0
        assert "02:121:03" in bridge.ctx.target_blocks

        # Slot change (woke up active or different owner) clears AZ block on 02:121:03,
        # and slot becoming free clears AZ block on 02:121:04.
        time.sleep(0.02)
        bridge.intel_sync.persist_galaxy_slots(
            [
                GalaxySlot(
                    coords="02:121:03",
                    position=3,
                    name="Icebox",
                    owner="Frostedshot",
                    status_color="active",
                ),
                GalaxySlot(
                    coords="02:121:04",
                    position=4,
                    name="",
                    owner="",
                    status_color="free",
                ),
            ],
            refresh_targets=True,
        )
        rows_changed = {r["coords"]: r for r in bridge.ctx.db.get_spy_targets(limit=100)}
        assert float(rows_changed["02:121:03"]["blocked_until_ts"]) == 0.0
        assert "02:121:03" not in bridge.ctx.target_blocks
        assert float(rows_changed.get("02:121:04", {}).get("blocked_until_ts", 0.0)) == 0.0
        assert "02:121:04" not in bridge.ctx.target_blocks
    finally:
        bridge.close()


def test_intel_flags_and_24h_own_raid_age_out_via_bridge(pg_dsn: str, tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg = StrategyConfig(
        allow_raids=True,
        inactive_raid_stage="stage0",
        operator_quiet_hours_utc="",
        spy_reserved_slots_only=False,
        allow_pvp_in_az=False,
    )
    save_strategy_config(cfg, cfg_path)
    now = time.time()
    p_home = _planet(101, "02:380:12", ships={"s3": 40, "s10": 15})
    st = GameState(31, 7, "cmdr", now, (p_home,), active_planet_id=101, researches={"r1": 10, "r5": 14})

    bridge = GameApiBridge(debug_port=9222, config_path=cfg_path, db_path=pg_dsn, log_dir=None)
    store = DatabaseStore.from_dsn(pg_dsn, pool_size=1, max_overflow=0)
    try:
        assert bridge.ctx.db is not None
        bridge.ctx.db.record_galaxy_slots(
            [
                GalaxySlot(
                    coords="02:150:05",
                    position=5,
                    name="FlatMine",
                    owner="IdleA",
                    status_color="yellow",
                ),
                GalaxySlot(
                    coords="02:150:06",
                    position=6,
                    name="NestedMine",
                    owner="IdleB",
                    status_color="yellow",
                ),
                GalaxySlot(
                    coords="02:150:07",
                    position=7,
                    name="HiddenShip",
                    owner="IdleC",
                    status_color="yellow",
                ),
            ],
            ts=now - 100.0,
        )
        # 1) Flat mines json
        bridge.ctx.db.record_spy_report(
            SpyReport(
                target_coords="02:150:05",
                planet_name="FlatMine",
                owner="IdleA",
                resources=Resources(400_000, 200_000, 200_000, 100_000),
                buildings={"b1": 18, "b3": 16},
                fleet={},
                defense={},
            ),
            is_inactive=True,
            status_color="yellow",
            ts=now - 95_000.0,
        )
        # 2) Nested {"level": int} mines json
        bridge.ctx.db.record_spy_report(
            SpyReport(
                target_coords="02:150:06",
                planet_name="NestedMine",
                owner="IdleB",
                resources=Resources(10_000, 10_000, 10_000, 10_000),
                buildings={},
                fleet={},
                defense={},
            ),
            is_inactive=True,
            status_color="yellow",
            ts=now - 60.0,
        )
        with store.session() as sess:
            rec = sess.query(SpyReportRecord).filter(SpyReportRecord.target_coords == "02:150:06").one()
            rec.buildings_json = json.dumps({"b3": {"level": 20}})
            sess.commit()

        # 3) Hidden report ("ships": false)
        bridge.ctx.db.record_spy_report(
            SpyReport(
                target_coords="02:150:07",
                planet_name="HiddenShip",
                owner="IdleC",
                resources=Resources(2_000_000, 2_000_000, 2_000_000, 500_000),
                buildings={},
                fleet={},
                defense={},
                raw_text=json.dumps({"ships": False}),
            ),
            is_inactive=True,
            status_color="yellow",
            ts=now - 60.0,
        )

        # Verify query_target_spy_intel_flags + gateway handle both flat int and nested {"level": int} + hidden.
        with store.session() as sess:
            flags = query_target_spy_intel_flags(sess)
        assert flags["02:150:05"][:2] == (False, True)
        assert flags["02:150:06"][:2] == (False, True)
        assert flags["02:150:07"][:2] == (True, False)
        gw_flags = bridge.ctx.db.get_target_spy_intel_flags()
        assert gw_flags["02:150:06"][:2] == (False, True)

        # Record two large own raids on 02:150:05 25 hours ago (drains 100% if not aged out; ages out cleanly now).
        for offset in (90_100.0, 89_800.0):
            bridge.ctx.db.record_raid(
                "02:150:05",
                attacked_ts=now - offset,
                arrival_ts=now - offset + 3600.0,
                outcome="looted",
                loot={"pig_iron": 300_000, "metal": 150_000, "kryptonite": 150_000, "spice": 80_000},
            )

        raid_targets = bridge.state_cache.refresh_raid_targets_locked(limit=100, state_override=st)
        st_plan = replace(st, raid_targets=tuple(raid_targets), raid_stats=bridge.ctx.db.get_raid_stats())
        actions = plan_actions(
            st_plan,
            config=cfg,
            scanned_systems={"02:150": now - 100.0},
            now_ts=now,
        )
        # 02:150:05 own-raid depletion aged out (>24h) on a stale known-mine report -> triggers fresh SPY,
        # not blind ATTACK, and hidden target 02:150:07 is never attacked.
        assert any(a.kind == "SPY" and "02:150:05" in a.target_name for a in actions)
        assert not any(a.kind == "ATTACK" and "02:150:05" in a.target_name for a in actions)
        assert not any(a.kind == "ATTACK" and "02:150:07" in a.target_name for a in actions)
    finally:
        store.close()
        bridge.close()


def test_stage0_inactive_refresh_mode_cap_and_page_ledger(pg_dsn: str, tmp_path: Path, monkeypatch: object) -> None:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(
        StrategyConfig(
            allow_galaxy_scan=True,
            allow_raids=True,
            inactive_raid_stage="stage0",
            inactive_refresh_daily_page_cap=3,
            inactive_refresh_interval_hours=12,
            home_galaxy_sweeps_per_day=2,
            home_galaxy_min_page_delay_seconds=0.0,
            strategic_sweep_budget=10,
            strategic_sweep_min_interval_minutes=60,
            strategic_sweep_min_spacia=2,
            operator_quiet_hours_utc="",
        ),
        cfg_path,
    )
    PAGE_LEDGER.reset()
    visited: list[tuple[int, int]] = []
    purposes_seen: list[str] = []

    class _Stage0Client:
        last_galaxy_nav_method = "arrow"
        last_galaxy_max_galaxies = 14

        def __enter__(self) -> _Stage0Client:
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
            purposes_seen.append(current_page_purpose())
            note_page_views(1)
            note_galaxy_views(1)
            visited.append((int(galaxy), int(system)))
            return _galaxy_html(int(galaxy), int(system), {}), int(galaxy), int(system)

    bridge = GameApiBridge(
        debug_port=9222,
        config_path=cfg_path,
        db_path=pg_dsn,
        log_dir=None,
        client_factory=lambda _p: _Stage0Client(),
        ensure_session_fn=lambda: None,
    )
    store = DatabaseStore.from_dsn(pg_dsn, pool_size=1, max_overflow=0)
    try:
        assert bridge.ctx.db is not None
        fake_clock = {"t": time.time() + 1200.0}
        mp = monkeypatch  # type: ignore[assignment]
        mp.setattr(time, "time", lambda: fake_clock["t"])
        now = fake_clock["t"]
        p_home = _planet(101, "02:380:12")
        bridge.ctx.last_state = GameState(31, 7, "cmdr", now, (p_home,), active_planet_id=101)
        stale_ts = now - 20.0 * 3600.0

        # Seed 3 home-galaxy yellow inactive systems, 1 out-of-galaxy yellow inactive (03:050),
        # and 1 out-of-galaxy strategic Spacia system (03:090).
        for sys_num, pos, owner in ((10, 4, "Idle10"), (20, 6, "Idle20"), (30, 8, "Idle30")):
            sl = [
                GalaxySlot(
                    coords=f"02:{sys_num:03d}:{pos:02d}",
                    position=pos,
                    name=f"P{sys_num}",
                    owner=owner,
                    status_color="yellow",
                )
            ]
            bridge.ctx.db.record_galaxy_scan(2, sys_num, sl, ts=stale_ts)
            bridge.ctx.db.record_galaxy_slots(sl, ts=stale_ts)

        other_gal = [
            GalaxySlot(coords="03:050:05", position=5, name="Remote", owner="IdleR", status_color="yellow"),
        ]
        bridge.ctx.db.record_galaxy_scan(3, 50, other_gal, ts=stale_ts)
        bridge.ctx.db.record_galaxy_slots(other_gal, ts=stale_ts)

        spacia_g3 = [
            GalaxySlot(
                coords=f"03:090:0{pos}",
                position=pos,
                name="Spacia",
                owner="Spacia",
                status_color="yellow",
                is_spacia=True,
            )
            for pos in (1, 2)
        ]
        bridge.ctx.db.record_galaxy_scan(3, 90, spacia_g3, ts=stale_ts)
        bridge.ctx.db.record_galaxy_slots(spacia_g3, ts=stale_ts)

        # Verify query_stage0_inactive_systems returns ONLY home-galaxy (G2) yellow inactives.
        with store.session() as sess:
            s0_sys = query_stage0_inactive_systems(sess, home_galaxy=2)
        assert [row["sector"] for row in s0_sys] == ["02:010", "02:020", "02:030"]
        assert [row["sector"] for row in bridge.ctx.db.get_stage0_inactive_systems(home_galaxy=2)] == [
            "02:010",
            "02:020",
            "02:030",
        ]

        # Seed prior-boot PlanEvalSample recording 1 inactive_galaxy_refresh page (<3 daily cap).
        bridge.ctx.db.record_plan_eval_sample(
            {
                "totals": {},
                "empire": {"runtime": {"boot_id": "boot-0"}, "pages": {"by_purpose": {"plan": 1}}},
                "colonies": [],
            },
            ts=now - 4200.0,
        )
        bridge.ctx.db.record_plan_eval_sample(
            {
                "totals": {},
                "empire": {
                    "runtime": {"boot_id": "boot-1"},
                    "pages": {"by_purpose": {"inactive_galaxy_refresh": 1}},
                },
                "colonies": [],
            },
            ts=now - 3600.0,
        )
        with store.session() as sess:
            assert query_inactive_refresh_pages_24h(sess, now=now) == 1
        assert bridge.ctx.db.get_inactive_refresh_pages_24h(now_ts=now) == 1

        # Background sweep worker must pick 'inactive_stage0' instead of blind 'home'.
        worker_calls: list[str] = []
        mp.setattr(bridge.ctx, "is_browser_port_open", lambda: True)
        bridge.ctx.last_live_command_mono = time.monotonic() - 10.0
        wait_step = {"n": 0}

        def _fake_wait(timeout: float | None = None) -> bool:
            _ = timeout
            wait_step["n"] += 1
            if wait_step["n"] == 1:
                return False
            bridge.ctx.sweep_stop_event.set()
            return True

        with mp.context() as worker_mp:  # type: ignore[union-attr]
            worker_mp.setattr(bridge.ctx.sweep_stop_event, "wait", _fake_wait)
            run_galaxy_sweep_worker_loop(
                bridge.ctx,
                get_state_fn=bridge.galaxy_sweep.get_galaxy_sweep_state_locked,
                has_p0_escape_fn=bridge.galaxy_sweep.has_urgent_p0_escape_flight_locked,
                has_p0_p1_ready_fn=bridge.galaxy_sweep.has_ready_p0_or_p1_action_locked,
                run_sweep_fn=lambda **kw: worker_calls.append(str(kw.get("mode") or "")) or {"ok": True},
            )
        bridge.ctx.sweep_stop_event.clear()
        assert worker_calls == ["inactive_stage0"]

        # Live dry-run respects remaining budget: cap 3 - 1 prior = 2 pages max across the 3 due G2 systems.
        dry_plan = bridge.run_galaxy_sweep(mode="inactive_stage0", dry_run=True)
        assert dry_plan["pages_planned"] == 2
        assert dry_plan["planned_targets"] == ["02:010", "02:020"]
        assert visited == []
        assert len(dry_plan["sample_targets"]) <= 2

        # Execute the 2 remaining daily refresh views and check purpose accounting + cap stop.
        res_live = bridge.run_galaxy_sweep(mode="inactive_stage0", delay_range=(0.0, 0.0), manual=True)
        assert res_live["executed"] is True
        assert res_live["pages_scanned"] == 2
        assert visited == [(2, 10), (2, 20)]
        assert purposes_seen == ["inactive_galaxy_refresh", "inactive_galaxy_refresh"]
        assert PAGE_LEDGER.snapshot()["by_purpose"]["inactive_galaxy_refresh"] == 2
        assert PAGE_LEDGER.galaxy_views_snapshot()["by_purpose"]["inactive_galaxy_refresh"] == 2

        # Combined prior-boot (1) + live (2) == daily cap (3) -> remaining 02:030 is skipped at cap.
        # Finding 7: Stage-0 does NOT suppress need-based 'home' sweeps when G2 home systems are due+stale,
        # and falls back to 'strategic' once home is not yet due.
        dry_capped = bridge.run_galaxy_sweep(mode="inactive_stage0", dry_run=True)
        assert dry_capped["pages_planned"] == 0

        fake_clock["t"] += 400.0
        bridge.ctx.sweep_stop_event.clear()
        worker_calls.clear()
        wait_step["n"] = 0
        with mp.context() as worker_mp:  # type: ignore[union-attr]
            worker_mp.setattr(bridge.ctx.sweep_stop_event, "wait", _fake_wait)
            run_galaxy_sweep_worker_loop(
                bridge.ctx,
                get_state_fn=bridge.galaxy_sweep.get_galaxy_sweep_state_locked,
                has_p0_escape_fn=bridge.galaxy_sweep.has_urgent_p0_escape_flight_locked,
                has_p0_p1_ready_fn=bridge.galaxy_sweep.has_ready_p0_or_p1_action_locked,
                run_sweep_fn=lambda **kw: worker_calls.append(str(kw.get("mode") or "")) or {"ok": True},
            )
        bridge.ctx.sweep_stop_event.clear()
        assert worker_calls == ["home"]

        bridge.ctx.db.save_galaxy_sweep_state({"next_home_sweep_due_ts": fake_clock["t"] + 3600.0})
        bridge.ctx.sweep_stop_event.clear()
        worker_calls.clear()
        wait_step["n"] = 0
        with mp.context() as worker_mp:  # type: ignore[union-attr]
            worker_mp.setattr(bridge.ctx.sweep_stop_event, "wait", _fake_wait)
            run_galaxy_sweep_worker_loop(
                bridge.ctx,
                get_state_fn=bridge.galaxy_sweep.get_galaxy_sweep_state_locked,
                has_p0_escape_fn=bridge.galaxy_sweep.has_urgent_p0_escape_flight_locked,
                has_p0_p1_ready_fn=bridge.galaxy_sweep.has_ready_p0_or_p1_action_locked,
                run_sweep_fn=lambda **kw: worker_calls.append(str(kw.get("mode") or "")) or {"ok": True},
            )
        bridge.ctx.sweep_stop_event.clear()
        assert worker_calls == ["strategic"]
    finally:
        PAGE_LEDGER.reset()
        store.close()
        bridge.close()


def test_stage0_refresh_counts_single_sample_and_server_boot_id_and_caps_arrow_sweep(
    pg_dsn: str, tmp_path: Path, monkeypatch: object
) -> None:
    """Finding 5: cold boot / single sample, SERVER_BOOT_ID match without double count, and mid-batch arrow cap."""
    cfg_path = tmp_path / "config.json"
    save_strategy_config(
        StrategyConfig(
            allow_galaxy_scan=True,
            inactive_raid_stage="stage0",
            inactive_refresh_daily_page_cap=4,
            inactive_refresh_interval_hours=12,
            home_galaxy_min_page_delay_seconds=0.0,
            galaxy_scan_click_delay_seconds=0.2,
            galaxy_scan_click_jitter_seconds=0.0,
            operator_quiet_hours_utc="",
        ),
        cfg_path,
    )
    PAGE_LEDGER.reset()
    visited_all: list[tuple[int, int]] = []
    seen_arrow_caps: list[int] = []
    last_sys = {"s": 0}

    class _ArrowClient:
        last_galaxy_nav_method = "si_navigate"
        last_galaxy_max_galaxies = 14

        def __enter__(self) -> _ArrowClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def ensure_in_game(self, priority: str = "normal") -> None:
            _ = priority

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
            _ = (pace, priority)
            seen_arrow_caps.append(int(max_arrow_distance))
            dist = abs(int(system) - last_sys["s"]) if last_sys["s"] > 0 else 0
            if 1 < dist < int(max_arrow_distance) and callable(on_intermediate_page):
                for inter_s in range(last_sys["s"] + 1, int(system)):
                    visited_all.append((int(galaxy), inter_s))
                    on_intermediate_page(_galaxy_html(int(galaxy), inter_s, {}), int(galaxy), inter_s)
            last_sys["s"] = int(system)
            visited_all.append((int(galaxy), int(system)))
            return _galaxy_html(int(galaxy), int(system), {}), int(galaxy), int(system)

    bridge = GameApiBridge(
        debug_port=9222,
        config_path=cfg_path,
        db_path=pg_dsn,
        log_dir=None,
        client_factory=lambda _p: _ArrowClient(),
        ensure_session_fn=lambda: None,
    )
    store = DatabaseStore.from_dsn(pg_dsn, pool_size=1, max_overflow=0)
    try:
        assert bridge.ctx.db is not None
        now = time.time() + 1200.0
        mp = monkeypatch  # type: ignore[assignment]
        mp.setattr(time, "time", lambda: now)
        bridge.ctx.last_state = GameState(31, 7, "cmdr", now, (_planet(101, "02:380:12"),), active_planet_id=101)
        stale_ts = now - 20.0 * 3600.0
        for s_n in (10, 12, 13, 20):
            sl = [
                GalaxySlot(coords=f"02:{s_n:03d}:04", position=4, name=f"I{s_n}", owner="Idle", status_color="yellow")
            ]
            bridge.ctx.db.record_galaxy_scan(2, s_n, sl, ts=stale_ts)
            bridge.ctx.db.record_galaxy_slots(sl, ts=stale_ts)

        # (5a) Cold boot (0 DB samples) with 3 live pages counts 3 used (remaining = 1), NOT 0!
        PAGE_LEDGER.add(3, "inactive_galaxy_refresh")
        plan_cold = query_stage0_inactive_refresh_plan_for_ctx(bridge.ctx, now_ts=now)
        assert plan_cold["pages_used_24h"] == 3 and plan_cold["remaining_daily_budget"] == 1

        # (5b) 1 DB sample on SAME SERVER_BOOT_ID matching live count counts 3, NEVER double-counting to 6!
        bridge.ctx.db.record_plan_eval_sample(
            {
                "totals": {},
                "empire": {
                    "runtime": {"boot_id": SERVER_BOOT_ID},
                    "pages": {"by_purpose": {"inactive_galaxy_refresh": 3}},
                },
                "colonies": [],
            },
            ts=now - 60.0,
        )
        plan_same_boot = query_stage0_inactive_refresh_plan_for_ctx(bridge.ctx, now_ts=now)
        assert plan_same_boot["pages_used_24h"] == 3 and plan_same_boot["remaining_daily_budget"] == 1

        # (5c) Mid-batch arrow-step cap=4 stops before (2, 20) after (2, 10) + arrow (2, 11)->(2, 12) + (2, 13).
        with store.session() as sess:
            from sqlalchemy import text

            sess.execute(text("TRUNCATE TABLE plan_eval_samples"))
            sess.commit()
        PAGE_LEDGER.reset()
        monkeypatch.setattr(  # type: ignore[attr-defined]
            bridge.ctx.db,
            "get_stage0_inactive_systems",
            lambda *, home_galaxy: [
                {"sector": f"02:{s_n:03d}", "galaxy": 2, "system": s_n, "last_scanned_ts": stale_ts, "yellow_count": 1}
                for s_n in (10, 12, 13, 20)
            ],
        )
        res = bridge.run_galaxy_sweep(mode="inactive_stage0", delay_range=(0.0, 0.0), manual=True)
        assert visited_all == [(2, 10), (2, 11), (2, 12), (2, 13)]
        assert len(visited_all) <= 4
        assert (2, 20) not in visited_all
        assert "daily page cap" in str(res.get("aborted_reason") or "").lower()
        assert seen_arrow_caps == [4, 3, 1]
        assert has_overdue_auto_sweep_locked(bridge.ctx, now_ts=now + 400_000.0) is True
    finally:
        PAGE_LEDGER.reset()
        store.close()
        bridge.close()
