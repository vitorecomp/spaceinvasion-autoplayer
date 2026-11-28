"""Runtime, commander payload, executor, and DB telemetry tests for hub convoy."""

from __future__ import annotations

from pathlib import Path
import time

from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.db.config_store import save_strategy_config
from backend.db.queries.telemetry_summary import query_raid_stats_detailed
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._ledgers_plan_eval import record_plan_eval_sample
from backend.runtime.commander.payloads import action_to_command_payload, hold_busy_fleet_slots
from backend.session.executor._missions_helpers import compute_transport_cargo_and_ships
from tests.unit.planner.test_hub_convoy import _cfg


def _make_bridge(tmp_path: Path) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(_cfg(), cfg_path)
    return GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "hub_convoy.db",
    )


def _runtime_state(now: float) -> GameState:
    hub = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:12",
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 15, "b7": 12, "b8": 5, "b9": 10, "b10": 8},
        resources=Resources(0, 100_000, 100_000, 100_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
    )
    waiting_col = PlanetState(
        planet_id=102,
        name="Colony-102",
        coords="02:381:04",
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 15, "b7": 0, "b8": 5, "b9": 4, "b10": 4},
        resources=Resources(0, 600_000, 400_000, 300_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={},
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now,
        speedup_factor=20.0,
        active_planet_id=101,
        planets=(hub, waiting_col),
        researches={"r4": 8, "r5": 8, "r15": 2},
    )


def test_commander_payload_and_executor_honor_hub_convoy_hulls() -> None:
    st = _runtime_state(1_700_000_000.0)
    col = PlanetState(
        planet_id=102,
        name="Colony-102",
        coords="02:381:04",
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 15, "b9": 4, "b10": 4},
        resources=Resources(0, 600_000, 400_000, 300_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s3": 6, "s2": 10, "s1": 50, "s11": 40},
    )
    convoy = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=102,
        planet_coords="02:381:04",
        target_id=101,
        target_name="Transport -> 02:380:12 (Hub)",
        cost=Resources(0, 600_000, 400_000, 200_000),
        reason="Hub convoy: 1.2M (0.6M Metal, 0.4M Kryptonite, 0.2M Spice) from [02:381:04], keeps 0.1M Spice floor [5x s3]",
        executable_now=True,
    )
    payload = action_to_command_payload(convoy, dry_run=True)
    assert payload["command"] == "transport"
    assert payload["ships"] == {"s3": 5}

    safe_cargo, ships_to_send, err = compute_transport_cargo_and_ships(st, col, convoy)
    assert err is None
    assert ships_to_send == {"s3": 5}
    assert safe_cargo is not None and safe_cargo.pig_iron == 0

    # P2 ready large raid stays ahead of P2 Hub convoy during busy-slot re-sort.
    large_raid = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=102,
        planet_coords="02:381:04",
        target_name="02:381:09 [Large raid]",
        reason="Spacia raid [Large raid]",
        executable_now=True,
    )
    other_spy = PlannedAction(
        priority="P2",
        kind="SPY",
        planet_id=999,
        planet_coords="02:381:09",
        target_name="02:381:10",
        reason="Scout",
        executable_now=True,
    )
    sorted_acts = hold_busy_fleet_slots([convoy, large_raid, other_spy], {999: 10.0}, re_sort_priority=True)
    assert sorted_acts[0].kind == "ATTACK"


def test_db_telemetry_and_dashboard_expose_hub_convoy_stats(tmp_path: Path) -> None:
    bridge = _make_bridge(tmp_path)
    try:
        now = time.time()
        st = _runtime_state(now)
        bridge.state_cache.record_state(st, fetched_home=True)

        convoy_act = PlannedAction(
            priority="P2",
            kind="TRANSPORT",
            planet_id=102,
            planet_coords="02:381:04",
            target_id=101,
            target_name="Transport -> 02:380:12 (Hub)",
            cost=Resources(0, 600_000, 400_000, 200_000),
            reason="Hub convoy: 1.2M (0.6M Metal, 0.4M Kryptonite, 0.2M Spice) from [02:381:04], keeps 0.1M Spice floor [5x s3]",
            executable_now=True,
        )
        assert bridge.ctx.db is not None
        bridge.ctx.db.record_action(
            source="commander",
            command="transport",
            action=convoy_act,
            executed=True,
            dry_run=False,
            message="Dispatched transport",
            details={"cost": convoy_act.cost.to_dict(), "plan": {"tag": "hub_convoy"}},
        )
        bridge.ctx.raid_stats_cache = None
        bridge.ctx.raid_stats_cache_ts = 0.0
        bridge.ctx.dash_static_cache_json = None

        with bridge.ctx.db._store.repositories() as repos:  # noqa: SLF001
            detailed = query_raid_stats_detailed(repos.session, now=now)
        assert detailed["hub_convoy"] == {
            "flights_24h": 1,
            "sent_24h": {"pig_iron": 0, "metal": 600_000, "kryptonite": 400_000, "spice": 200_000},
        }

        bridge.publish_snapshot()
        dash = bridge.dashboard(refresh=False)
        hc_dash = dash["combat"]["hub_convoy"]
        assert hc_dash["flights_24h"] == 1
        assert hc_dash["sent_24h"]["metal"] == 600_000
        assert hc_dash["sent_24h"]["pig_iron"] == 0
        assert hc_dash["waiting_colonies"] == 1

        ov = bridge.handle_command({"command": "combat_overview", "refresh": False})
        assert ov["combat"]["hub_convoy"]["flights_24h"] == 1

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
        rows = bridge.ctx.db.get_plan_eval_samples(limit=5)
        assert rows
        empire = rows[-1]["empire"]
        assert empire["hub_convoy"]["flights_24h"] == 1
        assert empire["hub_convoy"]["sent_24h"]["kryptonite"] == 400_000
        assert empire["hub_convoy"]["waiting_colonies"] == 1

        # Settings validation accepts valid overrides and rejects negative bounds.
        bridge.handle_command({"command": "update_config", "config": {"hub_convoy_enabled": False}})
        assert bridge.ctx.strategy_config.hub_convoy_enabled is False
        import pytest

        with pytest.raises(Exception, match="hub_convoy_min_load"):
            bridge.handle_command({"command": "update_config", "config": {"hub_convoy_min_load": -1}})
        with pytest.raises(Exception, match="hub_convoy_spice_floor"):
            bridge.handle_command({"command": "update_config", "config": {"hub_convoy_spice_floor": -5}})
    finally:
        bridge.close()
