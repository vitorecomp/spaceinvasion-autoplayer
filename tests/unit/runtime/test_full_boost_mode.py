"""Hermetic unit and PostgreSQL tests for Full Boost mode (`full_boost_enabled`)."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.core.config import StrategyConfig, load_strategy_config, save_strategy_config
from backend.core.galaxy_budget import resolve_recycle_galaxy_hit_price_res
from backend.core.gate_probation import apply_tick_gate_probation, compute_gate_probation_status
from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, PlannedAction, Resources
from backend.core.open_price import (
    OPEN_PRICE_HOLD_PREFIX,
    evaluate_action_open_price,
    evaluate_value_against_open_price,
    fleet_open_price_res,
    is_open_price_active,
    is_open_price_full_boost_enabled,
    open_price_night_pricing_scope,
)
from backend.core.page_cost import (
    enforcement_view_price_res,
    evaluate_sweep_view_price_cadence,
    extract_attack_page_cost_params,
    extract_recycle_page_cost_params,
    resolve_recycle_view_price_gate,
    should_defer_sweep_by_view_price,
)
from backend.core.page_purpose import note_galaxy_views, note_targeted_spacia_view
from backend.core.settings import (
    AUTONOMOUS_PROFILE_VALUES,
    SAFE_PROFILE_VALUES,
    SETTING_SPEC_BY_KEY,
    apply_profile_to_dict,
)
from backend.planner.heuristics import plan_actions, plan_interplanet_stationing
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._boot_probation import (
    ensure_boot_probation_initialized,
    hydrate_boot_and_limiter_payload,
    is_boot_probation_active,
    stamp_api_boot_ts,
)
from backend.runtime.bridge._context_locks import configure_page_limiter_from_config
from backend.runtime.bridge._exec_preflight_cache import check_recycle_hit_price_abort_msg
from backend.runtime.bridge._exec_preflight_hostile import check_yellow_attack_view_price_abort_msg
from backend.runtime.bridge._gate_hygiene import post_gate_sweep_cooldown_remaining
from backend.runtime.bridge._gate_page_floor import is_quiet_hours_optional_galaxy_hit_blocked
from backend.runtime.bridge._gate_probation import get_ctx_gate_probation_status
from backend.runtime.bridge._lifecycle_gates import set_last_gate_cleared_ts
from backend.runtime.bridge._open_price_preflight import check_fleet_open_price_abort_msg
from backend.runtime.bridge._resume_safe import activate_stale_resume_on_event
from backend.runtime.bridge._sweep_guards import (
    evaluate_auto_sweep_blocked_locked,
    home_block_interval_seconds,
    is_auto_sweep_gate_view_braked,
)
from backend.runtime.bridge._sweep_plan import prepare_sweep_batch_locked
from backend.runtime.bridge._sweep_stage0 import query_stage0_inactive_refresh_plan_for_ctx
from backend.runtime.bridge._sweep_worker import launch_background_galaxy_sweep, pick_due_worker_sweep_mode_locked
from backend.runtime.bridge._targeted_spacia_guard import (
    evaluate_targeted_spacia_blocked_locked,
    resolve_strategic_sweep_budget,
    resolve_targeted_strategic_budget,
    targeted_spacia_views_remaining,
)
from backend.runtime.bridge.rank_watch import is_rank_watch_sync_due
from backend.runtime.commander._escape_retry import init_tick_batch_flags
from backend.runtime.commander._inbox_sweep import build_inbox_sweep_tick_state
from backend.runtime.commander._types import BotControlSnapshot, CommanderOptions, LoopRuntimeState
from backend.runtime.commander.loop import run_commander_loop
from backend.runtime.commander.wakeup import resolve_wake_bounds
from backend.session.limiter import PageViewLimiter, RateLimitError


def _make_planet(pid: int = 101, coords: str = "02:100:05") -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name="Home",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=250,
        resources=Resources(200_000, 150_000, 100_000, 80_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b1": 5, "b5": 5, "b8": 4, "b9": 4, "b10": 2},
        ships={"s10": 10, "s3": 20},
        defense={},
    )


def _make_state(
    now_ts: float,
    *,
    fleet_alerts: tuple[FleetAlert, ...] = (),
    raid_targets: tuple[dict[str, object], ...] = (),
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        active_planet_id=101,
        planets=(_make_planet(),),
        researches={"r4": 8, "r5": 8, "r6": 10, "r7": 8},
        fleet_alerts=fleet_alerts,
        raid_targets=raid_targets,
        timestamp=now_ts,
    )


def _new_bridge(dsn: str, td: Path, *, cfg: StrategyConfig | None = None) -> GameApiBridge:
    cfg_path = td / "strategy.json"
    save_strategy_config(cfg or StrategyConfig(), cfg_path)
    return GameApiBridge(
        debug_port=19999,
        novnc_url="http://127.0.0.1:19999",
        env_file=td / "no.env",
        log_dir=None,
        db_path=dsn,
        db_url=dsn,
        config_path=cfg_path,
        ensure_session_fn=lambda: None,
    )


def test_setting_spec_and_profiles_never_flip_full_boost() -> None:
    """`full_boost_enabled` is a runtime bool defaulting to False and is never managed by profiles."""
    spec = SETTING_SPEC_BY_KEY["full_boost_enabled"]
    assert spec.group == "runtime"
    assert spec.kind == "bool"
    assert spec.default is False
    assert "full_boost_enabled" not in SAFE_PROFILE_VALUES
    assert "full_boost_enabled" not in AUTONOMOUS_PROFILE_VALUES

    base_on = asdict(StrategyConfig(full_boost_enabled=True))
    assert apply_profile_to_dict(base_on, "safe")["full_boost_enabled"] is True
    assert apply_profile_to_dict(base_on, "autonomous")["full_boost_enabled"] is True
    base_off = asdict(StrategyConfig(full_boost_enabled=False))
    assert apply_profile_to_dict(base_off, "safe")["full_boost_enabled"] is False
    assert apply_profile_to_dict(base_off, "autonomous")["full_boost_enabled"] is False


def test_limiter_uncap_zero_delay_clears_ramp_and_keeps_429_cooldown() -> None:
    """Full Boost uncaps limiter, zeroes delay, clears ramp/cautious, keeps 429 cooldown, and restores on OFF."""
    clock_now = [1000.0]
    limiter = PageViewLimiter(
        max_views_per_minute=24,
        min_delay_range=(0.9, 1.8),
        reserved_interactive_views=6,
        clock=lambda: clock_now[0],
        sleeper=lambda _s: None,
    )
    limiter.restore_runtime_state(None, now_wall=1_700_000_000.0, seed_cautious_if_stale=True)
    limiter.activate_resume_ramp(duration_seconds=600.0, max_views_per_minute=8, min_gap_seconds=3.0)
    limiter.record_rate_limit(retry_after=90.0)
    assert limiter.stats()["cautious_startup"] is True
    assert limiter.resume_ramp_remaining() > 0.0
    assert limiter.rate_limit_remaining() > 0.0

    # Enable Full Boost: uncaps, zeroes delay, clears cautious & ramp, preserves 429 cooldown
    configure_page_limiter_from_config(limiter, StrategyConfig(full_boost_enabled=True, page_view_limit_per_minute=24))
    assert limiter.max_views_per_minute == 600
    assert limiter.min_delay_range == (0.0, 0.0)
    assert limiter.reserved_interactive_views == 6
    assert limiter.stats()["cautious_startup"] is False
    assert limiter.resume_ramp_remaining() == 0.0
    assert limiter.rate_limit_remaining() == pytest.approx(90.0)
    with pytest.raises(RateLimitError):
        limiter.acquire(1, max_wait=0.0)

    # After 429 expires, consecutive acquires have zero pacing delay
    clock_now[0] += 95.0
    assert limiter.acquire(1, max_wait=0.0) == 0.0
    assert limiter.acquire(1, max_wait=0.0) == 0.0

    # Disable Full Boost: cleanly restores normal configured limit & delay range
    configure_page_limiter_from_config(limiter, StrategyConfig(full_boost_enabled=False, page_view_limit_per_minute=24))
    assert limiter.max_views_per_minute == 24
    assert limiter.min_delay_range == (0.9, 1.8)


def test_probation_post_gate_hold_and_resume_ramp_bypassed_in_full_boost(pg_dsn: str, tmp_path: Path) -> None:
    """Full Boost bypasses gate/boot probation, post-gate sweep hold, and stale-resume slow ramp."""
    now_ts = datetime(2026, 12, 2, 3, 0, 0, tzinfo=timezone.utc).timestamp()
    cleared_ts = now_ts - 120.0
    boot_ts = now_ts - 60.0

    st_norm = compute_gate_probation_status(cleared_ts, 45, now_ts=now_ts, api_boot_ts=boot_ts, full_boost=False)
    assert st_norm.active is True
    assert st_norm.gate_active is True
    assert st_norm.boot_active is True

    st_boost = compute_gate_probation_status(cleared_ts, 45, now_ts=now_ts, api_boot_ts=boot_ts, full_boost=True)
    assert st_boost.active is False
    assert st_boost.gate_active is False
    assert st_boost.boot_active is False
    assert st_boost.label == ""
    assert st_boost.reason == ""
    assert st_boost.remaining_seconds == 0.0

    spy_act = PlannedAction(
        priority="P2",
        kind="SPY",
        planet_id=101,
        planet_coords="02:100:05",
        target_name="02:100:08",
        reason="scout",
        executable_now=True,
    )
    held = apply_tick_gate_probation(
        None, 45, [spy_act], last_gate_cleared_ts=cleared_ts, api_boot_ts=boot_ts, now_ts=now_ts, full_boost=False
    )
    assert held[0].executable_now is False
    unheld = apply_tick_gate_probation(
        None, 45, [spy_act], last_gate_cleared_ts=cleared_ts, api_boot_ts=boot_ts, now_ts=now_ts, full_boost=True
    )
    assert unheld[0].executable_now is True

    bridge = _new_bridge(
        pg_dsn,
        tmp_path,
        cfg=StrategyConfig(full_boost_enabled=True, gate_probation_minutes=45, operator_quiet_hours_utc="01:00-07:00"),
    )
    try:
        set_last_gate_cleared_ts(bridge.ctx, cleared_ts)
        stamp_api_boot_ts(bridge.ctx, now_ts=boot_ts, overwrite=True)
        assert get_ctx_gate_probation_status(bridge.ctx, now_ts=now_ts).active is False
        assert is_boot_probation_active(bridge.ctx, now_ts=now_ts) is False
        assert post_gate_sweep_cooldown_remaining(bridge.ctx, last_gate_cleared_ts=cleared_ts, now_ts=now_ts) == 0.0

        # Stale resume should NOT arm resume ramp when Full Boost is active
        bridge.ctx.last_state = _make_state(now_ts - 1800.0)
        activate_stale_resume_on_event(bridge.ctx, trigger="bot_resumed", now_ts=now_ts)
        assert bridge.ctx.page_limiter.resume_ramp_remaining() == 0.0

        # Turning Full Boost OFF restores probation & hold immediately
        bridge.handle_command({"command": "update_config", "config": {"full_boost_enabled": False}})
        assert get_ctx_gate_probation_status(bridge.ctx, now_ts=now_ts).active is True
        assert is_boot_probation_active(bridge.ctx, now_ts=now_ts) is True
        assert post_gate_sweep_cooldown_remaining(bridge.ctx, last_gate_cleared_ts=cleared_ts, now_ts=now_ts) > 0.0
    finally:
        bridge.close()


def test_quiet_hours_sweeps_spacia_stage0_rank_watch_and_safety_invariants(pg_dsn: str, tmp_path: Path) -> None:
    """Full Boost lifts quiet-hours/sweep/spacia/stage0/spy caps while preserving hostile, scan-off & CAPTCHA guards."""
    quiet_ts = datetime(2026, 12, 2, 3, 0, 0, tzinfo=timezone.utc).timestamp()
    bridge = _new_bridge(
        pg_dsn,
        tmp_path,
        cfg=StrategyConfig(
            full_boost_enabled=True,
            allow_galaxy_scan=True,
            allow_raids=True,
            operator_quiet_hours_utc="01:00-07:00",
            quiet_hours_galaxy_hit_budget=5,
            gate_probation_minutes=45,
            home_galaxy_block_interval_minutes=15.0,
            strategic_sweep_budget=40,
            strategic_sweep_min_interval_minutes=60,
            targeted_spacia_sweep_max_views_per_hour=2,
            targeted_spacia_sweep_max_views_per_day=4,
            inactive_refresh_daily_page_cap=10,
            galaxy_scan_click_delay_seconds=2.5,
            galaxy_scan_click_jitter_seconds=0.8,
        ),
    )
    try:
        bridge.ctx.last_state = _make_state(quiet_ts)
        set_last_gate_cleared_ts(bridge.ctx, quiet_ts - 60.0)
        stamp_api_boot_ts(bridge.ctx, now_ts=quiet_ts - 30.0, overwrite=True)
        note_galaxy_views(350)
        for _ in range(5):
            note_targeted_spacia_view(ts=quiet_ts - 10.0)

        # 1. Quiet-hours galaxy hit floor, gate brake, block interval, targeted spacia caps, stage0, delay, rank_watch
        assert is_quiet_hours_optional_galaxy_hit_blocked(bridge.ctx, now_ts=quiet_ts) == (False, "")
        assert is_auto_sweep_gate_view_braked(bridge.ctx)[0] is False
        assert home_block_interval_seconds(bridge.ctx) == 0.0
        assert resolve_strategic_sweep_budget(bridge.ctx, pages=None, is_manual=False) == 40
        assert targeted_spacia_views_remaining(bridge.ctx, now_ts=quiet_ts)[0] == 400
        assert resolve_targeted_strategic_budget(bridge.ctx, None, is_manual=False, now_ts=quiet_ts) == 40
        assert evaluate_targeted_spacia_blocked_locked(bridge.ctx, now_ts=quiet_ts) == (False, "", False)
        assert evaluate_auto_sweep_blocked_locked(
            bridge.ctx, is_manual=False, now_ts=quiet_ts, has_overdue_fn=lambda _t: True
        ) == (False, "", False)

        s0_plan = query_stage0_inactive_refresh_plan_for_ctx(bridge.ctx, now_ts=quiet_ts)
        assert s0_plan["daily_page_cap"] == 400

        batch = prepare_sweep_batch_locked(
            bridge.ctx,
            {},
            mode="strategic",
            pages=5,
            galaxy=None,
            start_system=None,
            sweep_started_ts=quiet_ts,
            allocated_normal=1,
        )
        assert batch.cfg_delay_s == 0.0
        assert batch.cfg_jitter_s == 0.0

        rw_ok, rw_reason, _ = is_rank_watch_sync_due(bridge.ctx, bridge.ctx.last_state, now_ts=quiet_ts)
        assert rw_ok is True
        assert rw_reason != "quiet_hours"

        # Worker picks home sweep despite quiet hours, probation, 350 views since gate, and recent sweep completion
        sw_state = {"last_sweep_completed_ts": quiet_ts - 5.0, "next_home_sweep_due_ts": 0.0}
        assert pick_due_worker_sweep_mode_locked(bridge.ctx, sw_state, now_ts=quiet_ts) == "home"

        # Heuristic spy policy does NOT suppress discovery spies during quiet hours when boosted
        st_spy = _make_state(
            quiet_ts,
            raid_targets=(
                {
                    "coords": "02:100:08",
                    "owner": "InactiveBot",
                    "planet_name": "Target",
                    "status_color": "yellow",
                    "is_inactive": True,
                    "is_spacia": False,
                    "last_scanned_ts": quiet_ts - 30.0,
                },
            ),
        )
        acts_quiet = plan_actions(
            st_spy,
            config=StrategyConfig(
                allow_raids=True,
                allow_galaxy_scan=True,
                operator_quiet_hours_utc="01:00-07:00",
                full_boost_enabled=False,
            ),
            now_ts=quiet_ts,
        )
        acts_boost = plan_actions(
            st_spy,
            config=StrategyConfig(
                allow_raids=True,
                allow_galaxy_scan=True,
                operator_quiet_hours_utc="01:00-07:00",
                full_boost_enabled=True,
            ),
            now_ts=quiet_ts,
        )
        assert any(a.kind == "SPY" and not a.executable_now and "quiet" in a.reason.lower() for a in acts_quiet)
        assert any(a.kind == "SPY" and a.executable_now for a in acts_boost)

        # 2. Safety invariant: allow_galaxy_scan=False STILL stops automatic sweeps
        bridge.handle_command({"command": "update_config", "config": {"allow_galaxy_scan": False}})
        assert pick_due_worker_sweep_mode_locked(bridge.ctx, sw_state, now_ts=quiet_ts) is None
        bridge.handle_command({"command": "update_config", "config": {"allow_galaxy_scan": True}})

        # 3. Safety invariant: open P0 hostile alert STILL blocks sweeps & targeted Spacia views
        hostile = FleetAlert(
            mission="Attack",
            hostile=True,
            summary="Hostile attack",
            target_coords="02:100:05",
            origin_coords="02:200:09",
            arrival_ts=quiet_ts + 600.0,
        )
        bridge.ctx.last_state = _make_state(quiet_ts, fleet_alerts=(hostile,))
        assert pick_due_worker_sweep_mode_locked(bridge.ctx, sw_state, now_ts=quiet_ts) is None
        assert (
            evaluate_auto_sweep_blocked_locked(
                bridge.ctx, is_manual=False, now_ts=quiet_ts, has_overdue_fn=lambda _t: True
            )[0]
            is True
        )
        assert evaluate_targeted_spacia_blocked_locked(bridge.ctx, now_ts=quiet_ts)[0] is True

        # 4. Safety invariant: CAPTCHA gate STILL blocks automation & background sweeps
        bridge.ctx.bot_control["captcha_blocked"] = True
        cap_resp = launch_background_galaxy_sweep(
            bridge.ctx,
            manual=False,
            mode="home",
            pages=None,
            start_galaxy=None,
            start_system=None,
            get_state_fn=lambda **_kw: {},
            run_sweep_fn=lambda **_kw: {},
        )
        assert cap_resp["started"] is False
        assert cap_resp["captcha_blocked"] is True
    finally:
        bridge.close()


def test_update_config_immediate_propagation_persistence_and_restore(pg_dsn: str, tmp_path: Path) -> None:
    """`update_config` propagates Full Boost immediately to limiter, executor, sweep wake, and disk; OFF restores."""
    bridge = _new_bridge(
        pg_dsn,
        tmp_path,
        cfg=StrategyConfig(full_boost_enabled=False, page_view_limit_per_minute=24, max_actions_per_hour=60),
    )
    try:
        assert bridge.ctx.page_limiter.max_views_per_minute == 24
        assert bridge.ctx.live_executor.max_actions_per_hour == 60
        assert bridge.ctx.live_executor.action_delay_range == (0.4, 0.9)
        assert bridge.ctx.dry_executor.action_delay_range == (0.4, 0.9)
        bridge.ctx.page_limiter.activate_resume_ramp(duration_seconds=300.0)
        bridge.ctx.sweep_wake_event.clear()

        resp = bridge.handle_command({"command": "update_config", "config": {"full_boost_enabled": True}})
        assert resp["ok"] is True
        assert resp["config"]["full_boost_enabled"] is True
        assert bridge.ctx.page_limiter.max_views_per_minute == 600
        assert bridge.ctx.page_limiter.min_delay_range == (0.0, 0.0)
        assert bridge.ctx.page_limiter.resume_ramp_remaining() == 0.0
        assert bridge.ctx.live_executor.max_actions_per_hour == 100_000
        assert bridge.ctx.live_executor.action_delay_range == (0.0, 0.0)
        assert bridge.ctx.dry_executor.action_delay_range == (0.0, 0.0)
        assert bridge.ctx.sweep_wake_event.is_set() is True
        assert load_strategy_config(tmp_path / "strategy.json").full_boost_enabled is True

        # Apply profile must preserve full_boost_enabled=True
        prof_resp = bridge.handle_command({"command": "apply_profile", "profile": "safe"})
        assert prof_resp["config"]["full_boost_enabled"] is True
        assert bridge.ctx.live_executor.action_delay_range == (0.0, 0.0)
        assert bridge.ctx.dry_executor.action_delay_range == (0.0, 0.0)

        # Turn OFF restores normal pacing & hourly cap
        off_resp = bridge.handle_command({"command": "update_config", "config": {"full_boost_enabled": False}})
        assert off_resp["config"]["full_boost_enabled"] is False
        assert bridge.ctx.page_limiter.max_views_per_minute == 24
        assert bridge.ctx.page_limiter.min_delay_range == (0.9, 1.8)
        assert bridge.ctx.live_executor.max_actions_per_hour == 60
        assert bridge.ctx.live_executor.action_delay_range == (0.4, 0.9)
        assert bridge.ctx.dry_executor.action_delay_range == (0.4, 0.9)
    finally:
        bridge.close()


def test_commander_cadence_streak_max_actions_and_inbox_sweep_in_full_boost() -> None:
    """Commander lifts wake bounds, max_actions=25, tick_build_streak_max=10, quiet_hours, and inbox sweep hold."""
    cfg_on = StrategyConfig(
        full_boost_enabled=True,
        action_batch_interval_seconds=120,
        tick_build_streak_max=2,
        operator_quiet_hours_utc="00:00-23:59",
    )
    cfg_off = StrategyConfig(full_boost_enabled=False, action_batch_interval_seconds=120, tick_build_streak_max=2)

    assert resolve_wake_bounds(cfg_on, has_cli_interval=False, cli_interval_s=0.0) == (1.0, 30.0)
    assert resolve_wake_bounds(cfg_on, has_cli_interval=True, cli_interval_s=45.0) == (45.0, 900.0)
    assert resolve_wake_bounds(cfg_off, has_cli_interval=False, cli_interval_s=0.0) == (120.0, 900.0)

    state = _make_state(1_700_000_000.0)
    assert init_tick_batch_flags(cfg_on, True, 25, state)[1] == 10
    assert init_tick_batch_flags(cfg_off, True, 10, state)[1] == 2

    snap = BotControlSnapshot(
        gate_probation={"active": True},
        inbox_sweep={"enabled": True, "due": True},
    )
    rt = LoopRuntimeState(tick=5)
    assert (
        build_inbox_sweep_tick_state(
            snap, rt, gate_probation_minutes=45, full_boost=False, run_loop=True, effective_live=True
        ).enabled_due
        is False
    )
    assert (
        build_inbox_sweep_tick_state(
            snap, rt, gate_probation_minutes=45, full_boost=True, run_loop=True, effective_live=True
        ).enabled_due
        is True
    )

    # Loop passes max_actions=25 & quiet_hours_active=False under Full Boost (unless CLI --max-actions overrides)
    captured: dict[str, object] = {}

    class _StubApi:
        def health(self) -> dict[str, object]:
            return {"ok": True}

        def get_bot_control(self) -> dict[str, object]:
            return {
                "paused": False,
                "captcha_blocked": False,
                "login_blocked": False,
                "strategy_config": asdict(cfg_on),
            }

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            _ = include_buildings
            return state

        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            _ = payload
            return {"ok": True}

        def close(self) -> None:
            return None

    def _fake_tick(_api: object, **kwargs: object) -> tuple[GameState, None, None, None, list[dict[str, object]]]:
        captured["max_actions"] = kwargs["max_actions"]
        return state, None, None, None, []

    def _fake_summary(**kwargs: object) -> float:
        captured["quiet_hours_active"] = kwargs["quiet_hours_active"]
        captured["eff_min_interval_s"] = kwargs["eff_min_interval_s"]
        captured["eff_max_idle_s"] = kwargs["eff_max_idle_s"]
        return 5.0

    with (
        patch("backend.runtime.commander.loop.run_commander_tick", side_effect=_fake_tick),
        patch("backend.runtime.commander.loop.summarize_and_log_tick", side_effect=_fake_summary),
    ):
        rc = run_commander_loop(
            CommanderOptions(live=True, loop=True, max_ticks=1, log_dir=None),
            api=_StubApi(),
            config_loader=lambda _p: cfg_on,
            sleep_fn=lambda _s: None,
        )
    assert rc == 0
    assert captured["max_actions"] == 25
    assert captured["quiet_hours_active"] is False
    assert captured["eff_min_interval_s"] == 1.0
    assert captured["eff_max_idle_s"] == 30.0


def test_full_boost_persists_cleared_ramp_across_reload_and_avoids_cold_boot_cautious(
    pg_dsn: str, tmp_path: Path
) -> None:
    """Reload/restart with Full Boost ON keeps ramp/cautious cleared while preserving HTTP 429 cooldown."""
    # 1. Toggle Full Boost ON during an active 10m resume ramp + active HTTP 429 cooldown
    bridge1 = _new_bridge(
        pg_dsn,
        tmp_path,
        cfg=StrategyConfig(full_boost_enabled=False, page_view_limit_per_minute=24, max_actions_per_hour=60),
    )
    try:
        bridge1.ctx.page_limiter.activate_resume_ramp(duration_seconds=600.0)
        bridge1.ctx.page_limiter.record_rate_limit(retry_after=120.0)
        assert bridge1.ctx.page_limiter.resume_ramp_remaining() > 0.0
        bridge1.handle_command({"command": "update_config", "config": {"full_boost_enabled": True}})
        saved_rt = bridge1.ctx.db.load_runtime_state() if bridge1.ctx.db is not None else {}
        lim_saved = saved_rt.get("page_view_limiter") if isinstance(saved_rt, dict) else {}
        assert isinstance(lim_saved, dict)
        assert float(lim_saved.get("resume_ramp_until_wall") or 0.0) == 0.0
        assert float(lim_saved.get("rate_limit_until_wall") or 0.0) > 0.0
    finally:
        bridge1.close()

    # 2. Hot-reload / restart against same DB: stays uncapped, zero ramp/cautious, 429 cooldown preserved
    bridge2 = GameApiBridge(
        debug_port=19999,
        novnc_url="http://127.0.0.1:19999",
        env_file=tmp_path / "no.env",
        log_dir=None,
        db_path=pg_dsn,
        db_url=pg_dsn,
        config_path=None,
        ensure_session_fn=lambda: None,
    )
    try:
        assert bridge2.ctx.strategy_config.full_boost_enabled is True
        assert bridge2.ctx.page_limiter.max_views_per_minute == 600
        assert bridge2.ctx.page_limiter.min_delay_range == (0.0, 0.0)
        assert bridge2.ctx.page_limiter.resume_ramp_remaining() == 0.0
        assert bridge2.ctx.page_limiter.stats()["resume_ramp_active"] is False
        assert bridge2.ctx.page_limiter.stats()["cautious_startup"] is False
        assert bridge2.ctx.page_limiter.rate_limit_remaining() > 0.0
        assert bridge2.ctx.live_executor.max_actions_per_hour == 100_000
        assert bridge2.ctx.live_executor.action_delay_range == (0.0, 0.0)
        assert bridge2.ctx.dry_executor.action_delay_range == (0.0, 0.0)

        # 3. Stale/cold DB payload & legacy persisted resume ramp must NOT re-arm cautious/ramp when boosted
        now_wall = 1_800_000_000.0
        stale_rt = {
            "page_view_limiter": {
                "saved_ts_wall": now_wall - 10.0,
                "resume_ramp_until_wall": now_wall + 500.0,
                "cautious_until_wall": now_wall + 300.0,
                "rate_limit_until_wall": now_wall + 90.0,
            }
        }
        hydrate_boot_and_limiter_payload(
            bridge2.ctx, stale_rt, now_wall=now_wall, now_mono=1000.0, has_persisted_state=False
        )
        assert bridge2.ctx.page_limiter.stats()["resume_ramp_active"] is False
        assert bridge2.ctx.page_limiter.stats()["cautious_startup"] is False
        assert bridge2.ctx.page_limiter.rate_limit_remaining() > 0.0

        # Cold empty payload (None) also never seeds cautious startup under Full Boost
        hydrate_boot_and_limiter_payload(
            bridge2.ctx, None, now_wall=now_wall, now_mono=1000.0, has_persisted_state=False
        )
        assert bridge2.ctx.page_limiter.stats()["cautious_startup"] is False
    finally:
        bridge2.close()

    # 4. DB-less cold boot with Full Boost ON skips cautious startup seeding
    cfg_path = tmp_path / "boost_only.json"
    save_strategy_config(StrategyConfig(full_boost_enabled=True, page_view_limit_per_minute=24), cfg_path)
    bridge3 = GameApiBridge(
        debug_port=19999,
        novnc_url="http://127.0.0.1:19999",
        env_file=tmp_path / "no.env",
        log_dir=None,
        db_path=None,
        db_url=None,
        config_path=cfg_path,
        ensure_session_fn=lambda: None,
    )
    try:
        ensure_boot_probation_initialized(bridge3.ctx)
        assert bridge3.ctx.page_limiter.stats()["cautious_startup"] is False
        assert bridge3.ctx.page_limiter.max_views_per_minute == 600
        assert bridge3.ctx.page_limiter.min_delay_range == (0.0, 0.0)
    finally:
        bridge3.close()


def _empirical_open_and_view_price_stats() -> dict[str, object]:
    return {
        "open_price_economics": {
            "using_default_open_price": False,
            "gates_used": 6,
            "stop_hour_rate_wtd": 1_000_000.0,
            "day_stop_hours": 1.0,
            "night_stop_hours": 4.0,
            "weights": {"pig_iron": 1.0, "metal": 1.0, "kryptonite": 1.0, "spice": 1.0},
            "open_price_wtd": {
                "day_ordinary": 40_000,
                "day_spy": 40_000,
                "night_ordinary": 150_000,
                "night_spy": 150_000,
            },
            "avg_battle_loot_wtd": 20_000.0,
            "avg_battle_loot_raw": 20_000.0,
            "spy_conversion": {"unspied": 0.5, "respy": 0.5},
        },
        "page_cost_economics": {
            "gates_used": 6,
            "fleet_res_per_run_hour": 100_000_000.0,
            "views_per_check": 500.0,
            "day_stop_hours": 0.15,
            "night_stop_hours": 6.0,
            "page_price_res": 8_000,
            "using_default_price": False,
            "day_view_price_res": 30_000,
            "night_view_price_res": 150_000,
            "using_default_view_price": False,
            "est_pages": {"ATTACK": 4.0, "RECYCLE": 4.0, "TRANSPORT": 3.0, "SPY": 2.0},
        },
    }


def test_open_price_scope_nesting_and_contextvar_isolation() -> None:
    """`open_price_night_pricing_scope(..., full_boost=...)` zeroes open_price, preserves nested scopes, and resets."""
    day_ts = datetime(2026, 12, 2, 15, 0, 0, tzinfo=timezone.utc).timestamp()
    stats = _empirical_open_and_view_price_stats()

    assert is_open_price_full_boost_enabled() is False
    assert is_open_price_active(stats) is True
    for kind in ("SPY", "ATTACK", "RECYCLE", "TRANSPORT", "STATION"):
        price, _win, active = fleet_open_price_res(stats, kind, now_ts=day_ts)
        assert active is True and price == 40_000.0
        v = evaluate_value_against_open_price(stats, kind=kind, value_wtd=15_000.0, value_raw=15_000.0, now_ts=day_ts)
        assert v.allowed is False
        assert OPEN_PRICE_HOLD_PREFIX in v.hold_reason

    with open_price_night_pricing_scope(True, full_boost=True):
        assert is_open_price_full_boost_enabled() is True
        assert is_open_price_active(stats) is False
        for kind in ("SPY", "ATTACK", "RECYCLE", "TRANSPORT", "STATION"):
            price, _win, active = fleet_open_price_res(stats, kind, now_ts=day_ts)
            assert (price, active) == (0.0, False)
            v = evaluate_value_against_open_price(
                stats, kind=kind, value_wtd=15_000.0, value_raw=15_000.0, now_ts=day_ts
            )
            assert v.allowed is True
            assert v.active is False
            assert v.open_price_wtd == 0.0
            assert v.hold_reason == ""
        # Nested scope with full_boost=None must NOT clobber outer full_boost=True
        with open_price_night_pricing_scope(False):
            assert is_open_price_full_boost_enabled() is True
            assert is_open_price_active(stats) is False
        assert is_open_price_full_boost_enabled() is True

    # Outside scope: zero leaked ContextVar state
    assert is_open_price_full_boost_enabled() is False
    assert is_open_price_active(stats) is True
    v_after = evaluate_value_against_open_price(
        stats, kind="SPY", value_wtd=15_000.0, value_raw=15_000.0, now_ts=day_ts
    )
    assert v_after.allowed is False
    assert OPEN_PRICE_HOLD_PREFIX in v_after.hold_reason


def test_full_boost_zeroes_planner_open_price_view_price_and_page_cost_then_restores() -> None:
    """Planner SPY/ATTACK/RECYCLE/TRANSPORT/STATION clear open_price/view_price in Full Boost and restore on OFF."""
    day_ts = datetime(2026, 12, 2, 15, 0, 0, tzinfo=timezone.utc).timestamp()
    stats = _empirical_open_and_view_price_stats()
    home = PlanetState(
        planet_id=101,
        name="Home",
        coords="02:100:05",
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=250,
        resources=Resources(2_000_000, 2_000_000, 2_000_000, 500_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b1": 10, "b5": 10, "b8": 8, "b9": 8, "b10": 6},
        ships={"s2": 10, "s10": 15, "s3": 40, "s11": 5},
        defense={},
    )
    colony = PlanetState(
        planet_id=102,
        name="Colony",
        coords="02:100:06",
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=250,
        resources=Resources(0, 0, 0, 5_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b1": 5, "b5": 5, "b8": 4, "b9": 4, "b10": 2},
        ships={},
        defense={},
    )
    raid_targets = (
        {
            "coords": "02:100:08",
            "owner": "Spacia",
            "planet_name": "Spacia",
            "status_color": "yellow",
            "is_inactive": True,
            "is_spacia": True,
            "last_scanned_ts": day_ts - 60.0,
            "avg_attack_loot": {"pig_iron": 5_000, "metal": 5_000, "kryptonite": 5_000, "spice": 5_000},
        },
        {
            "coords": "02:100:09",
            "owner": "SmallYellow",
            "planet_name": "SmallYellow",
            "status_color": "yellow",
            "is_inactive": True,
            "is_spacia": False,
            "has_spy_intel": True,
            "last_scanned_ts": day_ts - 60.0,
            "last_spied_ts": day_ts - 30.0,
            "resources": {"pig_iron": 17_500, "metal": 17_500, "kryptonite": 17_500, "spice": 17_500},
            "fleet": {},
            "defense": {},
            "has_debris": True,
            "debris_pig_iron": 8_000,
            "debris_metal": 7_000,
        },
    )
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        active_planet_id=101,
        planets=(home, colony),
        researches={"r4": 8, "r5": 8, "r6": 10, "r7": 8},
        raid_targets=raid_targets,
        raid_stats=stats,
        timestamp=day_ts,
    )
    cfg_off = StrategyConfig(
        allow_raids=True,
        allow_galaxy_scan=True,
        allow_transport=True,
        flight_page_cost_enabled=True,
        recycle_hit_price_enabled=True,
        full_boost_enabled=False,
    )
    cfg_on = StrategyConfig(
        allow_raids=True,
        allow_galaxy_scan=True,
        allow_transport=True,
        flight_page_cost_enabled=True,
        recycle_hit_price_enabled=True,
        full_boost_enabled=True,
    )

    # View-price, sweep cadence, & page-cost gates active when OFF, zeroed when ON
    assert enforcement_view_price_res(state, cfg=cfg_off, now_ts=day_ts)[0] == 30_000
    assert enforcement_view_price_res(state, cfg=cfg_on, now_ts=day_ts) == (0, False)
    assert resolve_recycle_view_price_gate(state, cfg=cfg_off, now_ts=day_ts)[0] is True
    assert resolve_recycle_view_price_gate(state, cfg=cfg_on, now_ts=day_ts) == (False, 0, False)
    assert resolve_recycle_galaxy_hit_price_res(cfg_off, now_ts=day_ts, state_or_stats=state)[0] is True
    assert resolve_recycle_galaxy_hit_price_res(cfg_on, now_ts=day_ts, state_or_stats=state) == (False, 0.0, False)
    assert extract_attack_page_cost_params(state, cfg_off)[3] > 0.0
    assert extract_attack_page_cost_params(state, cfg_on)[3] == 0.0
    assert extract_recycle_page_cost_params(state, cfg_off)[3] > 0.0
    assert extract_recycle_page_cost_params(state, cfg_on)[3] == 0.0
    cad_off = evaluate_sweep_view_price_cadence(state, cfg_off, base_max_age_minutes=720, now_ts=day_ts)
    cad_on = evaluate_sweep_view_price_cadence(state, cfg_on, base_max_age_minutes=720, now_ts=day_ts)
    assert int(cad_off["view_price_res"]) == 30_000
    assert int(cad_on["view_price_res"]) == 0
    assert int(cad_on["block_cost_res"]) == 0
    assert int(cad_on["scaled_max_age_minutes"]) == 720
    assert cad_on["deferred"] is False
    assert should_defer_sweep_by_view_price(state, cfg_on, base_max_age_minutes=720, now_ts=day_ts) == (False, "")

    # 1. OFF: low-value SPY and ATTACK get `[Hold: open price ...]`; low-value RECYCLE is not executable
    acts_off = plan_actions(state, config=cfg_off, now_ts=day_ts)
    assert any(a.kind == "SPY" and not a.executable_now and OPEN_PRICE_HOLD_PREFIX in a.reason for a in acts_off)
    assert any(a.kind == "ATTACK" and not a.executable_now and OPEN_PRICE_HOLD_PREFIX in a.reason for a in acts_off)
    assert not any(a.kind == "RECYCLE" and a.executable_now for a in acts_off)

    # Low-value TRANSPORT via plan_actions gets `[Hold: open price ...]` when OFF
    st_trickle = GameState(
        timestamp=day_ts,
        universe_id=31,
        user_id=1,
        nickname="Hero",
        active_planet_id=102,
        planets=(
            PlanetState(
                planet_id=102,
                name="ColNeed",
                coords="02:100:06",
                planet_type="normal",
                temperature=20,
                fields_used=40,
                fields_max=250,
                resources=Resources(0, 5_000_000, 5_000_000, 5_000_000),
                storage=Resources(10_000_000, 10_000_000, 10_000_000, 10_000_000),
                energy=EnergyBalance(500, 200),
                buildings={"b1": 18, "b5": 5, "b8": 4, "b9": 4, "b10": 2},
                ships={},
                defense={},
            ),
            PlanetState(
                planet_id=104,
                name="SmallDonor",
                coords="02:100:09",
                planet_type="normal",
                temperature=20,
                fields_used=40,
                fields_max=250,
                resources=Resources(25_000, 5_000_000, 5_000_000, 5_000_000),
                storage=Resources(10_000_000, 10_000_000, 10_000_000, 10_000_000),
                energy=EnergyBalance(500, 200),
                buildings={"b1": 20, "b5": 5, "b8": 4, "b9": 4, "b10": 2},
                ships={"s1": 5},
                defense={},
            ),
        ),
        researches={"r4": 8, "r5": 8, "r6": 8},
        raid_stats=stats,
        speed_bonus={"fleet_speed": 1.0},
    )
    cfg_tr_off = StrategyConfig(
        allow_raids=False, allow_galaxy_scan=False, allow_transport=True, full_boost_enabled=False
    )
    cfg_tr_on = StrategyConfig(
        allow_raids=False, allow_galaxy_scan=False, allow_transport=True, full_boost_enabled=True
    )
    tr_off = [a for a in plan_actions(st_trickle, config=cfg_tr_off, now_ts=day_ts) if a.kind == "TRANSPORT"]
    assert any(not a.executable_now and OPEN_PRICE_HOLD_PREFIX in a.reason for a in tr_off)

    # Low-value STATION action blocked under OFF, allowed under ON
    st_ord = PlannedAction(
        priority="P2",
        kind="STATION",
        planet_id=101,
        planet_coords="02:100:05",
        target_id=102,
        target_name="Station -> 02:100:06 [1x s11]",
        reason="One-way deploy 1x s11 to Colony",
        executable_now=True,
    )
    with open_price_night_pricing_scope(False, full_boost=False):
        v_st_off = evaluate_action_open_price(state, st_ord, now_ts=day_ts)
    assert v_st_off.allowed is False and OPEN_PRICE_HOLD_PREFIX in v_st_off.hold_reason

    # 2. ON: SPY, ATTACK, RECYCLE, TRANSPORT, STATION carry zero `[Hold: open price ...]`
    acts_on = plan_actions(state, config=cfg_on, now_ts=day_ts)
    assert not any(OPEN_PRICE_HOLD_PREFIX in a.reason for a in acts_on)
    assert any(a.kind == "SPY" and a.executable_now for a in acts_on)
    assert any(a.kind == "ATTACK" and a.executable_now for a in acts_on)
    assert any(a.kind == "RECYCLE" and a.executable_now for a in acts_on)

    tr_on = [a for a in plan_actions(st_trickle, config=cfg_tr_on, now_ts=day_ts) if a.kind == "TRANSPORT"]
    assert any(a.executable_now and OPEN_PRICE_HOLD_PREFIX not in a.reason for a in tr_on)
    with open_price_night_pricing_scope(False, full_boost=True):
        v_st_on = evaluate_action_open_price(state, st_ord, now_ts=day_ts)
    assert v_st_on.allowed is True and v_st_on.open_price_wtd == 0.0 and v_st_on.hold_reason == ""
    st_on = plan_interplanet_stationing(state, cfg_on, now_ts=day_ts)
    assert not any(OPEN_PRICE_HOLD_PREFIX in a.reason for a in st_on)

    # 3. Turning OFF again immediately restores open_price holds (no leaked ContextVar)
    assert is_open_price_full_boost_enabled() is False
    acts_restored = plan_actions(state, config=cfg_off, now_ts=day_ts)
    assert any(a.kind == "SPY" and not a.executable_now and OPEN_PRICE_HOLD_PREFIX in a.reason for a in acts_restored)
    assert any(
        a.kind == "ATTACK" and not a.executable_now and OPEN_PRICE_HOLD_PREFIX in a.reason for a in acts_restored
    )
    tr_restored = [a for a in plan_actions(st_trickle, config=cfg_tr_off, now_ts=day_ts) if a.kind == "TRANSPORT"]
    assert any(not a.executable_now and OPEN_PRICE_HOLD_PREFIX in a.reason for a in tr_restored)
    v_st_restored = evaluate_action_open_price(state, st_ord, now_ts=day_ts)
    assert v_st_restored.allowed is False and OPEN_PRICE_HOLD_PREFIX in v_st_restored.hold_reason


def test_full_boost_bypasses_preflight_open_price_and_view_price_aborts_then_restores(
    pg_dsn: str, tmp_path: Path
) -> None:
    """Bridge preflight open_price, yellow view-price, and recycle hit-price aborts return None under Full Boost."""
    day_ts = datetime(2026, 12, 2, 15, 0, 0, tzinfo=timezone.utc).timestamp()
    stats = _empirical_open_and_view_price_stats()
    bridge = _new_bridge(
        pg_dsn,
        tmp_path,
        cfg=StrategyConfig(
            full_boost_enabled=False,
            flight_page_cost_enabled=True,
            recycle_hit_price_enabled=True,
        ),
    )
    try:
        state = GameState(
            universe_id=31,
            user_id=1,
            nickname="Hero",
            active_planet_id=101,
            planets=(_make_planet(),),
            researches={"r4": 8, "r5": 8, "r6": 10, "r7": 8},
            raid_targets=(
                {
                    "coords": "02:100:08",
                    "owner": "SmallYellow",
                    "status_color": "yellow",
                    "is_inactive": True,
                    "is_spacia": False,
                    "resources": {"pig_iron": 10_000, "metal": 10_000, "kryptonite": 0, "spice": 0},
                    "avg_attack_loot": {"pig_iron": 10_000, "metal": 10_000, "kryptonite": 0, "spice": 0},
                    "debris": 12_000,
                },
            ),
            raid_stats=stats,
            timestamp=day_ts,
        )
        bridge.ctx.last_state = state
        bridge.ctx.galaxy_debris_amounts = {"02:100:08": {"pig_iron": 6_000, "metal": 6_000}}

        spy_act = PlannedAction(
            priority="P2",
            kind="SPY",
            planet_id=101,
            planet_coords="02:100:05",
            target_name="02:100:08 (SmallYellow)",
            reason="scout [Hold: open price 0.04M > value 0.01M (day, raw 0.02M)]",
            executable_now=False,
        )
        atk_act = PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=101,
            planet_coords="02:100:05",
            target_name="02:100:08 (SmallYellow)",
            reason="raid target",
            executable_now=True,
        )
        rec_act = PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:100:05",
            target_name="02:100:08",
            reason="harvest debris",
            executable_now=True,
        )

        # OFF: all three preflight checks abort/hold
        assert check_fleet_open_price_abort_msg(bridge.ctx, "execute_next", state, spy_act, now_ts=day_ts) is not None
        assert (
            check_yellow_attack_view_price_abort_msg(bridge.ctx, state, atk_act, "02:100:08", now_ts=day_ts) is not None
        )
        assert (
            check_recycle_hit_price_abort_msg(bridge.ctx, state, rec_act, "02:100:08", 2, 100, now_ts=day_ts)
            is not None
        )

        # ON: all three preflight checks immediately return None
        bridge.handle_command({"command": "update_config", "config": {"full_boost_enabled": True}})
        assert check_fleet_open_price_abort_msg(bridge.ctx, "execute_next", state, spy_act, now_ts=day_ts) is None
        assert check_yellow_attack_view_price_abort_msg(bridge.ctx, state, atk_act, "02:100:08", now_ts=day_ts) is None
        assert check_recycle_hit_price_abort_msg(bridge.ctx, state, rec_act, "02:100:08", 2, 100, now_ts=day_ts) is None

        # OFF again: all three preflight checks immediately re-enforce
        bridge.handle_command({"command": "update_config", "config": {"full_boost_enabled": False}})
        assert check_fleet_open_price_abort_msg(bridge.ctx, "execute_next", state, spy_act, now_ts=day_ts) is not None
        assert (
            check_yellow_attack_view_price_abort_msg(bridge.ctx, state, atk_act, "02:100:08", now_ts=day_ts) is not None
        )
        assert (
            check_recycle_hit_price_abort_msg(bridge.ctx, state, rec_act, "02:100:08", 2, 100, now_ts=day_ts)
            is not None
        )
    finally:
        bridge.close()
