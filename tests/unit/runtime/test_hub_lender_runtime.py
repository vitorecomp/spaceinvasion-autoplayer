"""Runtime, yardstick telemetry, DB churn (returned_within_6h), dashboard, and config tests for hub_lender."""

from __future__ import annotations

from pathlib import Path
import time

import pytest

from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.db.config_store import save_strategy_config
from backend.db.queries.telemetry_summary import query_raid_stats_detailed
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._fleet_launch_telemetry import build_fleet_launch_telemetry
from backend.runtime.bridge._ledgers_plan_eval import record_plan_eval_sample
from backend.session.executor import ExecutionResult
from tests.unit.planner.test_hub_lender import _cfg

NOW = 1_700_000_000.0


def _make_bridge(tmp_path: Path) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(_cfg(), cfg_path)
    return GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "hub_lender.db",
    )


def _runtime_state(now: float) -> GameState:
    hub = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:12",
        temperature=20,
        fields_used=60,
        fields_max=300,
        energy=EnergyBalance(10_000, 4_000),
        planet_type="normal",
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 15, "b7": 12, "b8": 12, "b9": 13, "b10": 11, "b17": 1},
        resources=Resources(2_000_000, 67_000_000, 41_400_000, 12_200_000),
        storage=Resources(100_000_000, 100_000_000, 100_000_000, 100_000_000),
        ships={"s3": 60},
    )
    col = PlanetState(
        planet_id=102,
        name="Colony-102",
        coords="02:380:06",
        temperature=20,
        fields_used=60,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={"b1": 12, "b2": 12, "b3": 16, "b4": 10, "b7": 8, "b8": 0, "b9": 6, "b10": 4},
        resources=Resources(0, 800_000, 100_000, 300_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s3": 10},
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now,
        speedup_factor=20.0,
        active_planet_id=101,
        planets=(hub, col),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 2},
    )


def test_db_churn_returned_within_6h_dashboard_plan_eval_and_config_validation(tmp_path: Path) -> None:
    now = time.time()
    bridge = _make_bridge(tmp_path)
    try:
        st = _runtime_state(now)
        bridge.state_cache.record_state(st, fetched_home=True)
        assert bridge.ctx.db is not None

        # Yardstick telemetry on a Hub loan launch records RT, value_total, res/h, and slot_class="high".
        loan_act = PlannedAction(
            priority="P1",
            kind="TRANSPORT",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=102,
            target_name="Transport -> 02:380:06 (Colony-102)",
            cost=Resources(0, 0, 1_225_700, 0),
            reason="Hub loan: 1.23M Kryptonite to [02:380:06] for Fusion plant 28 [5x s3]",
            executable_now=True,
        )
        tel = build_fleet_launch_telemetry(
            bridge.ctx,
            st,
            ExecutionResult(executed=True, dry_run=False, action=loan_act, message="Dispatched 5x Transmitter"),
        )
        assert tel is not None
        assert tel["origin_planet_id"] == 101
        assert tel["flight_seconds_round_trip"] > 0
        assert tel["value_total"] == 1_225_700
        assert tel["value_per_slot_hour"] > 0.0
        assert tel["slot_class"] == "high"

        # Loan 1 landed 5h ago (RT=7200s -> 1-way 3600s -> launched 6h ago), and colony sent a convoy 3h later -> churn=1.
        bridge.ctx.db.record_action(
            source="commander",
            command="transport",
            action=PlannedAction(
                priority="P1",
                kind="TRANSPORT",
                planet_id=101,
                planet_coords="02:380:12",
                target_id=102,
                target_name="Transport -> 02:380:06 (Colony-102)",
                cost=Resources(0, 0, 1_225_700, 0),
                reason="Hub loan: 1.23M Kryptonite to [02:380:06] for Fusion plant 28 [5x s3]",
                executable_now=True,
            ),
            executed=True,
            dry_run=False,
            message="Dispatched 5x Transmitter",
            details={
                "cost": {"pig_iron": 0, "metal": 0, "kryptonite": 1_225_700, "spice": 0},
                "flight_seconds_round_trip": 7200.0,
                "value_total": 1_225_700,
                "value_per_slot_hour": 612_850.0,
                "slot_class": "high",
                "plan": {
                    "tag": "hub_lender",
                    "reason": "Hub loan: 1.23M Kryptonite to [02:380:06] for Fusion plant 28",
                },
            },
            ts=now - 6.0 * 3600.0,
        )
        bridge.ctx.db.record_action(
            source="commander",
            command="transport",
            action=PlannedAction(
                priority="P2",
                kind="TRANSPORT",
                planet_id=102,
                planet_coords="02:380:06",
                target_id=101,
                target_name="Transport -> 02:380:12 (Hub)",
                cost=Resources(0, 500_000, 0, 0),
                reason="Hub convoy: 0.5M (0.5M Metal) from [02:380:06], keeps 0.1M Spice floor [2x s3]",
                executable_now=True,
            ),
            executed=True,
            dry_run=False,
            message="Dispatched 2x Transmitter",
            details={
                "cost": {"pig_iron": 0, "metal": 500_000, "kryptonite": 0, "spice": 0},
                "plan": {"tag": "hub_convoy"},
            },
            ts=now - 2.0 * 3600.0,
        )
        # Loan 2 landed 2000s ago (< 3600s cooldown), no return convoy yet -> churn stays 1, cooldown blocks 102.
        bridge.ctx.db.record_action(
            source="commander",
            command="transport",
            action=PlannedAction(
                priority="P1",
                kind="TRANSPORT",
                planet_id=101,
                planet_coords="02:380:12",
                target_id=102,
                target_name="Transport -> 02:380:06 (Colony-102)",
                cost=Resources(0, 400_000, 0, 0),
                reason="Hub loan: 0.40M Metal to [02:380:06] for Mine 15 [2x s3]",
                executable_now=True,
            ),
            executed=True,
            dry_run=False,
            message="Dispatched 2x Transmitter",
            details={
                "cost": {"pig_iron": 0, "metal": 400_000, "kryptonite": 0, "spice": 0},
                "flight_seconds_round_trip": 3600.0,
                "plan": {"tag": "hub_lender"},
            },
            ts=now - 3800.0,
        )

        with bridge.ctx.db._store.repositories() as repos:  # noqa: SLF001
            detailed = query_raid_stats_detailed(repos.session, now=now)
        assert detailed["hub_lender"] == {
            "flights_24h": 2,
            "sent_24h": {"pig_iron": 0, "metal": 400_000, "kryptonite": 1_225_700, "spice": 0},
            "returned_within_6h": 1,
        }
        assert "102" in detailed["hub_lender_cooldowns"]

        bridge.ctx.raid_stats_cache = None
        bridge.ctx.dash_static_cache_json = None
        dash = bridge.dashboard(refresh=False)
        hl_dash = dash["combat"]["hub_lender"]
        assert hl_dash["enabled"] is True
        assert hl_dash["flights_24h"] == 2
        assert hl_dash["returned_within_6h"] == 1
        assert hl_dash["sent_24h"]["kryptonite"] == 1_225_700
        assert hl_dash["horizon_reserve"] == {
            "pig_iron": 0,
            "metal": 42_000_000,
            "kryptonite": 28_000_000,
            "spice": 7_000_000,
        }
        assert hl_dash["reserve_starbases"] == 14
        assert hl_dash["reserve_basis"] == "level 1 built, 12 h"
        assert (
            hl_dash["lendable"]["metal"] == 15_994_200
        )  # 67M - 42M horizon - 9M s16 squadron (3x) - 800 res - 5k cushion

        ov = bridge.handle_command({"command": "combat_overview", "refresh": False})
        assert ov["combat"]["hub_lender"]["flights_24h"] == 2
        assert ov["combat"]["hub_lender"]["returned_within_6h"] == 1
        assert ov["combat"]["hub_lender"]["reserve_starbases"] == 14
        assert ov["combat"]["hub_lender"]["reserve_basis"] == "level 1 built, 12 h"

        enriched = bridge.ledgers.attach_raid_stats(st)
        stored = record_plan_eval_sample(
            bridge.ctx,
            enriched,
            [],
            active_plan_result=None,
            active_rec=None,
            cfg=bridge.ctx.strategy_config,
            planner_mode="priority",
            now_ts=now + 400.0,
        )
        assert stored is True
        samples = bridge.ctx.db.get_plan_eval_samples(limit=5)
        assert samples
        empire = samples[-1]["empire"]
        assert empire["hub_lender"]["flights_24h"] == 2
        assert empire["hub_lender"]["returned_within_6h"] == 1
        assert empire["hub_lender"]["horizon_reserve"]["metal"] == 42_000_000

        bridge.handle_command({"command": "update_config", "config": {"hub_lender_enabled": False}})
        assert bridge.ctx.strategy_config.hub_lender_enabled is False
        with pytest.raises(Exception, match="hub_lender_convoy_cooldown_seconds"):
            bridge.handle_command({"command": "update_config", "config": {"hub_lender_convoy_cooldown_seconds": -1}})
    finally:
        bridge.close()
