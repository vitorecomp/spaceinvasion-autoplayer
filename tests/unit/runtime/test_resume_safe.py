"""Unit tests for `resume-safe`: long-stop fast-resume guards, stale plan hold, night flush, and 10m page ramp."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from backend.core.config import StrategyConfig
from backend.core.model import BuildingOffer, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.core.night_save_flush import reconcile_night_standing_save_flush_holds
from backend.core.resume_safe_filter import STALE_RESUME_OBSERVE_HOLD_MARKER, filter_actions_for_stale_resume
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._gate_probation import build_bot_control_probation_fields
from backend.runtime.bridge._lifecycle_gates import can_use_fast_resume_planets_only, is_post_gate_fast_resume
from backend.runtime.bridge._state_offers import carry_forward_prev_queues_and_metadata
from backend.runtime.bridge.operator_alerts import bind_operator_alert_hooks
from backend.session.auth import AntiBotChallengeError
from backend.session.limiter import (
    RESUME_RAMP_DURATION_SECONDS,
    RESUME_RAMP_MAX_VIEWS_PER_MINUTE,
    RESUME_RAMP_MIN_GAP_SECONDS,
    PageViewLimiter,
    p0_limiter_exempt_scope,
)


def _sample_state(*, ts: float, queues: tuple[QueueJob, ...] = ()) -> GameState:
    planet = PlanetState(
        planet_id=101,
        name="Home",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=200,
        energy=100,
        resources=Resources(pig_iron=500_000, metal=500_000, kryptonite=200_000, spice=100_000),
        storage=Resources(pig_iron=5_000_000, metal=5_000_000, kryptonite=5_000_000, spice=5_000_000),
        buildings={"b1": 10, "b5": 5, "b9": 6, "b10": 6},
        ships={"s16": 2, "s10": 5},
        building_offers=(
            BuildingOffer(
                building_id=1,
                name="Pig iron mine",
                current_level=10,
                target_level=11,
                cost=Resources(pig_iron=10_000, metal=5_000),
                can_build=True,
                status_text="Upgrade available",
                build_href="indexGame.es?action=internalBuildings&build=1",
            ),
        ),
    )
    colony = PlanetState(
        planet_id=102,
        name="Colony",
        coords="02:381:05",
        planet_type="normal",
        temperature=15,
        fields_used=20,
        fields_max=150,
        energy=50,
        resources=Resources(pig_iron=100_000, metal=100_000, kryptonite=100_000, spice=50_000),
        storage=Resources(pig_iron=5_000_000, metal=5_000_000, kryptonite=5_000_000, spice=5_000_000),
        buildings={"b1": 5, "b5": 3},
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Tester",
        timestamp=ts,
        planets=(planet, colony),
        active_planet_id=101,
        active_queues=queues,
    )


def test_limiter_resume_ramp_enforces_8_per_min_3s_gap_and_p0_exemption() -> None:
    assert RESUME_RAMP_MAX_VIEWS_PER_MINUTE == 8
    assert RESUME_RAMP_MIN_GAP_SECONDS == 3.0
    assert RESUME_RAMP_DURATION_SECONDS == 600.0

    clock = [1000.0]

    def _sleep(sec: float) -> None:
        clock[0] += float(sec)

    lim = PageViewLimiter(min_delay_range=(0.0, 0.0), clock=lambda: clock[0], sleeper=_sleep)
    lim.activate_resume_ramp()
    assert lim.resume_ramp_remaining() == 600.0

    # Normal views spacing >= 3s and capped at 8/min
    acquired_at: list[float] = []
    for _ in range(9):
        lim.acquire(priority="normal")
        acquired_at.append(clock[0])

    for prev_t, cur_t in zip(acquired_at[:-1], acquired_at[1:]):
        assert cur_t - prev_t >= 3.0 - 1e-9
    # 9th view had to wait for the 60s window (view #1 at 1000.0 expires at 1060.0)
    assert acquired_at[8] >= acquired_at[0] + 60.0 - 1e-9

    # P0 exempts both direct priority="P0" and interactive calls inside p0_limiter_exempt_scope
    before_p0 = clock[0]
    lim.acquire(priority="P0")
    with p0_limiter_exempt_scope(True):
        lim.acquire(priority="interactive")
    assert clock[0] == before_p0

    # Persisting and restoring retains remaining resume ramp window
    exported = lim.export_runtime_state(now_wall=2000.0)
    lim2 = PageViewLimiter(min_delay_range=(0.0, 0.0), clock=lambda: clock[0], sleeper=_sleep)
    lim2.restore_runtime_state(exported, now_wall=2120.0)
    assert 400.0 <= lim2.resume_ramp_remaining() <= 430.0


def test_carry_forward_prunes_finished_fleet_jobs_and_planets_only_requires_fresh_home_and_queues(
    tmp_path: Path, pg_dsn: str
) -> None:
    now = 1_795_600_000.0
    expired_fleet = QueueJob(
        category="fleet",
        name="Save -> [02:381:05]",
        origin_coords="02:380:12",
        finish_ts=now - 3600.0,
        remaining_seconds=0,
    )
    active_fleet = QueueJob(
        category="fleet",
        name="Transport",
        origin_coords="02:380:12",
        finish_ts=now + 900.0,
        remaining_seconds=900,
    )
    prev_st = _sample_state(ts=now - 39_600.0, queues=(expired_fleet, active_fleet))
    cur_st = _sample_state(ts=now, queues=())

    with patch("backend.runtime.bridge._state_offers.time.time", return_value=now):
        carried = carry_forward_prev_queues_and_metadata(
            prev_st,
            cur_st,
            fetched_buildings=False,
            fetched_research=False,
            fetched_home=False,
            observed_active_planet=True,
        )
    assert all(q.finish_ts != expired_fleet.finish_ts for q in carried.active_queues)
    assert any(q.name == "Transport" for q in carried.active_queues)

    snap_calls: list[tuple[bool, bool, bool, bool]] = []
    clock_now = [now]

    class _Client:
        driver = None
        last_snapshot_observed_active_planet = True
        last_snapshot_observed_home = True
        last_home_daily_bonus_present = False
        last_building_upgrades = None

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def read_full_snapshot(
            self,
            *,
            include_buildings: bool = True,
            include_research: bool = True,
            include_shipyard: bool = True,
            include_home: bool = True,
            **_kw: object,
        ) -> GameState:
            snap_calls.append((include_buildings, include_home, include_research, include_shipyard))
            return _sample_state(ts=clock_now[0], queues=())

    @contextmanager
    def _factory(_p: int) -> Iterator[_Client]:
        yield _Client()

    with (
        patch("time.time", side_effect=lambda: clock_now[0]),
        patch("backend.runtime.bridge._resume_safe.time.time", side_effect=lambda: clock_now[0]),
    ):
        bridge = GameApiBridge(debug_port=0, db_path=pg_dsn, log_dir=tmp_path / "logs", client_factory=_factory)
        try:
            bind_operator_alert_hooks(bridge.ctx, clock=lambda: clock_now[0])
            # Record home check 11h ago with fleet queue maturing in +10h -> later at `now`, home is stale and queue matured
            clock_now[0] = now - 39_600.0
            bridge.state_cache.record_state(
                _sample_state(ts=clock_now[0], queues=(expired_fleet,)),
                fetched_buildings=True,
                fetched_home=True,
            )
            clock_now[0] = now
            assert can_use_fast_resume_planets_only(bridge.ctx) is False

            bridge.record_antibot_pause(AntiBotChallengeError("Turnstile"))
            bridge.handle_command({"command": "bot_control", "paused": False})

            # Long stop arms observe-only Tick 1 + 10m page ramp; get_state reads F_planets + internalHome ONLY, consumes fast_resume
            st_out = bridge.get_state(include_buildings=True)
            assert snap_calls[-1] == (False, True, False, False)
            assert st_out["buildings_fetched"] is False
            assert is_post_gate_fast_resume(bridge.ctx, now_ts=clock_now[0]) is False
            assert bridge.ctx.page_limiter.resume_ramp_remaining() > 500.0
        finally:
            bridge.close()


def test_stale_home_skips_night_flush_hold_and_observe_only_filters_non_escape_actions() -> None:
    ts_night = datetime(2026, 11, 26, 4, 0, 0, tzinfo=timezone.utc).timestamp()
    st = _sample_state(ts=ts_night)
    s16_act = PlannedAction(
        priority="P1",
        kind="BUILD_SHIP",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=16,
        target_level=1,
        target_name="Imperial starbase",
        reason="Night flush",
        cost=Resources(pig_iron=1000),
        executable_now=True,
    )
    save_act = PlannedAction(
        priority="P1",
        kind="ESCAPE_FLIGHT",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="Save -> [02:381:05]",
        reason="Standing SAVE 2x Imperial starbase -> [02:381:05] at 10% (~8.0h RT, fuel only) [Standing save] [Flushable]",
        executable_now=True,
    )
    p0_escape = PlannedAction(
        priority="P0",
        kind="ESCAPE_FLIGHT",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="Save -> [02:381:05]",
        reason="Incoming attack",
        executable_now=True,
    )
    cfg = StrategyConfig(operator_quiet_hours_utc="03:30-13:30")

    # Fresh home holds standing save behind runnable s16 flush
    res_fresh = reconcile_night_standing_save_flush_holds(
        st, [s16_act, save_act], cfg, now_ts=ts_night, home_observation_stale=False
    )
    assert res_fresh[1].executable_now is False

    # Stale home never holds standing save behind night flush
    res_stale = reconcile_night_standing_save_flush_holds(
        st, [s16_act, save_act], cfg, now_ts=ts_night, home_observation_stale=True
    )
    assert res_stale[1].executable_now is True

    # Observe-only allows P0, ESCAPE_FLIGHT (incl standing save), RECALL_FLEET; holds BUILD_SHIP/BUILD
    filtered = filter_actions_for_stale_resume([s16_act, save_act, p0_escape], observe_only=True)
    held_s16 = next(a for a in filtered if a.kind == "BUILD_SHIP")
    assert held_s16.executable_now is False
    assert STALE_RESUME_OBSERVE_HOLD_MARKER in (held_s16.reason or "")
    assert all(a.executable_now for a in filtered if a.kind == "ESCAPE_FLIGHT")


def test_api_boot_unpaused_with_stale_home_arms_observe_only_and_ramp(tmp_path: Path, pg_dsn: str) -> None:
    now = 1_795_600_000.0
    clock_now = [now - 7200.0]

    class _Client:
        driver = None
        last_snapshot_observed_active_planet = True
        last_snapshot_observed_home = True
        last_home_daily_bonus_present = False
        last_building_upgrades = None

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def read_full_snapshot(self, **_kw: object) -> GameState:
            return _sample_state(ts=clock_now[0], queues=())

    @contextmanager
    def _factory(_p: int) -> Iterator[_Client]:
        yield _Client()

    with (
        patch("time.time", side_effect=lambda: clock_now[0]),
        patch("backend.runtime.bridge._resume_safe.time.time", side_effect=lambda: clock_now[0]),
    ):
        b1 = GameApiBridge(debug_port=0, db_path=pg_dsn, log_dir=tmp_path / "logs1", client_factory=_factory)
        try:
            bind_operator_alert_hooks(b1.ctx, clock=lambda: clock_now[0])
            b1.state_cache.record_state(_sample_state(ts=clock_now[0]), fetched_buildings=True, fetched_home=True)
            b1.lifecycle.persist_runtime_state()
        finally:
            b1.close()

        # Simulate 2-hour downtime then unpaused api_boot
        clock_now[0] = now
        b2 = GameApiBridge(debug_port=0, db_path=pg_dsn, log_dir=tmp_path / "logs2", client_factory=_factory)
        try:
            dbg = (
                b1.ctx.last_home_check_ts,
                b2.ctx.last_home_check_ts,
                b2.ctx.last_state is not None,
                dict(b2.ctx.bot_control),
                b2.ctx.db.load_runtime_state() if b2.ctx.db else None,
            )
            assert build_bot_control_probation_fields(b2.ctx).get("stale_resume_observe_only") is True, dbg
            assert b2.ctx.page_limiter.resume_ramp_remaining() > 500.0
        finally:
            b2.close()
