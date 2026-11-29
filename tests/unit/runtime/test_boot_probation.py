"""Hermetic & disposable-PostgreSQL tests for post-`api_boot` probation, limiter/cache persistence, and telemetry."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
from pathlib import Path
from typing import cast
from unittest.mock import patch

import psycopg
import pytest

from backend.core.config import StrategyConfig
from backend.core.gate_probation import (
    BOOT_PROBATION_HOLD_MARKER,
    DEFAULT_BOOT_PROBATION_MINUTES,
    PROBATION_HOLD_MARKER,
    apply_tick_gate_probation,
    compute_gate_probation_status,
    filter_actions_for_gate_probation,
    parse_bot_ctrl_boot_fields,
    resolve_seconds_since_api_boot,
    resolve_snapshot_boot_ts,
)
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    ResearchOffer,
    Resources,
)
from backend.parsing.models import GalaxySlot
from backend.core.page_purpose import (
    PAGE_LEDGER,
    command_context,
    note_page_views,
    note_requested_page,
    spy_fleet_opens_since,
)
from backend.core.standing_save import STANDING_SAVE_REASON_PREFIX
from backend.runtime.bridge import GameApiBridge
from backend.runtime.commander.executor import run_commander_tick
from backend.runtime.commander.wakeup import (
    FILLER_WAKE_SECONDS,
    IDLE_WAKE_MIN_SECONDS,
    compute_next_wakeup_seconds,
    parse_bot_control_snapshot,
)
from backend.session.auth import AntiBotChallengeError
from backend.session.client import GameBrowserClient, PageViewLimiter, RateLimitError
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeDriver, FakeSpaceInvasionServer


@contextmanager
def _patch_core_clocks(clock: FakeClock) -> Iterator[None]:
    with patch("time.time", side_effect=clock.time):
        yield


def _build_two_planet_server(clock: FakeClock) -> FakeSpaceInvasionServer:
    planets = {
        12476: {
            "planet_id": 12476,
            "name": "Hub",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 22,
            "fields_max": 300,
            "resources": [400_000, 300_000, 250_000, 120_000],
            "storage": [5_000_000, 5_000_000, 5_000_000, 2_000_000],
            "energy": {"produced": 2_000, "used": 1_200},
            "buildings": {"b1": 10, "b2": 8, "b3": 9, "b5": 12, "b8": 5, "b9": 8, "b10": 6},
            "ships": {"s1": 12, "s4": 30, "s10": 15, "s16": 2},
            "defense": {"d1": 10},
            "economy_rates": {f"resource{i}": 100 for i in range(1, 6)},
            "building_queue": [],
            "building_offers": None,
            "ship_offers": None,
        },
        12477: {
            "planet_id": 12477,
            "name": "Colony-West",
            "coords": "02:380:14",
            "planet_type": "normal",
            "temperature": 20,
            "fields_max": 300,
            "resources": [200_000, 150_000, 120_000, 80_000],
            "storage": [4_000_000, 4_000_000, 4_000_000, 1_500_000],
            "energy": {"produced": 1_500, "used": 900},
            "buildings": {"b1": 8, "b2": 6, "b3": 7, "b5": 10, "b9": 6, "b10": 4},
            "ships": {"s1": 8, "s4": 10, "s10": 5},
            "defense": {},
            "economy_rates": {f"resource{i}": 100 for i in range(1, 6)},
            "building_queue": [],
            "building_offers": None,
            "ship_offers": None,
        },
    }
    return FakeSpaceInvasionServer(
        clock=clock,
        planets=planets,
        active_planet_id=12476,
        galaxy_layout="2d_map",
        researches={"r1": 4, "r2": 4, "r3": 3, "r4": 4, "r6": 3, "r7": 2},
        galaxy_systems={
            (2, 380): [
                {
                    "position": 4,
                    "name": "SleepyRock",
                    "owner": "DormantOne",
                    "status_color": "yellow",
                    "has_debris": False,
                    "is_spacia": False,
                    "spy_href": "indexInternal.es?action=internalFleet&mission=spio&gal=2&sun=380&pla=4",
                },
                {
                    "position": 9,
                    "name": "SpaciaBase",
                    "owner": "Spacia",
                    "status_color": "yellow",
                    "has_debris": True,
                    "is_spacia": True,
                    "spy_href": "indexInternal.es?action=internalFleet&mission=spio&gal=2&sun=380&pla=9",
                },
            ]
        },
        spy_reports={
            "02:380:04": {
                "owner": "DormantOne",
                "resources": {"pig_iron": 90_000, "metal": 60_000, "kryptonite": 40_000, "spice": 10_000},
                "fleet": {},
                "defense": {},
                "dug_in": False,
                "is_spacia": False,
            }
        },
    )


def _sample_state(ts: float, *, alerts: tuple[FleetAlert, ...] = ()) -> GameState:
    return GameState(
        timestamp=ts,
        universe_id=31,
        user_id=101,
        nickname="Pilot",
        active_planet_id=12476,
        planets=(
            PlanetState(
                planet_id=12476,
                name="Hub",
                coords="02:380:12",
                planet_type="normal",
                temperature=22,
                fields_used=50,
                fields_max=300,
                energy=EnergyBalance(2_000, 1_200),
                resources=Resources(400_000, 300_000, 250_000, 120_000),
                storage=Resources(5_000_000, 5_000_000, 5_000_000, 2_000_000),
                buildings={"b1": 10, "b2": 8, "b5": 12, "b8": 5, "b9": 8},
                ships={"s1": 12, "s4": 30, "s10": 15, "s16": 2},
                building_offers=(
                    BuildingOffer(
                        building_id=1,
                        name="Pig iron mine",
                        current_level=10,
                        target_level=11,
                        cost=Resources(10_000, 0, 2_000, 0),
                        can_build=True,
                        status_text="Build",
                        build_href="indexInternal.es?action=internalBuildings&bau=1",
                    ),
                ),
            ),
            PlanetState(
                planet_id=12477,
                name="Colony-West",
                coords="02:380:14",
                planet_type="normal",
                temperature=20,
                fields_used=40,
                fields_max=300,
                energy=EnergyBalance(1_500, 900),
                resources=Resources(200_000, 150_000, 120_000, 80_000),
                storage=Resources(4_000_000, 4_000_000, 4_000_000, 1_500_000),
                buildings={"b1": 8, "b2": 6, "b5": 10},
                ships={"s1": 8, "s4": 10, "s10": 5},
            ),
        ),
        research_offers=(
            ResearchOffer(
                research_id=6,
                research_key="r6",
                name="Engine research",
                current_level=3,
                target_level=4,
                cost=Resources(5_000, 5_000, 5_000, 1_000),
                can_research=True,
                status_text="Research",
                research_href="indexInternal.es?action=internalResearch&forschen=6",
            ),
        ),
        fleet_alerts=alerts,
    )


def test_limiter_missing_or_stale_record_starts_cautious_while_honoring_cooldown() -> None:
    """Missing or stale (>300s) persisted limiter state starts cautious instead of appearing fresh."""
    clock = FakeClock(initial=1_764_300_000.0)

    # 1. Missing record -> cautious startup reduced normal cap + max pacing gap
    lim_missing = PageViewLimiter(
        max_views_per_minute=24,
        reserved_interactive_views=6,
        min_delay_range=(1.0, 2.0),
        clock=clock.monotonic,
        sleeper=clock.sleep,
    )
    status_missing = lim_missing.restore_runtime_state(None, now_wall=clock.time(), stale_after_seconds=300.0)
    assert status_missing == "cautious_missing"
    assert lim_missing.stats()["cautious_startup"] is True
    assert lim_missing.views_last_60s() == 0
    assert lim_missing.available_budget("normal") == 9  # halved from 18 while cautious
    assert lim_missing.available_budget("interactive") == 24
    # Cautious nav sets last_view_at to boot time & uses conservative upper delay bound (2.0s) even on call #1
    assert lim_missing.acquire(priority="normal") == pytest.approx(2.0, abs=0.05)
    with pytest.raises(RateLimitError) as gap_err:
        lim_missing.acquire(priority="normal", max_wait=0.5)
    assert gap_err.value.retry_after >= 1.9

    # Cautious cap expires cleanly after 120s
    clock.advance(121.0)
    assert lim_missing.stats()["cautious_startup"] is False
    assert lim_missing.available_budget("normal") == 18

    # 2. Fresh export + stale (>300s) restore with unexpired rate-limit cooldown
    lim_src = PageViewLimiter(
        max_views_per_minute=24,
        reserved_interactive_views=6,
        min_delay_range=(0.5, 1.5),
        clock=clock.monotonic,
        sleeper=clock.sleep,
    )
    lim_src.record_view(14)
    lim_src.record_rate_limit(500.0)
    exported = lim_src.export_runtime_state(now_wall=clock.time())

    # Restore 350s later (>300s stale cutoff): rolling 60s views expired, starts cautious, cooldown still active!
    clock.advance(350.0)
    lim_stale = PageViewLimiter(
        max_views_per_minute=24,
        reserved_interactive_views=6,
        min_delay_range=(0.5, 1.5),
        clock=clock.monotonic,
        sleeper=clock.sleep,
    )
    status_stale = lim_stale.restore_runtime_state(exported, now_wall=clock.time(), stale_after_seconds=300.0)
    assert status_stale == "cautious_stale"
    assert lim_stale.views_last_60s() == 0
    assert lim_stale.stats()["cautious_startup"] is True
    assert lim_stale.rate_limit_remaining() == pytest.approx(150.0, abs=1.0)
    assert lim_stale.rate_limit_hits == 1


def test_limiter_and_caches_survive_api_boot_via_pg(pg_dsn: str) -> None:
    """Fresh restart restores PageViewLimiter rolling state + snapshot/home/cooldown/galaxy caches from PG."""
    clock = FakeClock(initial=1_764_300_000.0)
    srv = _build_two_planet_server(clock)
    cfg = StrategyConfig(allow_raids=True, allow_research=True, allow_shipyard=True)

    with E2ETestHarness(server=srv, clock=clock, config=cfg, min_nav_delay=(0.0, 0.0)) as h:
        # Redirect bridge to shared pg_dsn if harness created its own PG DB -> test real bridge close/reopen instead!
        assert h.bridge is not None
        bridge1 = h.bridge
        lim1 = bridge1.ctx.page_limiter
        assert lim1.stats()["cautious_startup"] is True  # initial empty DB starts cautious!

        # Advance 121s so cautious window clears, then fetch live state and seed caches/limiter
        clock.advance(121.0)
        assert lim1.stats()["cautious_startup"] is False
        st1 = bridge1.get_state(include_buildings=True)
        assert st1["planets"]
        lim1.record_view(7)
        bridge1.ctx.target_blocks["02:380:04"] = (clock.time() + 1800.0, "outside your attack zone")
        bridge1.ctx.preflight_galaxy_system_cache[(2, 380)] = (
            clock.time(),
            (GalaxySlot("02:380:04", 4, "SleepyRock", "DormantOne", "yellow"),),
        )
        bridge1.ctx.galaxy_sweep_mem["next_sweep_due_ts"] = clock.time() + 900.0
        bridge1.lifecycle.persist_runtime_state()
        saved_views = lim1.views_last_60s()
        saved_hour_views = lim1.views_last_hour()
        assert saved_views >= 7

        # Simulate process reboot 4s later (< 6.0s SNAPSHOT_CACHE_TTL_S) with fresh PageViewLimiter & empty ledger
        clock.advance(4.0)
        srv.page_view_log.clear()
        PAGE_LEDGER.reset()
        h.page_limiter = PageViewLimiter(
            max_views_per_minute=24,
            reserved_interactive_views=6,
            min_delay_range=(0.0, 0.0),
            clock=clock.monotonic,
            sleeper=clock.sleep,
        )
        h.restart_bridge()
        assert h.bridge is not None
        bridge2 = h.bridge
        lim2 = bridge2.ctx.page_limiter

        assert lim2 is h.page_limiter
        assert lim2.stats()["cautious_startup"] is False
        assert lim2.views_last_60s() == saved_views
        assert lim2.views_last_hour() == saved_hour_views
        assert "02:380:04" in bridge2.ctx.target_blocks
        assert (2, 380) in bridge2.ctx.preflight_galaxy_system_cache
        assert bridge2.ctx.galaxy_sweep_mem.get("next_sweep_due_ts") == pytest.approx(clock.time() + 896.0, abs=2.0)

        # Warm state cache hit within 6s requires zero browser page views after reboot!
        bridge2.get_state(include_buildings=True)
        assert srv.page_view_log == []

        # After 75s (>6s snapshot TTL, <=600s home/buildings/research/shipyard TTL): skips secondary pages!
        clock.advance(75.0)
        bridge2.get_state(include_buildings=True)
        actions_seen = [entry["action"] for entry in srv.page_view_log]
        assert actions_seen == ["internalPlanetsOverview"]


def test_stale_offline_gap_restarts_cautious_and_refetches(pg_dsn: str, tmp_path: Path) -> None:
    """Offline gap > 300s (limiter) and > 900s (snapshot) restarts cautious and drops stale state cache."""
    clock = FakeClock(initial=1_764_300_000.0)
    srv = _build_two_planet_server(clock)
    drv = FakeDriver(srv)
    cfg_path = tmp_path / "cfg_stale.json"
    cfg_path.write_text('{"allow_raids": true, "allow_research": true}', encoding="utf-8")

    with patch("time.time", side_effect=clock.time):
        lim1 = PageViewLimiter(min_delay_range=(0.0, 0.0), clock=clock.monotonic, sleeper=clock.sleep)
        bridge1 = GameApiBridge(
            debug_port=0,
            config_path=cfg_path,
            db_path=pg_dsn,
            log_dir=None,
            page_limiter=lim1,
            client_factory=lambda _p: GameBrowserClient(drv, page_limiter=lim1, min_nav_delay=(0.0, 0.0), timeout=5.0),
            ensure_session_fn=lambda: None,
        )
        try:
            clock.advance(121.0)
            bridge1.get_state(include_buildings=True)
            lim1.record_view(6)
        finally:
            bridge1.close()

        # Advance 901s while bridge is down (> 300s limiter TTL & > 900s state TTL)
        clock.advance(901.0)
        srv.page_view_log.clear()
        lim2 = PageViewLimiter(min_delay_range=(0.0, 0.0), clock=clock.monotonic, sleeper=clock.sleep)
        bridge2 = GameApiBridge(
            debug_port=0,
            config_path=cfg_path,
            db_path=pg_dsn,
            log_dir=None,
            page_limiter=lim2,
            client_factory=lambda _p: GameBrowserClient(drv, page_limiter=lim2, min_nav_delay=(0.0, 0.0), timeout=5.0),
            ensure_session_fn=lambda: None,
        )
        try:
            assert lim2.stats()["cautious_startup"] is True
            assert lim2.views_last_60s() == 0
            bridge2.get_state(include_buildings=True)
            stale_actions = {entry["action"] for entry in srv.page_view_log}
            assert "internalPlanetsOverview" in stale_actions
            assert "internalBuildings" in stale_actions
        finally:
            bridge2.close()


def test_post_api_boot_probation_window_behavior_even_when_gate_probation_zero(pg_dsn: str, tmp_path: Path) -> None:
    """Every `api_boot` enforces a 10m probation window holding SPY/optional fleet opens while keeping P0/P1 essentials."""
    boot_ts = 1_764_300_000.0
    clock = FakeClock(initial=boot_ts)
    with _patch_core_clocks(clock):
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "gate_probation_minutes": 0,
                    "allow_galaxy_scan": True,
                    "allow_raids": True,
                    "allow_transport": True,
                    "auto_throttle_blast_furnace": True,
                }
            ),
            encoding="utf-8",
        )
        msg_opens: list[str] = []

        class _StubClient:
            driver = None
            last_galaxy_nav_method = "arrow"

            def __enter__(self) -> _StubClient:
                return self

            def __exit__(self, *_a: object) -> None:
                return None

            def ensure_in_game(self, **_kw: object) -> None:
                return None

            def open_messages(self, folder: str = "", **_kw: object) -> str:
                msg_opens.append(folder or "inbox")
                return "<html><body></body></html>"

        bridge = GameApiBridge(
            debug_port=0,
            config_path=cfg_path,
            db_path=pg_dsn,
            log_dir=None,
            client_factory=lambda _p: _StubClient(),  # type: ignore[arg-type,return-value]
            ensure_session_fn=lambda: None,
        )
        try:
            # Verify /bot_status exposes boot fields & active 10m boot probation even with gate_probation_minutes=0
            clock.advance(45.0)
            bc = bridge.get_bot_control()
            parsed_boot, parsed_sec = parse_bot_ctrl_boot_fields(bc)
            assert parsed_boot is not None
            assert parsed_sec == pytest.approx(45.0, abs=1.0)
            gp = cast(dict[str, object], bc["gate_probation"])
            assert gp["active"] is True
            assert gp["boot_active"] is True
            assert gp["gate_active"] is False
            assert gp["boot_minutes"] == DEFAULT_BOOT_PROBATION_MINUTES
            assert str(gp["label"]).startswith("boot probation until ")

            # Action filtering during post-boot probation: keeps P0/essentials, holds SPY (even under alert!) & optionals
            now_ts = clock.time()
            alert = FleetAlert(
                mission="ATTACK",
                hostile=True,
                summary="Hostile inbound to 02:380:14",
                target_coords="02:380:14",
                target_name="Colony-West",
                origin_coords="02:381:09",
                attacker="Raider",
                remaining_seconds=180.0,
                arrival_ts=now_ts + 180.0,
            )
            state_with_alert = _sample_state(now_ts, alerts=(alert,))
            status = compute_gate_probation_status(
                None,
                0,
                now_ts=now_ts,
                state=state_with_alert,
                api_boot_ts=parsed_boot,
                boot_probation_minutes=DEFAULT_BOOT_PROBATION_MINUTES,
            )
            assert status.active is True
            assert status.boot_active is True

            actions = [
                PlannedAction(
                    "P0", "ESCAPE_FLIGHT", 12477, "02:380:14", "Escape", "Hostile inbound", executable_now=True
                ),
                PlannedAction(
                    "P1",
                    "ESCAPE_FLIGHT",
                    12476,
                    "02:380:12",
                    "Standing save -> 02:380:14",
                    f"{STANDING_SAVE_REASON_PREFIX} 80%",
                    executable_now=True,
                ),
                PlannedAction("P1", "RECALL_FLEET", 12476, "02:380:12", "Recall", "Recall fleet", executable_now=True),
                PlannedAction(
                    "P1",
                    "RESEARCH",
                    12476,
                    "02:380:12",
                    "Engine research L4",
                    "Due research",
                    executable_now=True,
                ),
                PlannedAction(
                    "P2",
                    "BUILD",
                    12476,
                    "02:380:12",
                    "Pig iron mine L11",
                    "Mine ROI",
                    executable_now=True,
                ),
                PlannedAction(
                    "P1",
                    "SPY",
                    12477,
                    "02:380:14",
                    "[02:380:04] DormantOne",
                    "Pre-raid safety spy",
                    executable_now=True,
                ),
                PlannedAction(
                    "P2", "ATTACK", 12476, "02:380:12", "[02:380:04] DormantOne", "Raid", executable_now=True
                ),
                PlannedAction(
                    "P1", "TRANSPORT", 12476, "02:380:12", "Convoy -> 02:380:14", "Convoy", executable_now=True
                ),
                PlannedAction(
                    "P1", "THROTTLE_BUILDING", 12476, "02:380:12", "Blast furnace", "Hub throttle", executable_now=True
                ),
                PlannedAction(
                    "P1",
                    "THROTTLE_BUILDING",
                    12477,
                    "02:380:14",
                    "Blast furnace",
                    "Colony alert throttle",
                    executable_now=True,
                ),
            ]
            filtered = filter_actions_for_gate_probation(actions, status)
            by_key = {(a.planet_id, a.kind): a for a in filtered}
            assert by_key[(12477, "ESCAPE_FLIGHT")].executable_now is True
            assert by_key[(12476, "ESCAPE_FLIGHT")].executable_now is True
            assert by_key[(12476, "RECALL_FLEET")].executable_now is True
            assert by_key[(12476, "RESEARCH")].executable_now is True
            assert by_key[(12476, "BUILD")].executable_now is True
            # Colony throttle overridden by alert, while Hub throttle/TRANSPORT/ATTACK stay held
            assert by_key[(12477, "THROTTLE_BUILDING")].executable_now is True
            assert by_key[(12476, "THROTTLE_BUILDING")].executable_now is False
            assert by_key[(12476, "TRANSPORT")].executable_now is False
            assert by_key[(12476, "ATTACK")].executable_now is False
            # SPY is strictly disallowed during probation EVEN under an open hostile alert on that planet!
            assert by_key[(12477, "SPY")].executable_now is False
            assert BOOT_PROBATION_HOLD_MARKER in by_key[(12477, "SPY")].reason
            assert PROBATION_HOLD_MARKER not in by_key[(12477, "SPY")].reason

            # Unread spio folder auto-sync and auto galaxy sweeps are deferred during boot probation
            st_unread = GameState(
                timestamp=now_ts,
                universe_id=31,
                user_id=101,
                nickname="Pilot",
                active_planet_id=12476,
                planets=_sample_state(now_ts).planets,
                unread_messages={"total": 2, "spio": 2},
            )
            with _StubClient() as sc:
                assert bridge.intel_sync.sync_spio_if_unread(sc, st_unread, force=False) == 0  # type: ignore[arg-type]
                assert msg_opens == []

            sw_res = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
            )
            assert sw_res["executed"] is False
            assert sw_res["post_gate_cooldown"] is True
            assert "post-boot probation" in str(sw_res["message"]).lower()

            # Commander snapshot & wakeup cadence obey boot probation even when last_gate_cleared_ts is None
            snap = parse_bot_control_snapshot(bc, bridge.ctx.strategy_config, run_loop=True, effective_live=True)
            assert snap.seconds_since_api_boot == pytest.approx(45.0, abs=1.0)
            resolved_boot = resolve_snapshot_boot_ts(
                snap.api_boot_ts, snap.seconds_since_api_boot, snap.gate_probation, now_ts=now_ts
            )
            assert resolved_boot == pytest.approx(parsed_boot, abs=0.5)
            held_for_cmd = apply_tick_gate_probation(
                _sample_state(now_ts),
                0,
                [PlannedAction("P1", "SPY", 12476, "02:380:12", "[02:380:04]", "Safety spy", executable_now=True)],
                last_gate_cleared_ts=None,
                api_boot_ts=resolved_boot,
                now_ts=now_ts,
            )
            assert held_for_cmd[0].executable_now is False
            wake_s, wake_rsn = compute_next_wakeup_seconds(
                _sample_state(now_ts),
                held_for_cmd[0],
                min_interval_s=120.0,
                gate_probation_active=True,
            )
            assert wake_s >= IDLE_WAKE_MIN_SECONDS
            assert "probation" in wake_rsn.lower()

            # Commander E2E tick holds ATTACK during boot probation cleanly
            seen_cmds: list[dict[str, object]] = []

            class _CmdApi:
                def health(self) -> dict[str, object]:
                    return {"ok": True}

                def get_bot_control(self) -> dict[str, object]:
                    return bridge.get_bot_control()

                def get_state(self, *, include_buildings: bool = True) -> GameState:
                    _ = include_buildings
                    st = _sample_state(clock.time())
                    # Clear payable builds/research, ensure Fleet base exists, and provide an inactive raid target
                    return GameState(
                        timestamp=st.timestamp,
                        universe_id=st.universe_id,
                        user_id=st.user_id,
                        nickname=st.nickname,
                        active_planet_id=st.active_planet_id,
                        planets=tuple(
                            PlanetState(
                                planet_id=p.planet_id,
                                name=p.name,
                                coords=p.coords,
                                planet_type=p.planet_type,
                                temperature=p.temperature,
                                fields_used=p.fields_max,
                                fields_max=p.fields_max,
                                energy=p.energy,
                                resources=Resources(0, 0, 0, 50_000),
                                storage=p.storage,
                                buildings={**dict(p.buildings), "b10": 6},
                                ships={"s3": 30} if p.planet_id == 12476 else {},
                            )
                            for p in st.planets
                        ),
                        raid_targets=(
                            {
                                "coords": "02:380:04",
                                "owner": "DormantOne",
                                "status_color": "yellow",
                                "is_inactive": True,
                                "is_spacia": False,
                                "last_spied_ts": clock.time() - 60.0,
                                "total_loot_spice_eq": 80_000,
                                "resources": {
                                    "pig_iron": 90_000,
                                    "metal": 60_000,
                                    "kryptonite": 40_000,
                                    "spice": 10_000,
                                },
                                "fleet": {},
                                "defense": {},
                            },
                        ),
                    )

                def send_command(self, payload: dict[str, object]) -> dict[str, object]:
                    seen_cmds.append(dict(payload))
                    return {"ok": True, "executed": True}

                def close(self) -> None:
                    return None

            cmd_api = _CmdApi()
            planned_actions, _ = bridge.plan_assembly.plan_with_summary(
                cmd_api.get_state(), include_manual_queue=False, record_summary=False
            )
            held_attacks = [act for act in planned_actions if act.kind == "ATTACK"]
            assert held_attacks
            assert held_attacks[0].executable_now is False
            assert BOOT_PROBATION_HOLD_MARKER in held_attacks[0].reason

            _, actual, _, _, outcomes = run_commander_tick(
                cmd_api,  # type: ignore[arg-type]
                live=True,
                max_actions=3,
                config=StrategyConfig(
                    gate_probation_minutes=0,
                    allow_raids=True,
                    auto_throttle_blast_furnace=False,
                ),
                api_boot_ts=parsed_boot,
            )
            assert not any(c.get("command") == "attack" for c in seen_cmds)
            assert all(not bool(out.get("executed")) for out in outcomes)
            assert actual is not None
            assert actual.executable_now is False

            # After 601s -> boot probation clears, normal filler wakeups & message hygiene resume
            clock.advance(560.0)
            bc_after = bridge.get_bot_control()
            gp_after = cast(dict[str, object], bc_after["gate_probation"])
            assert gp_after["active"] is False
            assert gp_after["boot_active"] is False
            assert resolve_seconds_since_api_boot(parsed_boot, now_ts=clock.time()) == pytest.approx(605.0, abs=1.0)
            wake_post, _ = compute_next_wakeup_seconds(
                _sample_state(clock.time()),
                PlannedAction("P1", "SPY", 12476, "02:380:12", "[02:380:04]", "Discovery spy", executable_now=True),
                min_interval_s=120.0,
                gate_probation_active=False,
            )
            assert wake_post == pytest.approx(FILLER_WAKE_SECONDS)
        finally:
            bridge.close()


def test_gate_detected_records_seconds_since_api_boot_and_spy_opens_last_60m(pg_dsn: str, tmp_path: Path) -> None:
    """`gate_detected` runtime event and `/dashboard.latest_gate` record `seconds_since_api_boot` & `spy_opens_last_60m`."""
    PAGE_LEDGER.reset()
    clock = FakeClock(initial=1_764_300_000.0)

    with _patch_core_clocks(clock):
        bridge1 = GameApiBridge(
            debug_port=0,
            config_path=tmp_path / "cfg.json",
            db_path=pg_dsn,
            log_dir=None,
            client_factory=lambda _p: None,  # type: ignore[arg-type]
            ensure_session_fn=lambda: None,
        )
        try:
            assert bridge1.ctx.db is not None
            # Insert historical DB SPY rows:
            # - 1 executed SPY 25m ago -> counts (even across reboot)
            # - 1 pre-page aborted SPY 20m ago -> excluded
            # - 1 post-page internalFleet abort 15m ago -> counts
            # - 1 old executed SPY 75m ago -> outside 60m window
            t_base = clock.time()
            with psycopg.connect(pg_dsn) as conn:
                with conn.cursor() as cur:
                    for ts_val, ex_val, msg_val in (
                        (t_base - 1500.0, 1, "Dispatched spy probe (1x s10) to [02:380:09]."),
                        (t_base - 1200.0, 0, "Aborted: Spy probe count (1) below minimum 1 available."),
                        (t_base - 900.0, 0, "Aborted: This user can't be attacked!."),
                        (t_base - 4500.0, 1, "Dispatched spy probe (1x s10) to [02:380:04]."),
                    ):
                        cur.execute(
                            """
                            INSERT INTO action_history (
                                ts, source, priority, kind, command, executed, dry_run, planet_id,
                                planet_coords, target_name, reason, message, details_json
                            ) VALUES (%s, 'bridge', 'P1', 'SPY', 'spy', %s, 0, 12476, '02:380:12', '[02:380:09]', 'test', %s, '{}')
                            """,
                            (ts_val, ex_val, msg_val),
                        )
                conn.commit()
            bridge1.lifecycle.persist_runtime_state()
        finally:
            bridge1.close()

        # Reboot 30s later and perform 1 live SPY internalFleet page open (+ non-SPY internalFleet which must NOT count)
        clock.advance(30.0)
        PAGE_LEDGER.reset()
        bridge2 = GameApiBridge(
            debug_port=0,
            config_path=tmp_path / "cfg.json",
            db_path=pg_dsn,
            log_dir=None,
            client_factory=lambda _p: None,  # type: ignore[arg-type]
            ensure_session_fn=lambda: None,
        )
        try:
            clock.advance(125.0)
            with command_context("spy"):
                note_requested_page("internalFleet")
                note_page_views(1, now_wall=clock.time())
            with command_context("attack"):
                note_requested_page("internalFleet")
                note_page_views(1, now_wall=clock.time())
            assert spy_fleet_opens_since(clock.time() - 3600.0, now_ts=clock.time()) == 1

            with command_context("spy"):
                note_requested_page("internalFleet")
                bridge2.record_antibot_pause(AntiBotChallengeError("Turnstile on spy -> internalFleet"))

            dash = bridge2.dashboard(refresh=False)
            latest_gate = cast(dict[str, object], dash["latest_gate"])
            assert latest_gate is not None
            assert latest_gate["seconds_since_api_boot"] == pytest.approx(125.0, abs=1.0)
            # 2 DB SPY internalFleet opens (executed + post-page abort) + 1 live note_page_views open = 3
            assert latest_gate["spy_opens_last_60m"] == 3

            assert bridge2.ctx.db is not None
            raw_ev = bridge2.ctx.db.get_latest_runtime_event(kinds=("gate_detected",))
            assert raw_ev is not None
            det = cast(dict[str, object], raw_ev["details"])
            assert det["seconds_since_api_boot"] == pytest.approx(125.0, abs=1.0)
            assert det["spy_opens_last_60m"] == 3
        finally:
            PAGE_LEDGER.reset()
            bridge2.close()
