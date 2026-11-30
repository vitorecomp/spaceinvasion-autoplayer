"""PostgreSQL 48h RECYCLE median & bridge plan runtime integration tests for A2 ATTACK yield holds."""

from __future__ import annotations

from pathlib import Path
import time
from unittest.mock import patch

import pytest

from backend.combat.slot_yardstick import extract_recycle_median_rph_48h
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.db.config_store import save_strategy_config
from backend.planner.plan_eval_fleet import hold_labels
from backend.runtime.bridge import GameApiBridge


def _make_bridge(tmp_path: Path, **cfg_overrides: object) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(**cfg_overrides), cfg_path)
    with patch("time.time", return_value=time.time() - 601.0):
        return GameApiBridge(
            debug_port=0,
            config_path=cfg_path,
            env_file=tmp_path / ".env",
            log_dir=tmp_path / "logs",
            db_path=tmp_path / "low_cap_raids.db",
        )


def _state(
    now_ts: float,
    *,
    ships: dict[str, int] | None = None,
    fleet_base: int = 9,
    include_debris: bool = False,
) -> GameState:
    p1 = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:12",
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 10, "b9": 12, "b10": fleet_base},
        resources=Resources(0, 1_000_000, 1_000_000, 1_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s2": 20} if ships is None else dict(ships),
    )
    targets: list[dict[str, object]] = [
        {
            "coords": "02:381:05",
            "owner": "Spacia",
            "planet_name": "Spacia",
            "status_color": "inactive",
            "is_inactive": True,
            "is_spacia": True,
            "resources": {"pig_iron": 60_000, "metal": 60_000, "kryptonite": 60_000, "spice": 0},
            "ships": {},
            "defense": {},
            "spy_ts": now_ts - 600.0,
            "spy_fresh": True,
        },
        {
            "coords": "02:100:09",
            "owner": "Spacia",
            "planet_name": "Spacia",
            "status_color": "inactive",
            "is_inactive": True,
            "is_spacia": True,
            "resources": {"pig_iron": 30_000, "metal": 30_000, "kryptonite": 30_000, "spice": 0},
            "ships": {},
            "defense": {},
            "spy_ts": now_ts - 600.0,
            "spy_fresh": True,
        },
    ]
    if include_debris:
        targets.append(
            {
                "coords": "02:380:13",
                "owner": "Debris",
                "planet_name": "Debris",
                "status_color": "free",
                "is_inactive": False,
                "is_spacia": False,
                "debris": {"pig_iron": 50_000, "metal": 50_000},
                "resources": {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0},
                "ships": {},
                "defense": {},
            }
        )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=101,
        planets=(p1,),
        researches={"r4": 8, "r5": 8, "r6": 8},
        raid_targets=tuple(targets),
    )


@pytest.mark.usefixtures("pg_dsn")
def test_db_48h_recycle_median_gates_low_yield_attack_via_bridge(tmp_path: Path) -> None:
    now_ts = time.time()
    bridge = _make_bridge(
        tmp_path,
        allow_raids=True,
        allow_galaxy_scan=False,
        allow_colonize=False,
        allow_transport=False,
        allow_shipyard=False,
        allow_research=False,
        reserved_spy_slots=0,
        harvest_floor_r_hi_share=0.0,
        harvest_floor_raid_share=0.0,
        recycle_min_res_per_hour=0.0,
        flight_page_cost_enabled=False,
        slot_yardstick_enabled=True,
    )
    try:
        assert bridge.ctx.db is not None
        rec_act = PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="02:380:13",
            reason="RECYCLE",
        )
        # Seed RECYCLE rows: 3 within rolling 48h (including >24h at 36h and 47h) -> median 15,000.0 res/h.
        # One stale outlier at 49h ago must be ignored by the 48h cutoff.
        samples = (
            (now_ts - 49.0 * 3600.0, 999_999.0),
            (now_ts - 47.0 * 3600.0, 14_000.0),
            (now_ts - 36.0 * 3600.0, 16_000.0),
            (now_ts - 6.0 * 3600.0, 15_000.0),
        )
        for idx, (ts_v, rph) in enumerate(samples):
            bridge.ctx.db.record_action(
                source="api",
                command="recycle",
                action=rec_act,
                executed=True,
                dry_run=False,
                message=f"recycle #{idx}",
                details={"origin_planet_id": 101, "value_per_slot_hour": rph},
                ts=ts_v,
            )

        bridge.ctx.raid_stats_cache = None
        bridge.ctx.raid_stats_cache_ts = 0.0
        stats = bridge.ctx.db.get_raid_stats()
        assert extract_recycle_median_rph_48h(stats) == pytest.approx(15_000.0, abs=0.01)

        # 1) Non-competing s2 raid (zero ready harvests) passes above page+fuel even below 48h recycle median.
        st = bridge.ledgers.attach_raid_stats(_state(now_ts))
        bridge.state_cache.record_state(st, fetched_home=True)
        bridge.dashboard(refresh=False)
        bridge.wait_for_snapshot_rebuild()
        dash = bridge.dashboard(refresh=False)
        acts = [row for row in (dash.get("plan") or []) if isinstance(row, dict) and row.get("kind") == "ATTACK"]
        by_coord = {str(a.get("target_name", "")).split()[0]: a for a in acts}

        assert by_coord["02:381:05"]["executable_now"] is True
        assert by_coord["02:100:09"]["executable_now"] is True

        # 2) Distant guarded target whose expected loot (9,000) is below heavy fleet fuel (~24,734) is held!
        st_unprof = _state(now_ts, ships={"s5": 100}, fleet_base=9, include_debris=False)
        st_unprof = GameState(
            universe_id=st_unprof.universe_id,
            user_id=st_unprof.user_id,
            nickname=st_unprof.nickname,
            timestamp=st_unprof.timestamp,
            active_planet_id=st_unprof.active_planet_id,
            planets=st_unprof.planets,
            researches=st_unprof.researches,
            raid_targets=(
                {
                    "coords": "02:050:09",
                    "owner": "Spacia",
                    "planet_name": "Spacia",
                    "status_color": "inactive",
                    "is_inactive": True,
                    "is_spacia": True,
                    "resources": {"pig_iron": 6_000, "metal": 6_000, "kryptonite": 6_000, "spice": 0},
                    "ships": {},
                    "defense": {"d1": 5},
                    "spy_ts": now_ts - 600.0,
                    "spy_fresh": True,
                },
            ),
        )
        bridge.state_cache.record_state(bridge.ledgers.attach_raid_stats(st_unprof), fetched_home=True)
        bridge.dashboard(refresh=False)
        bridge.wait_for_snapshot_rebuild()
        dash_unprof = bridge.dashboard(refresh=False)
        acts_unprof = [
            row for row in (dash_unprof.get("plan") or []) if isinstance(row, dict) and row.get("kind") == "ATTACK"
        ]
        by_coord_unprof = {str(a.get("target_name", "")).split()[0]: a for a in acts_unprof}
        assert by_coord_unprof["02:050:09"]["executable_now"] is False
        assert hold_labels(str(by_coord_unprof["02:050:09"].get("reason") or "")) == ["expected loot below fuel cost"]
    finally:
        bridge.close()
