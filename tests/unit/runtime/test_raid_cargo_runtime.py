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

        bridge.dashboard(refresh=False)
        bridge.wait_for_snapshot_rebuild()
        dash = bridge.dashboard(refresh=False)
        combat = dash["combat"]
        assert isinstance(combat, dict)
        rc = combat["raid_cargo"]
        assert isinstance(rc, dict)
        assert rc["lootable_now"] == 114_000_000
        assert rc["want"] == 8_000_000
        assert rc["s3_owned"] == 7
        assert rc["s3_queued"] == 0
        assert rc["block"] == 10
        assert rc["factory_busy"] is False
        assert rc["loot_per_cargo_per_hour"] > 0.7
        assert rc["payback_hours"] is not None and rc["payback_hours"] <= 12.0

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
                    "raid_cargo_fast_payback_hours": 12.0,
                },
            }
        )
        assert upd["ok"] is True
        assert bridge.ctx.strategy_config.raid_cargo_auto is False
        assert bridge.ctx.strategy_config.raid_cargo_fill_share == pytest.approx(0.25)
        assert bridge.ctx.strategy_config.raid_cargo_max_transmitters == 300
        assert bridge.ctx.strategy_config.raid_cargo_fast_payback_hours == pytest.approx(12.0)

        with pytest.raises(Exception, match="raid_cargo_fill_share"):
            bridge.handle_command({"command": "update_config", "config": {"raid_cargo_fill_share": 0.01}})
        with pytest.raises(Exception, match="raid_cargo_fast_payback_hours"):
            bridge.handle_command({"command": "update_config", "config": {"raid_cargo_fast_payback_hours": 400.0}})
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


def test_battle_reports_in_db_drive_raid_cargo_payback_and_hybrid_rank(tmp_path: Path) -> None:
    import time

    from backend.parsing.models import InboxMessage, SpyReport

    bridge = _make_bridge(tmp_path)
    try:
        now = time.time()
        st = _sample_state()
        p1_lab = PlanetState(
            planet_id=st.planets[0].planet_id,
            name=st.planets[0].name,
            coords=st.planets[0].coords,
            temperature=st.planets[0].temperature,
            fields_used=st.planets[0].fields_used,
            fields_max=st.planets[0].fields_max,
            energy=st.planets[0].energy,
            planet_type=st.planets[0].planet_type,
            buildings={**st.planets[0].buildings, "b8": 8},
            resources=Resources(0, 5_000_000, 5_000_000, 500_000),
            storage=st.planets[0].storage,
            ships=st.planets[0].ships,
        )
        extras = tuple(
            PlanetState(
                planet_id=200 + i,
                name=f"Colony-{i}",
                coords=f"02:381:{1 + i:02d}",
                temperature=20,
                fields_used=10,
                fields_max=300,
                energy=EnergyBalance(500, 400),
                planet_type="normal",
                resources=Resources(),
                storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
            )
            for i in range(10)
        )
        st = GameState(
            universe_id=st.universe_id,
            user_id=st.user_id,
            nickname=st.nickname,
            timestamp=now,
            speedup_factor=st.speedup_factor,
            active_planet_id=st.active_planet_id,
            planets=(p1_lab, *extras),
            researches={"r1": 10, "r2": 10, "r3": 10, "r4": 8, "r5": 8, "r6": 7},
            specs=st.specs,
            raid_targets=({**st.raid_targets[0], "last_spied_ts": now - 600.0},),
        )
        bridge.state_cache.record_state(st, fetched_home=True)
        assert bridge.ctx.db is not None

        # Pre-dispatch SpyReport + executed ATTACK dispatches + matching hull-full won BattleReports in last 24h.
        # 2 trips * ~20M shortfall * 4.0h RT = ~320 hull-hours -> settles cleanly (>10 extra s3, block=10, payback<=12h).
        bridge.ctx.db.record_spy_report(
            SpyReport(
                target_coords="02:382:07",
                owner="Spacia",
                planet_name="Spacia",
                is_spacia=True,
                resources=Resources(25_000_000, 25_000_000, 25_000_000, 25_000_000),
                raw_text="Spy report",
            ),
            is_inactive=True,
            status_color="purple",
            ts=now - 50_000.0,
        )
        for trip_idx, off_s in enumerate((40_000.0, 25_000.0)):
            disp_ts = now - off_s
            bat_ts = disp_ts + 7_200.0
            atk_act = PlannedAction(
                priority="P2",
                kind="ATTACK",
                planet_id=101,
                planet_coords="02:380:12",
                target_name="02:382:07 (Spacia)",
                reason="Spacia raid [Fleet: 7x s3]",
            )
            bridge.ctx.db.record_action(
                source="api",
                command="attack",
                action=atk_act,
                executed=True,
                dry_run=False,
                message=f"Dispatched attack (7x s3) #{trip_idx}",
                details={"flight_seconds_round_trip": 14_400.0},
                ts=disp_ts,
            )
            bridge.ctx.db.record_game_messages(
                [
                    InboxMessage(
                        msg_uid=f"br-24h-{trip_idx}",
                        server_msg_id=f"br-24h-{trip_idx}",
                        folder_type="combat",
                        category="battle_report",
                        coords="02:382:07",
                        subject="Battle report",
                        body_text="Attacker wins",
                        parsed_data={
                            "outcome": "win",
                            "loot": {"pig_iron": 450_000, "metal": 450_000, "kryptonite": 450_000, "spice": 400_000},
                        },
                    )
                ],
                ts=bat_ts,
            )
        cmb_res = bridge.handle_command({"command": "combat_overview", "refresh": False})
        assert cmb_res["ok"] is True
        rc = cmb_res["combat"]["raid_cargo"]
        assert rc["loot_per_cargo_per_hour"] == pytest.approx(0.25, rel=0.05)
        assert rc["payback_hours"] is not None and rc["payback_hours"] <= 12.0
        assert rc["block"] == 10

        # In hybrid ai_planner mode, Raid cargo builds at P2 from surplus after P1 Research program (Warp engine).
        bridge.handle_command(
            {
                "command": "update_config",
                "config": {"allow_shipyard": True, "allow_research": True, "ai_adaptive_execution": False},
            }
        )
        bridge.ctx.db.record_ai_planner_run({"steps": [], "meta_parameters": {}}, set_active=True, ts=now)
        bridge.ctx.active_ai_cache = None
        bridge.ctx.auto_handoff_last_ts = now
        bridge.dashboard(refresh=False)
        bridge.wait_for_snapshot_rebuild()
        dash = bridge.dashboard(refresh=False)
        assert dash["combat"]["raid_cargo"] == rc
        assert bridge.ctx.last_state is not None
        actions = bridge.plan_assembly.plan_with_context(bridge.ctx.last_state)
        idx_rc = next(i for i, a in enumerate(actions) if a.kind == "BUILD_SHIP" and AI_RAID_CARGO_TAG in a.reason)
        idx_res = next(i for i, a in enumerate(actions) if a.kind == "RESEARCH" and "Warp engine" in a.target_name)
        assert actions[idx_rc].priority == "P2"
        assert actions[idx_rc].target_level == 10
        assert idx_res < idx_rc
    finally:
        bridge.close()
