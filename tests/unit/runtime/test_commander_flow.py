"""Hermetic unit & disposable-PostgreSQL tests for `commander-flow` (#532, #538)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
import datetime as dt
import logging
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import psycopg
import pytest

from backend.core.action_priority import (
    action_value_tier,
    ai_tick_rank_key,
    collect_waiting_raid_coords,
    is_pre_raid_safety_spy,
)
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.page_purpose import PAGE_LEDGER, command_context, galaxy_views_snapshot, note_galaxy_views
from backend.core.quiet_hours import is_quiet_hours_utc, normalize_quiet_hours_utc
from backend.db.config_store import save_strategy_config
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._commander_flow import (
    merge_raid_wait_extra_details,
    observe_planned_raids_for_ctx,
)
from backend.runtime.bridge._sweep_need import select_stale_home_systems_locked
from backend.runtime.commander._executor_plan import pick_next_ready_action
from backend.runtime.commander._types import CommanderOptions
from backend.runtime.commander.executor import execute_tick_batch
from backend.runtime.commander.loop import run_commander_loop
from backend.runtime.commander.wakeup import compute_next_wakeup_seconds
from backend.session.auth import AntiBotChallengeError
from scripts._mission_scoreboard_metrics import build_utc_days, commander_flow_for_day, parse_utc
from scripts._plan_outcomes_metrics import Period
from scripts.mission_scoreboard import build_scoreboard, format_scoreboard


def _make_state(ts: float) -> GameState:
    return GameState(
        timestamp=ts,
        universe_id=31,
        user_id=7,
        nickname="CmdTester",
        active_planet_id=801,
        planets=(
            PlanetState(
                planet_id=801,
                name="Home",
                coords="02:380:12",
                planet_type="normal",
                temperature=20,
                fields_used=40,
                fields_max=200,
                energy=EnergyBalance(produced=500, used=200),
                resources=Resources(pig_iron=500_000, metal=500_000, kryptonite=500_000, spice=200_000),
                storage=Resources(pig_iron=5_000_000, metal=5_000_000, kryptonite=5_000_000, spice=2_000_000),
                buildings={"b1": 10, "b2": 8, "b3": 9, "b4": 8, "b5": 12, "b9": 10},
            ),
            PlanetState(
                planet_id=802,
                name="Colony2",
                coords="02:381:04",
                planet_type="normal",
                temperature=20,
                fields_used=40,
                fields_max=200,
                energy=EnergyBalance(produced=500, used=200),
                resources=Resources(pig_iron=500_000, metal=500_000, kryptonite=500_000, spice=200_000),
                storage=Resources(pig_iron=5_000_000, metal=5_000_000, kryptonite=5_000_000, spice=2_000_000),
                buildings={"b1": 10, "b2": 8, "b3": 9, "b4": 8, "b5": 12, "b9": 10},
            ),
        ),
    )


def _make_bridge(tmp_path: Path, *, client_factory: object | None = None, pg_dsn: str = "") -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    if not cfg_path.exists():
        save_strategy_config(
            StrategyConfig(
                allow_galaxy_scan=True,
                galaxy_block_max_age_minutes=60,
                home_galaxy_block_interval_minutes=5,
            ),
            cfg_path,
        )
    return GameApiBridge(
        client_factory=client_factory or (lambda _p: MagicMock()),  # type: ignore[arg-type]
        config_path=cfg_path,
        db_path=pg_dsn or (tmp_path / "cmdflow.db"),
        log_dir=None,
    )


def test_quiet_hours_utc_normal_midnight_wrap_and_validation(tmp_path: Path) -> None:
    assert normalize_quiet_hours_utc("") == ""
    assert normalize_quiet_hours_utc("3:00 - 7:30") == "03:00-07:30"
    assert normalize_quiet_hours_utc("22:00-06:00") == "22:00-06:00"
    with pytest.raises(ValueError):
        normalize_quiet_hours_utc("25:00-07:00")
    with pytest.raises(ValueError):
        normalize_quiet_hours_utc("05:00-05:00")

    base_day = dt.datetime(2026, 11, 25, 0, 0, tzinfo=dt.timezone.utc).timestamp()
    assert is_quiet_hours_utc("03:00-07:00", now_ts=base_day + 4 * 3600) is True
    assert is_quiet_hours_utc("03:00-07:00", now_ts=base_day + 7 * 3600) is False
    assert is_quiet_hours_utc("22:00-06:00", now_ts=base_day + 23 * 3600) is True
    assert is_quiet_hours_utc("22:00-06:00", now_ts=base_day + 2 * 3600) is True
    assert is_quiet_hours_utc("22:00-06:00", now_ts=base_day + 12 * 3600) is False
    assert is_quiet_hours_utc("", now_ts=base_day + 4 * 3600) is False

    bridge = _make_bridge(tmp_path)
    try:
        assert StrategyConfig().galaxy_block_max_age_minutes == 4320
        assert StrategyConfig().operator_quiet_hours_utc == ""
        assert StrategyConfig().quiet_hours_galaxy_hit_budget == 300
        with pytest.raises(ApiRequestError):
            bridge.handle_command({"command": "update_config", "config": {"operator_quiet_hours_utc": "bad"}})
        upd = bridge.handle_command(
            {
                "command": "update_config",
                "config": {
                    "operator_quiet_hours_utc": "2:00-6:00",
                    "galaxy_block_max_age_minutes": 4320,
                    "quiet_hours_galaxy_hit_budget": 250,
                },
            }
        )
        upd_cfg = cast(dict[str, object], upd["config"])
        assert upd_cfg["operator_quiet_hours_utc"] == "02:00-06:00"
        assert upd_cfg["galaxy_block_max_age_minutes"] == 4320
        assert upd_cfg["quiet_hours_galaxy_hit_budget"] == 250
    finally:
        bridge.close()


def test_endless_sweep_365_overdue_caps_one_block_no_chaining_quiet_hold_and_own_debris_skip(
    tmp_path: Path, pg_dsn: str
) -> None:
    scanned: list[tuple[int, int]] = []

    class _SweepClient:
        driver = None
        last_galaxy_nav_method = "arrow"

        def __enter__(self) -> _SweepClient:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def step_galaxy_system(self, *, galaxy: int, system: int, **_kw: object) -> tuple[str, int, int]:
            scanned.append((galaxy, system))
            return f"<html><body>Galaxy {galaxy}:{system}</body></html>", galaxy, system

    @contextmanager
    def _factory(_port: int) -> Iterator[_SweepClient]:
        yield _SweepClient()

    bridge = _make_bridge(tmp_path, client_factory=_factory, pg_dsn=pg_dsn)
    try:
        # Fixed reference timestamp: 2026-11-25 14:00:00 UTC (outside 03:00-07:00 quiet hours)
        now_ts = parse_utc("2026-11-25T14:00:00Z")
        quiet_ts = parse_utc("2026-11-25T04:00:00Z")
        bridge.ctx.last_state = _make_state(now_ts)
        assert bridge.ctx.db is not None

        # Seed 345 overdue systems (>= 1.5x of 72h Rubblefields-OFF floor = 108h = 388,800s -> 400,000s)
        # and mark fresh scans before a baseline gate clear at 03:45Z so galaxy_views_since_gate starts at 0.
        for sys_i in range(1, 401):
            ts_scan = (quiet_ts - 1200.0) if (sys_i <= 35 or sys_i >= 380) else (now_ts - 400_000.0)
            bridge.ctx.db.record_galaxy_scan(2, sys_i, [], ts=ts_scan)
        with (
            patch("backend.runtime.bridge._lifecycle_gates.time.time", return_value=quiet_ts - 900.0),
            patch("backend.runtime.bridge.lifecycle.time.time", return_value=quiet_ts - 900.0),
        ):
            bridge.record_antibot_pause(AntiBotChallengeError("Seed baseline"))
            bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})
        bridge.handle_command({"command": "update_config", "config": {"gate_probation_minutes": 0}})
        bridge.ctx.invalidate_dashboard_cache()

        # Own-battle-only debris in system 02:379 (dist 1 from 380) vs external debris in 02:378 (dist 2)
        with psycopg.connect(pg_dsn, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO battle_reports (ts, msg_uid, target_coords, outcome, pig_iron, metal, kryptonite, spice, "
                "loot_spice_eq, attacker_lost_spice, defender_lost_spice, debris_pig_iron, debris_metal, "
                "debris_spice_eq, rounds, raw_text) VALUES "
                "(%s, 'own1', '02:379:05', 'win', 1, 1, 1, 1, 4, 0, 0, 50000, 20000, 10000, 1, 'ok'), "
                "(%s, 'own2', '02:378:05', 'win', 1, 1, 1, 1, 4, 0, 0, 50000, 20000, 10000, 1, 'ok')",
                (now_ts - 1200.0, now_ts - 1200.0),
            )
            conn.execute(
                "INSERT INTO galaxy_slots (coords, galaxy, system, position, has_debris, last_scanned_ts) VALUES "
                "('02:379:05', 2, 379, 5, 1, %s), ('02:378:05', 2, 378, 5, 1, %s), ('02:378:09', 2, 378, 9, 1, %s) "
                "ON CONFLICT (coords) DO UPDATE SET has_debris = EXCLUDED.has_debris, last_scanned_ts = EXCLUDED.last_scanned_ts",
                (now_ts - 400_000.0, now_ts - 400_000.0, now_ts - 400_000.0),
            )

        selected = select_stale_home_systems_locked(
            bridge.ctx,
            galaxy=2,
            start_system=1,
            max_count=10,
            now_ts=now_ts,
            age_multiplier=1.5,
            require_previously_scanned=True,
        )
        assert (2, 379) not in selected  # skipped: only fresh debris is from our own battle
        assert (2, 378) in selected  # kept: external debris at 02:378:09, selected nearest-first from colonies
        assert len(selected) == 10

        ready_raid = PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=801,
            planet_coords="02:380:12",
            target_name="[02:378:15] Inactive",
            reason="Raid 400,000 res (120,000 res/h)",
            executable_now=True,
        )
        ready_filler = PlannedAction(
            priority="P1",
            kind="THROTTLE_BUILDING",
            planet_id=801,
            planet_coords="02:380:12",
            target_name="Blast furnace",
            reason="Pig iron buffer low; throttle blast furnace",
            executable_now=True,
        )

        # 1) Ready raid ALWAYS blocks auto sweep even with 365/400 systems >= 2x overdue
        with (
            patch("backend.runtime.bridge._sweep_finalize.time.time", return_value=now_ts),
            patch("backend.runtime.bridge._sweep_need.time.time", return_value=now_ts),
            patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=now_ts),
            patch.object(bridge.plan_assembly, "plan_with_summary", return_value=([ready_raid], None)),
        ):
            blk_raid = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
            )
        assert blk_raid["executed"] is False and blk_raid["preempted"] is True

        # 2) Quiet hours defer automatic sweep even when 365/400 systems are overdue
        quiet_ts = parse_utc("2026-11-25T04:00:00Z")
        bridge.handle_command({"command": "update_config", "config": {"operator_quiet_hours_utc": "03:00-07:00"}})
        with (
            patch("backend.runtime.bridge._sweep_finalize.time.time", return_value=quiet_ts),
            patch("backend.runtime.bridge._sweep_need.time.time", return_value=quiet_ts),
            patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=quiet_ts),
            patch.object(bridge.plan_assembly, "plan_with_summary", return_value=([], None)),
        ):
            blk_quiet = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
            )
        assert blk_quiet["executed"] is False and "quiet hours" in str(blk_quiet["message"]).lower()

        # 3) Outside quiet hours with filler-only ready work: runs EXACTLY 1 block (<=10 systems), then refuses a 2nd block
        scanned.clear()
        with (
            patch("backend.runtime.bridge._sweep_finalize.time.time", return_value=now_ts),
            patch("backend.runtime.bridge._sweep_need.time.time", return_value=now_ts),
            patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=now_ts),
            patch.object(bridge.plan_assembly, "plan_with_summary", return_value=([ready_filler], None)),
        ):
            first_blk = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
            )
        assert first_blk["executed"] is True
        assert first_blk["pages_scanned"] == 10
        assert len(scanned) == 10

        # Even 10 minutes later (> 5m block interval), a 2nd consecutive block is refused while filler work is ready
        # and no live Commander command has run in between!
        later_ts = now_ts + 600.0
        with (
            patch("backend.runtime.bridge._sweep_finalize.time.time", return_value=later_ts),
            patch("backend.runtime.bridge._sweep_need.time.time", return_value=later_ts),
            patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=later_ts),
            patch.object(bridge.plan_assembly, "plan_with_summary", return_value=([ready_filler], None)),
        ):
            second_blk = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
            )
        assert second_blk["executed"] is False and second_blk["preempted"] is True
        assert len(scanned) == 10
    finally:
        bridge.close()


def test_pick_order_raids_pre_raid_safety_spy_rph_sort_and_raid_slot_reservation() -> None:
    p0 = PlannedAction(
        priority="P0",
        kind="ESCAPE_FLIGHT",
        planet_id=801,
        planet_coords="02:380:12",
        target_name="Escape",
        reason="Hostile inbound",
        executable_now=True,
    )
    emerg_throttle = PlannedAction(
        priority="P1",
        kind="THROTTLE_BUILDING",
        planet_id=801,
        planet_coords="02:380:12",
        target_id=2,
        target_level=0,
        target_name="Blast furnace",
        reason="Negative energy (-25) — pause blast furnace",
        executable_now=True,
    )
    non_emerg_throttle = PlannedAction(
        priority="P1",
        kind="THROTTLE_BUILDING",
        planet_id=802,
        planet_coords="02:381:04",
        target_id=2,
        target_level=0,
        target_name="Blast furnace",
        reason="Pig iron reserve dip — pause blast furnace",
        executable_now=True,
    )
    re_spy = PlannedAction(
        priority="P1",
        kind="SPY",
        planet_id=801,
        planet_coords="02:380:12",
        target_name="[02:350:02] OldFarm",
        reason="Refresh stale spy report",
        executable_now=True,
    )
    disc_spy = PlannedAction(
        priority="P1",
        kind="SPY",
        planet_id=801,
        planet_coords="02:380:12",
        target_name="02:350:03 (free slot)",
        reason="Uninhabited colony scout",
        executable_now=True,
    )
    waiting_raid = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=801,
        planet_coords="02:380:12",
        target_name="[02:360:07] BigFarm",
        reason="Waiting on fresh spy",
        executable_now=False,
    )
    pre_raid_spy = PlannedAction(
        priority="P1",
        kind="SPY",
        planet_id=801,
        planet_coords="02:380:12",
        target_name="[02:360:07] BigFarm",
        reason="Verify defenses before launch",
        executable_now=True,
    )
    raid_low = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=801,
        planet_coords="02:380:12",
        target_name="[02:370:01] Small",
        reason="Raid 120,000 res (18,000 res/h)",
        executable_now=True,
    )
    raid_high = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=802,
        planet_coords="02:381:04",
        target_name="[02:370:02] Rich",
        reason="Raid 600,000 res (95,000 res/h)",
        executable_now=True,
    )
    p2_recycle = PlannedAction(
        priority="P2",
        kind="RECYCLE",
        planet_id=801,
        planet_coords="02:380:12",
        target_name="[02:370:03]",
        reason="Recycle debris",
        executable_now=True,
    )
    builds = [
        PlannedAction(
            priority="P1",
            kind="BUILD",
            planet_id=801 + (i % 2),
            planet_coords=f"02:38{i % 2}:12",
            target_id=i + 1,
            target_level=5,
            target_name=f"Mine {i}",
            reason="Grow",
            executable_now=True,
        )
        for i in range(4)
    ]

    plan = [
        p2_recycle,
        non_emerg_throttle,
        re_spy,
        disc_spy,
        raid_low,
        pre_raid_spy,
        waiting_raid,
        raid_high,
        *builds,
        emerg_throttle,
        p0,
    ]
    waiting_coords = collect_waiting_raid_coords(plan)
    assert "02:360:07" in waiting_coords
    assert is_pre_raid_safety_spy(pre_raid_spy, waiting_raid_coords=waiting_coords) is True
    assert is_pre_raid_safety_spy(re_spy, waiting_raid_coords=waiting_coords) is False
    assert is_pre_raid_safety_spy(disc_spy, waiting_raid_coords=waiting_coords) is False
    assert action_value_tier(raid_high) == 2
    assert action_value_tier(pre_raid_spy, waiting_raid_coords=waiting_coords) == 2
    assert action_value_tier(non_emerg_throttle) == 3
    assert action_value_tier(re_spy) == 3
    assert ai_tick_rank_key(raid_high, set(), waiting_raid_coords=waiting_coords) < ai_tick_rank_key(
        raid_low, set(), waiting_raid_coords=waiting_coords
    )

    # Full batch order: P0 -> emerg throttle -> 1st BUILD -> reserved raid_high (after <=2 tier1s!) -> ...
    class _FakeBatchApi:
        def __init__(self) -> None:
            self.sent: list[tuple[str, str]] = []

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            _ = include_buildings
            return _make_state(1_700_000_000.0)

        def send_command(self, payload: Mapping[str, object]) -> dict[str, object]:
            self.sent.append(
                (
                    str(payload.get("command") or ""),
                    str(payload.get("target_coords") or payload.get("coords") or payload.get("building_id") or ""),
                )
            )
            return {"ok": True, "executed": True, "message": "ok"}

    api = _FakeBatchApi()
    st = _make_state(1_700_000_000.0)
    _, _, _, _, outcomes, _ = execute_tick_batch(
        api,  # type: ignore[arg-type]
        st,
        list(plan),
        None,
        live=True,
        max_actions=10,
        cfg=StrategyConfig(planner_mode="ai_planner", allow_multi_planet=False, tick_build_streak_max=2),
        is_ai_planner=True,
        active_fsc={},
        recompute=lambda _s, _m: list(plan),
    )
    assert len(outcomes) == 10
    # Verify raid_high ran at index 3 (right after P0 + 2 tier-1s: emerg_throttle + 1 BUILD!),
    # before remaining builds, non-emergency throttle, re-spy, and discovery spy.
    assert api.sent[0][0] == "escape_flight"
    assert api.sent[1][0] == "throttle_building"
    assert api.sent[2][0] == "build"
    assert api.sent[3] == ("attack", "02:370:02")  # higher RPH raid first!
    # Check pre_raid_spy runs strictly before non-emergency throttle and re-spy
    picked_after_high = pick_next_ready_action(
        [non_emerg_throttle, re_spy, disc_spy, p2_recycle, pre_raid_spy, waiting_raid],
        set(),
        set(),
        is_ai_planner=True,
    )
    assert picked_after_high is pre_raid_spy

    # #553: Starbase sink order with queue under half the horizon (e.g. 0.6 h of 12 h) promotes to Tier 2
    # ahead of P1 fillers and raids even when the shipyard is not completely idle, while >= half stays Tier 4.
    sb_sink_low = PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=801,
        planet_coords="02:380:12",
        target_id=16,
        target_level=6,
        target_name="Imperial starbase",
        reason="Starbase sink: 6 x Imperial starbase at hub, queue 0.6 h -> 3.3 h of 12 h horizon, stock pays 6",
        executable_now=True,
    )
    sb_sink_full = PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=801,
        planet_coords="02:380:12",
        target_id=16,
        target_level=6,
        target_name="Imperial starbase",
        reason="Starbase sink: 6 x Imperial starbase at hub, queue 7.5 h -> 10.2 h of 12 h horizon, stock pays 6",
        executable_now=True,
    )
    assert action_value_tier(sb_sink_low) == 2
    assert action_value_tier(sb_sink_full) == 4
    picked_sb = pick_next_ready_action(
        [non_emerg_throttle, re_spy, raid_high, sb_sink_low],
        set(),
        set(),
        is_ai_planner=True,
        idle_shipyard_pids=frozenset(),  # shipyard still has 0.6h queued!
    )
    assert picked_sb is sb_sink_low
    assert compute_next_wakeup_seconds(st, sb_sink_low, [], min_interval_s=120.0)[0] == 30.0
    assert compute_next_wakeup_seconds(st, sb_sink_full, [], min_interval_s=120.0)[0] == 60.0


def test_dynamic_wake_quiet_hours_and_loop_config_load_order_fix(tmp_path: Path) -> None:
    st = _make_state(1_700_000_000.0)
    ready_raid = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=801,
        planet_coords="02:380:12",
        target_name="[02:378:15]",
        reason="Raid",
        executable_now=True,
    )
    ready_filler = PlannedAction(
        priority="P1",
        kind="SPY",
        planet_id=801,
        planet_coords="02:380:12",
        target_name="[02:378:16]",
        reason="Refresh stale spy report",
        executable_now=True,
    )
    # High-value ready -> 30s even during quiet hours and even when min_interval_s=120
    assert compute_next_wakeup_seconds(st, ready_raid, [], min_interval_s=120.0, quiet_hours_active=False)[0] == 30.0
    assert compute_next_wakeup_seconds(st, ready_raid, [], min_interval_s=120.0, quiet_hours_active=True)[0] == 30.0
    # Filler ready -> 60s normal, 300s quiet hours
    assert compute_next_wakeup_seconds(st, ready_filler, [], min_interval_s=120.0, quiet_hours_active=False)[0] == 60.0
    assert compute_next_wakeup_seconds(st, ready_filler, [], min_interval_s=120.0, quiet_hours_active=True)[0] == 300.0
    # Idle (nothing ready, no closer timer) -> 300s
    assert compute_next_wakeup_seconds(st, None, [], min_interval_s=60.0, max_idle_s=900.0)[0] == 300.0

    # Loop load-order fix: DB strategy_config in /bot_status has action_batch_interval_seconds=60,
    # whereas local default StrategyConfig() has 120. A waiting action with wait_seconds=70 must
    # wake in 72s (respecting DB 60s), NOT 120s!
    sleeps: list[float] = []
    telemetry_calls: list[dict[str, object]] = []

    class _FakeLoopApi:
        def get_bot_control(self) -> dict[str, object]:
            return {
                "paused": False,
                "captcha_blocked": False,
                "login_blocked": False,
                "strategy_config": {"action_batch_interval_seconds": 60, "operator_quiet_hours_utc": ""},
            }

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            _ = include_buildings
            return st

        def send_command(self, payload: Mapping[str, object]) -> dict[str, object]:
            return {"ok": True, "executed": False, "message": "wait", "payload": dict(payload)}

        def report_commander_telemetry(
            self, *, wake_seconds: float | None = None, wake_reason: str = "", sweep_deferred: bool = False
        ) -> dict[str, object]:
            telemetry_calls.append(
                {"wake_seconds": wake_seconds, "wake_reason": wake_reason, "sweep_deferred": sweep_deferred}
            )
            return {"ok": True}

        def health(self) -> dict[str, object]:
            return {"ok": True}

        def close(self) -> None:
            return None

    wait_act = PlannedAction(
        priority="P2",
        kind="BUILD",
        planet_id=801,
        planet_coords="02:380:12",
        target_name="Metal mine",
        reason="Waiting",
        executable_now=False,
        wait_seconds=70.0,
    )
    opts = CommanderOptions(loop=True, max_ticks=2, interval=0.0, log_dir=tmp_path)
    with patch("backend.runtime.commander.loop.run_commander_tick", return_value=(st, None, None, wait_act, [])):
        rc = run_commander_loop(
            opts,
            api=_FakeLoopApi(),  # type: ignore[arg-type]
            config_loader=lambda _p: StrategyConfig(),  # default 120s
            logger=logging.getLogger("test_commander_flow"),
            jitter_fn=lambda _a, _b: 0.0,
            sleep_fn=sleeps.append,
            monotonic_fn=lambda: 1000.0,
        )
    assert rc == 0
    assert sleeps == [72.0]  # proves DB action_batch_interval_seconds=60 took effect (not stuck at 120s!)
    assert telemetry_calls and telemetry_calls[0]["wake_seconds"] == 72.0


def test_telemetry_raid_wait_galaxy_views_since_gate_persistence_and_scoreboard_line(
    tmp_path: Path, pg_dsn: str
) -> None:
    PAGE_LEDGER.reset()
    base_ts = parse_utc("2026-11-25T10:00:00Z")
    day0 = Period("2026-11-25", parse_utc("2026-11-25T00:00:00Z"), parse_utc("2026-11-26T00:00:00Z"))

    bridge = _make_bridge(tmp_path, pg_dsn=pg_dsn)
    try:
        assert bridge.ctx.db is not None
        # Seed running hours (2h of production snapshots)
        for m in range(0, 121, 5):
            bridge.ctx.db.record_hourly_production(
                pig_iron_per_hour=100_000.0,
                metal_per_hour=100_000.0,
                kryptonite_per_hour=100_000.0,
                spice_per_hour=50_000.0,
                active_builders=2,
                ts=base_ts + m * 60.0,
            )

        # Trigger first gate and clear it at base_ts + 100
        with (
            patch("backend.runtime.bridge._lifecycle_gates.time.time", return_value=base_ts + 50.0),
            patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=base_ts + 50.0),
            command_context("spy"),
        ):
            bridge.record_antibot_pause(AntiBotChallengeError("Turnstile"))
        with (
            patch("backend.runtime.bridge._lifecycle_gates.time.time", return_value=base_ts + 100.0),
            patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=base_ts + 100.0),
            patch("backend.runtime.bridge.lifecycle.time.time", return_value=base_ts + 100.0),
        ):
            bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})

        # Simulate 4 galaxy views after clear (3 via in-process browser hook, + 4 DB scans)
        note_galaxy_views(3)
        for idx in range(4):
            bridge.ctx.db.record_galaxy_scan(2, 10 + idx, [], ts=base_ts + 150.0 + idx)

        # Observe ready raid at t=base_ts+200, then launch at t=base_ts+380 (180s = 3.0m wait)
        raid_act = PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=801,
            planet_coords="02:380:12",
            target_name="[02:378:15] Target",
            reason="Raid 500k",
            executable_now=True,
        )
        observe_planned_raids_for_ctx(bridge.ctx, [raid_act], now_ts=base_ts + 200.0)
        extra = merge_raid_wait_extra_details(
            bridge.ctx, raid_act, executed=True, dry_run=False, extra_details=None, now_ts=base_ts + 380.0
        )
        assert extra == {"ready_wait_seconds": 180.0}
        bridge.ctx.db.record_action(
            source="api",
            command="attack",
            action={"kind": "ATTACK", "target_name": "[02:378:15] Target"},
            executed=True,
            dry_run=False,
            message="Sent",
            ts=base_ts + 380.0,
            details=extra,
        )
        # Commander telemetry API call: wake + sweep-deferred tick
        with patch("backend.runtime.bridge._commander_flow.time.time", return_value=base_ts + 400.0):
            tel = bridge.handle_command(
                {
                    "command": "commander_telemetry",
                    "wake_seconds": 30.0,
                    "wake_reason": "high-value batch",
                    "sweep_deferred": True,
                }
            )
        cf = cast(dict[str, object], tel["commander_flow"])
        assert cf["current_wake_seconds"] == 30.0
        assert cf["sweep_deferred_ticks_24h"] == 1
        assert cf["galaxy_views_since_gate"] == 4
        assert cf["raid_wait_median_minutes"] == 3.0
        assert cf["raid_wait_p90_minutes"] == 3.0

        # Persist runtime state & restart bridge -> galaxy_views_since_gate survives restart and lands in gate ledger!
        bridge.lifecycle.persist_runtime_state()
    finally:
        bridge.close()

    bridge2 = _make_bridge(tmp_path, pg_dsn=pg_dsn)
    try:
        note_galaxy_views(2)  # +2 views in new boot -> 4 persisted + 2 = 6!
        bridge2.publish_snapshot()
        dash2 = bridge2.dashboard(refresh=False)
        cf2 = cast(dict[str, object], dash2["commander_flow"])
        assert cf2["galaxy_views_since_gate"] == 6

        with (
            patch("backend.runtime.bridge._lifecycle_gates.time.time", return_value=base_ts + 500.0),
            patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=base_ts + 500.0),
            command_context("galaxy_sweep"),
        ):
            bridge2.record_antibot_pause(AntiBotChallengeError("Turnstile 2"))
        bridge2.publish_snapshot()
        lg2 = cast(dict[str, object], bridge2.dashboard(refresh=False)["latest_gate"])
        assert lg2["galaxy_views_since_gate"] == 6
    finally:
        bridge2.close()

    # Pure helper + full PostgreSQL scoreboard line check
    pure = commander_flow_for_day(
        [base_ts + 380.0, base_ts + 420.0],
        [base_ts + 380.0],
        [(base_ts + 380.0, 180.0)],
        [base_ts + 400.0],
        day0,
        running_hours=2.0,
    )
    assert pure["actions_per_hour"] == pytest.approx(1.0)
    assert pure["raids_per_hour"] == pytest.approx(0.5)
    assert pure["raid_wait_median_minutes"] == pytest.approx(3.0)
    assert pure["sweep_deferred_ticks"] == 1

    days = build_utc_days(day0.start, day0.end)
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute("SET default_transaction_read_only = on")
        sb = build_scoreboard(conn, days, until=day0.end)
    d_cf = cast(dict[str, object], cast(list[dict[str, object]], sb["days"])[0]["commander_flow"])
    assert d_cf["raids"] == 1
    assert d_cf["raid_wait_median_minutes"] == pytest.approx(3.0)
    assert d_cf["sweep_deferred_ticks"] == 1
    rendered = format_scoreboard(sb)
    assert "commander flow" in rendered
    assert "raid wait med 3.0m / p90 3.0m (n=1)" in rendered
    assert "sweep-deferred 1" in rendered


def test_quiet_hours_galaxy_budget_guard_blocks_recycle_preflight_but_allows_raid_preflight(
    tmp_path: Path, pg_dsn: str
) -> None:
    from backend.runtime.bridge._exec_preflight import (
        check_hostile_live_galaxy_preflight,
        check_recycle_live_galaxy_preflight,
    )

    PAGE_LEDGER.reset()
    opened: list[tuple[int, int]] = []

    class _PreflightClient:
        def open_galaxy(self, *, galaxy: int, system: int, priority: str = "interactive") -> str:
            _ = priority
            opened.append((galaxy, system))
            note_galaxy_views(1)
            return "<html><body>empty galaxy</body></html>"

    bridge = _make_bridge(tmp_path, pg_dsn=pg_dsn)
    try:
        bridge.handle_command(
            {
                "command": "update_config",
                "config": {
                    "operator_quiet_hours_utc": "03:00-07:00",
                    "quiet_hours_galaxy_hit_budget": 10,
                    "recycle_hit_price_enabled": False,
                },
            }
        )
        quiet_ts = parse_utc("2026-11-25T04:30:00Z")
        day_ts = parse_utc("2026-11-25T14:30:00Z")
        st = _make_state(quiet_ts)
        # Ensure origin planet has recyclers (s11) and raid cargo ships (s4)
        st = GameState(
            **{
                **st.__dict__,
                "planets": tuple(PlanetState(**{**p.__dict__, "ships": {"s4": 20, "s11": 5}}) for p in st.planets),
            }
        )
        rec_act = PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=801,
            planet_coords="02:380:12",
            target_level=2,
            target_name="[02:378:15]",
            reason="Recycle debris",
            executable_now=True,
        )
        raid_act = PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=801,
            planet_coords="02:380:12",
            target_name="[02:378:15] Spacia",
            reason="Raid Spacia [spacia]",
            executable_now=True,
        )
        client = _PreflightClient()

        # 1) Under budget (5 < 10) inside quiet hours -> recycle preflight IS allowed to call open_galaxy
        with command_context("galaxy_sweep"):
            note_galaxy_views(5)
        snap = galaxy_views_snapshot()
        assert snap["total"] == 5 and cast(dict[str, int], snap["by_purpose"])["galaxy_sweep"] == 5
        with patch("backend.runtime.bridge._exec_preflight.time.time", return_value=quiet_ts):
            _, abort_under = check_recycle_live_galaxy_preflight(
                bridge.ctx,
                bridge.state_cache,
                bridge.intel_sync,
                client,
                "recycle",
                st,
                rec_act,  # type: ignore[arg-type]
                serialize_action_fn=lambda a, _s: {"kind": a.kind},
            )
        assert opened == [(2, 378)]
        assert abort_under is not None and "quiet-hours galaxy budget guard" not in str(abort_under.get("message", ""))

        # 2) At/above budget (10 >= 10) inside quiet hours -> recycle preflight is BLOCKED with 0 open_galaxy hits!
        note_galaxy_views(4)  # 5 + 1 (from above) + 4 = 10 >= budget 10
        opened.clear()
        with patch("backend.runtime.bridge._exec_preflight.time.time", return_value=quiet_ts):
            _, abort_over = check_recycle_live_galaxy_preflight(
                bridge.ctx,
                bridge.state_cache,
                bridge.intel_sync,
                client,
                "recycle",
                st,
                rec_act,  # type: ignore[arg-type]
                serialize_action_fn=lambda a, _s: {"kind": a.kind},
            )
        assert opened == []
        assert abort_over is not None and "quiet-hours galaxy budget guard" in str(abort_over.get("message", ""))

        # 3) Raid (ATTACK) preflight is ALWAYS allowed even inside quiet hours above budget!
        opened.clear()
        with patch("backend.runtime.bridge._exec_preflight.time.time", return_value=quiet_ts):
            check_hostile_live_galaxy_preflight(
                bridge.ctx,
                bridge.intel_sync,
                client,
                "attack",
                st,
                raid_act,  # type: ignore[arg-type]
                serialize_action_fn=lambda a, _s: {"kind": a.kind},
            )
        assert opened == [(2, 378)]

        # 4) Outside quiet hours, recycle preflight is allowed again even above budget!
        opened.clear()
        with patch("backend.runtime.bridge._exec_preflight.time.time", return_value=day_ts):
            check_recycle_live_galaxy_preflight(
                bridge.ctx,
                bridge.state_cache,
                bridge.intel_sync,
                client,
                "recycle",
                st,
                rec_act,  # type: ignore[arg-type]
                serialize_action_fn=lambda a, _s: {"kind": a.kind},
            )
        assert opened == [(2, 378)]
    finally:
        bridge.close()
