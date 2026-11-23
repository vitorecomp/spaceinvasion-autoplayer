"""Runtime bridge and API integration tests for raid cargo (`combat.raid_cargo`, config, postprocess)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
)
from backend.planner.heuristics import AI_RAID_CARGO_TAG
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._exec_postprocess import (
    ExecutionHooks,
    apply_raid_transport_ship_colony_effects,
)
from backend.session.executor import ExecutionResult


def _make_bridge(tmp_path: Path) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(planner_mode="ai_planner", ai_adaptive_execution=True), cfg_path)
    return GameApiBridge(
        client_factory=lambda _p: MagicMock(),
        config_path=cfg_path,
        db_path=tmp_path / "raid_cargo.db",
        log_dir=None,
    )


def _sample_state() -> GameState:
    p1 = PlanetState(
        planet_id=101,
        name="Home",
        coords="02:380:12",
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(500, 400),
        planet_type="normal",
        buildings={"b1": 15, "b2": 10, "b3": 15, "b4": 15, "b9": 10, "b10": 8},
        resources=Resources(0, 5_000_000, 5_000_000, 0),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s3": 7},
    )
    tgt = {
        "coords": "02:382:07",
        "owner": "Spacia",
        "planet_name": "Spacia",
        "is_spacia": True,
        "status_color": "purple",
        "has_spy_intel": True,
        "last_spied_ts": 1_700_000_000.0,
        "resources": {"pig_iron": 0, "metal": 100_000_000, "kryptonite": 100_000_000, "spice": 0},
        "fleet": {},
        "defense": {},
    }
    return GameState(
        universe_id=1,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_001_000.0,
        speedup_factor=20.0,
        active_planet_id=101,
        planets=(p1,),
        researches={"r4": 8, "r5": 8},
        specs={"fleeter": 2},
        raid_targets=(tgt,),
    )


def test_dashboard_combat_overview_and_config_validation(tmp_path: Path) -> None:
    bridge = _make_bridge(tmp_path)
    try:
        st = _sample_state()
        bridge.state_cache.record_state(st, fetched_home=True)

        dash = bridge.dashboard(refresh=False)
        combat = dash["combat"]
        assert isinstance(combat, dict)
        rc = combat["raid_cargo"]
        assert isinstance(rc, dict)
        assert rc["lootable_now"] == 114_000_000
        assert rc["want"] == 57_000_000
        assert rc["s3_owned"] == 7
        assert rc["s3_queued"] == 0
        assert rc["block"] == 40
        assert rc["factory_busy"] is False

        cmb_res = bridge.handle_command({"command": "combat_overview", "refresh": False})
        assert cmb_res["ok"] is True
        assert cmb_res["combat"]["raid_cargo"] == rc

        upd = bridge.handle_command(
            {
                "command": "update_config",
                "config": {
                    "raid_cargo_auto": False,
                    "raid_cargo_fill_share": 0.25,
                    "raid_cargo_max_transmitters": 300,
                },
            }
        )
        assert upd["ok"] is True
        assert bridge.ctx.strategy_config.raid_cargo_auto is False
        assert bridge.ctx.strategy_config.raid_cargo_fill_share == pytest.approx(0.25)
        assert bridge.ctx.strategy_config.raid_cargo_max_transmitters == 300

        with pytest.raises(Exception, match="raid_cargo_fill_share"):
            bridge.handle_command({"command": "update_config", "config": {"raid_cargo_fill_share": 0.01}})
    finally:
        bridge.close()


def test_postprocess_exempts_raid_cargo_from_infra_and_spare_ledgers(tmp_path: Path) -> None:
    bridge = _make_bridge(tmp_path)
    try:
        st = _sample_state()
        act = PlannedAction(
            priority="P2",
            kind="BUILD_SHIP",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=3,
            target_name="Transmitter",
            target_level=40,
            cost=Resources(metal=25_000, kryptonite=25_000),
            reason=f"{AI_RAID_CARGO_TAG} 40 Transmitters: lootable 114.0M, cargo 1.8M, want 57.0M",
            executable_now=True,
        )
        res = ExecutionResult(action=act, executed=True, dry_run=False, message="Ordered 40x Transmitter")
        recorded_infra: list[int] = []
        recorded_spare: list[int] = []
        hooks = ExecutionHooks(
            on_record_infra_transport_spend=lambda _a, q: recorded_infra.append(q),
            on_record_spare_ship_spend=lambda _a, q: recorded_spare.append(q),
        )
        apply_raid_transport_ship_colony_effects(
            bridge.ctx,
            bridge.state_cache,
            bridge.intel_sync,
            bridge.lifecycle,
            hooks,
            st,
            res,
            "build_ship",
        )
        assert recorded_infra == []
        assert recorded_spare == []
    finally:
        bridge.close()
