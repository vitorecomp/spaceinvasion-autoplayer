"""PostgreSQL 7-day telemetry query & dashboard/combat_overview parity tests for flight page cost."""

from __future__ import annotations

import json
from pathlib import Path
import time

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.db.config_store import save_strategy_config
from backend.db.models import (
    GalaxyScanHistory,
    HourlyProductionHistory,
    LootRecycleHourly,
    PlanEvalSample,
    RuntimeEvent,
)
from backend.db.queries import query_raid_stats_detailed
from backend.runtime.bridge import GameApiBridge


def _make_bridge(tmp_path: Path, **cfg_overrides: object) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(**cfg_overrides), cfg_path)
    return GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "page_cost.db",
    )


def _state(now_ts: float) -> GameState:
    p1 = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:12",
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={"b10": 9},
        resources=Resources(0, 1_000_000, 1_000_000, 1_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s11": 20},
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=101,
        planets=(p1,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 0},
        raid_targets=(
            {
                "coords": "02:380:13",
                "owner": "",
                "planet_name": "",
                "status_color": "free",
                "is_inactive": False,
                "is_spacia": False,
                "has_debris": True,
                "debris": {"pig_iron": 40_000, "metal": 0, "kryptonite": 0, "spice": 0},
            },
            {
                "coords": "02:380:14",
                "owner": "",
                "planet_name": "",
                "status_color": "free",
                "is_inactive": False,
                "is_spacia": False,
                "has_debris": True,
                "debris": {"pig_iron": 10_000, "metal": 0, "kryptonite": 0, "spice": 0},
            },
        ),
    )


@pytest.mark.usefixtures("pg_dsn")
def test_db_7d_page_cost_query_and_dashboard_combat_overview_parity(tmp_path: Path) -> None:
    now_ts = time.time()
    bridge = _make_bridge(
        tmp_path,
        allow_raids=True,
        allow_transport=False,
        allow_shipyard=False,
        allow_research=False,
        harvest_floor_r_hi_share=0.0,
        harvest_floor_raid_share=0.0,
        recycle_min_res_per_hour=0.0,
        flight_page_cost_enabled=True,
        recycle_hit_price_enabled=False,
    )
    try:
        assert bridge.ctx.db is not None
        base_ts = now_ts - 10.0 * 3600.0
        with bridge.ctx.db._store.repositories() as repos:
            sess = repos.session
            # Seed PlanEvalSamples across 2 processes; RECYCLE gained 28 pages across 4 launches -> 7.0 pages/flight.
            samples = [
                (base_ts, "b1", {"recycle": 5, "attack": 2, "transport": 10, "spy": 4, "galaxy": 100}),
                (base_ts + 7200.0, "b1", {"recycle": 19, "attack": 16, "transport": 25, "spy": 16, "galaxy": 1500}),
                (base_ts + 25_000.0, "b2", {"recycle": 14, "attack": 12, "transport": 12, "spy": 12, "galaxy": 1500}),
            ]
            for idx, (ts_v, boot_id, by_p) in enumerate(samples):
                sess.add(
                    PlanEvalSample(
                        sample_bucket=int(ts_v // 60) + idx,
                        ts=ts_v,
                        empire_json=json.dumps({"runtime": {"boot_id": boot_id}, "pages": {"by_purpose": by_p}}),
                    )
                )
            # Seed 3 gates (each 1.5h stopped) inside [base_ts, now_ts].
            for g in range(3):
                gt = base_ts + 500.0 + g * 8000.0
                sess.add(RuntimeEvent(ts=gt, kind="gate_detected", source="test"))
                sess.add(RuntimeEvent(ts=gt + 5400.0, kind="gate_cleared", source="test"))
            # Seed 2h of running minute samples & loot bucket -> ~7M res/h.
            for m in range(121):
                mt = base_ts + m * 60.0
                sess.add(HourlyProductionHistory(minute_bucket=int(mt // 60), recorded_at=mt))
            sess.add(
                LootRecycleHourly(
                    hour_bucket=int((base_ts // 3600) * 3600),
                    stolen_total=5_000_000.0,
                    recycled_total=3_000_000.0,
                )
            )
            sess.add(GalaxyScanHistory(ts=base_ts + 1000.0, galaxy=2, system=380))
            sess.flush()

        # Seed executed ActionHistory launches inside [base_ts, now_ts].
        for kind, cnt in (("RECYCLE", 4), ("ATTACK", 4), ("TRANSPORT", 5), ("SPY", 4)):
            act = PlannedAction(
                priority="P2", kind=kind, planet_id=101, planet_coords="02:380:12", target_name="02:380:13", reason=kind
            )
            for idx in range(cnt):
                bridge.ctx.db.record_action(
                    source="api",
                    command=kind.lower(),
                    action=act,
                    executed=True,
                    dry_run=False,
                    message=f"{kind} #{idx}",
                    ts=base_ts + 1200.0 + idx * 10.0,
                )

        with bridge.ctx.db._store.repositories() as repos:
            detailed = query_raid_stats_detailed(repos.session, now=now_ts)
        pc = detailed["page_cost_economics"]
        assert pc["gates_used"] == 3
        assert pc["using_default_price"] is False
        assert pc["median_stop_hours"] == 1.5
        assert pc["est_pages"]["RECYCLE"] == 7.0
        assert 1_500 <= pc["page_price_res"] <= 12_000

        bridge.ctx.raid_stats_cache = None
        bridge.ctx.raid_stats_cache_ts = 0.0
        st = bridge.ledgers.attach_raid_stats(_state(now_ts))
        bridge.state_cache.record_state(st, fetched_home=True)

        bridge.dashboard(refresh=False)
        bridge.wait_for_snapshot_rebuild()
        dash = bridge.dashboard(refresh=False)
        ov = bridge.handle_command({"command": "combat_overview", "refresh": False})
        for payload in (dash, ov):
            sy = payload["combat"]["slot_yardstick"]
            assert sy["page_cost_enabled"] is True
            assert sy["gates_used"] == 3
            assert sy["median_stop_hours"] == 1.5
            assert sy["est_pages"]["RECYCLE"] == 7.0
            assert sy["rejected_by_page_cost"]["RECYCLE"] == 1
            assert sy["rejected_by_floor"]["RECYCLE"] == 0
            assert sy["pages_saved_per_hour_est"] > 0.0

        # Toggling off via update_config immediately clears page-cost rejections.
        bridge.handle_command({"command": "update_config", "config": {"flight_page_cost_enabled": False}})
        bridge.publish_snapshot()
        dash_off = bridge.dashboard(refresh=False)
        assert dash_off["combat"]["slot_yardstick"]["page_cost_enabled"] is False
        assert dash_off["combat"]["slot_yardstick"]["rejected_by_page_cost"]["RECYCLE"] == 0
    finally:
        bridge.close()
