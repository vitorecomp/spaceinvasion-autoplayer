"""Tests for gate resume feedback state, fast post-gate resume, and cause-analysis gate ledger."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import TracebackType
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
import requests

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.page_purpose import command_context, note_requested_page
from backend.db.config_store import save_strategy_config
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._ledgers_plan_eval import EVENT_GATE_CLEARED, EVENT_GATE_DETECTED
from backend.runtime.bridge._lifecycle_gates import (
    GATE_RESUMING_TIMEOUT_SECONDS,
    is_post_gate_fast_resume,
    note_executed_action_for_gate_ledger,
)
from backend.session.auth import AntiBotChallengeError
from backend.session.executor import ExecutionResult
from tests.e2e.harness import E2ETestHarness
from tests.goldens.api_scenario import FrozenClock, build_config, build_server
from tests.goldens.scenarios import GOLDEN_EPOCH


def _make_bridge(tmp_path: Path, *, client_factory: object | None = None) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    if not cfg_path.exists():
        save_strategy_config(
            StrategyConfig(
                planner_mode="priority",
                max_planets=2,
                allow_research=True,
                allow_shipyard=True,
            ),
            cfg_path,
        )
    return GameApiBridge(
        client_factory=client_factory or (lambda _p: MagicMock()),  # type: ignore[arg-type]
        config_path=cfg_path,
        db_path=tmp_path / "state.db",
        log_dir=None,
    )


def _sample_state(*, ts: float = 5000.0) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=ts,
        planets=(
            PlanetState(
                planet_id=801,
                coords="02:380:01",
                name="Prime",
                planet_type="normal",
                temperature=20,
                fields_used=50,
                fields_max=250,
                resources=Resources(50_000, 40_000, 30_000, 20_000),
                storage=Resources(500_000, 500_000, 500_000, 500_000),
                energy=EnergyBalance(produced=4000, used=1200),
                buildings={"b1": 14, "b2": 10, "b5": 12, "b8": 5, "b9": 10},
            ),
        ),
        active_planet_id=801,
        researches={"r1": 8},
        speedup_factor=20.0,
    )


def _record_executed_action(
    bridge: GameApiBridge, kind: str, *, dry_run: bool = False, ts: float | None = None
) -> None:
    assert bridge.ctx.db is not None
    action = PlannedAction(
        priority="P2",
        kind=kind,
        planet_id=801,
        planet_coords="02:380:01",
        target_name=f"Target {kind}",
        reason="test",
        target_id=1,
        target_level=15,
        executable_now=True,
    )
    bridge.ctx.db.record_action(
        source="api",
        command=kind.lower(),
        action=action,
        executed=True,
        dry_run=dry_run,
        message=f"Executed {kind}",
        ts=ts,
    )


def test_resuming_from_gate_lifecycle_expiry_action_clear_and_restart(tmp_path: Path) -> None:
    fake_now = [1_000_000.0]

    def _clock() -> float:
        return fake_now[0]

    with (
        patch("backend.runtime.bridge._lifecycle_gates.time.time", side_effect=_clock),
        patch("backend.runtime.bridge.lifecycle.time.time", side_effect=_clock),
        patch("backend.runtime.bridge._ledgers_plan_eval.time.time", side_effect=_clock),
    ):
        bridge = _make_bridge(tmp_path)
        try:
            with command_context("tick_once"):
                note_requested_page("internalBuildings")
                bridge.record_antibot_pause(AntiBotChallengeError("Turnstile verification"))

            fake_now[0] += 30.0
            resumed = bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})
            bc = cast(dict[str, object], resumed["bot_control"])
            assert bc["paused"] is False
            assert bc["captcha_blocked"] is False
            assert bc["resuming_from_gate"] is True
            assert bc["resuming_started_ts"] == 1_000_030.0
            assert bc["resuming_until_ts"] == 1_000_030.0 + GATE_RESUMING_TIMEOUT_SECONDS
            assert is_post_gate_fast_resume(bridge.ctx) is True

            # Persistence across bridge restart preserves unexpired resuming window
            bridge.close()
            bridge2 = _make_bridge(tmp_path)
            try:
                bc2 = bridge2.get_bot_control()
                assert bc2.get("resuming_from_gate") is True
                assert bc2.get("resuming_until_ts") == 1_000_030.0 + GATE_RESUMING_TIMEOUT_SECONDS
                assert is_post_gate_fast_resume(bridge2.ctx) is True

                # Elapsed 300s automatically clears resuming_from_gate
                fake_now[0] += GATE_RESUMING_TIMEOUT_SECONDS + 0.1
                bc_exp = bridge2.get_bot_control()
                assert "resuming_from_gate" not in bc_exp
                assert is_post_gate_fast_resume(bridge2.ctx) is False
                bridge2.publish_snapshot()
                dash_exp = bridge2.dashboard(refresh=False)
                assert "resuming_from_gate" not in cast(dict[str, object], dash_exp["bot_control"])

                # Trigger another gate, resume, and clear via real executed action
                fake_now[0] += 10.0
                bridge2.record_antibot_pause(AntiBotChallengeError("Second gate"))
                bridge2.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})
                assert bridge2.get_bot_control().get("resuming_from_gate") is True

                st = _sample_state(ts=fake_now[0])
                action = PlannedAction(
                    priority="P2",
                    kind="BUILD",
                    planet_id=801,
                    planet_coords="02:380:01",
                    target_name="Pig iron mine",
                    reason="test",
                    target_id=1,
                    target_level=15,
                    executable_now=True,
                )
                bridge2.execution._record_post_execution(  # noqa: SLF001 - test action completion clear
                    "build",
                    MagicMock(),
                    st,
                    ExecutionResult(action=action, dry_run=False, executed=True, message="Queued"),
                    dry_run=False,
                    manual_queue_id=None,
                    source="api",
                )
                assert "resuming_from_gate" not in bridge2.get_bot_control()
                assert is_post_gate_fast_resume(bridge2.ctx) is False
            finally:
                bridge2.close()
        finally:
            bridge.close()


def test_post_gate_fast_resume_skips_slow_auxiliary_syncs_once_and_recovers_on_error(tmp_path: Path) -> None:
    calls: list[tuple[bool, bool, bool]] = []
    fail_once = [True]

    class _FakeClient:
        driver = None
        last_snapshot_observed_active_planet = True
        last_home_daily_bonus_present = False
        last_building_upgrades = None

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(
            self,
            _exc_type: type[BaseException] | None,
            _exc: BaseException | None,
            _tb: TracebackType | None,
        ) -> None:
            return None

        def read_full_snapshot(
            self,
            *,
            include_buildings: bool = True,
            include_research: bool = True,
            include_shipyard: bool = True,
            include_home: bool = True,
            return_home: bool = False,
            priority: str = "normal",
        ) -> GameState:
            calls.append((include_buildings, include_research, include_shipyard))
            if fail_once[0]:
                fail_once[0] = False
                raise RuntimeError("transient read stall")
            return _sample_state()

    @contextmanager
    def _factory(_port: int) -> Iterator[_FakeClient]:
        yield _FakeClient()

    bridge = _make_bridge(tmp_path, client_factory=_factory)
    try:
        spio_mock = MagicMock(return_value=0)
        bridge.state_cache.bind_hooks(on_sync_spio_if_unread=spio_mock)
        bridge.ctx.last_research_sync_at = 0.0
        bridge.ctx.last_shipyard_sync_at = 0.0

        bridge.record_antibot_pause(AntiBotChallengeError("Turnstile"))
        bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})

        with (
            patch("backend.runtime.bridge._ledgers_universe.sync_universe_status_if_due") as m_uni,
            patch("backend.runtime.bridge._alien_status.sync_alien_status_if_due") as m_alien,
            patch("backend.runtime.bridge.merchant_status.sync_merchant_status_if_due") as m_merch,
            patch("backend.runtime.bridge._space_pass.sync_space_pass_if_due") as m_sp,
        ):
            # First snapshot throws before record_state -> fast resume must stay armed
            try:
                bridge.get_state(include_buildings=False)
            except RuntimeError:
                pass
            assert is_post_gate_fast_resume(bridge.ctx) is True

            # First successful state read uses fast resume: skips research/shipyard & aux syncs,
            # clears UI `resuming_from_gate` immediately (no 5-min modal/banner trap during probation),
            # while keeping `is_post_gate_fast_resume` armed until the first executed action or 120s cap.
            bridge.get_state(include_buildings=True)
            assert calls[-1] == (True, False, False)
            assert m_uni.call_count == 0
            assert m_alien.call_count == 0
            assert m_merch.call_count == 0
            assert m_sp.call_count == 0
            assert spio_mock.call_count == 0
            assert "resuming_from_gate" not in bridge.get_bot_control()
            assert is_post_gate_fast_resume(bridge.ctx) is True

            # First executed action clears fast-resume; following ticks drain the 4 deferred syncs 1 per tick
            note_executed_action_for_gate_ledger(bridge.ctx, "BUILD")
            assert is_post_gate_fast_resume(bridge.ctx) is False
            bridge.ctx.last_snapshot_at = -1e9
            bridge.ctx.last_home_at = None
            bridge.get_state(include_buildings=True)
            assert calls[-1] == (True, True, False)
            assert m_merch.call_count == 0
            assert m_sp.call_count == 0

            bridge.ctx.last_snapshot_at = -1e9
            bridge.ctx.last_home_at = None
            bridge.get_state(include_buildings=True)
            assert calls[-1] == (True, False, True)
            assert m_merch.call_count == 0
            assert m_sp.call_count == 0

            bridge.ctx.last_snapshot_at = -1e9
            bridge.ctx.last_home_at = None
            bridge.get_state(include_buildings=True)
            assert calls[-1] == (True, False, False)
            assert m_merch.call_count == 1
            assert m_sp.call_count == 0

            bridge.ctx.last_snapshot_at = -1e9
            bridge.ctx.last_home_at = None
            bridge.get_state(include_buildings=True)
            assert calls[-1] == (True, False, False)
            assert m_merch.call_count == 1
            assert m_sp.call_count == 1
            assert m_uni.call_count >= 1
            assert m_alien.call_count >= 1
            assert spio_mock.call_count >= 1
    finally:
        bridge.close()


def test_gate_detected_details_ledger_and_dashboard_latest_gate(tmp_path: Path) -> None:
    fake_now = [2_000_000.0]

    def _clock() -> float:
        return fake_now[0]

    with (
        patch("backend.runtime.bridge._lifecycle_gates.time.time", side_effect=_clock),
        patch("backend.runtime.bridge._ledgers_plan_eval.time.time", side_effect=_clock),
        patch("backend.runtime.bridge.lifecycle.time.time", side_effect=_clock),
    ):
        bridge = _make_bridge(tmp_path)
        try:
            # Record 6 executed actions and 1 skipped dry-run action
            kinds: Sequence[str] = ("SPY", "ATTACK", "TRANSPORT", "TRAIN_SHIPS", "RESEARCH", "BUILD")
            for idx, kind in enumerate(kinds):
                _record_executed_action(bridge, kind, dry_run=False, ts=fake_now[0] + idx)
            _record_executed_action(bridge, "DEMOLISH_BUILDING", dry_run=True, ts=fake_now[0] + 100.0)

            fake_now[0] += 200.0
            bridge.ctx.page_limiter.record_view()
            bridge.ctx.page_limiter.record_view()

            with command_context("tick_once"):
                note_requested_page("https://example.invalid/indexInternal.es?action=internalBuildings&sid=SECRET123")
                bridge.record_antibot_pause(AntiBotChallengeError("Turnstile sid=SECRET123"))

            assert bridge.ctx.db is not None
            ev1 = bridge.ctx.db.get_latest_runtime_event(kinds=(EVENT_GATE_DETECTED,))
            assert ev1 is not None
            det1 = cast(dict[str, object], ev1["details"])
            assert det1 == {
                "command_kind": "tick_once",
                "requested_page": "internalBuildings",
                "seconds_since_previous_gate_cleared": None,
                "seconds_since_api_boot": 200.0,
                "spy_opens_last_60m": 1,
                "page_views_last_60s": 2,
                "pages_last_hour": 2,
                "pages_since_previous_gate": None,
                "galaxy_views_since_gate": None,
                "last_executed_action_kinds": ["BUILD", "RESEARCH", "TRAIN_SHIPS", "TRANSPORT", "ATTACK"],
            }

            dash1 = bridge.dashboard(refresh=False)
            lg1 = cast(dict[str, object], dash1["latest_gate"])
            assert lg1["command_kind"] == "tick_once"
            assert lg1["requested_page"] == "internalBuildings"
            assert lg1["seconds_since_previous_gate_cleared"] is None
            assert lg1["page_views_last_60s"] == 2
            assert lg1["pages_last_hour"] == 2
            assert lg1["pages_since_previous_gate"] is None
            assert lg1["last_executed_action_kinds"] == ["BUILD", "RESEARCH", "TRAIN_SHIPS", "TRANSPORT", "ATTACK"]
            assert "SECRET123" not in str(lg1["message"])

            # Clear gate, restart bridge, verify gate intervals and page counters persist across restart
            fake_now[0] += 45.0
            bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})
            bridge.close()

            bridge2 = _make_bridge(tmp_path)
            try:
                # Re-verify dashboard loads latest_gate from DB across restart and delta section_versions includes it
                delta0 = bridge2.dashboard_delta()
                assert "latest_gate" in cast(dict[str, object], delta0["section_versions"])
                assert cast(dict[str, object], delta0["latest_gate"])["command_kind"] == "tick_once"

                fake_now[0] += 120.0
                bridge2.ctx.page_limiter.record_view(3)
                with command_context("galaxy_sweep"):
                    note_requested_page("internalGalaxy(2:15)")
                    note_requested_page("internalGalaxy")  # must not drop (2:15)
                    bridge2.lifecycle.record_login_pause("Session expired")

                assert bridge2.ctx.db is not None
                ev2 = bridge2.ctx.db.get_latest_runtime_event(kinds=(EVENT_GATE_DETECTED, EVENT_GATE_CLEARED))
                assert ev2 is not None and ev2["kind"] == EVENT_GATE_DETECTED
                det2 = cast(dict[str, object], ev2["details"])
                assert det2["command_kind"] == "galaxy_sweep"
                assert det2["requested_page"] == "internalGalaxy(2:15)"
                assert det2["seconds_since_previous_gate_cleared"] == 120.0
                assert det2["pages_since_previous_gate"] == 3
                assert det2["pages_last_hour"] == 5
                bridge2.dashboard(refresh=False)
                bridge2.wait_for_snapshot_rebuild()
                lg2 = cast(dict[str, object], bridge2.dashboard(refresh=False)["latest_gate"])
                assert lg2["command_kind"] == "galaxy_sweep"
                assert lg2["requested_page"] == "internalGalaxy(2:15)"
                assert lg2["seconds_since_previous_gate_cleared"] == 120.0
                assert lg2["pages_since_previous_gate"] == 3
                assert lg2["pages_last_hour"] == 5
            finally:
                bridge2.close()
        finally:
            bridge.close()


@pytest.mark.usefixtures("pg_dsn")
def test_http_end_to_end_gate_ledger_and_resume_clear_on_executed_build() -> None:
    """Through HTTP /command and /dashboard, a gate logs command+page ledger and resume clears on build."""
    with ExitStack() as stack:
        clock = FrozenClock(GOLDEN_EPOCH)
        server = build_server(clock)
        http = requests.Session()
        http.trust_env = False
        stack.callback(http.close)
        h = stack.enter_context(E2ETestHarness(server=server, clock=clock, config=build_config()))

        warm = http.post(f"{h.base_url}/command", json={"command": "plan", "dry_run": True}, timeout=15.0)
        assert warm.status_code == 200 and warm.json()["ok"] is True

        # Trigger Turnstile on a live menu page fetch under POST /command plan(refresh=true)
        orig_nav = h.bridge.ctx.client_factory

        @contextmanager
        def _antibot_on_buildings(port: int) -> Iterator[object]:
            with orig_nav(port) as real_client:
                real_read = real_client.read_full_snapshot

                def _fail_on_nav(**kwargs: object) -> object:
                    note_requested_page("internalBuildings")
                    raise AntiBotChallengeError("Turnstile verification sid=HIDE_ME")

                real_client.read_full_snapshot = _fail_on_nav  # type: ignore[method-assign]
                try:
                    yield real_client
                finally:
                    real_client.read_full_snapshot = real_read  # type: ignore[method-assign]

        h.bridge.ctx.client_factory = _antibot_on_buildings
        try:
            r_gate = http.post(f"{h.base_url}/command", json={"command": "plan", "refresh": True}, timeout=15.0)
            assert r_gate.status_code == 503
            assert r_gate.json()["captcha_detected"] is True
        finally:
            h.bridge.ctx.client_factory = orig_nav

        dash_gated = http.get(f"{h.base_url}/dashboard?refresh=0", timeout=10.0).json()
        lg = dash_gated["latest_gate"]
        assert lg["command_kind"] == "plan"
        assert lg["requested_page"] == "internalBuildings"
        assert int(lg["page_views_last_60s"]) >= 1
        assert "HIDE_ME" not in str(lg["message"])

        clock.advance(25.0)
        resumed = http.post(
            f"{h.base_url}/command",
            json={"command": "bot_control", "paused": False, "captcha_solved": True},
            timeout=10.0,
        )
        assert resumed.status_code == 200
        assert resumed.json()["bot_control"]["resuming_from_gate"] is True
        assert http.get(f"{h.base_url}/bot_status", timeout=10.0).json()["resuming_from_gate"] is True

        # Execute a real non-dry-run build -> clears resuming_from_gate immediately in /bot_status & /dashboard
        r_build = http.post(
            f"{h.base_url}/command",
            json={"command": "build", "planet_id": 20001, "building_id": 1, "dry_run": False},
            timeout=15.0,
        )
        assert r_build.status_code == 200
        assert r_build.json()["executed"] is True
        assert "resuming_from_gate" not in http.get(f"{h.base_url}/bot_status", timeout=10.0).json()
        h.bridge.publish_snapshot()
        dash_after = http.get(f"{h.base_url}/dashboard?refresh=0", timeout=10.0).json()
        assert "resuming_from_gate" not in dash_after["bot_control"]
        assert dash_after["latest_gate"]["command_kind"] == "plan"


@pytest.mark.usefixtures("pg_dsn")
def test_first_fresh_live_get_state_clears_resuming_from_gate_without_mutating_action() -> None:
    """First fresh live GET /state after Resume clears `resuming_from_gate` even when probation skips actions."""
    with ExitStack() as stack:
        clock = FrozenClock(GOLDEN_EPOCH)
        server = build_server(clock)
        http = requests.Session()
        http.trust_env = False
        stack.callback(http.close)
        h = stack.enter_context(E2ETestHarness(server=server, clock=clock, config=build_config()))

        # Prime a fresh cached state, then simulate CAPTCHA pause + operator Resume within SNAPSHOT_CACHE_TTL_S (6s).
        assert http.get(f"{h.base_url}/state", timeout=15.0).status_code == 200
        snap_before = h.bridge.ctx.last_snapshot_at
        clock.advance(1.0)
        h.bridge.record_antibot_pause(AntiBotChallengeError("Turnstile active"))
        clock.advance(1.0)
        resumed = http.post(
            f"{h.base_url}/command",
            json={"command": "bot_control", "paused": False, "captcha_solved": True},
            timeout=10.0,
        )
        assert resumed.status_code == 200
        assert resumed.json()["bot_control"]["resuming_from_gate"] is True

        # 1) Cached GET /state hit (within 6s TTL, no browser read) must NOT clear `resuming_from_gate`.
        r_cached = http.get(f"{h.base_url}/state?include_buildings=0", timeout=15.0)
        assert r_cached.status_code == 200
        assert h.bridge.ctx.last_snapshot_at == snap_before
        assert http.get(f"{h.base_url}/bot_status", timeout=10.0).json().get("resuming_from_gate") is True

        # 2) Expire snapshot cache so GET /state performs a real live browser read -> clears `resuming_from_gate`
        # immediately (0 mutating actions executed) while keeping `is_post_gate_fast_resume` armed for that tick.
        clock.advance(10.0)
        r_live = http.get(f"{h.base_url}/state?include_buildings=0", timeout=15.0)
        assert r_live.status_code == 200
        assert h.bridge.ctx.last_snapshot_at > snap_before
        assert server.action_log == []
        bot_st = http.get(f"{h.base_url}/bot_status", timeout=10.0).json()
        assert "resuming_from_gate" not in bot_st
        assert is_post_gate_fast_resume(h.bridge.ctx, now_ts=clock.time()) is True
        h.bridge.wait_for_snapshot_rebuild(timeout_s=10.0)
        dash_after = http.get(f"{h.base_url}/dashboard?refresh=0", timeout=10.0).json()
        assert "resuming_from_gate" not in dash_after["bot_control"]
        assert h.bridge.ctx.db is not None
        persisted_bc = cast(dict[str, object], h.bridge.ctx.db.load_runtime_state().get("bot_control") or {})
        assert "resuming_from_gate" not in persisted_bc
