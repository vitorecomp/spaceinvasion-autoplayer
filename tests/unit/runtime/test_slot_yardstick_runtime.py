"""Runtime, execution telemetry, DB query, and dashboard/API parity tests for fleet-slot yardstick."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import time

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.db.config_store import save_strategy_config
from backend.db.queries.telemetry_summary import query_raid_stats_detailed
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.execution import ActionExecutionService
from backend.session.executor import ExecutionResult


def _cfg(**overrides: object) -> StrategyConfig:
    base = {
        "planner_mode": "priority",
        "allow_raids": True,
        "allow_transport": True,
        "allow_multi_planet": True,
        "reserved_spy_slots": 1,
        "colony_escape_reserved_slots": 0,
        "slot_yardstick_enabled": True,
        "slot_reserve_sigma": 2.0,
        "harvest_floor_raid_share": 0.0,
    }
    base.update(overrides)
    return StrategyConfig(**base)


def _make_bridge(tmp_path: Path) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(_cfg(), cfg_path)
    return GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "slot_yardstick.db",
    )


def _state(now: float) -> GameState:
    hub = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:12",
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={"b10": 8},
        resources=Resources(0, 1_000_000, 1_000_000, 1_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s3": 10, "s10": 5, "s11": 20},
    )
    col = PlanetState(
        planet_id=102,
        name="Colony-102",
        coords="02:381:04",
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={"b10": 8},
        resources=Resources(0, 1_000_000, 1_000_000, 1_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s3": 10, "s11": 20},
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now,
        speedup_factor=20.0,
        active_planet_id=101,
        planets=(hub, col),
        researches={"r4": 8, "r5": 8, "r6": 8},
        raid_targets=(
            {
                "coords": "02:381:09",
                "owner": "Spacia",
                "planet_name": "Spacia",
                "status_color": "red",
                "is_inactive": True,
                "is_spacia": True,
                "has_debris": True,
                "has_spy_intel": True,
                "resources": {"pig_iron": 400_000, "metal": 400_000, "kryptonite": 400_000, "spice": 400_000},
                "debris": {"pig_iron": 30_000, "metal": 20_000, "kryptonite": 0, "spice": 0},
            },
        ),
    )


class _StubExec:
    last_observed_active_planet_id = None
    last_observed_active_planet_confirmed = None

    def __init__(self, msg: str) -> None:
        self._msg = msg

    def execute_action(self, client: object, state: GameState, action: PlannedAction, **_kw: object) -> ExecutionResult:
        del client, state
        return ExecutionResult(executed=True, dry_run=False, action=action, message=self._msg)


def test_execution_persists_yardstick_details_and_db_aggregates_24h(tmp_path: Path) -> None:
    bridge = _make_bridge(tmp_path)
    try:
        now = time.time()
        st = _state(now)
        bridge.state_cache.record_state(st, fetched_home=True)
        assert bridge.ctx.db is not None

        # Record 5 high-value ATTACK/TRANSPORT launches + 1 STATION + 1 RECYCLE through ActionExecutionService.
        atk_act = PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="02:381:09 (Spacia)",
            reason="Spacia raid",
            executable_now=True,
        )
        tr_act = PlannedAction(
            priority="P1",
            kind="TRANSPORT",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=102,
            target_name="Transport -> 02:381:04 (Colony-102)",
            cost=Resources(0, 500_000, 300_000, 200_000),
            reason="P1 supply [4x s3]",
            executable_now=True,
        )
        st_act = PlannedAction(
            priority="P2",
            kind="STATION",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=102,
            target_name="Station -> 02:381:04 [2x s11]",
            reason="One-way deploy",
            executable_now=True,
        )
        rec_act = PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=11,
            target_level=3,
            target_name="Rubble -> 02:381:09",
            reason="Harvest ~50,000 rubble",
            executable_now=True,
        )

        # Also seed 1 legacy row without yardstick telemetry to verify it is ignored cleanly.
        bridge.ctx.db.record_action(
            source="api",
            command="attack",
            action=atk_act,
            executed=True,
            dry_run=False,
            message="Legacy row",
            details={"cost": {}},
            ts=now - 100.0,
        )

        # Execute 3 ATTACK + 2 TRANSPORT + 1 P2 Hub convoy (even low res/h -> still high!) + 1 STATION + 1 RECYCLE.
        svc = ActionExecutionService(bridge.ctx, bridge.state_cache, bridge.intel_sync, bridge.lifecycle)
        for idx in range(3):
            bridge.ctx.live_executor = _StubExec(f"Dispatched attack (4x s3) to [02:381:09] from [02:380:12]. #{idx}")
            svc.execute_and_summarize("attack", None, st, atk_act, dry_run=False)
        for idx in range(2):
            bridge.ctx.live_executor = _StubExec(
                f"Dispatched transport (4x s3) to [02:381:04] from [02:380:12]. #{idx}"
            )
            svc.execute_and_summarize("transport", None, st, tr_act, dry_run=False)
        low_rph_convoy = PlannedAction(
            priority="P2",
            kind="TRANSPORT",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=102,
            target_name="Transport -> 02:381:04 (Colony-102)",
            cost=Resources(0, 10_000, 0, 0),
            reason="Hub convoy: 10.0k (10.0k Metal) from [02:380:12] [1x s3] (10h RT · 1,000 res/h)",
            executable_now=True,
        )
        bridge.ctx.live_executor = _StubExec("Dispatched transport (1x s3) to [02:381:04] from [02:380:12]. #convoy")
        svc.execute_and_summarize("transport", None, st, low_rph_convoy, dry_run=False)
        bridge.ctx.live_executor = _StubExec("Dispatched station (2x s11) to [02:381:04] from [02:380:12].")
        svc.execute_and_summarize("station", None, st, st_act, dry_run=False)
        bridge.ctx.live_executor = _StubExec("Dispatched recycle (3x s11) to [02:381:09] from [02:380:12].")
        svc.execute_and_summarize("recycle", None, st, rec_act, dry_run=False)

        with bridge.ctx.db._store.repositories() as repos:  # noqa: SLF001
            detailed = query_raid_stats_detailed(repos.session, now=now + 10.0)
        sy_hist = detailed["slot_yardstick_history"]
        p101 = sy_hist["by_planet"]["101"]
        assert p101["hi_count_24h"] == 7
        assert p101["r_hi_count"] == 6
        assert p101["r_hi"] > 0.0
        assert p101["raid_r_hi_count"] == 3
        assert len(sy_hist["recent_classes"]) == 8
        assert (
            sum(1 for row in sy_hist["recent_classes"] if row["kind"] == "TRANSPORT" and row["slot_class"] == "high")
            == 3
        )

        # Dashboard & combat_overview expose exact per-colony + empire yardstick keys.
        bridge.ctx.raid_stats_cache = None
        bridge.ctx.raid_stats_cache_ts = 0.0
        bridge.ctx.dash_static_cache_json = None
        st_with_queues = GameState(
            **{
                **st.__dict__,
                "active_queues": (
                    QueueJob(
                        category="fleet",
                        name="Recycle → [02:381:09]",
                        remaining_text="1h",
                        remaining_seconds=3600.0,
                        detail="Outbound · 3x s11",
                        origin_coords="02:380:12",
                    ),
                ),
            }
        )
        bridge.state_cache.record_state(st_with_queues, fetched_home=True)
        bridge.dashboard(refresh=False)
        bridge.wait_for_snapshot_rebuild()
        dash = bridge.dashboard(refresh=False)
        sy_dash = dash["combat"]["slot_yardstick"]
        assert len(sy_dash["colonies"]) == 2
        row101 = next(c for c in sy_dash["colonies"] if c["planet_id"] == 101)
        assert {"max_slots", "in_flight_high", "in_flight_low", "L_hi", "peak_hi", "low_cap", "R_hi"}.issubset(
            row101.keys()
        )
        assert row101["in_flight_low"] == 1
        assert row101["R_hi"] > 0.0

        ov = bridge.handle_command({"command": "combat_overview", "refresh": False})
        assert ov["combat"]["slot_yardstick"]["empire"]["max_slots"] == 18

        # Settings validation checks.
        bridge.handle_command({"command": "update_config", "config": {"slot_reserve_sigma": 1.5}})
        assert bridge.ctx.strategy_config.slot_reserve_sigma == 1.5
        with pytest.raises(Exception, match="slot_reserve_sigma"):
            bridge.handle_command({"command": "update_config", "config": {"slot_reserve_sigma": 6.0}})
        with pytest.raises(Exception, match="harvest_floor_raid_share"):
            bridge.handle_command({"command": "update_config", "config": {"harvest_floor_raid_share": -0.1}})
    finally:
        bridge.close()


def test_bridge_apply_fleet_slot_holds_parity_with_planner(tmp_path: Path) -> None:
    bridge = _make_bridge(tmp_path)
    try:
        now = time.time()
        st = _state(now)
        # Seed high L_hi=4 on planet 101 so low_cap = 9 - 0 - 8 = 1 (no SPY action in list).
        # 1st low recycle fits in cap 1; 2nd low recycle is held; rich recycle (>= R_hi) passes!
        st = replace(
            st,
            raid_stats={
                "slot_yardstick_history": {
                    "empire": {
                        "hi_count_24h": 96,
                        "hi_rt_count": 96,
                        "hi_mean_rt_h": 1.0,
                        "r_hi": 200_000.0,
                        "r_hi_count": 96,
                    },
                    "by_planet": {
                        "101": {
                            "hi_count_24h": 96,
                            "hi_rt_count": 96,
                            "hi_mean_rt_h": 1.0,
                            "r_hi": 200_000.0,
                            "r_hi_count": 96,
                        }
                    },
                }
            },
        )
        low_rec_1 = PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=11,
            target_level=3,
            target_name="Rubble -> 02:310:05",
            reason="Harvest ~48,000 rubble (20h RT · 2,400 res/h)",
            executable_now=True,
        )
        low_rec_2 = PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=11,
            target_level=3,
            target_name="Rubble -> 02:311:05",
            reason="Harvest ~40,000 rubble (20h RT · 2,000 res/h)",
            executable_now=True,
        )
        rich_rec = PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=11,
            target_level=10,
            target_name="Rubble -> 02:380:13",
            reason="Harvest ~1,000,000 rubble (2h RT · 500,000 res/h)",
            executable_now=True,
        )
        held = bridge.ledgers.apply_fleet_slot_holds(st, [low_rec_1, low_rec_2, rich_rec], cfg=_cfg())
        assert held[0].executable_now is True
        assert held[1].executable_now is False
        assert "cap 1 low-value of 9 slots" in held[1].reason
        assert held[2].executable_now is True

        # Legacy switch lets all pass.
        unheld = bridge.ledgers.apply_fleet_slot_holds(
            st, [low_rec_1, low_rec_2, rich_rec], cfg=_cfg(slot_yardstick_enabled=False)
        )
        assert all(a.executable_now for a in unheld)
    finally:
        bridge.close()


def test_event_recycle_logs_event_slot_class_and_leaves_low_cap_for_regular_recycles(tmp_path: Path) -> None:
    bridge = _make_bridge(tmp_path)
    try:
        now = time.time()
        st = _state(now)
        bridge.state_cache.record_state(st, fetched_home=True)
        assert bridge.ctx.db is not None

        # Seed high-value history on planet 101 so L_hi=4 -> peak_hi=8, low_cap=9-1-8=0? Wait b10=8 -> 9 slots;
        # use L_hi=2.25 (54 launches @ 1h) -> peak_hi=ceil(2.25+2*1.5)=6 -> low_cap = 9 - 1 - 6 = 2.
        atk_seed = PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="02:381:09 (Spacia)",
            reason="Spacia raid",
            executable_now=True,
        )
        for idx in range(54):
            bridge.ctx.db.record_action(
                source="api",
                command="attack",
                action=atk_seed,
                executed=True,
                dry_run=False,
                message=f"Seed #{idx}",
                details={
                    "origin_planet_id": 101,
                    "slot_class": "high",
                    "flight_seconds_round_trip": 3600.0,
                    "value_per_slot_hour": 300_000.0,
                },
                ts=now - 3600.0 + idx,
            )

        ev_planned = PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=11,
            target_level=2,
            target_name="Rubble -> 02:382:05",
            reason="Rubblefields event: Harvest ~25,000 rubble at 02:382:05 with 2 Recycler(s) (1x clear · 10h RT · 2,500 res/h)",
            executable_now=True,
        )
        # Store planner action in plan_history just like Commander + /command recycle flow.
        bridge.ctx.plan_eval.plan_history.append((now, [ev_planned]))
        ev_cmd_act = PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=11,
            target_level=2,
            target_name="Rubble -> 02:382:05",
            reason="API recycle command",
            executable_now=True,
        )
        svc = ActionExecutionService(bridge.ctx, bridge.state_cache, bridge.intel_sync, bridge.lifecycle)
        bridge.ctx.live_executor = _StubExec("Dispatched recycle (2x s11) to [02:382:05] from [02:380:12].")
        svc.execute_and_summarize("recycle", None, st, ev_cmd_act, dry_run=False)

        # When rubble_event_bypass_low_cap is disabled, the cap governs event recycles so <R_hi logs "low".
        bridge.ctx.strategy_config = _cfg(rubble_event_bypass_low_cap=False)
        ev_governed = PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=11,
            target_level=2,
            target_name="Rubble -> 02:382:06",
            reason="Rubblefields event: Harvest ~25,000 rubble at 02:382:06 with 2 Recycler(s) (1x clear · 10h RT · 2,500 res/h)",
            executable_now=True,
        )
        bridge.ctx.live_executor = _StubExec("Dispatched recycle (2x s11) to [02:382:06] from [02:380:12].")
        svc.execute_and_summarize("recycle", None, st, ev_governed, dry_run=False)

        with bridge.ctx.db._store.repositories() as repos:  # noqa: SLF001
            sy_hist = query_raid_stats_detailed(repos.session, now=now + 10.0)["slot_yardstick_history"]
        cls_by_target = {row["target_coords"]: row["slot_class"] for row in sy_hist["recent_classes"]}
        assert cls_by_target["02:382:05"] == "event"
        assert cls_by_target["02:382:06"] == "low"
        assert sy_hist["by_planet"]["101"]["hi_count_24h"] == 54  # event never inflates L_hi!

        bridge.ctx.strategy_config = _cfg(rubble_event_bypass_low_cap=True)
        st_q = replace(
            st,
            active_queues=(
                QueueJob(
                    category="fleet",
                    name="Recycle → [02:382:05] Debris",
                    remaining_text="2h",
                    remaining_seconds=7200.0,
                    detail="Outbound · 2 Recycler",
                    origin_coords="02:380:12",
                ),
                QueueJob(
                    category="fleet",
                    name="Recycle → [02:382:06] Debris",
                    remaining_text="4h",
                    remaining_seconds=14400.0,
                    detail="Outbound · 2 Recycler",
                    origin_coords="02:380:12",
                ),
                QueueJob(
                    category="fleet",
                    name="Transport → [02:381:04] Colony-102",
                    remaining_text="30m",
                    remaining_seconds=1800.0,
                    detail="Outbound · 25 Recycler",
                    origin_coords="02:380:12",
                ),
            ),
            raid_stats={"slot_yardstick_history": sy_hist},
        )
        # low_cap=2: only 1 real low recycle ([02:382:06]) counts against low_cap,
        # because [02:382:05] is "event" and Transport with 25 Recyclers is "high"!
        reg_low = PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=11,
            target_level=3,
            target_name="Rubble -> 02:383:01",
            reason="Harvest ~30,000 rubble (10h RT · 3,000 res/h)",
            executable_now=True,
        )
        held = bridge.ledgers.apply_fleet_slot_holds(st_q, [reg_low], cfg=_cfg())
        assert held[0].executable_now is True
        dash_snap = bridge.ledgers.attach_raid_stats(st_q)
        bridge.state_cache.record_state(dash_snap, fetched_home=True)
        ov = bridge.handle_command({"command": "combat_overview", "refresh": False})
        emp_ys = ov["combat"]["slot_yardstick"]["empire"]
        assert (emp_ys["in_flight_high"], emp_ys["in_flight_low"], emp_ys["in_flight_event"]) == (1, 1, 1)
    finally:
        bridge.close()
