"""Tests for `page-cut-1`: message hygiene, state reuse/10m freshness, galaxy counting/need-based sweeps, post-gate hygiene, and ship-order priority."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import TracebackType
from typing import cast
from unittest.mock import MagicMock, patch

from backend.core.config import StrategyConfig
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
)
from backend.core.page_purpose import PAGE_LEDGER, command_context
from backend.db.config_store import save_strategy_config
from backend.parsing import parse_header_resources, parse_header_unread_counts
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._gate_hygiene import pending_post_gate_deferred_syncs
from backend.runtime.bridge._message_hygiene import note_attack_dispatched_for_messages
from backend.runtime.bridge._state_freshness import should_fetch_home_page
from backend.runtime.commander.executor import execute_tick_batch, pick_next_ready_action
from backend.runtime.commander.loop import CommanderOptions, run_commander_loop
from backend.session.auth import AntiBotChallengeError
from backend.session.client._galaxy_step import GalaxyStepper
from backend.session.client._state import ClientSessionState
from backend.session.client.galaxy import GalaxyNavigator
from backend.session.executor._planet_state import read_overview_from_action_page
from backend.session.limiter import PageViewLimiter


def _make_state(
    *,
    unread: Mapping[str, int] | None = None,
    alerts: tuple[FleetAlert, ...] = (),
    with_offers: bool = True,
    raid_stats: dict[str, object] | None = None,
    ts: float = 1_700_000_000.0,
) -> GameState:
    offers = (
        (
            BuildingOffer(
                building_id=1,
                name="Pig iron mine",
                current_level=14,
                target_level=15,
                cost=Resources(10_000, 5_000, 0, 0),
                can_build=True,
                status_text="Build",
                build_href="indexInternal.es?action=internalBuildItem&bid=1",
            ),
        )
        if with_offers
        else ()
    )
    p1 = PlanetState(
        planet_id=801,
        coords="02:380:12",
        name="Hub",
        planet_type="normal",
        temperature=20,
        fields_used=90,
        fields_max=250,
        resources=Resources(500_000, 400_000, 300_000, 200_000),
        storage=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000),
        energy=EnergyBalance(produced=6000, used=2000),
        buildings={"b1": 14, "b2": 10, "b5": 12, "b8": 8, "b9": 12, "b17": 2},
        ships={"s4": 10, "s10": 5},
        building_offers=offers,
    )
    p2 = PlanetState(
        planet_id=802,
        coords="02:380:14",
        name="Forge",
        planet_type="normal",
        temperature=15,
        fields_used=80,
        fields_max=240,
        resources=Resources(500_000, 400_000, 300_000, 200_000),
        storage=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000),
        energy=EnergyBalance(produced=6000, used=2000),
        buildings={"b1": 14, "b2": 10, "b5": 12, "b8": 5, "b9": 12},
        ships={"s4": 10},
        building_offers=offers,
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=ts,
        planets=(p1, p2),
        active_planet_id=801,
        researches={"r1": 8, "r12": 2},
        unread_messages=dict(unread or {}),
        fleet_alerts=alerts,
        speedup_factor=20.0,
        raid_stats=dict(raid_stats or {}),
    )


def _make_bridge(
    tmp_path: Path,
    *,
    client_factory: object | None = None,
    config: StrategyConfig | None = None,
    page_limiter: PageViewLimiter | None = None,
) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    if not cfg_path.exists():
        save_strategy_config(
            config
            or StrategyConfig(
                planner_mode="priority",
                max_planets=2,
                allow_research=True,
                allow_shipyard=True,
                allow_raids=True,
                allow_galaxy_scan=True,
            ),
            cfg_path,
        )
    return GameApiBridge(
        client_factory=client_factory or (lambda _p: MagicMock()),  # type: ignore[arg-type]
        config_path=cfg_path,
        db_path=tmp_path / "state.db",
        log_dir=None,
        page_limiter=page_limiter,
    )


def test_header_parsers_and_message_unread_only_cooldown_and_urgent_exceptions(tmp_path: Path) -> None:
    live_header_html = """
    <html><head>
      <script>var ress=[7091179,1627563,755876,963357],max=[51200000,25600000,25600000,25600000];</script>
    </head><body>
      <a href="indexInternal.es?action=internalMessages&amp;sid=REDACTED" id="msg-txt">
        You have <font color="#FF0000">2</font> unread Messages!
      </a>
      <div id="msg.info.container"><table>
        <tr><td><a href="indexInternal.es?action=internalMessages&amp;type=spio">Spying</a></td><td id="msg-spio"> 0 / 0 </td></tr>
        <tr><td><a href="indexInternal.es?action=internalMessages&amp;type=battle">Battle</a></td><td id="msg-battle"> 0 / 0 </td></tr>
        <tr><td><a href="indexInternal.es?action=internalMessages&amp;type=fleet">Fleets</a></td><td id="msg-fleet"> 2 / 5 </td></tr>
      </table></div>
    </body></html>
    """
    assert parse_header_resources(live_header_html) == Resources(7091179, 1627563, 755876, 963357)
    assert parse_header_unread_counts(live_header_html) == {"spio": 0, "battle": 0, "fleet": 2, "total": 2}
    # Hidden ticker rate inputs must never be misread as header stocks
    hidden_only = '<form id="ress"><input type="hidden" id="roheisen" value="29.13"/><input id="metall" value="1"/><input id="kryptonit" value="1"/><input id="spice" value="1"/></form>'
    assert parse_header_resources(hidden_only) is None

    mono = [1000.0]
    opened_folders: list[str] = []
    current_unread: dict[str, int] = {"spio": 0, "battle": 0, "fleet": 2, "total": 2}

    class _Client:
        driver = None
        last_snapshot_observed_active_planet = True
        last_home_daily_bonus_present = False
        last_building_upgrades = None

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def read_full_snapshot(self, **_kw: object) -> GameState:
            return _make_state(unread=current_unread)

        def open_messages(self, folder: str = "", **_kw: object) -> str:
            opened_folders.append(folder)
            return "<html><body><div>No reports</div></body></html>"

    @contextmanager
    def _factory(_p: int) -> Iterator[_Client]:
        yield _Client()

    import time as _boot_time

    with patch("time.time", return_value=_boot_time.time() - 601.0):
        bridge = _make_bridge(tmp_path, client_factory=_factory)
    try:
        with (
            patch("backend.runtime.bridge._intel_spio_sync.time.monotonic", side_effect=lambda: mono[0]),
            patch("backend.runtime.bridge._message_hygiene.time.monotonic", side_effect=lambda: mono[0]),
            patch("backend.runtime.bridge.state_cache.time.monotonic", side_effect=lambda: mono[0]),
            patch("backend.runtime.bridge._state_freshness.time.monotonic", side_effect=lambda: mono[0]),
        ):
            # 1) spio==0, fleet==2 -> opens ONLY fleet, NEVER opens spio
            bridge.get_state(include_buildings=False)
            assert opened_folders == ["fleet"]

            # 2) 60s later (< 5 min): fleet still unread (even higher), cooldown blocks re-read
            mono[0] += 60.0
            current_unread["fleet"] = 3
            current_unread["total"] = 3
            bridge.ctx.last_snapshot_at = -1e9
            bridge.get_state(include_buildings=False)
            assert opened_folders == ["fleet"]

            # 3) Pending SPY decision + unread spio > 0 reads spio immediately without piggybacking fleet
            bridge.ctx.pending_spy_sync = True
            bridge.ctx.last_spy_dispatched_at = mono[0] - 10.0
            current_unread["spio"] = 1
            current_unread["total"] = 4
            bridge.ctx.last_snapshot_at = -1e9
            bridge.get_state(include_buildings=False)
            assert opened_folders == ["fleet", "spio"]

            # 4) Battle reads on unread (first read immediate), then enforces 5-min cooldown even after ATTACK
            mono[0] += 20.0
            note_attack_dispatched_for_messages(bridge.ctx, now_mono=mono[0] - 10.0)
            current_unread["battle"] = 1
            current_unread["total"] = 5
            bridge.ctx.last_snapshot_at = -1e9
            bridge.get_state(include_buildings=False)
            assert opened_folders == ["fleet", "spio", "battle"]

            # 5) 5 min later: fleet (60m default without Rubblefields) stays skipped; battle opens only on new unread
            mono[0] = 1301.0
            current_unread["spio"] = 0
            current_unread["battle"] = 0
            current_unread["fleet"] = 2
            current_unread["total"] = 2
            bridge.ctx.last_snapshot_at = -1e9
            bridge.get_state(include_buildings=False)
            assert opened_folders == ["fleet", "spio", "battle"]

            # 6) After 60 minutes (3600s) from fleet's last read, fleet becomes due again
            mono[0] = 4601.0
            bridge.ctx.last_snapshot_at = -1e9
            bridge.get_state(include_buildings=False)
            assert opened_folders == ["fleet", "spio", "battle", "fleet"]
    finally:
        bridge.close()


def test_state_header_reuse_and_ten_minute_planet_and_home_freshness(tmp_path: Path) -> None:
    base = _make_state()
    refresh_flags: list[bool] = []

    class _OverviewClient:
        def read_planets_overview(self, *, refresh: bool = False, **_kw: object) -> GameState:
            refresh_flags.append(bool(refresh))
            return base

    hdr_html = "<script>var ress=[111000, 222000, 333000, 444000];</script>"
    reused = read_overview_from_action_page(_OverviewClient(), base, 801, hdr_html, deduct_ships={"s4": 3})  # type: ignore[arg-type]
    assert isinstance(reused, GameState)
    assert refresh_flags == [False]
    p801 = next(p for p in reused.planets if p.planet_id == 801)
    assert p801.resources == Resources(111000, 222000, 333000, 444000)
    assert p801.ships["s4"] == 7

    # Missing header falls back to F_planets refresh=True
    fallback = read_overview_from_action_page(_OverviewClient(), base, 801, "<html>plain</html>")  # type: ignore[arg-type]
    assert isinstance(fallback, GameState)
    assert refresh_flags == [False, True]

    # 10-minute planet/home freshness in get_state + hostile override + explicit plan refresh=True
    mono = [2000.0]
    snap_calls: list[tuple[bool, bool]] = []

    class _SnapClient:
        driver = None
        last_snapshot_observed_active_planet = True
        last_home_daily_bonus_present = False
        last_building_upgrades = None

        def __enter__(self) -> _SnapClient:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def read_full_snapshot(
            self, *, include_buildings: bool = True, include_home: bool = True, **_kw: object
        ) -> GameState:
            snap_calls.append((include_buildings, include_home))
            return _make_state(with_offers=True)

    @contextmanager
    def _factory(_p: int) -> Iterator[_SnapClient]:
        yield _SnapClient()

    bridge = _make_bridge(tmp_path, client_factory=_factory)
    try:
        with (
            patch("backend.runtime.bridge.state_cache.time.monotonic", side_effect=lambda: mono[0]),
            patch("backend.runtime.bridge._state_freshness.time.monotonic", side_effect=lambda: mono[0]),
            patch("backend.runtime.api.handlers._browser_session.time.monotonic", side_effect=lambda: mono[0]),
        ):
            bridge.get_state(include_buildings=True)
            assert snap_calls[-1] == (True, True)

            # 120s later (< 600s): snapshot cache (6s) expires, but planet & home stay fresh -> skip both
            mono[0] += 120.0
            bridge.get_state(include_buildings=True)
            assert snap_calls[-1] == (False, False)

            # Explicit operator plan(refresh=True) forces fresh home + buildings
            bridge.handle_command({"command": "plan", "dry_run": True, "refresh": True})
            assert snap_calls[-1] == (True, True)

            # Hostile attack alert refreshes internalHome after >30s without waiting 10 minutes
            bridge.ctx.last_state = replace(
                cast(GameState, bridge.ctx.last_state),
                fleet_alerts=(FleetAlert(mission="ATTACK", hostile=True, summary="Attack incoming at 02:380:12"),),
            )
            assert should_fetch_home_page(bridge.ctx, now_mono=mono[0] + 20.0) is False
            assert should_fetch_home_page(bridge.ctx, now_mono=mono[0] + 31.0) is True

            # Non-hostile state waits full 600s
            bridge.ctx.last_state = replace(cast(GameState, bridge.ctx.last_state), fleet_alerts=())
            assert should_fetch_home_page(bridge.ctx, now_mono=mono[0] + 300.0) is False
            mono[0] += 601.0
            bridge.get_state(include_buildings=True)
            assert snap_calls[-1] == (True, True)
    finally:
        bridge.close()


def test_galaxy_stepper_counts_every_load_and_need_based_auto_sweep_caps_and_yields(tmp_path: Path) -> None:
    # 1) GalaxyStepper/GalaxyNavigator count every arrow & si.navigate load even when pace=False, without double-counting when pace=True
    limiter = PageViewLimiter(max_views_per_minute=200, min_delay_range=(0.0, 0.0), sleeper=lambda _s: None)
    cur_coords = [2, 10]

    class _FakeDriver:
        def execute_script(self, _script: str, *args: object) -> object:
            if len(args) >= 2 and isinstance(args[0], int) and isinstance(args[1], int):
                cur_coords[0], cur_coords[1] = args[0], args[1]
            return True

        @property
        def page_source(self) -> str:
            return f"<html><body>Galaxy {cur_coords[0]}:{cur_coords[1]}</body></html>"

    class _FakeFrames:
        def switch_frame(self, _name: str) -> None:
            return None

        def open_galaxy(self, *, galaxy: int, system: int, priority: str = "normal") -> str:
            cur_coords[0], cur_coords[1] = galaxy, system
            limiter.record_view(1)
            return f"<html><body>Galaxy {galaxy}:{system}</body></html>"

    class _FakeGuards:
        def check_page_guards(self, _html: str) -> None:
            return None

    class _FakeDom:
        def click_system_arrow(self, step_dir: int) -> str:
            cur_coords[1] += step_dir
            return "clicked"

        def click_galaxy_arrow(self, gal_dir: int) -> str:
            cur_coords[0] += gal_dir
            return "clicked"

        def wait_galaxy_step_landed(
            self,
            *,
            expected_galaxy: int,
            expected_system: int,
            **_kw: object,
        ) -> tuple[bool, tuple[int, int]]:
            cur_coords[0], cur_coords[1] = expected_galaxy, expected_system
            return True, (expected_galaxy, expected_system)

        def sync_galaxy_json_textarea(self) -> None:
            return None

        def record_universe_bounds(self, **_kw: object) -> None:
            return None

    sess = ClientSessionState(
        driver=_FakeDriver(),  # type: ignore[arg-type]
        detach_on_close=True,
        page_limiter=limiter,
        min_nav_delay_override=(0.0, 0.0),
        min_nav_delay=(0.0, 0.0),
        timeout=5.0,
        max_limiter_wait=5.0,
    )
    stepper = GalaxyStepper(sess, _FakeFrames(), _FakeGuards(), _FakeDom())  # type: ignore[arg-type]
    nav = GalaxyNavigator(sess, _FakeFrames(), _FakeGuards())  # type: ignore[arg-type]
    nav._dom = _FakeDom()  # type: ignore[assignment]
    nav._stepper = stepper

    before_total = limiter.total_views()
    before_ledger = cast(dict[str, int], PAGE_LEDGER.snapshot()["by_purpose"]).get("galaxy_sweep", 0)
    with command_context("galaxy_sweep"):
        # 3 system arrow steps with pace=False -> exact +3 in limiter & PAGE_LEDGER
        ok, coords = stepper.step_via_system_arrows(
            eff_gal=2,
            cur_s=10,
            sys_arg=13,
            max_sys=400,
            max_gal=6,
            eff_arrow_max=50,
            pace=False,
            priority="normal",
            on_intermediate_page=None,
        )
        assert ok and coords == (2, 13)
        assert limiter.total_views() - before_total == 3
        assert cast(dict[str, int], PAGE_LEDGER.snapshot()["by_purpose"]).get("galaxy_sweep", 0) - before_ledger == 3

        # 1 galaxy arrow step with pace=False -> +1 (total +4)
        sess.last_galaxy_step_clicks = 0
        ok_g, coords_g = stepper.step_via_galaxy_arrow(cur_g=2, cur_s=13, eff_gal=3, sys_arg=13, max_gal=6, pace=False)
        assert ok_g and coords_g == (3, 13)
        assert limiter.total_views() - before_total == 4

        # 1 si.navigate jump with pace=False -> +1 (total +5)
        sess.last_galaxy_step_clicks = 0
        ok_n, coords_n = stepper.step_via_si_navigate(cur_g=3, cur_s=13, eff_gal=3, sys_arg=50, max_gal=6, pace=False)
        assert ok_n and coords_n == (3, 50)
        assert limiter.total_views() - before_total == 5

        # End-to-end step_galaxy_system with pace=True (1 jump via si.navigate) -> +1 only (NO double count!)
        with patch.object(stepper, "probe_ajax_step_state", return_value=(True, 3, 50, 400, 6)):
            nav.step_galaxy_system(galaxy=3, system=120, pace=True, priority="normal")
        assert limiter.total_views() - before_total == 6
        assert cast(dict[str, int], PAGE_LEDGER.snapshot()["by_purpose"]).get("galaxy_sweep", 0) - before_ledger == 6

    # 2) galaxy_block_max_age_minutes validation, stale-only <= 10/tick auto sweep, P0/P1 yield, and 1.5x filler floor
    assert StrategyConfig().galaxy_block_max_age_minutes == 4320
    scanned_live_coords: list[tuple[int, int]] = []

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
            scanned_live_coords.append((galaxy, system))
            return f"<html><body>Galaxy {galaxy}:{system}</body></html>", galaxy, system

    @contextmanager
    def _sweep_factory(_p: int) -> Iterator[_SweepClient]:
        yield _SweepClient()

    bridge = _make_bridge(tmp_path, client_factory=_sweep_factory)
    try:
        try:
            bridge.handle_command({"command": "update_config", "config": {"galaxy_block_max_age_minutes": 1}})
            raise AssertionError("Expected ApiRequestError for galaxy_block_max_age_minutes=1")
        except ApiRequestError:
            pass
        bridge.handle_command(
            {"command": "update_config", "config": {"galaxy_block_max_age_minutes": 45, "gate_probation_minutes": 0}}
        )
        assert bridge.ctx.strategy_config.galaxy_block_max_age_minutes == 45

        now_ts = 1_700_010_000.0
        bridge.ctx.last_state = _make_state(ts=now_ts)
        # Even with legacy galaxy_block_max_age_minutes=45, Rubblefields OFF enforces the >= 72h (259,200s) floor:
        # Mark 1..354 and 380..400 fresh (10m) and 355..379 stale at 76h (273,600s: > 72h, < 1.5x = 108h even at +500s).
        # Nearest-to-colonies (hub 02:380:12) picks 379..370 backward without cross-cluster jumps.
        assert bridge.ctx.db is not None
        for sys_i in range(1, 401):
            age_s = 273_600.0 if 355 <= sys_i <= 379 else 1200.0
            bridge.ctx.db.record_galaxy_scan(2, sys_i, [], ts=now_ts - age_s)
        PAGE_LEDGER.reset()
        with (
            patch("backend.runtime.bridge._lifecycle_gates.time.time", return_value=now_ts - 900.0),
            patch("backend.runtime.bridge.lifecycle.time.time", return_value=now_ts - 900.0),
        ):
            bridge.record_antibot_pause(AntiBotChallengeError("Seed baseline"))
            bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})
        bridge.ctx.invalidate_dashboard_cache()

        with (
            patch("backend.runtime.bridge._sweep_finalize.time.time", return_value=now_ts),
            patch("backend.runtime.bridge._sweep_need.time.time", return_value=now_ts),
            patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=now_ts),
        ):
            dry = bridge.galaxy_sweep.run_galaxy_sweep(mode="home", dry_run=True, automatic=True, manual=False)
            assert dry["pages_planned"] == 10
            assert [row["sector"] for row in cast(list[dict[str, object]], dry["sample_targets"])] == [
                "02:379",
                "02:378",
                "02:377",
                "02:376",
                "02:375",
            ]

            # Automatic sweep defers while P1 is ready and all scanned systems are < 2x max age (90 min)
            ready_p1 = PlannedAction(
                priority="P1",
                kind="BUILD_SHIP",
                planet_id=801,
                planet_coords="02:380:12",
                target_name="Imperial starbase",
                reason="Starbase first squadron",
                target_id=14,
                executable_now=True,
            )
            with patch.object(bridge.plan_assembly, "plan_with_summary", return_value=([ready_p1], None)):
                blocked = bridge.galaxy_sweep.run_galaxy_sweep(
                    mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
                )
            assert blocked["executed"] is False
            assert blocked["preempted"] is True
            assert "P1" in str(blocked["message"])

            # Mark 355..369 overdue (115h = 414,000s >= 1.5 * 72h = 388,800s) while 370..379 stay at 76h (< 1.5x):
            # 1) Ready P0 STILL blocks even when blocks are >= 1.5x overdue
            for sys_i in range(355, 370):
                bridge.ctx.db.record_galaxy_scan(2, sys_i, [], ts=now_ts - 414_000.0)
            ready_p0 = PlannedAction(
                priority="P0",
                kind="FLEET_ESCAPE",
                planet_id=801,
                planet_coords="02:380:12",
                target_name="Escape flight",
                reason="Incoming attack",
                executable_now=True,
            )
            with patch.object(bridge.plan_assembly, "plan_with_summary", return_value=([ready_p1, ready_p0], None)):
                blocked_p0 = bridge.galaxy_sweep.run_galaxy_sweep(
                    mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
                )
            assert blocked_p0["executed"] is False
            assert blocked_p0["preempted"] is True
            assert "P0" in str(blocked_p0["message"])

            # 2) 10-minute post-gate cooldown STILL blocks even when blocks are >= 2x overdue
            with (
                patch("backend.runtime.bridge._lifecycle_gates.time.time", return_value=now_ts - 120.0),
                patch("backend.runtime.bridge.lifecycle.time.time", return_value=now_ts - 120.0),
            ):
                bridge.record_antibot_pause(AntiBotChallengeError("Turnstile"))
                bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})
            with patch.object(bridge.plan_assembly, "plan_with_summary", return_value=([ready_p1], None)):
                blocked_gate = bridge.galaxy_sweep.run_galaxy_sweep(
                    mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
                )
            assert blocked_gate["executed"] is False
            assert blocked_gate["post_gate_cooldown"] is True

            # 3) After 10-min hold expires:
            #    - High-value P1 (builder/starbase) STILL blocks even when blocks are >= 2x overdue (no 2x P1 override).
            #    - Filler-only ready work yields 1 block (<= 10 strictly >= 1.5x overdue systems) to the 1.5x filler floor.
            later_ts = now_ts + 500.0
            scanned_live_coords.clear()
            bridge.ctx.invalidate_dashboard_cache()
            with (
                patch("backend.runtime.bridge._sweep_finalize.time.time", return_value=later_ts),
                patch("backend.runtime.bridge._sweep_need.time.time", return_value=later_ts),
                patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=later_ts),
                patch.object(bridge.plan_assembly, "plan_with_summary", return_value=([ready_p1], None)),
            ):
                still_blocked = bridge.galaxy_sweep.run_galaxy_sweep(
                    mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
                )
            assert still_blocked["executed"] is False
            assert still_blocked["preempted"] is True

            ready_filler = PlannedAction(
                priority="P1",
                kind="SPY",
                planet_id=801,
                planet_coords="02:380:12",
                target_name="[02:381:04] Routine re-spy",
                reason="Refresh stale spy report",
                executable_now=True,
            )
            bridge.ctx.invalidate_dashboard_cache()
            with (
                patch("backend.runtime.bridge._sweep_finalize.time.time", return_value=later_ts),
                patch("backend.runtime.bridge._sweep_need.time.time", return_value=later_ts),
                patch("backend.runtime.bridge._gate_hygiene.time.time", return_value=later_ts),
                patch.object(bridge.plan_assembly, "plan_with_summary", return_value=([ready_filler], None)),
            ):
                overdue_res = bridge.galaxy_sweep.run_galaxy_sweep(
                    mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
                )
            assert overdue_res["executed"] is True
            assert overdue_res["pages_scanned"] == 10
            assert scanned_live_coords == [(2, s) for s in range(369, 359, -1)]
    finally:
        bridge.close()


def test_post_gate_ten_min_sweep_hold_staggered_sync_restart_and_5s_poll(tmp_path: Path) -> None:
    fake_wall = [2_100_000.0]
    calls: list[tuple[bool, bool, bool]] = []

    class _Client:
        driver = None
        last_snapshot_observed_active_planet = True
        last_home_daily_bonus_present = False
        last_building_upgrades = None

        def __enter__(self) -> _Client:
            return self

        def __exit__(
            self, _et: type[BaseException] | None, _e: BaseException | None, _tb: TracebackType | None
        ) -> None:
            return None

        def read_full_snapshot(
            self,
            *,
            include_buildings: bool = True,
            include_research: bool = True,
            include_shipyard: bool = True,
            **_kw: object,
        ) -> GameState:
            calls.append((include_buildings, include_research, include_shipyard))
            return _make_state(with_offers=False)

    @contextmanager
    def _factory(_p: int) -> Iterator[_Client]:
        yield _Client()

    with (
        patch("backend.runtime.bridge._lifecycle_gates.time.time", side_effect=lambda: fake_wall[0]),
        patch("backend.runtime.bridge._ledgers_plan_eval.time.time", side_effect=lambda: fake_wall[0]),
        patch("backend.runtime.bridge.lifecycle.time.time", side_effect=lambda: fake_wall[0]),
        patch("backend.runtime.bridge._gate_hygiene.time.time", side_effect=lambda: fake_wall[0]),
        patch("backend.runtime.bridge._sweep_need.time.time", side_effect=lambda: fake_wall[0]),
        patch("backend.runtime.bridge._ledgers_universe.sync_universe_status_if_due"),
        patch("backend.runtime.bridge._alien_status.sync_alien_status_if_due"),
        patch("backend.runtime.bridge.merchant_status.sync_merchant_status_if_due") as m_merch,
        patch("backend.runtime.bridge._space_pass.sync_space_pass_if_due") as m_sp,
    ):
        bridge = _make_bridge(tmp_path, client_factory=_factory)
        try:
            bridge.record_antibot_pause(AntiBotChallengeError("Turnstile"))
            bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})

            # 1) No automatic sweep during the 10-minute post-gate hold
            fake_wall[0] += 60.0
            held = bridge.galaxy_sweep.run_galaxy_sweep(mode="home", dry_run=False, automatic=True, manual=False)
            assert held["executed"] is False
            assert held["post_gate_cooldown"] is True

            # 2) Fast-resume tick skips all 4 and stays armed until action or 120s cap; after cap next tick runs research ONLY
            bridge.get_state(include_buildings=True)
            assert calls[-1] == (True, False, False)
            fake_wall[0] += 61.0  # past 120s fast-resume cap
            bridge.ctx.last_snapshot_at = -1e9
            bridge.ctx.last_home_at = None
            bridge.get_state(include_buildings=True)
            assert calls[-1] == (True, True, False)
            assert pending_post_gate_deferred_syncs(bridge.ctx) == ("shipyard", "merchant", "space_pass")
        finally:
            bridge.close()

        # 3) After restart, remaining 3 deferred syncs STILL drain 1 per tick & sweep hold remains until 600s
        bridge2 = _make_bridge(tmp_path, client_factory=_factory)
        try:
            assert pending_post_gate_deferred_syncs(bridge2.ctx) == ("shipyard", "merchant", "space_pass")
            held2 = bridge2.galaxy_sweep.run_galaxy_sweep(mode="home", dry_run=False, automatic=True, manual=False)
            assert held2["post_gate_cooldown"] is True

            bridge2.get_state(include_buildings=True)
            assert calls[-1] == (True, False, True)
            assert m_merch.call_count == 0 and m_sp.call_count == 0

            bridge2.ctx.last_snapshot_at = -1e9
            bridge2.ctx.last_home_at = None
            bridge2.get_state(include_buildings=True)
            assert calls[-1] == (True, False, False)
            assert m_merch.call_count == 1 and m_sp.call_count == 0

            bridge2.ctx.last_snapshot_at = -1e9
            bridge2.ctx.last_home_at = None
            bridge2.get_state(include_buildings=True)
            assert calls[-1] == (True, False, False)
            assert m_merch.call_count == 1 and m_sp.call_count == 1
            assert pending_post_gate_deferred_syncs(bridge2.ctx) == ()
        finally:
            bridge2.close()

    # 4) Rolling 3600s limiter window prunes views older than 1 hour
    mono_lim = [100.0]
    lim = PageViewLimiter(clock=lambda: mono_lim[0], sleeper=lambda _s: None)
    lim.record_view(4)
    mono_lim[0] += 1800.0
    lim.record_view(3)
    assert lim.views_last_hour() == 7
    mono_lim[0] += 1801.0
    assert lim.views_last_hour() == 3

    # 5) Gate poll stays at 1.5s even with a large commander interval
    sleeps: list[float] = []

    class _GateApi:
        def __init__(self) -> None:
            self.n = 0

        def get_bot_control(self) -> dict[str, object]:
            self.n += 1
            return {"paused": True, "captcha_blocked": True, "captcha_message": "Turnstile"}

        def close(self) -> None:
            return None

    rc = run_commander_loop(
        CommanderOptions(loop=True, max_ticks=2, interval=120.0, log_dir=tmp_path),
        api=_GateApi(),  # type: ignore[arg-type]
        config_loader=lambda _p: StrategyConfig(),
        jitter_fn=lambda a, _b: a,
        sleep_fn=sleeps.append,
        monotonic_fn=lambda: 100.0,
    )
    assert rc == 0 and sleeps == [1.5]


def test_p1_starbase_and_p2_idle_shipyard_build_ship_pick_order() -> None:
    def _act(priority: str, kind: str, pid: int, name: str, *, reason: str = "ready") -> PlannedAction:
        return PlannedAction(
            priority=priority,
            kind=kind,
            planet_id=pid,
            planet_coords="02:380:12" if pid == 801 else "02:380:14",
            target_name=name,
            reason=reason,
            target_id=16 if kind == "BUILD_SHIP" else (24 if kind == "MERCHANT_TRADE" else 1),
            target_level=1 if kind == "BUILD_SHIP" else (60_000 if kind == "MERCHANT_TRADE" else None),
            executable_now=True,
        )

    # 1) Ready P1 starbase BUILD_SHIP beside ready P1 builds, research, trades, transports, spies, throttles
    p1_actions = [
        _act("P1", "SPY", 801, "02:380:09 (Spacia)"),
        _act("P1", "TRANSPORT", 801, "Convoy -> 02:380:14"),
        _act("P1", "MERCHANT_TRADE", 801, "Pig iron -> Metal"),
        _act("P1", "THROTTLE_BUILDING", 801, "Blast furnace", reason="Throttle pig iron surplus"),
        _act("P1", "BUILD_SHIP", 801, "Imperial starbase"),
        _act("P1", "RESEARCH", 801, "Teleportation"),
        _act("P1", "BUILD", 801, "Pig iron mine"),
    ]
    picked_order: list[str] = []
    remaining = list(p1_actions)
    while remaining:
        nxt = pick_next_ready_action(remaining, set(), set(), is_ai_planner=True, build_streak=0, build_streak_max=5)
        assert nxt is not None
        picked_order.append(nxt.kind)
        remaining.remove(nxt)
    assert picked_order[:4] == ["BUILD", "RESEARCH", "BUILD_SHIP", "MERCHANT_TRADE"]
    assert picked_order.index("BUILD_SHIP") < picked_order.index("TRANSPORT")
    assert picked_order.index("BUILD_SHIP") < picked_order.index("SPY")
    assert picked_order.index("BUILD_SHIP") < picked_order.index("THROTTLE_BUILDING")

    # 2) Ready P2 BUILD_SHIP for a planet whose shipyard is idle by the order ledger ranks FIRST among P2
    now_ts = 1_700_000_000.0
    state_with_ledger = _make_state(
        ts=now_ts,
        raid_stats={
            "shipyard_orders": [
                # Planet 802 has an active 4-hour starbase order (s16); planet 801 is IDLE!
                {
                    "planet_id": 802,
                    "ship_id": 16,
                    "quantity": 10,
                    "ts": now_ts - 600.0,
                }
            ]
        },
    )
    p2_actions = [
        _act("P2", "MERCHANT_TRADE", 801, "Metal -> Spice"),
        _act("P2", "BUILD", 802, "Metal mine"),
        _act("P2", "TRANSPORT", 801, "Surplus convoy"),
        _act("P2", "BUILD_SHIP", 802, "Imperial starbase (busy shipyard)"),
        _act("P2", "BUILD_SHIP", 801, "Imperial starbase (idle shipyard)"),
    ]
    sent_targets: list[str] = []

    class _FakeCmdApi:
        def get_state(self, *, include_buildings: bool = False) -> GameState:
            return state_with_ledger

        def send_command(self, payload: Mapping[str, object]) -> dict[str, object]:
            sent_targets.append(f"{payload.get('command')}:{payload.get('planet_id')}")
            return {"ok": True, "executed": True, "message": "ok"}

    def _recompute(_st: object, _mq: Sequence[Mapping[str, object]] | None) -> list[PlannedAction]:
        return list(p2_actions)

    execute_tick_batch(
        _FakeCmdApi(),  # type: ignore[arg-type]
        state_with_ledger,
        list(p2_actions),
        None,
        live=True,
        max_actions=3,
        cfg=StrategyConfig(planner_mode="ai_planner", allow_multi_planet=False),
        is_ai_planner=True,
        active_fsc={},
        recompute=_recompute,
    )
    # Idle shipyard planet 801's P2 BUILD_SHIP runs FIRST among P2; next is P2 MERCHANT_TRADE (not busy 802 ship)
    assert sent_targets[0] == "build_ship:801"
    assert sent_targets[1] == "merchant_trade:801"
