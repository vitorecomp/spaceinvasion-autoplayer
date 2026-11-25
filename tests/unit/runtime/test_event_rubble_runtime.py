"""Runtime, DB recycle-counting, bounded Space Pass recheck, and dashboard parity tests for `event-rubble`."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import time
from zoneinfo import ZoneInfo

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.db.config_store import save_strategy_config
from backend.db.models.messages import RecycleReport
from backend.db.queries._rubble_event import is_full_rubble_report, query_rubble_event_clears_since
from backend.planner.heuristics import plan_actions
from backend.planner.plan_eval import build_plan_eval_sample
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._event_calendar import is_rubble_space_pass_recheck_due, mark_rubble_goal_recheck_done
from backend.runtime.bridge._ledgers_universe import record_universe_status

_BERLIN = ZoneInfo("Europe/Berlin")


def _berlin_ts(year: int, month: int, day: int, hour: int = 12) -> float:
    return datetime(year, month, day, hour, 0, tzinfo=_BERLIN).timestamp()


def _make_bridge(tmp_path: Path, **cfg_overrides: object) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(**cfg_overrides), cfg_path)
    return GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "event_rubble.db",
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
                "debris": {"pig_iron": 30_000, "metal": 10_000, "kryptonite": 0, "spice": 0},
            },
            {
                "coords": "02:100:05",
                "owner": "",
                "planet_name": "",
                "status_color": "free",
                "is_inactive": False,
                "is_spacia": False,
                "has_debris": True,
                "debris": {"pig_iron": 25_000, "metal": 15_000, "kryptonite": 0, "spice": 0},
            },
        ),
    )


@pytest.mark.usefixtures("pg_dsn")
def test_recycle_report_full_clear_count_and_bounded_space_pass_recheck(tmp_path: Path) -> None:
    assert is_full_rubble_report(
        cargo_capacity=40_000,
        debris_avail_pig=20_000,
        debris_avail_metal=10_000,
        harvested_pig_iron=20_000,
        harvested_metal=10_000,
        harvested_kryptonite=0,
        harvested_spice=0,
    )
    assert not is_full_rubble_report(
        cargo_capacity=40_000,
        debris_avail_pig=60_000,
        debris_avail_metal=0,
        harvested_pig_iron=40_000,
        harvested_metal=0,
        harvested_kryptonite=0,
        harvested_spice=0,
    )
    assert not is_full_rubble_report(
        cargo_capacity=40_000,
        debris_avail_pig=0,
        debris_avail_metal=0,
        harvested_pig_iron=0,
        harvested_metal=0,
        harvested_kryptonite=0,
        harvested_spice=0,
    )

    bridge = _make_bridge(tmp_path, space_pass_status_enabled=True, allow_raids=True)
    try:
        base_ts = _berlin_ts(2026, 11, 28, 10)
        record_universe_status(
            bridge.ctx,
            planet_limit=10,
            shop_extra=0,
            event_calendar={
                "active_event": "rubblefields",
                "entries": [
                    {
                        "slug": "rubblefields",
                        "name": "Rubblefields",
                        "start_date": "2026-11-27",
                        "end_date": "2026-12-03",
                        "active": True,
                    }
                ],
            },
            ts=base_ts,
        )
        with bridge.ctx.db._store.repositories() as repos:
            repos.session.add_all(
                [
                    RecycleReport(
                        ts=base_ts + 120.0,
                        msg_uid="rr-full-1",
                        coords="02:380:13",
                        recycler_count=2,
                        cargo_capacity=40_000,
                        debris_avail_pig=20_000,
                        debris_avail_metal=10_000,
                        harvested_pig_iron=20_000,
                        harvested_metal=10_000,
                    ),
                    RecycleReport(
                        ts=base_ts + 240.0,
                        msg_uid="rr-partial-cap",
                        coords="02:380:14",
                        recycler_count=2,
                        cargo_capacity=40_000,
                        debris_avail_pig=80_000,
                        debris_avail_metal=0,
                        harvested_pig_iron=40_000,
                        harvested_metal=0,
                    ),
                    RecycleReport(
                        ts=base_ts + 300.0,
                        msg_uid="rr-miss",
                        coords="02:380:15",
                        recycler_count=2,
                        cargo_capacity=40_000,
                        debris_avail_pig=0,
                        debris_avail_metal=0,
                        harvested_pig_iron=0,
                        harvested_metal=0,
                    ),
                ]
            )
            repos.session.flush()
            assert query_rubble_event_clears_since(repos.session, since_ts=base_ts, now=base_ts + 400.0) == 1

        sp_below = {
            "read_ts": base_ts,
            "tasks": [{"name": "Recycle 100 full rubblefields", "done": 98, "goal": 100, "free_collected": False}],
        }
        # 1h later, effective_done=99 < 100 -> not due yet (< 3h interval).
        due_1h, key_1h = is_rubble_space_pass_recheck_due(bridge.ctx, sp_below, now_ts=base_ts + 3600.0)
        assert (due_1h, key_1h) == (False, None)
        # 3h later -> due for periodic check.
        due_3h, key_3h = is_rubble_space_pass_recheck_due(bridge.ctx, sp_below, now_ts=base_ts + 3.0 * 3600.0 + 1.0)
        assert (due_3h, key_3h) == (True, None)

        # If Space Pass was at 99 + 1 local clear = 100, trigger one-time goal-reached check early.
        sp_99 = {
            "read_ts": base_ts,
            "tasks": [{"name": "Recycle 100 full rubblefields", "done": 99, "goal": 100, "free_collected": False}],
        }
        due_goal, period_key = is_rubble_space_pass_recheck_due(bridge.ctx, sp_99, now_ts=base_ts + 600.0)
        assert due_goal is True and period_key is not None
        mark_rubble_goal_recheck_done(bridge.ctx, period_key, ts=base_ts + 600.0)
        assert is_rubble_space_pass_recheck_due(bridge.ctx, sp_99, now_ts=base_ts + 700.0) == (False, None)
    finally:
        bridge.close()


@pytest.mark.usefixtures("pg_dsn")
def test_dashboard_combat_overview_and_plan_eval_parity(tmp_path: Path) -> None:
    now_ts = time.time()
    today_iso = datetime.fromtimestamp(now_ts, tz=_BERLIN).date().isoformat()
    bridge = _make_bridge(
        tmp_path,
        allow_raids=True,
        allow_transport=False,
        allow_shipyard=False,
        allow_research=False,
        harvest_floor_r_hi_share=0.10,
        harvest_floor_raid_share=0.0,
        recycle_min_res_per_hour=0.0,
    )
    try:
        record_universe_status(
            bridge.ctx,
            planet_limit=10,
            shop_extra=0,
            event_calendar={
                "active_event": "spacia_raid",
                "entries": [
                    {
                        "slug": "spacia_raid",
                        "name": "Spacia-Raid",
                        "start_date": today_iso,
                        "end_date": today_iso,
                        "active": True,
                        "boost": True,
                    }
                ],
            },
            ts=now_ts,
        )
        assert bridge.ctx.db is not None
        seed_act = PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="02:381:09 (Spacia)",
            reason="Spacia raid",
            executable_now=True,
        )
        for idx in range(6):
            bridge.ctx.db.record_action(
                source="api",
                command="attack",
                action=seed_act,
                executed=True,
                dry_run=False,
                message=f"Won raid #{idx}",
                details={
                    "origin_planet_id": 101,
                    "slot_class": "high",
                    "flight_seconds_round_trip": 3600.0,
                    "value_per_slot_hour": 200_000.0,
                },
                ts=now_ts - 600.0 + idx,
            )
        bridge.ctx.raid_stats_cache = None
        bridge.ctx.raid_stats_cache_ts = 0.0
        st = bridge.ledgers.attach_raid_stats(_state(now_ts))
        bridge.state_cache.record_state(st, fetched_home=True)

        dash = bridge.dashboard(refresh=False)
        overview = bridge.handle_command({"command": "combat_overview", "refresh": False})
        for payload in (dash, overview):
            sy = payload["combat"]["slot_yardstick"]
            assert sy["harvest_floor_r_hi_share"] == 0.10
            assert sy["harvest_floor_rejected_count"] == 1
            assert sy["harvest_floor_rejected_value_per_day"] > 0.0
            ev = payload["combat"]["event_rubble"]
            assert ev["active_event"] == "spacia_raid"
            assert ev["rubblefields"]["active"] is False

        acts = plan_actions(st, config=bridge.ctx.strategy_config, now_ts=now_ts)
        sample = build_plan_eval_sample(st, acts, config=bridge.ctx.strategy_config, now_ts=now_ts)
        assert sample["empire"]["event_rubble"]["active_event"] == "spacia_raid"
        assert sample["empire"]["slot_yardstick"]["R_hi"] == 200_000.0
    finally:
        bridge.close()
