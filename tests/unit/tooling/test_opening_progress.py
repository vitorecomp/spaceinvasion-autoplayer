"""Hermetic unit and disposable-PostgreSQL tests for `scripts/opening_progress.py`."""

from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import subprocess
import sys

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from scripts.opening_progress import (
    compute_opening_progress,
    format_opening_progress,
    main,
    parse_t0,
)

REPO_ROOT: Path = Path(__file__).resolve().parents[3]
HOUR: float = 3600.0
T0: float = parse_t0("2026-12-01T00:00:00Z")


def _planet(
    pid: int,
    coords: str,
    *,
    planet_type: str = "normal",
    fields_max: int = 315,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type=planet_type,
        temperature=10,
        fields_used=12,
        fields_max=fields_max,
        resources=Resources(pig_iron=5_000, metal=5_000, kryptonite=4_000, spice=2_000),
        storage=Resources(pig_iron=50_000, metal=50_000, kryptonite=50_000, spice=50_000),
        energy=EnergyBalance(produced=400, used=300),
        buildings={"b1": 10, "b2": 10, "b3": 10, "b4": 7},
    )


def _state(
    ts: float,
    *,
    normal_count: int,
    r4: int,
    asteroids: int = 0,
    speedup: float = 20.0,
) -> GameState:
    pls = [_planet(100 + i, f"02:380:{i + 1:02d}") for i in range(normal_count)]
    for j in range(asteroids):
        pls.append(_planet(900 + j, f"02:380:{j + 1:02d}", planet_type="asteroid", fields_max=10))
    return GameState(
        universe_id=32,
        user_id=42,
        nickname="opener",
        timestamp=ts,
        planets=tuple(pls),
        active_planet_id=100,
        researches={"r1": 4, "r2": 1, "r3": 2, "r4": r4},
        speedup_factor=speedup,
    )


def test_compute_opening_progress_handles_pending_and_undersized_cap_bounce() -> None:
    rows: dict[str, list[tuple[object, ...]]] = {
        "snapshots": [
            (1, T0, 32, "4", "20.0", 1),
            (2, T0 + 14.0 * HOUR, 32, "8", "20.0", 3),
            # Undersized bounce hit 11/11 briefly at 28h, then abandoned back to 10/11
            (3, T0 + 28.0 * HOUR, 32, "8", "20.0", 11),
            (4, T0 + 28.5 * HOUR, 32, "8", "20.0", 10),
        ],
        "planet_bounds": [(T0, T0 + 28.5 * HOUR)],
        "planet_r4_8": [(T0 + 14.0 * HOUR,)],
        "colonize_actions": [(T0 + 17.5 * HOUR,)],
        "colony_attempts": [
            (T0 + 17.5 * HOUR + 2.0, "dispatched"),  # within 15s of action -> single launch
            (T0 + 28.2 * HOUR, "deleted_undersized"),
        ],
        "prod_series": [(T0 + 28.5 * HOUR, 210_000.0, 60_000.0, 50_000.0, 40_000.0, 30_000.0, 10)],
        "config": [
            (
                json.dumps(
                    {
                        "max_planets": 11,
                        "planet_limit_from_universe": True,
                        "autonomy_profile": "autonomous",
                        "opening_table_enabled": True,
                    }
                ),
            )
        ],
        "meta": [("universe_status", json.dumps({"planet_limit": 11, "day": "2026-12-01"}))],
        "tutorial": [(11, 11, True)],
        "action_bounds": [(T0 + HOUR, T0 + 28.5 * HOUR)],
    }
    rep = compute_opening_progress(rows)
    assert rep["benchmark"] == "eleven_planets"
    assert rep["effective_cap"] == 11
    assert rep["colonization"] == {"launches": 1, "kept": 0, "deleted_undersized": 1, "refused": 0}
    cps = rep["checkpoints"]
    assert isinstance(cps, dict)
    assert cps["t_r4_8_h"]["achieved"] is True and cps["t_r4_8_h"]["actual"] == pytest.approx(14.0)
    assert cps["t_first_s8_launch_h"]["achieved"] is True
    assert cps["t_first_s8_launch_h"]["actual"] == pytest.approx(17.5)
    assert cps["t_first_s8_launch_h"]["within_mark"] is True
    assert cps["t_planet_cap_h"]["achieved"] is False
    assert cps["speq_per_h_96h"]["achieved"] is False

    rendered = format_opening_progress(rep)
    assert "eleven_planets" in rendered
    assert "pending 10/11" in rendered
    assert "live 210,000/h" in rendered
    assert "Rocket engine 8 (r4=8)" in rendered
    assert "First colony ship launch" in rendered


def test_opening_progress_end_to_end_read_only_postgresql(pg_dsn: str, capsys: pytest.CaptureFixture[str]) -> None:
    gw = RuntimeDatabaseGateway.from_dsn(pg_dsn, pool_size=2, max_overflow=0, ensure_ready=True)
    try:
        # Empty DB exits cleanly before any snapshots arrive.
        assert main(["--dsn", pg_dsn]) == 0
        assert "no telemetry rows recorded" in capsys.readouterr().out

        gw.save_strategy_config_snapshot(
            asdict(
                StrategyConfig(
                    autonomy_profile="autonomous",
                    planner_mode="ai_planner",
                    max_planets=11,
                    planet_limit_from_universe=True,
                    opening_table_enabled=True,
                )
            ),
            ts=T0,
        )
        gw.save_meta_json("universe_status", {"day": "2026-12-01", "planet_limit": 14, "shop_extra": 3}, ts=T0)
        gw.save_meta_json("bridge_runtime_state", {"ai_planner_latched": True}, ts=T0 + 54.0 * HOUR)
        gw.save_meta_json("program_phase_latched", True, ts=T0 + 54.0 * HOUR)

        for st in (_state(T0, normal_count=1, r4=0), _state(T0 + 14.5 * HOUR, normal_count=1, r4=8)):
            gw.record_state_snapshot(st, planet_min_interval_seconds=0.0, rank_min_interval_seconds=0.0)
            gw.record_full_state_snapshot(st, source="poll")
        gw.record_action(
            source="commander",
            command="colonize",
            action={
                "priority": "P1",
                "kind": "COLONIZE",
                "planet_id": 100,
                "planet_coords": "02:380:01",
                "target_name": "02:380:05",
            },
            executed=True,
            dry_run=False,
            message="ok",
            details={},
            ts=T0 + 16.9 * HOUR,
        )
        gw.record_colony_attempt(
            target_coords="02:380:05",
            event_type="dispatched",
            origin_coords="02:380:01",
            ts=T0 + 16.9 * HOUR + 1.0,
        )
        # 14 normal planets + 1 asteroid (asteroid must not inflate normal cap count)
        cap_st = _state(T0 + 53.0 * HOUR, normal_count=14, asteroids=1, r4=8)
        gw.record_full_state_snapshot(cap_st, source="poll")
        gw.record_hourly_production(
            pig_iron_per_hour=250_000.0,
            metal_per_hour=220_000.0,
            kryptonite_per_hour=180_000.0,
            spice_per_hour=110_000.0,
            total_per_hour=760_000.0,
            speq_per_hour=985_000.0,
            planet_count=14,
            active_builders=14,
            ts=T0 + 96.0 * HOUR,
        )
        gw.record_full_state_snapshot(_state(T0 + 96.0 * HOUR, normal_count=14, asteroids=1, r4=8), source="poll")
    finally:
        gw.close()

    assert main(["--dsn", pg_dsn, "--json"]) == 0
    out_json = capsys.readouterr().out
    parsed = json.loads(out_json)
    assert parsed["universe_id"] == 32
    assert parsed["benchmark"] == "fourteen_planets"
    assert parsed["effective_cap"] == 14
    assert parsed["ai_planner_latched"] is True
    assert parsed["program_phase_latched"] is True
    assert parsed["elapsed_h"] == pytest.approx(96.0)

    cps = parsed["checkpoints"]
    assert cps["t_r4_8_h"]["actual"] == pytest.approx(14.5)
    assert cps["t_first_s8_launch_h"]["actual"] == pytest.approx(16.9)
    assert cps["t_first_s8_launch_h"]["within_mark"] is True
    assert cps["t_planet_cap_h"]["actual"] == pytest.approx(53.0)
    assert cps["t_planet_cap_h"]["within_mark"] is True
    assert cps["speq_per_h_96h"]["actual"] == pytest.approx(985_000.0)

    assert main(["--dsn", pg_dsn]) == 0
    text = capsys.readouterr().out
    assert "fourteen_planets" in text
    assert "985.0k/h" in text
    assert "ai_latched=on, program=on" in text

    # Usage validation & standalone subprocess execution (guards against import cycles)
    assert main(["--t0", "not-a-timestamp"]) == 2
    assert main(["--cap", "0"]) == 2
    assert parse_t0(str(T0)) == pytest.approx(T0)
    cli = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "opening_progress.py"), "--dsn", pg_dsn, "--json"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30.0,
    )
    assert cli.returncode == 0, f"CLI failed: {cli.stderr}"
    assert json.loads(cli.stdout)["checkpoints"]["t_planet_cap_h"]["actual"] == pytest.approx(53.0)
