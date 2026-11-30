"""Hermetic tests for fresh-login-on-restart mode, shell profile wipe, and scheduler guards."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import time
from typing import Any

import pytest
import requests
from selenium.common.exceptions import NoSuchElementException
from selenium.webdriver.common.by import By

from backend.core.browser_restart import (
    RESULT_FAILED,
    RESULT_RESTARTED,
    compute_quiet_adjusted_due_ts,
    evaluate_browser_restart_readiness,
    fresh_login_flag_path,
    project_daily_restarts,
)
from backend.core.config import StrategyConfig, strategy_config_from_dict
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.core.page_purpose import PAGE_LEDGER
from backend.core.quiet_hours import is_quiet_hours_utc
from backend.runtime.api.http_server import create_api_server
from backend.runtime.bridge import GameApiBridge, ensure_debug_browser_ready
from backend.runtime.bridge._helpers import clear_entered_portal_universes
from backend.runtime.bridge.browser_restart import build_browser_restart_status, execute_browser_restart
from backend.runtime.bridge.operator_alerts import bind_operator_alert_hooks
from backend.session.auth import (
    AntiBotChallengeError,
    Credentials,
    LoginRejectedError,
    SpaceInvasionAuthError,
    TwoFactorRequiredError,
    delete_saved_session_cookies,
)
from backend.session.browser import BrowserConfig, login_with_browser
from backend.session.limiter import PageViewLimiter

_REPO_ROOT = Path(__file__).resolve().parents[3]
_ENTRYPOINT_SH = _REPO_ROOT / "docker" / "browser-entrypoint.sh"


@pytest.fixture(autouse=True)
def _isolate_entered_portal_universes() -> Generator[None, None, None]:
    clear_entered_portal_universes()
    try:
        yield
    finally:
        clear_entered_portal_universes()


_LOGIN_FORM_HTML = (
    '<html><head><title>BitMeUp</title></head><body><form id="bitmeup-login">'
    '<input id="bitmeup.login.email" /><input id="bitmeup.login.password" />'
    '<input id="slideLoggedIn" type="checkbox" /><button class="loginbutton">Login</button>'
    "</form></body></html>"
)
_PORTAL_HTML = """
<!DOCTYPE html><html><head><title>SpaceInvasion Portal</title></head><body>
<div id="sip-tab-universe">universe selection</div>
<script>
SI_TPL.startPortal={SID:"sid=fresh999",instances:[
  {id:46,si2:false,name:"Sirius",descr:'Endless',acc:{title:"Sirius"},speed:1.5,flightSpeed:2}
],campaign:{available:false}};
</script>
</body></html>
"""
_GAME_SHELL_HTML = (
    '<html><head><title>SpaceInvasion</title></head><body><iframe id="F_Hauptframe"></iframe></body></html>'
)


class _StubElement:
    def __init__(self, *, selected: bool = False) -> None:
        self.selected = selected
        self.clicked = False
        self.typed: list[str] = []

    def is_displayed(self) -> bool:
        return True

    def is_selected(self) -> bool:
        return self.selected

    def click(self) -> None:
        self.clicked = True
        self.selected = not self.selected

    def clear(self) -> None:
        return None

    def send_keys(self, *vals: object) -> None:
        for val in vals:
            self.typed.append(str(val))


class _PortalStubDriver:
    """Minimal Selenium stub driving BitMeUp login, portal universe entry, 2FA, and Turnstile gates."""

    def __init__(
        self, *, scenario: str = "login_ok", stay_preselected: bool = True, already_in_game: bool = False
    ) -> None:
        self.scenario = scenario
        self.stay_preselected = stay_preselected
        self.already_in_game = already_in_game
        self.submitted_stay_logged_in: bool | None = None
        self.visited_urls: list[str] = []
        self.elements: dict[tuple[str, str], _StubElement] = {}
        self.tfa_el: _StubElement | None = None
        if already_in_game:
            self.current_url = "https://w1-spaceinvasion.bitmeup.com/indexGame.es?sid=live0"
            self.page_source = _GAME_SHELL_HTML
            self.title = "SpaceInvasion"
            self.elements = {(By.ID, "F_Hauptframe"): _StubElement()}
        else:
            self.current_url = "https://spaceinvasion.bitmeup.com/?locale=en"
            self.page_source = _LOGIN_FORM_HTML
            self.title = "BitMeUp"
            self._wire_login_dom()

    def _wire_login_dom(self) -> None:
        email_el = _StubElement()
        pass_el = _StubElement()
        stay_el = _StubElement(selected=self.stay_preselected)
        btn_el = _StubElement()

        def _on_submit() -> None:
            btn_el.clicked = True
            self.submitted_stay_logged_in = stay_el.is_selected()
            if self.scenario == "antibot":
                self.page_source = '<div class="cf-turnstile">Verify</div>'
                self.elements = {}
                return
            if self.scenario == "bad_password":
                err_el = _StubElement()
                err_el.text = "E-Mail or password wrong"  # type: ignore[attr-defined]
                self.elements[(By.ID, "form.error.login")] = err_el
                return
            if self.scenario == "2fa":
                self.tfa_el = _StubElement()
                self.elements[(By.ID, "2fa-bitmeup-code")] = self.tfa_el
                return
            self.current_url = "https://spaceinvasion.bitmeup.com/?sid=fresh999"
            self.page_source = _PORTAL_HTML
            self.title = "SpaceInvasion Portal"
            self.elements = {(By.ID, "sip-tab-universe"): _StubElement()}

        btn_el.click = _on_submit  # type: ignore[method-assign]
        self.elements = {
            (By.ID, "bitmeup.login.email"): email_el,
            (By.ID, "bitmeup.login.password"): pass_el,
            (By.ID, "slideLoggedIn"): stay_el,
            (By.CSS_SELECTOR, ".loginbutton"): btn_el,
        }

    def get(self, url: str) -> None:
        self.visited_urls.append(url)
        if self.scenario == "antibot_on_landing":
            self.current_url = url
            self.page_source = '<div class="cf-turnstile">Verify</div>'
            self.elements = {}
            return
        if "action=externalLogin" in url:
            self.current_url = "https://w1-spaceinvasion.bitmeup.com/indexGame.es?sid=fresh999"
            self.page_source = _GAME_SHELL_HTML
            self.title = "SpaceInvasion"
            self.elements = {(By.ID, "F_Hauptframe"): _StubElement()}
        elif url.startswith("https://spaceinvasion.bitmeup.com"):
            self.current_url = url
            self.page_source = _LOGIN_FORM_HTML
            self.title = "BitMeUp"
            self._wire_login_dom()

    def find_element(self, by: str, value: str) -> _StubElement:
        if (by, value) not in self.elements:
            raise NoSuchElementException(f"Missing {(by, value)}")
        return self.elements[(by, value)]

    def execute_script(self, _script: str) -> bool:
        return "SI_TPL.startPortal" in self.page_source

    def get_cookies(self) -> list[dict[str, object]]:
        return [{"name": "PHPSESSID", "value": "secret-session-cookie", "domain": ".bitmeup.com", "path": "/"}]

    def quit(self) -> None:
        return None


def _sample_state(*, now_ts: float) -> GameState:
    return GameState(
        universe_id=46,
        user_id=999,
        nickname="tester",
        active_planet_id=101,
        planets=(
            PlanetState(
                planet_id=101,
                name="Home",
                coords="02:380:01",
                planet_type="normal",
                resources=Resources(20_000, 20_000, 20_000, 20_000),
                energy=EnergyBalance(800, 300),
                temperature=15,
                fields_used=50,
                fields_max=250,
                storage=Resources(100_000, 100_000, 100_000, 100_000),
            ),
        ),
        timestamp=now_ts,
    )


def _write_env_file(env_path: Path, *, stay_logged_in: bool = True, two_factor_code: str = "654321") -> Path:
    env_path.write_text(
        "\n".join(
            [
                "SPACEINVASION_EMAIL=pilot@example.com",
                "SPACEINVASION_PASSWORD=top-secret-pw",
                "SPACEINVASION_UNIVERSE=Sirius",
                f"SPACEINVASION_STAY_LOGGED_IN={'1' if stay_logged_in else '0'}",
                f"SPACEINVASION_2FA_CODE={two_factor_code}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return env_path


def _make_fake_restart_hooks(sessions_dir: Path, boot_id_path: Path, next_boot_id: str) -> dict[str, Any]:
    req_path = sessions_dir / ".browser_restart_default.req"
    clock = {"t": 100.0}

    def _sleep(dt: float) -> None:
        clock["t"] += max(0.05, float(dt))

    def _version(_p: int, _h: str) -> dict[str, str]:
        if req_path.exists():
            req_path.unlink(missing_ok=True)
            boot_id_path.write_text(f"{next_boot_id}\n", encoding="utf-8")
            return {"webSocketDebuggerUrl": f"ws://127.0.0.1:9222/devtools/browser/{next_boot_id}"}
        return {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/pre"}

    return {
        "sleep_fn": _sleep,
        "monotonic_fn": lambda: float(clock["t"]),
        "version_fn": _version,
    }


def test_settings_defaults_and_off_mode_parity(pg_dsn: str, tmp_path: Path) -> None:
    """With `browser_fresh_login_on_restart=False` and `browser_restart_in_quiet_hours=True`, behavior matches today."""
    cfg_default = StrategyConfig()
    assert cfg_default.browser_fresh_login_on_restart is False
    assert cfg_default.browser_restart_in_quiet_hours is True

    cfg_roundtrip = strategy_config_from_dict(
        {"browser_fresh_login_on_restart": True, "browser_restart_in_quiet_hours": False}
    )
    assert cfg_roundtrip.browser_fresh_login_on_restart is True
    assert cfg_roundtrip.browser_restart_in_quiet_hours is False

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    cookie_path = sessions_dir / "default.json"
    cookie_path.write_text('{"cookies":[{"name":"sid","value":"keep-me"}]}\n', encoding="utf-8")

    class _Client:
        driver = None
        current_url = "https://w1-spaceinvasion.bitmeup.com/indexGame.es?sid=keep"

        def close_browser_via_cdp(self) -> bool:
            return True

        def ensure_in_game(self, priority: str = "normal") -> None:
            _ = priority

        def read_planets_overview(self, refresh: bool = False, priority: str = "normal") -> GameState:
            _ = (refresh, priority)
            return _sample_state(now_ts=1_750_000_000.0)

    @contextmanager
    def _factory(_port: int) -> Generator[_Client, None, None]:
        yield _Client()

    bridge = GameApiBridge(
        debug_port=0,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        client_factory=_factory,  # type: ignore[arg-type]
        ensure_session_fn=lambda: None,
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
    )
    try:
        assert not fresh_login_flag_path(sessions_dir, "default").exists()
        assert cookie_path.exists()

        now = 1_750_000_000.0
        bridge.ctx.browser_restart.boot_ts = now - 3600.0
        bridge.ctx.is_browser_port_open = lambda: True  # type: ignore[method-assign]
        boot_id_path = sessions_dir / ".browser_container_boot_id_default"
        boot_id_path.write_text("boot-1\n", encoding="utf-8")

        hooks = _make_fake_restart_hooks(sessions_dir, boot_id_path, "boot-2")
        res = execute_browser_restart(
            bridge.ctx,
            bridge.state_cache,
            bridge.lifecycle,
            reason="manual",
            dry_run=False,
            now_ts=now,
            **hooks,
        )
        assert res["ok"] is True
        assert res["fresh_login"] is False
        assert "fresh login" not in str(res["message"]).lower()
        assert cookie_path.exists()
        assert bridge.ctx.db is not None
        events = bridge.ctx.db.get_runtime_events(kinds=("browser_restart",), limit=5)
        assert events[0]["details"]["fresh_login"] is False
        assert events[0]["details"]["login_seconds"] is None
    finally:
        bridge.close()


def test_flag_lifecycle_and_cookie_deletion_never_reads_secret(
    pg_dsn: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Switching `browser_fresh_login_on_restart` manages flag file and unlinks cookies without reading them."""
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    cookie_path = sessions_dir / "default.json"
    secret_marker = "TOP_SECRET_SESSION_COOKIE_VALUE_DO_NOT_READ"
    cookie_path.write_text(f'{{"cookies":[{{"name":"PHPSESSID","value":"{secret_marker}"}}]}}\n', encoding="utf-8")

    bridge = GameApiBridge(
        debug_port=0,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        ensure_session_fn=lambda: None,
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
    )
    try:
        flag = fresh_login_flag_path(sessions_dir, "default")
        assert not flag.exists()
        assert cookie_path.exists()

        r_on = bridge.handle_command({"command": "update_config", "config": {"browser_fresh_login_on_restart": True}})
        assert r_on["ok"] is True
        assert flag.exists()
        assert not cookie_path.exists()

        # Re-creating a bogus cookie path doesn't get touched on unrelated config edits, and secrets were never read.
        r_off = bridge.handle_command({"command": "update_config", "config": {"browser_fresh_login_on_restart": False}})
        assert r_off["ok"] is True
        assert not flag.exists()

        captured = capsys.readouterr()
        assert secret_marker not in caplog.text
        assert secret_marker not in captured.out
        assert secret_marker not in captured.err

        # Also test direct helper `delete_saved_session_cookies` on named account.
        alt_cookie = sessions_dir / "eu_alt.json"
        alt_cookie.write_text("do-not-read\n", encoding="utf-8")
        assert delete_saved_session_cookies(sessions_dir, "EU Alt") is True
        assert not alt_cookie.exists()
    finally:
        bridge.close()


def test_entrypoint_profile_wipe_shell_function_safety(tmp_path: Path) -> None:
    """Sourced `wipe_browser_profile_if_flagged` wipes nested/dotfile entries and never escapes `$PROFILE_DIR`."""
    outer_parent = tmp_path / "work"
    profile_dir = outer_parent / "profile" / "default"
    sibling_dir = outer_parent / "profile" / "other_account"
    outside_target = outer_parent / "outside_secret_dir"
    flag_file = outer_parent / ".browser_fresh_login_default"

    (profile_dir / "Default" / "Network").mkdir(parents=True)
    (profile_dir / ".hidden_dir").mkdir(parents=True)
    sibling_dir.mkdir(parents=True)
    outside_target.mkdir(parents=True)

    (profile_dir / "Default" / "Network" / "Cookies").write_text("cookie-db", encoding="utf-8")
    (profile_dir / ".dotcookie").write_text("dot-data", encoding="utf-8")
    (profile_dir / ".hidden_dir" / "local storage.ldb").write_text("nested", encoding="utf-8")
    (profile_dir / "space file.txt").write_text("spaces", encoding="utf-8")
    (profile_dir / "escape_link").symlink_to(outside_target)

    sibling_keep = sibling_dir / "keep.txt"
    sibling_keep.write_text("sibling-ok", encoding="utf-8")
    outside_keep = outside_target / "do_not_delete.txt"
    outside_keep.write_text("outside-ok", encoding="utf-8")
    parent_keep = outer_parent / "parent_keep.txt"
    parent_keep.write_text("parent-ok", encoding="utf-8")

    # 1. Without flag file: no-op, profile untouched.
    rc_noop = subprocess.run(
        [
            "bash",
            "-c",
            f'set -euo pipefail; source "{_ENTRYPOINT_SH}"; wipe_browser_profile_if_flagged "{profile_dir}" "{flag_file}"',
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert rc_noop.stdout.strip() == ""
    assert (profile_dir / ".dotcookie").exists()

    # 2. With flag file: empties everything inside `profile_dir`, logs one line, leaves outside dirs untouched.
    flag_file.write_text("1\n", encoding="utf-8")
    rc_wipe = subprocess.run(
        [
            "bash",
            "-c",
            f'set -euo pipefail; source "{_ENTRYPOINT_SH}"; wipe_browser_profile_if_flagged "{profile_dir}" "{flag_file}"',
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    log_lines = [ln for ln in rc_wipe.stdout.splitlines() if ln.strip()]
    assert len(log_lines) == 1
    assert "Fresh-login mode enabled" in log_lines[0]
    assert profile_dir.is_dir()
    assert list(profile_dir.iterdir()) == []
    assert sibling_keep.read_text(encoding="utf-8") == "sibling-ok"
    assert outside_keep.read_text(encoding="utf-8") == "outside-ok"
    assert parent_keep.read_text(encoding="utf-8") == "parent-ok"

    # 3. Symlinked profile_dir or shallow root path MUST fail safely without deleting targets.
    symlink_profile = outer_parent / "symlink_profile"
    symlink_profile.symlink_to(outside_target)
    for bad_path in ("/", "/tmp", "relative/profile", str(symlink_profile)):
        res_bad = subprocess.run(
            [
                "bash",
                "-c",
                f'set -euo pipefail; source "{_ENTRYPOINT_SH}"; wipe_browser_profile_if_flagged "{bad_path}" "{flag_file}"',
            ],
            capture_output=True,
            text=True,
        )
        assert res_bad.returncode != 0
    assert outside_keep.exists()

    # 4. Entrypoint calls wipe both at startup and inside the Chromium launch loop.
    ep_text = _ENTRYPOINT_SH.read_text(encoding="utf-8")
    assert ep_text.count('wipe_browser_profile_if_flagged "$PROFILE_DIR" "$FRESH_LOGIN_FLAG_FILE"') == 2


def test_login_with_browser_fresh_mode_unchecks_stay_skips_cookies_and_stops_on_gates(tmp_path: Path) -> None:
    """`fresh_login=True` unchecks `#slideLoggedIn`, skips cookie write, never types 2FA, and stops on Turnstile."""
    sess_dir = tmp_path / ".sessions"
    cfg = BrowserConfig(headless=True, profile_dir=tmp_path / "profile", timeout=1.0, typing_delay_range=(0.0, 0.0))
    creds = Credentials(
        email="pilot@example.com",
        password="secret",
        stay_logged_in=True,
        two_factor_code="654321",
    )

    drv_ok = _PortalStubDriver(scenario="login_ok", stay_preselected=True, already_in_game=False)
    res = login_with_browser(
        creds=creds,
        config=cfg,
        session_dir=sess_dir,
        require_in_game=True,
        driver_factory=lambda _c: drv_ok,
        fresh_login=True,
        expect_login_form=True,
    )
    assert res.entered_universe == "Sirius"
    assert drv_ok.submitted_stay_logged_in is False
    assert res.cookie_names == ()
    assert not (sess_dir / "default.json").exists()

    # 2FA must raise TwoFactorRequiredError without ever typing into #2fa-bitmeup-code (even with creds/provider set).
    drv_2fa = _PortalStubDriver(scenario="2fa")
    with pytest.raises(TwoFactorRequiredError):
        login_with_browser(
            creds=creds,
            config=cfg,
            session_dir=sess_dir,
            two_factor_provider=lambda: "999999",
            driver_factory=lambda _c: drv_2fa,
            fresh_login=True,
            expect_login_form=True,
        )
    assert drv_2fa.tfa_el is not None
    assert drv_2fa.tfa_el.typed == []

    # Turnstile raises AntiBotChallengeError immediately without touching wait_for_manual_gate.
    drv_ab = _PortalStubDriver(scenario="antibot")
    gate_called: list[str] = []
    with pytest.raises(AntiBotChallengeError):
        login_with_browser(
            creds=Credentials(email="pilot@example.com", password="secret"),
            config=BrowserConfig(
                headless=False, profile_dir=tmp_path / "p2", timeout=1.0, typing_delay_range=(0.0, 0.0)
            ),
            session_dir=sess_dir,
            wait_for_manual_gate=lambda msg: gate_called.append(msg),
            driver_factory=lambda _c: drv_ab,
            fresh_login=True,
            expect_login_form=True,
        )
    assert gate_called == []

    # Rejected login raises LoginRejectedError cleanly.
    drv_bad = _PortalStubDriver(scenario="bad_password")
    with pytest.raises(LoginRejectedError):
        login_with_browser(
            creds=creds,
            config=cfg,
            session_dir=sess_dir,
            driver_factory=lambda _c: drv_bad,
            fresh_login=True,
            expect_login_form=True,
        )


def test_ensure_debug_browser_ready_does_not_retry_antibot_or_2fa(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ensure_debug_browser_ready` never retries `login_with_browser` after AntiBot/2FA/LoginRejected errors."""
    sessions_dir = tmp_path / "sessions"
    env_file = _write_env_file(tmp_path / ".env")
    login_calls: list[dict[str, object]] = []
    monkeypatch.setattr("backend.runtime.bridge._helpers.is_debug_port_open", lambda *_a, **_kw: True)
    monkeypatch.setenv("SPACEINVASION_ALERT_WEBHOOK_URL", "https://ntfy.sh/si-fresh-login-test")

    class _AttachRaises:
        def __init__(self, exc: BaseException) -> None:
            self._exc = exc

        def __enter__(self) -> _AttachRaises:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def ensure_in_game(self) -> None:
            raise self._exc

    monkeypatch.setattr(
        "backend.runtime.bridge._helpers.login_with_browser",
        lambda **kw: login_calls.append(dict(kw)),
    )
    for fatal_exc in (
        AntiBotChallengeError("Turnstile active"),
        TwoFactorRequiredError("2FA required"),
        LoginRejectedError("Wrong password"),
    ):
        monkeypatch.setattr(
            "backend.runtime.bridge._helpers.GameBrowserClient.attach",
            lambda **_kw: _AttachRaises(fatal_exc),
        )
        with pytest.raises(type(fatal_exc)):
            ensure_debug_browser_ready(
                debug_port=19222,
                env_file=env_file,
                sessions_dir=sessions_dir,
                fresh_login=True,
                expect_login_form=False,
            )
    assert login_calls == []


def test_fresh_login_across_manual_scheduled_and_self_restart_with_single_attempt_hard_stops(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After restart or container self-restart, fresh login runs once under lock; 2FA/Turnstile/reject hard-stop."""
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    env_file = _write_env_file(tmp_path / ".env", stay_logged_in=True, two_factor_code="654321")
    boot_id_path = sessions_dir / ".browser_container_boot_id_default"
    boot_id_path.write_text("boot-1\n", encoding="utf-8")

    # Save a dummy cookie file first to confirm enabling fresh-login deletes it.
    (sessions_dir / "default.json").write_text('{"cookies":[]}\n', encoding="utf-8")

    scenario: dict[str, Any] = {
        "mode": "login_ok",
        "logged_in": False,
        "ensure_in_game_calls": 0,
        "login_calls": 0,
        "client_reads": 0,
    }
    monkeypatch.setattr("backend.runtime.bridge._helpers.is_debug_port_open", lambda *_a, **_kw: True)
    monkeypatch.setenv("SPACEINVASION_ALERT_WEBHOOK_URL", "https://ntfy.sh/si-fresh-login-test")

    class _LiveClient:
        def __init__(self) -> None:
            self.driver: Any = _PortalStubDriver(scenario="login_ok", already_in_game=True)
            self.current_url = "https://w1-spaceinvasion.bitmeup.com/indexGame.es?sid=fresh999"

        def __enter__(self) -> _LiveClient:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def close_browser_via_cdp(self) -> bool:
            scenario["logged_in"] = False
            return True

        def ensure_in_game(self, priority: str = "normal") -> None:
            _ = priority
            scenario["ensure_in_game_calls"] += 1
            if not scenario["logged_in"]:
                raise SpaceInvasionAuthError("On portal login page")

        def read_planets_overview(self, refresh: bool = False, priority: str = "normal") -> GameState:
            _ = (refresh, priority)
            scenario["client_reads"] += 1
            return _sample_state(now_ts=1_750_000_000.0)

        def read_full_snapshot(self, **_kw: object) -> GameState:
            scenario["client_reads"] += 1
            return _sample_state(now_ts=1_750_000_000.0)

    monkeypatch.setattr(
        "backend.runtime.bridge._helpers.GameBrowserClient.attach",
        lambda **_kw: _LiveClient(),
    )

    def _fake_login_with_browser(**kwargs: Any) -> Any:
        scenario["login_calls"] += 1
        scenario["logged_in"] = False
        assert kwargs.get("require_in_game") is True
        assert kwargs.get("fresh_login") is True
        assert kwargs.get("expect_login_form") is True
        assert kwargs.get("session_dir") == sessions_dir
        assert kwargs["creds"].stay_logged_in is True  # _PortalStubDriver + login_with_browser clears it internally
        drv = _PortalStubDriver(scenario=scenario["mode"], stay_preselected=True, already_in_game=False)
        res = login_with_browser(
            creds=kwargs["creds"],
            config=BrowserConfig(profile_dir=tmp_path / "prof", timeout=1.0, typing_delay_range=(0.0, 0.0)),
            session_dir=sessions_dir,
            require_in_game=True,
            driver_factory=lambda _c: drv,
            fresh_login=True,
            expect_login_form=True,
        )
        assert drv.submitted_stay_logged_in is False
        scenario["logged_in"] = True
        return res

    monkeypatch.setattr("backend.runtime.bridge._helpers.login_with_browser", _fake_login_with_browser)

    bridge = GameApiBridge(
        debug_port=19222,
        env_file=env_file,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        client_factory=lambda _p: _LiveClient(),  # type: ignore[arg-type]
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
    )
    sent_alerts: list[dict[str, str]] = []

    def _alert_sender(*, title: str = "", message: str = "", **_kw: object) -> tuple[bool, str | None]:
        sent_alerts.append({"title": title, "message": message})
        return True, None

    bind_operator_alert_hooks(
        bridge.ctx,
        sender=_alert_sender,
        sync_dispatch=True,
    )
    try:
        bridge.handle_command({"command": "update_config", "config": {"browser_fresh_login_on_restart": True}})
        assert fresh_login_flag_path(sessions_dir, "default").exists()
        assert not (sessions_dir / "default.json").exists()

        now = 1_750_000_000.0
        bridge.ctx.browser_restart.boot_ts = now - 3600.0
        bridge.ctx.is_browser_port_open = lambda: True  # type: ignore[method-assign]

        hooks1 = _make_fake_restart_hooks(sessions_dir, boot_id_path, "boot-2")
        # 1. Manual restart in fresh-login mode -> login_with_browser called ONCE under lock, no cookies saved.
        res1 = execute_browser_restart(
            bridge.ctx,
            bridge.state_cache,
            bridge.lifecycle,
            reason="manual",
            dry_run=False,
            now_ts=now,
            **hooks1,
        )
        assert res1["ok"] is True, res1
        assert res1["fresh_login"] is True
        assert isinstance(res1["login_seconds"], float)
        assert "fresh login" in str(res1["message"]).lower()
        assert scenario["login_calls"] == 1
        assert not (sessions_dir / "default.json").exists()

        assert bridge.ctx.db is not None
        evs = bridge.ctx.db.get_runtime_events(kinds=("browser_restart",), limit=5)
        assert evs[0]["details"]["fresh_login"] is True
        assert isinstance(evs[0]["details"]["login_seconds"], float)
        assert "fresh login" in str(evs[0]["message"]).lower()

        # 2. Simulated container came back by itself (new boot_id written externally, browser lost login).
        scenario["logged_in"] = False
        boot_id_path.write_text("boot-3\n", encoding="utf-8")
        res_self = bridge.handle_command({"command": "ensure_session"})
        assert res_self["ok"] is True
        assert scenario["login_calls"] == 2
        ev_latest = bridge.ctx.db.get_latest_runtime_event(kinds=("browser_restart",))
        assert ev_latest is not None
        assert ev_latest["source"] == "self_restart"
        assert ev_latest["details"]["fresh_login"] is True
        assert isinstance(ev_latest["details"]["login_seconds"], float)
        assert "fresh login" in str(ev_latest["message"]).lower()

        # 3. 2FA prompt on next container self-restart -> HARD STOP, zero retries!
        scenario["mode"] = "2fa"
        scenario["logged_in"] = False
        boot_id_path.write_text("boot-4\n", encoding="utf-8")
        with pytest.raises(TwoFactorRequiredError):
            bridge.handle_command({"command": "plan", "refresh": True})
        assert scenario["login_calls"] == 3
        assert bridge.ctx.bot_control.get("paused") is True
        assert bridge.ctx.bot_control.get("login_blocked") is True
        assert any(
            n["category"] == "login_gate" and n["requires_action"] is True
            for n in bridge.ctx.db.get_notifications(status="unread")
        )
        assert len(sent_alerts) >= 1

        # Second call MUST NOT retry login or open browser client while blocked.
        reads_before = scenario["client_reads"]
        plan_cached = bridge.handle_command({"command": "plan", "refresh": True})
        assert plan_cached["ok"] is True
        with pytest.raises(SpaceInvasionAuthError):
            bridge.handle_command({"command": "home_check"})
        assert scenario["login_calls"] == 3
        assert scenario["client_reads"] == reads_before

        # Resume clears gate -> test Turnstile on next restart -> captcha_gate hard stop!
        bridge.handle_command({"command": "bot_control", "paused": False})
        assert not bridge.ctx.bot_control.get("login_blocked")

        scenario["mode"] = "antibot"
        scenario["logged_in"] = False
        sent_before = len(sent_alerts)
        boot_id_path.write_text("boot-5\n", encoding="utf-8")
        with pytest.raises(AntiBotChallengeError):
            bridge.handle_command({"command": "ensure_session"})
        assert scenario["login_calls"] == 4
        assert bridge.ctx.bot_control.get("paused") is True
        assert bridge.ctx.bot_control.get("captcha_blocked") is True
        assert any(
            n["category"] == "captcha_gate" and n["requires_action"] is True
            for n in bridge.ctx.db.get_notifications(status="unread")
        )
        assert len(sent_alerts) > sent_before

        # Resume -> rejected password during explicit scheduled restart -> login_blocked + SINGLE attempt (never retries)!
        bridge.handle_command({"command": "bot_control", "paused": False})
        scenario["mode"] = "bad_password"
        sched_now = now + 4000.0
        bridge.ctx.browser_restart.last_restart_ts = sched_now - 9 * 3600.0
        bridge.ctx.browser_restart.timer_anchor_ts = sched_now - 9 * 3600.0
        bridge.ctx.browser_restart.last_attempt_ts = sched_now - 9 * 3600.0
        hooks_bad = _make_fake_restart_hooks(sessions_dir, boot_id_path, "boot-6")
        res_bad = execute_browser_restart(
            bridge.ctx,
            bridge.state_cache,
            bridge.lifecycle,
            reason="scheduled",
            dry_run=False,
            now_ts=sched_now,
            **hooks_bad,
        )
        assert res_bad["ok"] is False
        assert res_bad["result"] == RESULT_FAILED
        assert bridge.ctx.bot_control.get("login_blocked") is True
        assert scenario["login_calls"] == 5

        # Even if someone forces plan/ensure_session after resume before resolving, same failed boot is rejected once,
        # and during bad attempt itself there was strictly 1 login attempt.
        bridge.ctx.bot_control.pop("login_blocked", None)
        with pytest.raises(SpaceInvasionAuthError):
            bridge.handle_command({"command": "ensure_session"})
        assert scenario["login_calls"] == 5
    finally:
        bridge.close()


def test_scheduler_guards_probation_and_quiet_hours_with_bot_status_blockers(pg_dsn: str) -> None:
    """Guards 2a/2b block scheduled restarts during post-check/boot probation and quiet hours with `/bot_status` reasons."""
    # Pure core checks: 2a post-check probation (10m vs 61m) & boot probation, and 2b quiet hours.
    anchor = datetime(2026, 5, 10, 20, 0, tzinfo=timezone.utc).timestamp()  # +8h = 04:00 UTC next day
    now_in_quiet = datetime(2026, 5, 11, 4, 10, tzinfo=timezone.utc).timestamp()

    blocked_gate = evaluate_browser_restart_readiness(
        now_ts=now_in_quiet,
        boot_ts=anchor,
        timer_anchor_ts=anchor,
        last_restart_ts=anchor,
        last_attempt_ts=anchor,
        last_result=RESULT_RESTARTED,
        interval_hours=8,
        quiet_hours_utc="01:00-07:00",
        captcha_blocked=False,
        login_blocked=False,
        universe_mismatch_blocked=False,
        paused=False,
        in_progress=False,
        inflight_browser_other_waiters=0,
        galaxy_sweep_running=False,
        pending_manual_queue_count=0,
        merchant_status=None,
        state=_sample_state(now_ts=now_in_quiet),
        gate_probation_active=True,
        gate_probation_remaining_seconds=2100.0,
        restart_in_quiet_hours=True,
    )
    assert blocked_gate["scheduled_due"] is True
    assert blocked_gate["conditions"]["no_open_gates"] is False
    assert blocked_gate["scheduled_ready"] is False
    assert any("post-check gate probation" in str(b).lower() for b in blocked_gate["blockers"])  # type: ignore[attr-defined]

    blocked_boot = evaluate_browser_restart_readiness(
        now_ts=now_in_quiet,
        boot_ts=anchor,
        timer_anchor_ts=anchor,
        last_restart_ts=anchor,
        last_attempt_ts=anchor,
        last_result=RESULT_RESTARTED,
        interval_hours=8,
        quiet_hours_utc="01:00-07:00",
        captcha_blocked=False,
        login_blocked=False,
        universe_mismatch_blocked=False,
        paused=False,
        in_progress=False,
        inflight_browser_other_waiters=0,
        galaxy_sweep_running=False,
        pending_manual_queue_count=0,
        merchant_status=None,
        state=_sample_state(now_ts=now_in_quiet),
        boot_probation_active=True,
        boot_probation_remaining_seconds=420.0,
        restart_in_quiet_hours=True,
    )
    assert blocked_boot["scheduled_ready"] is False
    assert blocked_boot["boot_probation_active"] is True
    assert any("boot probation" in str(b).lower() for b in blocked_boot["blockers"])  # type: ignore[attr-defined]

    # 2b: quiet hours allowed (default True) -> ready at 04:10 UTC; disallowed (False) -> deferred to 07:00 UTC!
    quiet_ok = evaluate_browser_restart_readiness(
        now_ts=now_in_quiet,
        boot_ts=anchor,
        timer_anchor_ts=anchor,
        last_restart_ts=anchor,
        last_attempt_ts=anchor,
        last_result=RESULT_RESTARTED,
        interval_hours=8,
        quiet_hours_utc="01:00-07:00",
        captcha_blocked=False,
        login_blocked=False,
        universe_mismatch_blocked=False,
        paused=False,
        in_progress=False,
        inflight_browser_other_waiters=0,
        galaxy_sweep_running=False,
        pending_manual_queue_count=0,
        merchant_status=None,
        state=_sample_state(now_ts=now_in_quiet),
        restart_in_quiet_hours=True,
    )
    assert quiet_ok["scheduled_ready"] is True

    quiet_blocked = evaluate_browser_restart_readiness(
        now_ts=now_in_quiet,
        boot_ts=anchor,
        timer_anchor_ts=anchor,
        last_restart_ts=anchor,
        last_attempt_ts=anchor,
        last_result=RESULT_RESTARTED,
        interval_hours=8,
        quiet_hours_utc="01:00-07:00",
        captcha_blocked=False,
        login_blocked=False,
        universe_mismatch_blocked=False,
        paused=False,
        in_progress=False,
        inflight_browser_other_waiters=0,
        galaxy_sweep_running=False,
        pending_manual_queue_count=0,
        merchant_status=None,
        state=_sample_state(now_ts=now_in_quiet),
        restart_in_quiet_hours=False,
    )
    expected_after_quiet = datetime(2026, 5, 11, 7, 0, tzinfo=timezone.utc).timestamp()
    assert quiet_blocked["scheduled_ready"] is False
    assert quiet_blocked["next_restart_ts"] == pytest.approx(expected_after_quiet)
    assert is_quiet_hours_utc("01:00-07:00", now_ts=float(quiet_blocked["next_restart_ts"])) is False  # type: ignore[arg-type]
    assert any("quiet hours" in str(b).lower() for b in quiet_blocked["blockers"])  # type: ignore[attr-defined]
    preview_slots = project_daily_restarts(
        anchor_ts=anchor, interval_hours=8, quiet_hours_utc="01:00-07:00", count=4, restart_in_quiet_hours=False
    )
    assert all(slot["in_quiet_window"] is False for slot in preview_slots)
    eff_ts, shifted, _note = compute_quiet_adjusted_due_ts(
        nominal_due_ts=anchor + 8 * 3600.0,
        anchor_ts=anchor,
        quiet_hours_utc="01:00-07:00",
        interval_hours=8,
        restart_in_quiet_hours=False,
    )
    assert shifted is True
    assert eff_ts == pytest.approx(expected_after_quiet)

    # Real HTTP `/bot_status` integration check for blockers (boot probation + gate probation + quiet hours).
    bridge = GameApiBridge(
        debug_port=0,
        db_path=pg_dsn,
        db_backend="postgres",
        ensure_session_fn=lambda: None,
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
    )
    server = create_api_server(bridge, host="127.0.0.1", port=0)
    try:
        import threading

        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        base_url = f"http://127.0.0.1:{server.server_port}"
        now_real = time.time()
        utc_now = datetime.now(timezone.utc)
        q_start = (utc_now - timedelta(hours=2)).strftime("%H:%M")
        q_end = (utc_now + timedelta(hours=2)).strftime("%H:%M")
        quiet_win = f"{q_start}-{q_end}"

        bridge.ctx.browser_restart.boot_ts = now_real - 10 * 3600.0
        bridge.ctx.browser_restart.timer_anchor_ts = now_real - 9 * 3600.0
        bridge.handle_command(
            {
                "command": "update_config",
                "config": {
                    "gate_probation_minutes": 45,
                    "operator_quiet_hours_utc": quiet_win,
                    "browser_restart_in_quiet_hours": False,
                },
            }
        )
        # Simulate opening & clearing a gate so post-check probation is active right now, alongside boot probation.
        bridge.record_login_pause(SpaceInvasionAuthError("Check required"))
        bridge.handle_command({"command": "bot_control", "paused": False})

        resp = requests.get(f"{base_url}/bot_status", timeout=5.0)
        assert resp.status_code == 200
        br_status = resp.json()["browser_restart"]
        blockers_l = [str(b).lower() for b in br_status["blockers"]]
        assert br_status["scheduled_ready"] is False
        assert any("post-check gate probation" in b for b in blockers_l)
        assert any("boot probation" in b for b in blockers_l)
        assert any("quiet hours" in b for b in blockers_l)
        assert is_quiet_hours_utc(quiet_win, now_ts=float(br_status["next_restart_ts"])) is False

        # Cleared 10m ago -> blocked; cleared 61m ago -> allowed once boot probation also elapsed.
        st_10m = build_browser_restart_status(bridge.ctx, now_ts=now_real + 600.0)
        assert st_10m["scheduled_ready"] is False
        assert any("post-check gate probation" in str(b).lower() for b in st_10m["blockers"])  # type: ignore[attr-defined]
        bridge.handle_command({"command": "update_config", "config": {"browser_restart_in_quiet_hours": True}})
        st_61m = build_browser_restart_status(bridge.ctx, now_ts=now_real + 61 * 60.0)
        assert st_61m["conditions"]["no_open_gates"] is True
        assert st_61m["scheduled_ready"] is True
    finally:
        server.shutdown()
        server.server_close()
        bridge.close()


def test_api_boot_fresh_mode_checks_in_game_before_login(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """API boot in fresh mode probes `ensure_in_game()` first (`0` logins/`0` pages if live) and logs in once if gone."""
    from types import SimpleNamespace

    from bin import game_api as game_api_cli

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    fresh_login_flag_path(sessions_dir, "default").write_text("1\n", encoding="utf-8")
    env_file = _write_env_file(tmp_path / ".env", stay_logged_in=True)
    monkeypatch.setenv("SPACEINVASION_SESSIONS_DIR", str(sessions_dir))

    boot_state: dict[str, Any] = {
        "in_game": True,
        "ensure_calls": 0,
        "login_calls": 0,
        "driver_gets": 0,
    }

    class _BootAttachClient:
        def __enter__(self) -> _BootAttachClient:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def ensure_in_game(self) -> None:
            boot_state["ensure_calls"] += 1
            if not boot_state["in_game"]:
                raise SpaceInvasionAuthError("On portal login form")

    def _fake_login_with_browser(**kwargs: Any) -> Any:
        boot_state["login_calls"] += 1
        assert kwargs.get("fresh_login") is True
        assert kwargs.get("expect_login_form") is True
        assert kwargs.get("require_in_game") is True
        drv = _PortalStubDriver(scenario="login_ok", stay_preselected=True, already_in_game=False)
        res = login_with_browser(
            creds=kwargs["creds"],
            config=BrowserConfig(profile_dir=tmp_path / "prof", timeout=1.0, typing_delay_range=(0.0, 0.0)),
            session_dir=sessions_dir,
            require_in_game=True,
            driver_factory=lambda _c: drv,
            fresh_login=True,
            expect_login_form=True,
        )
        boot_state["driver_gets"] += len(drv.visited_urls)
        boot_state["in_game"] = True
        return res

    monkeypatch.setattr("backend.runtime.bridge._helpers.is_debug_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr("backend.runtime.bridge._helpers.GameBrowserClient.attach", lambda **_kw: _BootAttachClient())
    monkeypatch.setattr("backend.runtime.bridge._helpers.login_with_browser", _fake_login_with_browser)

    # 1. Live in-game tab on both local & remote container hosts: 0 logins and 0 pages loaded.
    for host in ("127.0.0.1", "browser"):
        pages_before = int(PAGE_LEDGER.snapshot()["total"])  # type: ignore[arg-type]
        args = SimpleNamespace(account="default", debug_host=host, debug_port=19222, env_file=env_file)
        ok_boot, exc_boot = game_api_cli._prepare_browser_or_defer(args)
        assert (ok_boot, exc_boot) == (True, None)
        assert boot_state["login_calls"] == 0
        assert boot_state["driver_gets"] == 0
        assert int(PAGE_LEDGER.snapshot()["total"]) == pages_before  # type: ignore[arg-type]
    assert boot_state["ensure_calls"] == 2

    # 2. Wiped browser on login form at API boot -> fallback logs in exactly once with fresh semantics.
    boot_state["in_game"] = False
    args_login = SimpleNamespace(account="default", debug_host="browser", debug_port=19222, env_file=env_file)
    ok_relogin, exc_relogin = game_api_cli._prepare_browser_or_defer(args_login)
    assert (ok_relogin, exc_relogin) == (True, None)
    assert boot_state["ensure_calls"] == 3
    assert boot_state["login_calls"] == 1
    assert boot_state["driver_gets"] >= 1
    assert boot_state["in_game"] is True
    assert not (sessions_dir / "default.json").exists()

    # 3. AntiBot at API boot -> container startup defers in paused state with 0 logins.
    class _BootAntiBotClient(_BootAttachClient):
        def ensure_in_game(self) -> None:
            raise AntiBotChallengeError("Turnstile on boot")

    monkeypatch.setattr("backend.runtime.bridge._helpers.GameBrowserClient.attach", lambda **_kw: _BootAntiBotClient())
    monkeypatch.setattr(game_api_cli, "is_container_runtime", lambda: True)
    monkeypatch.setattr(game_api_cli, "is_debug_port_open", lambda *_a, **_kw: True)
    ok_ab, exc_ab = game_api_cli._prepare_browser_or_defer(args_login)
    assert ok_ab is True
    assert isinstance(exc_ab, AntiBotChallengeError)
    assert boot_state["login_calls"] == 1


def test_first_boot_id_while_not_in_game_triggers_fresh_restart_and_resets_timer(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """First boot_id with empty `last_known_boot_id` probes tab state: logs in/records/resets timer if not in game."""
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    env_file = _write_env_file(tmp_path / ".env", stay_logged_in=True)
    boot_id_path = sessions_dir / ".browser_container_boot_id_default"
    # Note: boot_id_path is intentionally absent at API boot so last_known_boot_id starts "".

    live_state: dict[str, Any] = {"in_game": True, "login_calls": 0}
    monkeypatch.setattr("backend.runtime.bridge._helpers.is_debug_port_open", lambda *_a, **_kw: True)

    class _ProbeClient:
        def __init__(self) -> None:
            self.driver: Any = _PortalStubDriver(scenario="login_ok", already_in_game=True)
            self.current_url = "https://w1-spaceinvasion.bitmeup.com/indexGame.es?sid=bootfirst1"

        def __enter__(self) -> _ProbeClient:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def ensure_in_game(self, priority: str = "normal") -> None:
            _ = priority
            if not live_state["in_game"]:
                raise SpaceInvasionAuthError("On portal login form")

        def read_planets_overview(self, refresh: bool = False, priority: str = "normal") -> GameState:
            _ = (refresh, priority)
            return _sample_state(now_ts=time.time())

        def read_full_snapshot(self, **_kw: object) -> GameState:
            self.ensure_in_game()
            return _sample_state(now_ts=time.time())

    def _fake_login(**kwargs: Any) -> Any:
        live_state["login_calls"] += 1
        drv = _PortalStubDriver(scenario="login_ok", stay_preselected=True, already_in_game=False)
        res = login_with_browser(
            creds=kwargs["creds"],
            config=BrowserConfig(profile_dir=tmp_path / "prof", timeout=1.0, typing_delay_range=(0.0, 0.0)),
            session_dir=sessions_dir,
            require_in_game=True,
            driver_factory=lambda _c: drv,
            fresh_login=True,
            expect_login_form=True,
        )
        live_state["in_game"] = True
        return res

    monkeypatch.setattr("backend.runtime.bridge._helpers.GameBrowserClient.attach", lambda **_kw: _ProbeClient())
    monkeypatch.setattr("backend.runtime.bridge._helpers.login_with_browser", _fake_login)

    bridge = GameApiBridge(
        debug_port=19222,
        env_file=env_file,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        client_factory=lambda _p: _ProbeClient(),  # type: ignore[arg-type]
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
    )
    try:
        bridge.handle_command({"command": "update_config", "config": {"browser_fresh_login_on_restart": True}})
        assert bridge.ctx.browser_restart.last_known_boot_id == ""
        old_anchor = time.time() - 7200.0
        bridge.ctx.browser_restart.last_restart_ts = old_anchor
        bridge.ctx.browser_restart.timer_anchor_ts = old_anchor

        # Subcase A: boot_id appears while already in game -> stamp ID only, zero logins/restarts.
        boot_id_path.write_text("boot-already-in-game\n", encoding="utf-8")
        res_ok = bridge.handle_command({"command": "ensure_session"})
        assert res_ok["ok"] is True
        assert live_state["login_calls"] == 0
        assert bridge.ctx.browser_restart.last_known_boot_id == "boot-already-in-game"
        assert bridge.ctx.browser_restart.timer_anchor_ts == pytest.approx(old_anchor)
        assert bridge.ctx.db is not None
        assert bridge.ctx.db.get_latest_runtime_event(kinds=("browser_restart",)) is None

        # Subcase B (#1444): last_known_boot_id == "", boot_id appears while tab is NOT in game -> restart + event + timer reset!
        bridge.ctx.browser_restart.last_known_boot_id = ""
        live_state["in_game"] = False
        boot_id_path.write_text("boot-recreated-pod\n", encoding="utf-8")
        t_before = time.time()
        res_recreated = bridge.handle_command({"command": "ensure_session"})
        assert res_recreated["ok"] is True
        assert live_state["login_calls"] == 1
        assert bridge.ctx.browser_restart.last_known_boot_id == "boot-recreated-pod"
        assert bridge.ctx.browser_restart.last_restart_ts is not None
        assert bridge.ctx.browser_restart.last_restart_ts >= t_before - 1.0
        assert bridge.ctx.browser_restart.timer_anchor_ts >= t_before - 1.0
        ev = bridge.ctx.db.get_latest_runtime_event(kinds=("browser_restart",))
        assert ev is not None
        assert ev["source"] == "self_restart"
        assert ev["details"]["fresh_login"] is True
        assert isinstance(ev["details"]["login_seconds"], float)

        # Subcase C (#1439 + #1463): mid-session crash (boot_id unchanged) emits session_relogin and preserves restart timers.
        saved_restart_ts = bridge.ctx.browser_restart.last_restart_ts
        saved_anchor_ts = bridge.ctx.browser_restart.timer_anchor_ts
        saved_next_ts = bridge.get_bot_control()["browser_restart"]["next_restart_ts"]
        live_state["in_game"] = False
        snap_res = bridge.handle_command({"command": "plan", "refresh": True})
        assert snap_res["ok"] is True
        assert live_state["login_calls"] == 2
        ev_restart_after = bridge.ctx.db.get_latest_runtime_event(kinds=("browser_restart",))
        assert ev_restart_after is not None and ev_restart_after["id"] == ev["id"]
        ev_crash = bridge.ctx.db.get_latest_runtime_event(kinds=("session_relogin",))
        assert ev_crash is not None
        assert ev_crash["details"]["fresh_login"] is True
        assert ev_crash["details"]["boot_id_unchanged"] is True
        assert isinstance(ev_crash["details"]["login_seconds"], float)
        assert isinstance(ev_crash["details"]["pages_loaded"], int)
        assert isinstance(ev_crash["details"]["seconds_since_prev_login"], float)
        assert bridge.ctx.browser_restart.last_restart_ts == saved_restart_ts
        assert bridge.ctx.browser_restart.timer_anchor_ts == saved_anchor_ts
        assert bridge.get_bot_control()["browser_restart"]["next_restart_ts"] == saved_next_ts

        # Single-attempt protection when mid-session crash login hits 2FA with boot_id unchanged:
        live_state["in_game"] = False
        monkeypatch.setattr(
            "backend.runtime.bridge._helpers.login_with_browser",
            lambda **_kw: (_ for _ in ()).throw(TwoFactorRequiredError("2FA on crash recovery")),
        )
        with pytest.raises(TwoFactorRequiredError):
            bridge.handle_command({"command": "plan", "refresh": True})
        assert live_state["login_calls"] == 2
        assert bridge.ctx.bot_control.get("login_blocked") is True
        assert bridge.ctx.browser_restart.failed_fresh_login_boot_id == "boot-recreated-pod"
        assert bridge.ctx.browser_restart.last_restart_ts == saved_restart_ts
        assert bridge.ctx.browser_restart.timer_anchor_ts == saved_anchor_ts
        assert bridge.get_bot_control()["browser_restart"]["next_restart_ts"] == saved_next_ts
        ev_fail = bridge.ctx.db.get_latest_runtime_event(kinds=("session_relogin",))
        assert ev_fail is not None and ev_fail["details"]["result"] == "failed"
    finally:
        bridge.close()
