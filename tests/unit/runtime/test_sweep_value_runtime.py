"""Runtime bridge tests for self-tuning `sweep-value` rules (`#1033`, `#1046`)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import time
from typing import cast
from unittest.mock import patch

from backend.combat.sweep_value import (
    RUBBLE_OFF_MIN_AGE_MINUTES,
    RUBBLE_ON_MIN_AGE_MINUTES,
    evaluate_sweep_age_floor,
)
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, QueueJob, Resources
from backend.core.page_purpose import PAGE_LEDGER, note_galaxy_views, seed_targeted_spacia_views
from backend.db.config_store import save_strategy_config
from backend.parsing import GalaxySlot
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._lifecycle_gates import set_last_gate_cleared_ts
from backend.runtime.bridge._sweep_guards import evaluate_auto_sweep_blocked_locked
from backend.runtime.bridge._sweep_step_guards import check_pre_step_abort_locked
from backend.runtime.bridge._sweep_worker import pick_due_worker_sweep_mode_locked, run_galaxy_sweep_worker_loop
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

            # 2) External unharvested debris >= 2.5 days of capacity (including in-flight s11) pauses auto home,
            # while targeted strategic Spacia refresh bypasses the home-debris backlog pause.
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

            with patch.object(bridge.plan_assembly, "plan_with_summary", return_value=([], None)):
                strat_ok = bridge.galaxy_sweep.run_galaxy_sweep(
                    mode="strategic", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
                )
            assert strat_ok["executed"] is True
            assert len(scanned) >= 1 and all(g == 3 for g, _ in scanned)
            scanned.clear()
            PAGE_LEDGER.reset()
            bridge.ctx.db.save_galaxy_sweep_state({"last_strategic_sweep_ts": 0.0, "next_strategic_sweep_due_ts": 0.0})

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


def _run_worker_once(bridge: GameApiBridge, *, now_ts: float) -> list[str]:
    calls: list[str] = []
    bridge.ctx.sweep_stop_event.clear()
    bridge.ctx.last_live_command_mono = time.monotonic() - 10.0
    step = {"n": 0}

    def _fake_wait(timeout: float | None = None) -> bool:
        _ = timeout
        step["n"] += 1
        if step["n"] == 1:
            return False
        bridge.ctx.sweep_stop_event.set()
        return True

    with (
        patch.object(bridge.ctx, "is_browser_port_open", return_value=True),
        patch.object(bridge.ctx.sweep_stop_event, "wait", side_effect=_fake_wait),
        patch("backend.runtime.bridge._sweep_worker.time.time", return_value=now_ts),
        patch("backend.runtime.bridge._sweep_guards.time.time", return_value=now_ts),
        patch("backend.runtime.bridge._sweep_need.time.time", return_value=now_ts),
        patch("backend.runtime.bridge._sweep_format.time.time", return_value=now_ts),
        patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=now_ts),
        patch("backend.runtime.bridge._targeted_spacia_guard.time.time", return_value=now_ts),
        patch.object(bridge.plan_assembly, "plan_with_summary", return_value=([], None)),
    ):
        run_galaxy_sweep_worker_loop(
            bridge.ctx,
            get_state_fn=bridge.galaxy_sweep.get_galaxy_sweep_state_locked,
            has_p0_escape_fn=bridge.galaxy_sweep.has_urgent_p0_escape_flight_locked,
            has_p0_p1_ready_fn=bridge.galaxy_sweep.has_ready_p0_or_p1_action_locked,
            run_sweep_fn=lambda **kw: calls.append(str(kw.get("mode") or "")) or {"ok": True},
        )
    bridge.ctx.sweep_stop_event.clear()
    return calls


def test_strategic_spacia_bypasses_debris_backlog_and_view_price_but_keeps_all_safety_guards(
    tmp_path: Path, pg_dsn: str
) -> None:
    """`strategic` / `inactive_stage0` bypass home-only debris backlog & view_price deferral while keeping all safety guards."""
    PAGE_LEDGER.reset()
    cfg = StrategyConfig(
        planner_mode="priority",
        allow_galaxy_scan=True,
        home_galaxy_sweeps_per_day=2,
        home_galaxy_block_size=10,
        home_galaxy_block_interval_minutes=0.0,
        home_galaxy_min_page_delay_seconds=0.0,
        strategic_sweep_budget=10,
        strategic_sweep_min_interval_minutes=60,
        strategic_sweep_min_spacia=1,
        targeted_spacia_sweep_max_views_per_hour=2,
        targeted_spacia_sweep_max_views_per_day=3,
        gate_probation_minutes=0,
        operator_quiet_hours_utc="03:00-07:00",
    )

    @contextmanager
    def _unused_factory(_port: int) -> Iterator[object]:
        yield object()

    bridge = _make_bridge(tmp_path, client_factory=_unused_factory, pg_dsn=pg_dsn, cfg=cfg)
    try:
        ctx = bridge.ctx
        assert ctx.db is not None
        day_ts = parse_utc("2026-11-28T15:00:00Z")
        ctx.last_state = _make_state(day_ts, s11_docked=80)
        # Seed BOTH stale home systems (G2) and stale strategic Spacia systems (G3).
        for sys_i in range(200, 210):
            ctx.db.record_galaxy_scan(2, sys_i, [], ts=day_ts - 90.0 * 3600.0)
        for sys_i in (11, 12, 13):
            slot = GalaxySlot(
                coords=f"03:{sys_i:03d}:05",
                position=5,
                name="Spacia",
                owner="Spacia",
                status_color="yellow",
                is_spacia=True,
            )
            ctx.db.record_galaxy_scan(3, sys_i, [slot], ts=day_ts - 90.0 * 3600.0)
            ctx.db.record_galaxy_slots([slot], ts=day_ts - 90.0 * 3600.0)
        set_last_gate_cleared_ts(ctx, day_ts - 3600.0)
        ctx.boot_completed_ts = day_ts - 3600.0

        def _pre_step_strat(ts_now: float) -> str | None:
            with (
                patch("backend.runtime.bridge._sweep_need.time.time", return_value=ts_now),
                patch("backend.runtime.bridge._sweep_guards.time.time", return_value=ts_now),
                patch("backend.runtime.bridge._sweep_format.time.time", return_value=ts_now),
                patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=ts_now),
                patch("backend.runtime.bridge._targeted_spacia_guard.time.time", return_value=ts_now),
            ):
                return check_pre_step_abort_locked(
                    ctx,
                    bridge.lifecycle,
                    client_holder=None,
                    record_state_fn=None,
                    priority="normal",
                    is_manual=False,
                    eff_toggle=True,
                    sweep_mode="strategic",
                    is_targeted_step=True,
                    has_p0_escape_fn=lambda: (False, ""),
                    has_p0_p1_ready_fn=lambda: (False, ""),
                    on_publish_snapshot=None,
                )

        # (a1) Debris backlog >= 2.5d blocks `home` & `None`, but `strategic` & `inactive_stage0` proceed.
        ctx.galaxy_debris_amounts["02:379:04"] = {
            "pig_iron": 20_000_000,
            "metal": 20_000_000,
            "kryptonite": 0,
            "spice": 0,
        }
        blk_home, rsn_home, _ = evaluate_auto_sweep_blocked_locked(
            ctx, is_manual=False, now_ts=day_ts, has_overdue_fn=lambda _: False, sweep_mode="home"
        )
        blk_none, _, _ = evaluate_auto_sweep_blocked_locked(
            ctx, is_manual=False, now_ts=day_ts, has_overdue_fn=lambda _: False, sweep_mode=None
        )
        blk_strat, _, _ = evaluate_auto_sweep_blocked_locked(
            ctx, is_manual=False, now_ts=day_ts, has_overdue_fn=lambda _: False, sweep_mode="strategic"
        )
        blk_s0, _, _ = evaluate_auto_sweep_blocked_locked(
            ctx, is_manual=False, now_ts=day_ts, has_overdue_fn=lambda _: False, sweep_mode="inactive_stage0"
        )
        assert blk_home is True and ("backlog" in rsn_home.lower() or "2.5" in rsn_home)
        assert blk_none is True
        assert blk_strat is False and blk_s0 is False
        assert pick_due_worker_sweep_mode_locked(ctx, {}, now_ts=day_ts) == "strategic"
        assert _pre_step_strat(day_ts) is None
        assert _run_worker_once(bridge, now_ts=day_ts) == ["strategic"]

        # (a2) High view_price deferral blocks `home`, but `strategic` & `inactive_stage0` still proceed.
        ctx.galaxy_debris_amounts.clear()
        night_ts = parse_utc("2026-11-28T05:00:00Z")
        ctx.strategy_config = replace(cfg, operator_quiet_hours_utc="")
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
            "gate_stops": [{"hour_utc": 5, "minute_utc": 300, "stop_hours": 37.5}],
        }
        ctx.raid_stats_cache = {"page_cost_economics": econ}
        ctx.last_state = _make_state(night_ts, s11_docked=80, raid_stats=ctx.raid_stats_cache)
        set_last_gate_cleared_ts(ctx, night_ts - 3600.0)
        ctx.boot_completed_ts = night_ts - 3600.0
        blk_vp_home, rsn_vp_home, _ = evaluate_auto_sweep_blocked_locked(
            ctx, is_manual=False, now_ts=night_ts, has_overdue_fn=lambda _: False, sweep_mode="home"
        )
        blk_vp_strat, _, _ = evaluate_auto_sweep_blocked_locked(
            ctx, is_manual=False, now_ts=night_ts, has_overdue_fn=lambda _: False, sweep_mode="strategic"
        )
        blk_vp_s0, _, _ = evaluate_auto_sweep_blocked_locked(
            ctx, is_manual=False, now_ts=night_ts, has_overdue_fn=lambda _: False, sweep_mode="inactive_stage0"
        )
        assert blk_vp_home is True and "view_price" in rsn_vp_home
        assert blk_vp_strat is False and blk_vp_s0 is False
        assert pick_due_worker_sweep_mode_locked(ctx, {}, now_ts=night_ts) == "strategic"
        assert _pre_step_strat(night_ts) is None
        assert _run_worker_once(bridge, now_ts=night_ts) == ["strategic"]

        # (b) Safety & anti-bot guards STILL block `strategic` even while `home` is backlog-paused.
        ctx.raid_stats_cache = {}
        ctx.galaxy_debris_amounts["02:379:04"] = {
            "pig_iron": 20_000_000,
            "metal": 20_000_000,
            "kryptonite": 0,
            "spice": 0,
        }
        ctx.last_state = _make_state(day_ts, s11_docked=80)
        ctx.strategy_config = cfg
        set_last_gate_cleared_ts(ctx, day_ts - 3600.0)
        ctx.boot_completed_ts = day_ts - 3600.0

        def _assert_strategic_blocked(ts_chk: float, token: str) -> None:
            assert pick_due_worker_sweep_mode_locked(ctx, {}, now_ts=ts_chk) is None
            blk, rsn, _ = evaluate_auto_sweep_blocked_locked(
                ctx, is_manual=False, now_ts=ts_chk, has_overdue_fn=lambda _: False, sweep_mode="strategic"
            )
            assert blk is True and token in rsn.lower()
            pre = _pre_step_strat(ts_chk)
            assert pre is not None and token in pre.lower()

        # 1. Quiet hours
        _assert_strategic_blocked(parse_utc("2026-11-28T05:00:00Z"), "quiet")
        # 2. Post-gate probation (45m window, past 10m hold)
        ctx.strategy_config = replace(cfg, gate_probation_minutes=45)
        set_last_gate_cleared_ts(ctx, day_ts - 900.0)
        _assert_strategic_blocked(day_ts, "probation")
        # 3. 10-minute post-gate sweep hold (with probation=0)
        ctx.strategy_config = cfg
        set_last_gate_cleared_ts(ctx, day_ts - 120.0)
        _assert_strategic_blocked(day_ts, "10-minute")
        set_last_gate_cleared_ts(ctx, day_ts - 3600.0)
        # 4. Open hostile alert
        ctx.last_state = GameState(
            timestamp=day_ts,
            universe_id=31,
            user_id=7,
            nickname="SweepTester",
            active_planet_id=801,
            planets=ctx.last_state.planets,
            fleet_alerts=(
                FleetAlert(
                    mission="ATTACK",
                    hostile=True,
                    summary="Incoming attack",
                    target_coords="02:380:12",
                    remaining_seconds=600,
                    arrival_ts=day_ts + 600.0,
                ),
            ),
        )
        _assert_strategic_blocked(day_ts, "hostile")
        ctx.last_state = _make_state(day_ts, s11_docked=80)
        # 5. 300-hit gate view brake
        note_galaxy_views(300)
        _assert_strategic_blocked(day_ts, "brake")
        PAGE_LEDGER.reset()
        # 6. Hourly (2/h) and daily (3/d) targeted_spacia caps
        seed_targeted_spacia_views([day_ts - 120.0, day_ts - 60.0], now_ts=day_ts)
        _assert_strategic_blocked(day_ts, "hourly cap")
        later_ts = day_ts + 7200.0
        seed_targeted_spacia_views([later_ts - 30.0], now_ts=later_ts)
        _assert_strategic_blocked(later_ts, "daily cap")
    finally:
        PAGE_LEDGER.reset()
        bridge.close()


def test_backlog_preserves_updated_ts_and_scopes_sweep_value_to_fresh_home_galaxy(
    tmp_path: Path,
    pg_dsn: str,
) -> None:
    """`get_galaxy_debris_amounts` keeps `updated_ts` and `sweep_value` ignores >72h ghost & non-home debris."""
    day_ts = parse_utc("2026-11-28T15:00:00Z")
    fresh_g2_ts = day_ts - 6.0 * 3600.0
    ghost_g2_ts = day_ts - 100.0 * 3600.0
    fresh_g3_ts = day_ts - 3.0 * 3600.0
    fresh_heavy_g2_ts = day_ts - 2.0 * 3600.0

    bridge = _make_bridge(tmp_path, client_factory=lambda _port: None, pg_dsn=pg_dsn)
    try:
        assert bridge.ctx.db is not None
        ctx = bridge.ctx
        ctx.boot_completed_ts = day_ts - 3600.0
        set_last_gate_cleared_ts(ctx, day_ts - 3600.0)
        ctx.last_state = _make_state(day_ts, s11_docked=80)

        ctx.db.save_meta_json(
            "galaxy_debris_amounts",
            {
                "02:010:04": [2_000_000, 2_000_000, 0, 0, fresh_g2_ts],
                "02:020:04": [25_000_000, 25_000_000, 0, 0, ghost_g2_ts],
                "03:010:04": [25_000_000, 25_000_000, 0, 0, fresh_g3_ts],
                "04:010:04": [1_000, 2_000, 3_000, 4_000],
            },
            ts=day_ts,
        )
        deb_loaded = ctx.db.get_galaxy_debris_amounts()
        assert deb_loaded["02:010:04"]["updated_ts"] == int(round(fresh_g2_ts))
        assert deb_loaded["02:020:04"]["updated_ts"] == int(round(ghost_g2_ts))
        assert "updated_ts" not in deb_loaded["04:010:04"]

        # 1) DB-backed guard path (empty in-memory map -> loads updated_ts from DB cleanly)
        ctx.galaxy_debris_amounts.clear()
        with patch("backend.runtime.bridge._sweep_format.time.time", return_value=day_ts):
            blk_unblocked, _, _ = evaluate_auto_sweep_blocked_locked(
                ctx, is_manual=False, now_ts=day_ts, has_overdue_fn=lambda _: False, sweep_mode="home"
            )
            assert blk_unblocked is False

            # 2) Hydrated in-memory map + /bot_status fast view (`mem_only=True`)
            ctx.galaxy_debris_amounts = deb_loaded
            sv_unblocked = cast(dict[str, object], bridge.get_bot_control()["sweep_value"])
        assert sv_unblocked["field_count"] == 1
        assert sv_unblocked["known_debris_res"] == 4_000_000
        assert sv_unblocked["backlog_paused"] is False
        assert sv_unblocked["paused"] is False

        # Adding fresh home-galaxy debris above 2.5d threshold still triggers `backlog_paused=True`.
        ctx.db.save_meta_json(
            "galaxy_debris_amounts",
            {
                "02:010:04": [2_000_000, 2_000_000, 0, 0, fresh_g2_ts],
                "02:020:04": [25_000_000, 25_000_000, 0, 0, ghost_g2_ts],
                "02:030:04": [12_500_000, 12_500_000, 0, 0, fresh_heavy_g2_ts],
                "03:010:04": [25_000_000, 25_000_000, 0, 0, fresh_g3_ts],
            },
            ts=day_ts + 1.0,
        )
        ctx.galaxy_debris_amounts.clear()
        with patch("backend.runtime.bridge._sweep_format.time.time", return_value=day_ts):
            blk_paused, rsn_paused, _ = evaluate_auto_sweep_blocked_locked(
                ctx, is_manual=False, now_ts=day_ts, has_overdue_fn=lambda _: False, sweep_mode="home"
            )
            assert blk_paused is True and "backlog covers" in rsn_paused.lower()
            ctx.galaxy_debris_amounts = ctx.db.get_galaxy_debris_amounts()
            sv_paused = cast(dict[str, object], bridge.get_bot_control()["sweep_value"])
        assert sv_paused["field_count"] == 2
        assert sv_paused["known_debris_res"] == 29_000_000
        assert sv_paused["backlog_paused"] is True
        assert sv_paused["paused"] is True
    finally:
        bridge.close()
