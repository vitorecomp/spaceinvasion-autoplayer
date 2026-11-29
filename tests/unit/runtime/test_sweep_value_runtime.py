"""Runtime bridge tests for self-tuning `sweep-value` rules (`#1033`, `#1046`)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import cast
from unittest.mock import patch

from backend.combat.sweep_value import (
    RUBBLE_OFF_MIN_AGE_MINUTES,
    RUBBLE_ON_MIN_AGE_MINUTES,
    evaluate_sweep_age_floor,
)
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.core.page_purpose import PAGE_LEDGER, note_galaxy_views
from backend.db.config_store import save_strategy_config
from backend.parsing import GalaxySlot
from backend.runtime.bridge import GameApiBridge
from backend.session.auth import AntiBotChallengeError
from scripts._mission_scoreboard_metrics import parse_utc


def _make_state(
    ts: float,
    *,
    s11_docked: int = 80,
    active_queues: tuple[QueueJob, ...] = (),
    raid_stats: dict[str, object] | None = None,
) -> GameState:
    return GameState(
        timestamp=ts,
        universe_id=31,
        user_id=7,
        nickname="SweepTester",
        active_planet_id=801,
        planets=(
            PlanetState(
                planet_id=801,
                name="Hub",
                coords="02:380:12",
                planet_type="normal",
                temperature=20,
                fields_used=40,
                fields_max=200,
                energy=EnergyBalance(produced=500, used=200),
                resources=Resources(pig_iron=500_000, metal=500_000, kryptonite=500_000, spice=200_000),
                storage=Resources(pig_iron=5_000_000, metal=5_000_000, kryptonite=5_000_000, spice=2_000_000),
                buildings={"b1": 10, "b2": 8, "b5": 12, "b9": 10},
                ships={"s11": s11_docked} if s11_docked > 0 else {},
            ),
            PlanetState(
                planet_id=802,
                name="Outpost",
                coords="02:200:05",
                planet_type="normal",
                temperature=20,
                fields_used=40,
                fields_max=200,
                energy=EnergyBalance(produced=500, used=200),
                resources=Resources(pig_iron=500_000, metal=500_000, kryptonite=500_000, spice=200_000),
                storage=Resources(pig_iron=5_000_000, metal=5_000_000, kryptonite=5_000_000, spice=2_000_000),
                buildings={"b1": 10, "b2": 8, "b5": 12, "b9": 10},
            ),
        ),
        active_queues=active_queues,
        researches={"r1": 4, "r5": 12},
        raid_stats=raid_stats or {},
    )


def _make_bridge(
    tmp_path: Path,
    *,
    client_factory: object,
    pg_dsn: str,
    cfg: StrategyConfig | None = None,
) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(
        cfg
        or StrategyConfig(
            planner_mode="priority",
            allow_galaxy_scan=True,
            home_galaxy_block_size=10,
            home_galaxy_block_interval_minutes=0.0,
            home_galaxy_min_page_delay_seconds=0.0,
            strategic_sweep_budget=10,
            strategic_sweep_min_interval_minutes=0.0,
            strategic_sweep_min_spacia=1,
            operator_quiet_hours_utc="03:00-07:00",
        ),
        cfg_path,
    )
    return GameApiBridge(
        client_factory=client_factory,  # type: ignore[arg-type]
        config_path=cfg_path,
        db_path=tmp_path / "state.db",
        db_url=pg_dsn,
        log_dir=None,
    )


def test_sweep_value_300_gate_brake_2_5d_backlog_pause_and_rubble_floor(tmp_path: Path, pg_dsn: str) -> None:
    scanned: list[tuple[int, int]] = []
    PAGE_LEDGER.reset()

    class _SweepClient:
        driver = None
        last_galaxy_nav_method = "arrow"

        def __enter__(self) -> _SweepClient:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def step_galaxy_system(self, *, galaxy: int, system: int, **_kw: object) -> tuple[str, int, int]:
            scanned.append((galaxy, system))
            return f"<html><body>Galaxy {galaxy}:{system}</body></html>", galaxy, system

    @contextmanager
    def _factory(_port: int) -> Iterator[_SweepClient]:
        yield _SweepClient()

    bridge = _make_bridge(tmp_path, client_factory=_factory, pg_dsn=pg_dsn)
    try:
        # Day timestamp outside 03:00-07:00 quiet hours
        day_ts = parse_utc("2026-11-28T15:00:00Z")
        bridge.ctx.last_state = _make_state(day_ts, s11_docked=80)
        assert bridge.ctx.db is not None

        # Seed all home systems 48h old (< 72h RubbleOFF floor) EXCEPT 200..210 left at 80h (>= 72h RubbleOFF floor)
        for sys_i in range(1, 401):
            age_s = 80.0 * 3600.0 if 198 <= sys_i <= 212 else 48.0 * 3600.0
            bridge.ctx.db.record_galaxy_scan(2, sys_i, [], ts=day_ts - age_s)
        # Seed strategic Spacia systems in galaxy 3 at 80h age
        for sys_i in range(1, 15):
            bridge.ctx.db.record_galaxy_scan(
                3,
                sys_i,
                [
                    GalaxySlot(
                        coords=f"03:{sys_i:03d}:05",
                        position=5,
                        name="Spacia",
                        owner="Spacia",
                        status_color="yellow",
                        is_spacia=True,
                    )
                ],
                ts=day_ts - 80.0 * 3600.0,
            )

        # Baseline cleared gate after historical seed scans (>10m ago) so views_since starts at 0.
        with (
            patch("backend.runtime.bridge._lifecycle_gates.time.time", return_value=day_ts - 900.0),
            patch("backend.runtime.bridge.lifecycle.time.time", return_value=day_ts - 900.0),
        ):
            bridge.record_antibot_pause(AntiBotChallengeError("Seed baseline"))
            bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})
        bridge.ctx.invalidate_dashboard_cache()

        # Even if legacy galaxy_block_max_age_minutes=30, Rubblefields OFF keeps the 72h (4320m) floor.
        bridge.handle_command(
            {"command": "update_config", "config": {"galaxy_block_max_age_minutes": 30, "gate_probation_minutes": 0}}
        )

        # 1) Nearest-to-colony selection (near 02:200 / 02:380, NOT 02:001) & own-planet debris ignored
        bridge.ctx.galaxy_debris_amounts["02:380:12"] = {
            "pig_iron": 30_000_000,
            "metal": 30_000_000,
            "kryptonite": 0,
            "spice": 0,
        }
        with (
            patch("backend.runtime.bridge._sweep_finalize.time.time", return_value=day_ts),
            patch("backend.runtime.bridge._sweep_need.time.time", return_value=day_ts),
            patch("backend.runtime.bridge._sweep_guards.time.time", return_value=day_ts),
            patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=day_ts),
        ):
            dry_home = bridge.galaxy_sweep.run_galaxy_sweep(mode="home", dry_run=True, automatic=True, manual=False)
            assert dry_home["pages_planned"] == 10
            assert all(
                198 <= int(row["system"]) <= 212 for row in cast(list[dict[str, object]], dry_home["sample_targets"])
            )

            # 2) External unharvested debris >= 2.5 days of capacity (including in-flight s11) pauses auto home & strategic!
            bridge.ctx.last_state = _make_state(
                day_ts,
                s11_docked=80,
                active_queues=(
                    QueueJob(
                        category="fleet",
                        name="Recycle [02:370:05]",
                        detail="Outbound · 20 Recycler",
                        origin_coords="02:380:12",
                    ),
                ),
            )
            bridge.ctx.galaxy_debris_amounts["02:379:04"] = {
                "pig_iron": 15_000_000,
                "metal": 15_000_000,
                "kryptonite": 0,
                "spice": 0,
            }
            paused_home = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
            )
            assert paused_home["executed"] is False
            assert "2.5" in str(paused_home["message"]) or "backlog" in str(paused_home["message"]).lower()

            paused_strat = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="strategic", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
            )
            assert paused_strat["executed"] is False
            assert "backlog" in str(paused_strat["message"]).lower() or "2.5" in str(paused_strat["message"])

            # /bot_status exposes live sweep_value decision & backlog readout
            with patch("backend.runtime.bridge._sweep_format.time.time", return_value=day_ts):
                bot_st = bridge.get_bot_control()
            sv_paused = cast(dict[str, object], bot_st["sweep_value"])
            assert sv_paused["paused"] is True and sv_paused["backlog_paused"] is True
            assert "backlog covers " in str(sv_paused["decision"])
            assert "of Recycler capacity" in str(sv_paused["decision"])
            assert float(sv_paused["backlog_days"]) >= 2.5  # type: ignore[arg-type]

            # Scanned sectors endpoint stays valid & manual sweeps remain allowed despite the automatic backlog pause
            sec = bridge.handle_command({"command": "scanned_sectors"})
            assert sec["ok"] is True

            manual_dry = bridge.galaxy_sweep.run_galaxy_sweep(mode="home", dry_run=True, automatic=False, manual=True)
            assert int(manual_dry["pages_planned"]) >= 1  # type: ignore[arg-type]

            # Clear external backlog; reset 198..212 to 48h old (still before baseline gate at day_ts - 900s) and verify RubbleOFF skips while RubbleON sees due systems!
            bridge.ctx.galaxy_debris_amounts.pop("02:379:04", None)
            with patch("backend.runtime.bridge._sweep_format.time.time", return_value=day_ts):
                sv_active = cast(dict[str, object], bridge.get_bot_control()["sweep_value"])
            assert sv_active["paused"] is False and str(sv_active["decision"]).startswith("active:")
            for sys_i in range(198, 213):
                bridge.ctx.db.record_galaxy_scan(2, sys_i, [], ts=day_ts - 48.0 * 3600.0)
            bridge.ctx.last_state = _make_state(day_ts, s11_docked=80)
            off_floor = evaluate_sweep_age_floor(bridge.ctx.last_state, bridge.ctx.strategy_config, now_ts=day_ts)
            assert int(off_floor["floor_minutes"]) == RUBBLE_OFF_MIN_AGE_MINUTES  # type: ignore[arg-type]
            rubble_off_dry = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="home", dry_run=True, automatic=True, manual=False
            )
            assert rubble_off_dry["pages_planned"] == 0

            bridge.ctx.last_state = _make_state(
                day_ts,
                s11_docked=80,
                raid_stats={
                    "event_calendar": {
                        "entries": [
                            {
                                "slug": "rubblefields",
                                "name": "Rubblefields",
                                "start_date": "2026-11-27",
                                "end_date": "2026-12-03",
                                "active": True,
                            }
                        ]
                    }
                },
            )
            on_floor = evaluate_sweep_age_floor(bridge.ctx.last_state, bridge.ctx.strategy_config, now_ts=day_ts)
            assert int(on_floor["floor_minutes"]) == RUBBLE_ON_MIN_AGE_MINUTES  # type: ignore[arg-type]
            assert bool(on_floor["rubble_event_active"]) is True
            rubble_on_dry = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="home", dry_run=True, automatic=True, manual=False
            )
            assert int(rubble_on_dry["pages_planned"]) >= 1  # type: ignore[arg-type]

        # 3) Anti-bot brake at galaxy_views_since_gate >= 300 applies DAY AND NIGHT; clears after gate clear + 10m hold
        with (
            patch("backend.runtime.bridge._lifecycle_gates.time.time", return_value=day_ts - 900.0),
            patch("backend.runtime.bridge.lifecycle.time.time", return_value=day_ts - 900.0),
        ):
            bridge.record_antibot_pause(AntiBotChallengeError("Turnstile"))
            bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})
        bridge.ctx.invalidate_dashboard_cache()

        with (
            patch("backend.runtime.bridge._sweep_finalize.time.time", return_value=day_ts),
            patch("backend.runtime.bridge._sweep_need.time.time", return_value=day_ts),
            patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=day_ts),
            patch.object(bridge.plan_assembly, "plan_with_summary", return_value=([], None)),
        ):
            ok_under = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
            )
        assert ok_under["executed"] is True
        assert len(scanned) == 10

        # Push galaxy_views_since_gate past 300: brake applies DAY AND NIGHT regardless of quiet-hours setting
        note_galaxy_views(300)
        for check_ts, clear_quiet in (
            (day_ts + 120.0, False),
            (parse_utc("2026-11-28T05:00:00Z"), True),
        ):
            if clear_quiet:
                bridge.handle_command({"command": "update_config", "config": {"operator_quiet_hours_utc": ""}})
            with (
                patch("backend.runtime.bridge._sweep_finalize.time.time", return_value=check_ts),
                patch("backend.runtime.bridge._sweep_need.time.time", return_value=check_ts),
                patch("backend.runtime.bridge._sweep_guards.time.time", return_value=check_ts),
                patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=check_ts),
                patch.object(bridge.plan_assembly, "plan_with_summary", return_value=([], None)),
            ):
                br_home = bridge.galaxy_sweep.run_galaxy_sweep(
                    mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
                )
                br_strat = bridge.galaxy_sweep.run_galaxy_sweep(
                    mode="strategic", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
                )
            assert br_home["executed"] is False
            assert br_strat["executed"] is False
            assert "300" in str(br_home["message"]) or "brake" in str(br_home["message"]).lower()
            assert "300" in str(br_strat["message"]) or "brake" in str(br_strat["message"]).lower()

        # Quiet hours blocks even below 300 views; post-gate 10-min probation holds immediately after gate clear
        bridge.handle_command({"command": "update_config", "config": {"operator_quiet_hours_utc": "03:00-07:00"}})
        with (
            patch("backend.runtime.bridge._lifecycle_gates.time.time", return_value=day_ts - 120.0),
            patch("backend.runtime.bridge.lifecycle.time.time", return_value=day_ts - 120.0),
        ):
            bridge.record_antibot_pause(AntiBotChallengeError("Second"))
            bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})
        bridge.ctx.invalidate_dashboard_cache()
        with (
            patch("backend.runtime.bridge._sweep_finalize.time.time", return_value=day_ts),
            patch("backend.runtime.bridge._sweep_need.time.time", return_value=day_ts),
            patch("backend.runtime.bridge._sweep_guards.time.time", return_value=day_ts),
            patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=day_ts),
        ):
            prob = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
            )
            assert prob["executed"] is False and prob["post_gate_cooldown"] is True

        quiet_ts = parse_utc("2026-11-28T05:00:00Z")
        with (
            patch("backend.runtime.bridge._sweep_finalize.time.time", return_value=quiet_ts),
            patch("backend.runtime.bridge._sweep_need.time.time", return_value=quiet_ts),
            patch("backend.runtime.bridge._sweep_guards.time.time", return_value=quiet_ts),
            patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=quiet_ts),
        ):
            q_blk = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
            )
            assert q_blk["executed"] is False and "quiet hours" in str(q_blk["message"]).lower()
    finally:
        PAGE_LEDGER.reset()
        bridge.close()
