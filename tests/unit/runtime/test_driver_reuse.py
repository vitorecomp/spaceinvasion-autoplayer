"""Hermetic tests for persistent ChromeDriver reuse, auto re-attach, and shell/frame skips."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from selenium.common.exceptions import (
    InvalidSessionIdException,
    NoSuchElementException,
    NoSuchFrameException,
    WebDriverException,
)

from backend.core.config import StrategyConfig
from backend.core.model import BuildingOffer, EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.runtime.bridge import GameApiBridge
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.browser import is_attached_driver_alive, is_fatal_driver_error
from backend.session.client import GameBrowserClient, RateLimitError
from backend.session.executor import ActionExecutor
from tests.e2e.harness import FakeClock, FakeDriver, FakeSpaceInvasionServer


def _make_bridge(tmp_path: Path, pg_dsn: str, *, ensure_session_fn: object = None) -> GameApiBridge:
    env_file = tmp_path / ".env"
    env_file.write_text("SI_USER=u\nSI_PASS=p\n", encoding="utf-8")
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text('{"browser_fresh_login_on_restart": true}\n', encoding="utf-8")
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    bridge = GameApiBridge(
        debug_port=19222,
        env_file=env_file,
        account="reuse-test",
        config_path=cfg_path,
        log_dir=None,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        ensure_session_fn=ensure_session_fn if callable(ensure_session_fn) else (lambda: None),
        max_limiter_wait=1.0,
        executor_max_limiter_wait=1.0,
    )
    bridge.ctx.strategy_config = StrategyConfig(browser_fresh_login_on_restart=True)
    return bridge


class _TrackingFakeDriver(FakeDriver):
    """FakeDriver tracking detach/quit/page_source/find_element/href calls without real sockets."""

    def __init__(self, srv: FakeSpaceInvasionServer) -> None:
        super().__init__(srv)
        self.detach_calls = 0
        self.quit_calls = 0
        self.top_page_source_calls = 0
        self.top_find_element_calls = 0
        self.haupt_href_calls = 0
        self.haupt_page_source_calls = 0
        self.service: object = SimpleNamespace(process=None, stop=self._stop_svc)
        self.window_handles: list[str] = ["tab-main"]
        self.raise_on_next_page_source: BaseException | None = None
        self.hide_navi_until_top_probe = False
        self.on_cdp_close: object = None

    def _stop_svc(self) -> None:
        self.detach_calls += 1

    def quit(self) -> None:
        self.quit_calls += 1

    def execute_cdp_cmd(self, cmd: str, params: dict[str, object]) -> dict[str, object]:
        if cmd == "Browser.close" and callable(self.on_cdp_close):
            self.on_cdp_close()
        return {}

    def execute_script(self, script: str, *args: object) -> object:
        if self._current_frame == "F_Hauptframe" and script.strip() == "return location.href;":
            self.haupt_href_calls += 1
        return super().execute_script(script, *args)

    @property
    def page_source(self) -> str:
        if self.raise_on_next_page_source is not None:
            exc = self.raise_on_next_page_source
            self.raise_on_next_page_source = None
            raise exc
        if self._current_frame is None:
            self.top_page_source_calls += 1
            if self.hide_navi_until_top_probe:
                self.hide_navi_until_top_probe = False
        elif self._current_frame == "F_Hauptframe":
            self.haupt_page_source_calls += 1
        return super().page_source

    def find_element(self, by: str, value: str) -> object:
        if self._current_frame is None:
            self.top_find_element_calls += 1
        if self.hide_navi_until_top_probe and value == "F_Navi":
            raise NoSuchFrameException("simulated F_Navi missing while shell cache stale")
        return super().find_element(by, value)


def _attach_factory(
    srv: FakeSpaceInvasionServer,
    created: list[_TrackingFakeDriver],
    *,
    selenium_marked: bool = False,
) -> object:
    def _attach(**kwargs: object) -> GameBrowserClient:
        if selenium_marked:
            cls = type("SeleniumMarkedFakeDriver", (_TrackingFakeDriver,), {"__module__": "selenium.webdriver.chrome"})
            drv: _TrackingFakeDriver = cls(srv)
        else:
            drv = _TrackingFakeDriver(srv)
        created.append(drv)
        return GameBrowserClient(
            drv,
            detach_on_close=True,
            min_nav_delay=(0.0, 0.0),
            page_limiter=kwargs.get("page_limiter"),  # type: ignore[arg-type]
        )

    return _attach


def _sample_state() -> GameState:
    offer = BuildingOffer(
        building_id=1,
        name="Metal Mine",
        current_level=4,
        target_level=5,
        cost=Resources(100, 50, 0, 0),
        can_build=True,
        status_text="Build",
    )
    planet = PlanetState(
        planet_id=12476,
        name="Homeworld",
        coords="02:380:05",
        planet_type="normal",
        resources=Resources(50_000, 50_000, 50_000, 50_000),
        energy=EnergyBalance(500, 100),
        temperature=20,
        fields_used=40,
        fields_max=200,
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        buildings={"1": 4},
        building_offers={"1": offer},
    )
    return GameState(
        universe_id=31, user_id=999, nickname="tester", active_planet_id=12476, planets=(planet,), timestamp=time.time()
    )


def test_pooled_driver_reused_across_health_state_commands_and_detached_on_close(pg_dsn: str, tmp_path: Path) -> None:
    srv = FakeSpaceInvasionServer(clock=FakeClock())
    created: list[_TrackingFakeDriver] = []
    bridge = _make_bridge(tmp_path, pg_dsn)
    try:
        pool = bridge.ctx.client_pool
        assert pool is not None
        with (
            patch("backend.session.browser.is_debug_port_open", return_value=True),
            patch.object(GameBrowserClient, "attach", side_effect=_attach_factory(srv, created)),
        ):
            assert bridge.health()["in_game"] is True
            assert bridge.get_state(include_buildings=False)["active_planet_id"] == 12476
            assert bridge.handle_command({"command": "page_frames"})["ok"] is True
            assert bridge.handle_command({"command": "home_check"})["ok"] is True
            assert len(created) == 1
            assert pool.attach_count == 1
            assert pool.reuse_count >= 3
            assert pool.reattach_count == 0
            assert created[0].detach_calls == 0
            assert pool.has_cached_client() is True

        bridge.close()
        assert created[0].detach_calls == 1
        assert created[0].quit_calls == 0
        assert pool.has_cached_client() is False
    finally:
        bridge.close()


def test_auto_reattach_on_dead_proc_empty_handles_port_change_and_mid_call_errors(pg_dsn: str, tmp_path: Path) -> None:
    srv = FakeSpaceInvasionServer(clock=FakeClock())
    created: list[_TrackingFakeDriver] = []
    bridge = _make_bridge(tmp_path, pg_dsn)
    try:
        pool = bridge.ctx.client_pool
        assert pool is not None
        with (
            patch("backend.session.browser.is_debug_port_open", return_value=True),
            patch.object(GameBrowserClient, "attach", side_effect=_attach_factory(srv, created)),
        ):
            # 1. Dead subprocess triggers clean pre-checkout re-attach.
            assert bridge.health()["in_game"] is True
            dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
            dead_proc.wait(timeout=5.0)
            created[0].service = SimpleNamespace(process=dead_proc, stop=created[0]._stop_svc)
            assert is_attached_driver_alive(created[0]) is False
            assert bridge.health()["in_game"] is True
            assert created[0].detach_calls == 1
            assert pool.attach_count == 2
            assert pool.reattach_count == 1

            # 2. Empty window_handles triggers pre-checkout re-attach.
            created[1].window_handles = []
            assert bridge.handle_command({"command": "page_frames"})["ok"] is True
            assert created[1].detach_calls == 1
            assert pool.attach_count == 3
            assert pool.reattach_count == 2

            # 3. Debug port change invalidates old client and re-attaches on new port.
            bridge.ctx.debug_port = 19223
            assert bridge.health()["in_game"] is True
            assert created[2].detach_calls == 1
            assert pool.attach_count == 4
            assert pool.reattach_count == 3

            # 4. Mid-call fatal error during /health probe drops broken driver & retries cleanly once.
            created[3].raise_on_next_page_source = InvalidSessionIdException("not connected to DevTools")
            assert bridge.health()["in_game"] is True
            assert created[3].detach_calls == 1
            assert pool.attach_count == 5

            # 5. Live checkout fatal error drops driver WITHOUT retrying, while non-fatal keeps it.
            inv_before = pool.invalidate_count
            with pytest.raises(WebDriverException):
                with bridge.ctx.client_factory(19223):
                    raise InvalidSessionIdException("session deleted")
            assert pool.invalidate_count == inv_before + 1
            assert pool.has_cached_client() is False

            assert bridge.health()["in_game"] is True
            attach_before = pool.attach_count
            for non_fatal in (
                NoSuchElementException("missing"),
                RateLimitError("cooldown", retry_after=1.0),
                AntiBotChallengeError("turnstile"),
            ):
                assert is_fatal_driver_error(non_fatal) is False
                with pytest.raises(type(non_fatal)):
                    with bridge.ctx.client_factory(19223):
                        raise non_fatal
                assert pool.has_cached_client() is True
                assert pool.attach_count == attach_before
    finally:
        bridge.close()


def test_restart_invalidates_pooled_driver_before_ensure_session_and_reattaches(pg_dsn: str, tmp_path: Path) -> None:
    srv = FakeSpaceInvasionServer(clock=FakeClock())
    created: list[_TrackingFakeDriver] = []
    cached_inside_ensure: list[bool] = []
    ensure_calls = 0
    bridge_holder: list[GameApiBridge] = []

    def _ensure_session() -> None:
        nonlocal ensure_calls
        ensure_calls += 1
        assert bridge_holder[0].ctx.client_pool is not None
        cached_inside_ensure.append(bridge_holder[0].ctx.client_pool.has_cached_client())

    bridge = _make_bridge(tmp_path, pg_dsn, ensure_session_fn=_ensure_session)
    bridge_holder.append(bridge)
    try:
        pool = bridge.ctx.client_pool
        assert pool is not None
        ws_holder = ["ws://before-restart"]

        def _read_cdp_ver(_port: int, _host: str, *, timeout: float = 1.5) -> dict[str, str]:
            _ = timeout
            return {"webSocketDebuggerUrl": ws_holder[0]}

        def _attach_with_cdp(**kwargs: object) -> GameBrowserClient:
            cli = _attach_factory(srv, created)(**kwargs)  # type: ignore[operator]
            drv = cli.driver
            if isinstance(drv, _TrackingFakeDriver):
                drv.on_cdp_close = lambda: ws_holder.__setitem__(0, "ws://after-restart")
            return cli

        with (
            patch("backend.session.browser.is_debug_port_open", return_value=True),
            patch("backend.runtime.bridge.browser_restart.read_cdp_version_info", side_effect=_read_cdp_ver),
            patch.object(GameBrowserClient, "attach", side_effect=_attach_with_cdp),
        ):
            assert bridge.health()["in_game"] is True
            assert bridge.get_state(include_buildings=False)["active_planet_id"] == 12476
            assert pool.has_cached_client() is True

            res = bridge.handle_command(
                {"command": "restart_browser", "dry_run": False, "ignore_boot_cooldown": True, "reason": "manual"}
            )
            assert res["ok"] is True
            assert ensure_calls >= 1
            assert cached_inside_ensure and all(val is False for val in cached_inside_ensure)
            assert created[0].detach_calls == 1
            assert len(created) == 2

            # Self-restart / fresh-login recovery invalidates pooled driver too.
            created[1].raise_on_next_page_source = SpaceInvasionAuthError("login expired")
            with (
                patch.object(bridge.ctx.browser_restart, "last_known_boot_id", "stale-boot-id"),
                patch.object(bridge.ctx, "last_url", "https://example.invalid/login"),
            ):
                _ = bridge.handle_command({"command": "page_frames"})
            assert created[1].detach_calls == 1 or ensure_calls >= 2
    finally:
        bridge.close()


def test_shell_verify_ttl_skip_health_forced_probe_cached_fallback_and_hauptframe_skip() -> None:
    srv = FakeSpaceInvasionServer(clock=FakeClock())
    drv = type("SeleniumMarkedFakeDriver", (_TrackingFakeDriver,), {"__module__": "selenium.webdriver.chrome"})(srv)

    # 1. Default standalone client (ttl == 0.0) probes live on every ensure_in_game().
    standalone = GameBrowserClient(drv, min_nav_delay=(0.0, 0.0))
    standalone.ensure_in_game()
    assert standalone.was_last_ensure_cached() is False
    probes_after_first = drv.top_page_source_calls + drv.top_find_element_calls
    standalone.ensure_in_game()
    assert standalone.was_last_ensure_cached() is False
    assert drv.top_page_source_calls + drv.top_find_element_calls > probes_after_first

    # 2. Pooled TTL > 0 probes once, then skips redundant top-shell reads until invalidated.
    drv2 = type("SeleniumMarkedFakeDriver", (_TrackingFakeDriver,), {"__module__": "selenium.webdriver.chrome"})(srv)
    pooled = GameBrowserClient(drv2, min_nav_delay=(0.0, 0.0))
    pooled.set_shell_verify_ttl(15.0)
    pooled.ensure_in_game()
    assert pooled.was_last_ensure_cached() is False
    p1 = drv2.top_page_source_calls + drv2.top_find_element_calls
    assert p1 > 0
    pooled.ensure_in_game()
    assert pooled.was_last_ensure_cached() is True
    assert drv2.top_page_source_calls + drv2.top_find_element_calls == p1

    # 3. invalidate_shell_cache() forces a live probe (used by /health & login checks).
    pooled.invalidate_shell_cache()
    pooled.ensure_in_game()
    assert pooled.was_last_ensure_cached() is False
    assert drv2.top_page_source_calls + drv2.top_find_element_calls > p1

    # 4. Cached ensure skip recovers in 1 shot if F_Navi went missing right before navigation.
    pooled.ensure_in_game()
    assert pooled.was_last_ensure_cached() is True
    top_before_recover = drv2.top_page_source_calls + drv2.top_find_element_calls
    drv2.hide_navi_until_top_probe = True
    executor = ActionExecutor(dry_run=False)
    act = PlannedAction(
        priority="P2",
        kind="BUILD",
        planet_id=12476,
        planet_coords="02:380:05",
        target_name="Metal Mine",
        target_id=1,
        target_level=5,
        reason="test",
        executable_now=True,
    )
    res = executor.execute_action(pooled, _sample_state(), act)
    assert res.executed is True
    assert drv2.hide_navi_until_top_probe is False
    assert drv2.top_page_source_calls + drv2.top_find_element_calls > top_before_recover

    # 5. Known other hauptframe action skips reuse check entirely;
    # same action on mismatched URL short-circuits at location.href; matching action reuses without navigate_menu.
    nav_calls: list[str] = []
    orig_nav = pooled.navigate_menu

    def _rec_nav(action: str, *, priority: str = "normal") -> str:
        nav_calls.append(action)
        return orig_nav(action, priority=priority)

    with patch.object(pooled, "navigate_menu", side_effect=_rec_nav):
        pooled.mark_hauptframe_action("internalMessages")
        href_before = drv2.haupt_href_calls
        assert executor.execute_action(pooled, _sample_state(), act).executed is True
        assert drv2.haupt_href_calls == href_before
        assert len(nav_calls) == 1

        pooled.mark_hauptframe_action("internalBuildings")
        href_before2 = drv2.haupt_href_calls
        hf_ps_before = drv2.haupt_page_source_calls
        assert executor.execute_action(pooled, _sample_state(), act).executed is True
        assert drv2.haupt_href_calls == href_before2 + 1
        assert drv2.haupt_page_source_calls == hf_ps_before + 2  # 1 reuse read + 1 post-build frame read
        assert len(nav_calls) == 1  # navigated 0 additional times!
