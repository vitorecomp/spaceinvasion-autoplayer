"""Runtime integration tests for PG `view_price` metrics, preflight gates, and sweep cadence."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.db.config_store import save_strategy_config
from backend.db.models import HourlyProductionHistory, LootRecycleHourly, PlanEvalSample, RuntimeEvent
from backend.db.queries import query_raid_stats_detailed
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._exec_preflight import (
    check_hostile_live_galaxy_preflight,
    check_recycle_live_galaxy_preflight,
)
from backend.runtime.bridge._sweep_need import check_auto_sweep_blocked_locked, galaxy_block_max_age_seconds


def _make_bridge(tmp_path: Path, **cfg_overrides: object) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(**cfg_overrides), cfg_path)
    return GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "view_price.db",
    )


def _state(
    now_ts: float, *, raid_targets: tuple[dict[str, object], ...] = (), raid_stats: dict[str, object] | None = None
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
        buildings={"b10": 9},
        resources=Resources(0, 1_000_000, 1_000_000, 1_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s11": 20, "s3": 40, "s10": 5},
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=101,
        planets=(p1,),
        researches={"r4": 8, "r5": 8, "r6": 8},
        raid_targets=raid_targets,
        raid_stats=raid_stats or {},
    )


def test_db_query_reads_gate_galaxy_views_and_partitions_day_night_stops(tmp_path: Path) -> None:
    bridge = _make_bridge(tmp_path)
    now_ts = datetime(2026, 11, 25, 20, 0, tzinfo=timezone.utc).timestamp()
    base_ts = now_ts - 48.0 * 3600.0
    try:
        assert bridge.ctx.db is not None
        with bridge.ctx.db._store.repositories() as repos:
            sess = repos.session
            sess.add(
                PlanEvalSample(
                    sample_bucket=int(base_ts // 300),
                    ts=base_ts,
                    empire_json=json.dumps({"runtime": {"boot_id": "b1"}, "pages": {"by_purpose": {"galaxy": 10}}}),
                )
            )
            sess.add(
                PlanEvalSample(
                    sample_bucket=int((now_ts - 60.0) // 300),
                    ts=now_ts - 60.0,
                    empire_json=json.dumps({"runtime": {"boot_id": "b1"}, "pages": {"by_purpose": {"galaxy": 2_010}}}),
                )
            )
            for m in range(61):
                mt = base_ts + m * 60.0
                sess.add(HourlyProductionHistory(minute_bucket=int(mt // 60), recorded_at=mt))
            sess.add(
                LootRecycleHourly(
                    hour_bucket=int((base_ts // 3600) * 3600), stolen_total=10_000_000.0, recycled_total=0.0
                )
            )

            # 2 day stops (0.10h, 0.20h -> med 0.15h) + 2 disjoint quiet stops (2.0h, 10.0h -> med 6.0h), 400/500/600 views -> med 500.
            stops = [
                (datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc).timestamp(), 360.0, 400),
                (datetime(2026, 11, 24, 20, 0, tzinfo=timezone.utc).timestamp(), 720.0, 500),
                (datetime(2026, 11, 25, 0, 30, tzinfo=timezone.utc).timestamp(), 2.0 * 3600.0, 600),
                (datetime(2026, 11, 25, 4, 30, tzinfo=timezone.utc).timestamp(), 10.0 * 3600.0, 500),
            ]
            for det_t, dur_s, gviews in stops:
                sess.add(
                    RuntimeEvent(
                        ts=det_t,
                        kind="gate_detected",
                        source="test",
                        details_json=json.dumps({"galaxy_views_since_previous_gate": gviews}),
                    )
                )
                sess.add(RuntimeEvent(ts=det_t + dur_s, kind="gate_cleared", source="test"))
            sess.flush()

            detailed = query_raid_stats_detailed(sess, now=now_ts)
        pc = detailed["page_cost_economics"]
        assert pc["gates_used"] == 4
        assert pc["views_per_check"] == 500.0
        assert pc["day_stop_hours"] == 0.15
        assert pc["night_stop_hours"] == 6.0
        # 10M/h * 0.15 / 500 = 3,000 day; 10M/h * 6.0 / 500 = 120,000 night.
        assert pc["day_view_price_res"] == 3_000
        assert pc["night_view_price_res"] == 120_000
    finally:
        bridge.close()


@pytest.mark.parametrize("clock_offset_days", [0, 365, -365])
def test_preflight_and_sweep_enforce_view_price_without_galaxy_hits(tmp_path: Path, clock_offset_days: int) -> None:
    shift = timedelta(days=clock_offset_days)
    day_ts = (datetime(2026, 11, 25, 16, 0, tzinfo=timezone.utc) + shift).timestamp()
    night_ts = (datetime(2026, 11, 25, 5, 0, tzinfo=timezone.utc) + shift).timestamp()
    bridge = _make_bridge(tmp_path)
    try:
        econ = {
            "gates_used": 4,
            "fleet_res_per_run_hour": 2_000_000.0,
            "views_per_check": 500.0,
            "day_stop_hours": 0.75,
            "night_stop_hours": 37.5,
            "day_view_price_res": 3_000,
            "night_view_price_res": 150_000,
            "using_default_view_price": False,
            "quiet_bucket_window_utc": "00:00-08:00",
            "gate_stops": [
                {"hour_utc": 15, "minute_utc": 900, "stop_hours": 0.75},
                {"hour_utc": 17, "minute_utc": 1020, "stop_hours": 0.75},
                {"hour_utc": 2, "minute_utc": 120, "stop_hours": 37.5},
                {"hour_utc": 5, "minute_utc": 300, "stop_hours": 37.5},
            ],
        }
        rs = {"page_cost_economics": econ}
        bridge.ctx.raid_stats_cache = rs

        class _CountingClient:
            def __init__(self) -> None:
                self.galaxy_calls = 0

            def open_galaxy(self, galaxy: int, system: int) -> str:
                del galaxy, system
                self.galaxy_calls += 1
                return ""

        client = _CountingClient()
        targets = (
            {
                "coords": "02:380:14",
                "owner": "",
                "planet_name": "",
                "status_color": "free",
                "has_debris": True,
                "debris": {"pig_iron": 40_000, "metal": 0, "kryptonite": 0, "spice": 0},
            },
            {
                "coords": "02:380:15",
                "owner": "YellowLow",
                "planet_name": "LowY",
                "status_color": "yellow",
                "is_inactive": True,
                "is_spacia": False,
                "resources": {"pig_iron": 40_000, "metal": 0, "kryptonite": 0, "spice": 0},
            },
        )
        st_night = _state(night_ts, raid_targets=targets, raid_stats=rs)
        bridge.ctx.last_state = st_night

        rec_act = PlannedAction(
            priority="P1",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="02:380:14 (Debris)",
            reason="Recycle 40k",
            target_level=2,
            executable_now=True,
        )
        atk_yellow = PlannedAction(
            priority="P1",
            kind="ATTACK",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="02:380:15 (Yellow)",
            reason="Raid",
            executable_now=True,
        )

        # At night (150k/hit), both RECYCLE (40k < 150k) and yellow ATTACK (40k < 150k) abort with 0 galaxy hits!
        with patch("backend.runtime.bridge._exec_preflight.time.time", return_value=night_ts):
            _, rec_abort = check_recycle_live_galaxy_preflight(
                bridge.ctx,
                bridge.state_cache,
                bridge.intel_sync,
                client,  # type: ignore[arg-type]
                "execute_next",
                st_night,
                rec_act,
                serialize_action_fn=lambda a, s: {"kind": a.kind},
            )
            atk_abort = check_hostile_live_galaxy_preflight(
                bridge.ctx,
                bridge.intel_sync,
                client,  # type: ignore[arg-type]
                "execute_next",
                st_night,
                atk_yellow,
                serialize_action_fn=lambda a, s: {"kind": a.kind},
            )
        assert rec_abort is not None and "galaxy-hit price gate" in str(rec_abort["message"])
        assert "view-price:" in str(rec_abort["message"])
        assert atk_abort is not None and "view-price gate" in str(atk_abort["message"])
        assert client.galaxy_calls == 0

        # Sweep cadence scales dynamically (>= 4320m base) and defers during quiet hours & high view_price!
        assert galaxy_block_max_age_seconds(bridge.ctx, now_ts=night_ts) >= 4320.0 * 60.0
        assert galaxy_block_max_age_seconds(bridge.ctx, now_ts=day_ts) >= 4320.0 * 60.0
        assert galaxy_block_max_age_seconds(bridge.ctx, now_ts=night_ts) > galaxy_block_max_age_seconds(
            bridge.ctx, now_ts=day_ts
        )
        blk_night, rsn_night, _ = check_auto_sweep_blocked_locked(bridge.ctx, is_manual=False, now_ts=night_ts)
        blk_day, _rsn_day, _ = check_auto_sweep_blocked_locked(bridge.ctx, is_manual=False, now_ts=day_ts)
        assert blk_night is True and "view_price" in rsn_night
        assert blk_day is False

        # Configured operator quiet hours also defer inside the quiet window even when view_price is low.
        bridge.ctx.strategy_config = replace(bridge.ctx.strategy_config, operator_quiet_hours_utc="03:30-13:30")
        blk_qh, rsn_qh, _ = check_auto_sweep_blocked_locked(bridge.ctx, is_manual=False, now_ts=night_ts)
        assert blk_qh is True and "quiet hours" in rsn_qh.lower()
    finally:
        bridge.close()
