"""Hermetic regression tests covering lifecycle-close locking, CAPTCHA/TTL isolation, retry scoping, and relogin."""

from __future__ import annotations

from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from selenium.common.exceptions import (
    JavascriptException,
    NoSuchElementException,
    NoSuchFrameException,
    TimeoutException,
)
from selenium.webdriver.chrome.service import Service as ChromeService

from backend.core.config import StrategyConfig
from backend.runtime.bridge import GameApiBridge
from backend.session.auth import (
    AntiBotChallengeError,
    LoginRejectedError,
    SpaceInvasionAuthError,
    TwoFactorRequiredError,
)
from backend.session.browser import (
    build_chrome_service_managed,
    close_or_detach_driver,
    is_fatal_driver_error,
    reap_tracked_driver_procs,
)
from backend.session.client import GameBrowserClient
from tests.e2e.harness import FakeClock, FakeDriver, FakeSpaceInvasionServer

_TURNSTILE_HTML = (
    "<html><head><title>Just a moment...</title></head>"
    '<body><div class="cf-turnstile">Cloudflare security check</div></body></html>'
)
_LOGIN_HTML = '<html><body><form id="bitmeup-login"><input id="bitmeup.login.email" /></form></body></html>'


def _make_bridge(
    tmp_path: Path, pg_dsn: str, *, name: str = "safe", ensure_fn: object = None, port: int = 19231
) -> GameApiBridge:
    env_file = tmp_path / f".env_{name}"
    env_file.write_text("SI_USER=u\nSI_PASS=p\n", encoding="utf-8")
    cfg_path = tmp_path / f"cfg_{name}.json"
    cfg_path.write_text("{}\n", encoding="utf-8")
    sdir = tmp_path / f"sess_{name}"
    sdir.mkdir(parents=True, exist_ok=True)
    br = GameApiBridge(
        debug_port=port,
        env_file=env_file,
        account=name,
        config_path=cfg_path,
        log_dir=None,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sdir,
        ensure_session_fn=ensure_fn if callable(ensure_fn) else (lambda: None),
        max_limiter_wait=1.0,
        executor_max_limiter_wait=1.0,
    )
    br.ctx.strategy_config = StrategyConfig(browser_fresh_login_on_restart=True)
    return br


class _SafetyFakeDriver(FakeDriver):
    def __init__(self, srv: FakeSpaceInvasionServer, *, svc: object = None) -> None:
        super().__init__(srv)
        self.detach_calls = 0
        self.top_ps_calls = 0
        self.top_override_html: str | None = None
        self.enter_ev: threading.Event | None = None
        self.proceed_ev: threading.Event | None = None
        self.window_handles: list[str] = ["tab-main"]
        self.service: object = svc if svc is not None else SimpleNamespace(process=None, stop=self._stop_svc)

    def _stop_svc(self) -> None:
        self.detach_calls += 1

    @property
    def page_source(self) -> str:
        if self.enter_ev is not None and self.proceed_ev is not None:
            self.enter_ev.set()
            self.proceed_ev.wait(timeout=5.0)
        if self._current_frame is None:
            self.top_ps_calls += 1
            if self.top_override_html is not None:
                return self.top_override_html
        return super().page_source

    def find_element(self, by: str, value: str) -> object:
        if (
            self._current_frame is None
            and self.top_override_html is not None
            and value in ("F_planets", "F_Navi", "F_Hauptframe")
        ):
            raise NoSuchElementException(f"Top shell replaced; missing {value}")
        return super().find_element(by, value)


def _attach_for(srv: FakeSpaceInvasionServer, out: list[_SafetyFakeDriver], *, svc: object = None) -> object:
    def _attach(**kwargs: object) -> GameBrowserClient:
        drv = _SafetyFakeDriver(srv, svc=svc)
        out.append(drv)
        return GameBrowserClient(
            drv,
            detach_on_close=True,
            min_nav_delay=(0.0, 0.0),
            page_limiter=kwargs.get("page_limiter"),  # type: ignore[arg-type]
        )

    return _attach


def test_lifecycle_close_waits_for_ctx_lock_and_does_not_reap_other_bridge_drivers(pg_dsn: str, tmp_path: Path) -> None:
    reap_tracked_driver_procs()
    srv = FakeSpaceInvasionServer(clock=FakeClock())
    shim = tmp_path / "other_drv.py"
    shim.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n", encoding="utf-8")
    shim.chmod(0o755)

    svc2 = build_chrome_service_managed(str(shim), service_cls=ChromeService)
    svc2.port = 19975
    svc2._start_process(str(shim))
    assert svc2.process is not None and svc2.process.poll() is None

    created1: list[_SafetyFakeDriver] = []
    created2: list[_SafetyFakeDriver] = []
    br1 = _make_bridge(tmp_path, pg_dsn, name="br1", port=19231)
    br2 = _make_bridge(tmp_path, pg_dsn, name="br2", port=19232)
    try:
        with (
            patch("backend.session.browser.is_debug_port_open", return_value=True),
            patch.object(GameBrowserClient, "attach", side_effect=_attach_for(srv, created1)),
        ):
            assert br1.health()["in_game"] is True
            created1[0].enter_ev = threading.Event()
            created1[0].proceed_ev = threading.Event()
            worker_res: list[dict[str, object]] = []
            w_th = threading.Thread(target=lambda: worker_res.append(br1.handle_command({"command": "page_frames"})))
            w_th.start()
            assert created1[0].enter_ev.wait(timeout=5.0)

            close_done = threading.Event()
            c_th = threading.Thread(target=lambda: (br1.close(), close_done.set()))
            c_th.start()
            time.sleep(0.15)
            # While br1 holds ctx.lock, close() must NOT detach br1 or kill br2's chromedriver.
            assert created1[0].detach_calls == 0
            assert close_done.is_set() is False
            assert svc2.process.poll() is None

            created1[0].proceed_ev.set()
            w_th.join(timeout=5.0)
            c_th.join(timeout=5.0)
            assert close_done.is_set() is True
            assert worker_res and worker_res[0]["ok"] is True
            assert created1[0].detach_calls == 1
            assert svc2.process.poll() is None, "br1.close() killed another bridge's live chromedriver!"

        with (
            patch("backend.session.browser.is_debug_port_open", return_value=True),
            patch.object(GameBrowserClient, "attach", side_effect=_attach_for(srv, created2, svc=svc2)),
        ):
            assert br2.health()["in_game"] is True
    finally:
        br1.close()
        br2.close()
        close_or_detach_driver(SimpleNamespace(service=svc2), keep_running=True)
        reap_tracked_driver_procs()


def test_cached_shell_detects_turnstile_and_login_redirect_and_inner_nav_does_not_extend_ttl(
    pg_dsn: str, tmp_path: Path
) -> None:
    srv = FakeSpaceInvasionServer(clock=FakeClock())
    # 1. Inner-frame navigation must NOT extend last_shell_verified_mono across >15s bursts.
    fake_now = [100.0]
    drv = _SafetyFakeDriver(srv)
    cli = GameBrowserClient(drv, min_nav_delay=(0.0, 0.0))
    cli.set_shell_verify_ttl(15.0)
    with patch("backend.session.client.time.monotonic", side_effect=lambda: fake_now[0]):
        cli.ensure_in_game()
        assert cli.was_last_ensure_cached() is False
        assert drv.top_ps_calls >= 1
        fake_now[0] = 108.0
        cli.navigate_menu("internalBuildings")
        fake_now[0] = 114.0
        cli.navigate_menu("internalMessages")
        fake_now[0] = 114.5
        cli.ensure_in_game()
        assert cli.was_last_ensure_cached() is True
        top_before_expiry = drv.top_ps_calls
        fake_now[0] = 116.0  # 16s after initial live probe, only 2s after navigate_menu!
        cli.ensure_in_game()
        assert cli.was_last_ensure_cached() is False
        assert drv.top_ps_calls > top_before_expiry

    # 2. Within 15s cached window, get_state, home_check, and dashboard(refresh=True) catch Turnstile / login redirect.
    created: list[_SafetyFakeDriver] = []
    br = _make_bridge(tmp_path, pg_dsn, name="ttl_cap", port=19233)
    try:
        with (
            patch("backend.session.browser.is_debug_port_open", return_value=True),
            patch.object(GameBrowserClient, "attach", side_effect=_attach_for(srv, created)),
        ):
            assert br.get_state(include_buildings=False)["active_planet_id"] == 12476
            created[0].top_override_html = _LOGIN_HTML
            with pytest.raises(SpaceInvasionAuthError):
                br.get_state(include_buildings=True)

            created[0].top_override_html = _TURNSTILE_HTML
            dash = br.dashboard(refresh=True)
            assert br.ctx.bot_control["captcha_blocked"] is True
            assert dash["health"]["in_game"] is False

            br_hc = _make_bridge(tmp_path, pg_dsn, name="ttl_hc", port=19236)
            try:
                br_hc.handle_command({"command": "bot_control", "action": "resume"})
                created_hc: list[_SafetyFakeDriver] = []
                with patch.object(GameBrowserClient, "attach", side_effect=_attach_for(srv, created_hc)):
                    assert br_hc.get_state(include_buildings=False)["active_planet_id"] == 12476
                    created_hc[0].top_override_html = _TURNSTILE_HTML
                    with pytest.raises(AntiBotChallengeError):
                        br_hc.handle_command({"command": "home_check"})
                    assert br_hc.ctx.bot_control["captcha_blocked"] is True
            finally:
                br_hc.close()
    finally:
        br.close()


def test_retry_excludes_auth_subclasses_dom_errors_and_views_post_read_writes(pg_dsn: str, tmp_path: Path) -> None:
    for non_fatal in (
        AntiBotChallengeError("Turnstile disconnected"),
        TwoFactorRequiredError("2FA disconnected"),
        LoginRejectedError("bad login disconnected"),
        NoSuchFrameException("missing frame"),
        JavascriptException("js error"),
        TimeoutException("slow render"),
        FileNotFoundError("missing.db"),
        OSError("Permission denied"),
    ):
        assert is_fatal_driver_error(non_fatal) is False

    srv = FakeSpaceInvasionServer(clock=FakeClock())
    created: list[_SafetyFakeDriver] = []
    br = _make_bridge(tmp_path, pg_dsn, name="retry_scope", port=19234)
    try:
        pool = br.ctx.client_pool
        assert pool is not None
        with (
            patch("backend.session.browser.is_debug_port_open", return_value=True),
            patch.object(GameBrowserClient, "attach", side_effect=_attach_for(srv, created)),
        ):
            assert br.health()["in_game"] is True
            # AntiBotChallengeError whose message mentions "disconnected" must NOT retry health probe!
            ensure_calls = 0

            def _boom_antibot(**_kw: object) -> None:
                nonlocal ensure_calls
                ensure_calls += 1
                raise AntiBotChallengeError("Turnstile network disconnected")

            with patch.object(GameBrowserClient, "ensure_in_game", side_effect=_boom_antibot):
                h = br.health()
                assert h["in_game"] is False
                assert br.ctx.bot_control["captcha_blocked"] is True
                assert ensure_calls == 1
            br.handle_command({"command": "bot_control", "action": "resume"})

            # DB/file OSError in post-read persistence must NOT double-run read_snapshot or drop healthy driver.
            read_calls = 0
            orig_read_snap = br.state_cache.read_snapshot

            def _counted_read(*args: object, **kwargs: object) -> object:
                nonlocal read_calls
                read_calls += 1
                return orig_read_snap(*args, **kwargs)  # type: ignore[arg-type]

            with (
                patch.object(br.state_cache, "read_snapshot", side_effect=_counted_read),
                patch.object(br.state_cache, "record_state", side_effect=OSError("disk full")),
                pytest.raises(OSError, match="disk full"),
            ):
                br.dashboard(refresh=True)
            assert read_calls == 1
            assert pool.has_cached_client() is True
            assert pool.fatal_drop_count == 0
    finally:
        br.close()


def test_ensure_session_relogin_invalidates_pooled_driver_before_ensure_session(pg_dsn: str, tmp_path: Path) -> None:
    srv = FakeSpaceInvasionServer(clock=FakeClock())
    created: list[_SafetyFakeDriver] = []
    seen_cached: list[bool] = []
    holder: list[GameApiBridge] = []

    def _ensure() -> None:
        assert holder[0].ctx.client_pool is not None
        seen_cached.append(holder[0].ctx.client_pool.has_cached_client())

    br = _make_bridge(tmp_path, pg_dsn, name="relogin_inv", ensure_fn=_ensure, port=19235)
    holder.append(br)
    try:
        with (
            patch("backend.session.browser.is_debug_port_open", return_value=True),
            patch.object(GameBrowserClient, "attach", side_effect=_attach_for(srv, created)),
        ):
            assert br.health()["in_game"] is True
            assert br.ctx.client_pool is not None and br.ctx.client_pool.has_cached_client() is True
            res = br.handle_command({"command": "ensure_session"})
            assert res["ok"] is True
            assert seen_cached == [False]
            assert created[0].detach_calls == 1
    finally:
        br.close()
