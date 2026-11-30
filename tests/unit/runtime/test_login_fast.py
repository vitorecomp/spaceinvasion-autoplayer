"""Hermetic tests for `login-fast`: entrypoint tab reuse and single-driver frame verification."""

from __future__ import annotations

from collections.abc import Generator
import json
from pathlib import Path
import time
from typing import Any

import pytest
from selenium.common.exceptions import NoSuchElementException
from selenium.webdriver.common.by import By

from backend.core.browser_restart import RESULT_FAILED, RESULT_RESTARTED
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._helpers import clear_entered_portal_universes
from backend.runtime.bridge.browser_restart import execute_browser_restart
from backend.session.auth import AntiBotChallengeError, Credentials
from backend.session.browser import BrowserConfig, login_with_browser
from backend.session.limiter import PageViewLimiter


@pytest.fixture(autouse=True)
def _isolate_entered_portal_universes() -> Generator[None, None, None]:
    clear_entered_portal_universes()
    try:
        yield
    finally:
        clear_entered_portal_universes()


_LOGIN_HTML = (
    '<html><head><title>BitMeUp</title></head><body><form id="bitmeup-login">'
    '<input id="bitmeup.login.email"><input id="bitmeup.login.password">'
    '<input id="slideLoggedIn" type="checkbox"><button class="loginbutton">Login</button>'
    "</form></body></html>"
)
_PORTAL_HTML = (
    '<html><head><title>SpaceInvasion Portal</title></head><body><div id="sip-tab-universe">ok</div>'
    '<script>SI_TPL.startPortal={SID:"sid=s1",instances:[{id:46,si2:false,name:"Sirius",descr:"E",'
    'acc:{title:"Sirius"},speed:1.5,flightSpeed:2}],campaign:{available:false}};</script></body></html>'
)
_PLANETS_JSON = json.dumps(
    {
        "active": 101,
        "planets": [
            {
                "id": 101,
                "name": "Home",
                "coords": "02:380:01",
                "type": "normal",
                "res": [20000, 20000, 20000, 20000],
                "energy": [800, 300],
                "temp": 15,
                "fields": [50, 250],
                "storage": [100000, 100000, 100000, 100000],
                "ships": {},
            }
        ],
    }
)
_GAME_HTML = (
    "<html><head><title>SpaceInvasion</title></head><body>"
    '<iframe id="F_planets" src="indexInternal.es?page=internalPlanetsOverview"></iframe>'
    '<iframe id="F_Hauptframe" src="indexInternal.es?page=internalHome"></iframe>'
    '<iframe id="F_Navi" src="indexInternal.es?page=internalNavi"></iframe>'
    "</body></html>"
)


class _El:
    def __init__(self, *, selected: bool = False, text_content: str = "") -> None:
        self.selected = selected
        self.clicked = False
        self.text_content = text_content
        self.text = ""

    def is_displayed(self) -> bool:
        return True

    def is_selected(self) -> bool:
        return self.selected

    def click(self) -> None:
        self.clicked = True
        self.selected = not self.selected

    def clear(self) -> None:
        return None

    def send_keys(self, *_vals: object) -> None:
        return None

    def get_attribute(self, name: str) -> str:
        if name == "textContent":
            return self.text_content
        if name == "src":
            return "indexInternal.es?page=internalPlanetsOverview"
        return ""


class _SwitchTo:
    def __init__(self, drv: _StubGameDriver) -> None:
        self._drv = drv

    def default_content(self) -> None:
        self._drv.cur_frame = None

    def frame(self, frame_ref: object) -> None:
        if frame_ref is self._drv.frame_els.get("F_planets"):
            self._drv.cur_frame = "F_planets"
        elif frame_ref is self._drv.frame_els.get("F_Hauptframe"):
            self._drv.cur_frame = "F_Hauptframe"
        elif frame_ref is self._drv.frame_els.get("F_Navi"):
            self._drv.cur_frame = "F_Navi"
        else:
            self._drv.cur_frame = str(frame_ref)

    def window(self, handle: str) -> None:
        self._drv.current_window_handle = handle

    def new_window(self, _kind: str) -> None:
        self._drv.window_handles.append("tab-new")
        self._drv.current_window_handle = "tab-new"
        self._drv.tab_urls["tab-new"] = "about:blank"


class _ServiceStub:
    def __init__(self) -> None:
        self.stopped = 0

    def stop(self) -> None:
        self.stopped += 1


class _StubGameDriver:
    def __init__(self, *, mode: str = "entrypoint_login_form") -> None:
        self.mode = mode
        self.visited_urls: list[str] = []
        self.cur_frame: str | None = None
        self.window_handles = ["tab-0"]
        self.current_window_handle = "tab-0"
        self.tab_urls: dict[str, str] = {}
        self.service = _ServiceStub()
        self.switch_to = _SwitchTo(self)
        self.frame_els: dict[str, _El] = {}
        self.elements: dict[tuple[str, str], _El] = {}
        self.submitted_stay: bool | None = None
        self.page_source = ""
        self.title = ""
        if mode == "entrypoint_login_form":
            self.tab_urls["tab-0"] = "https://spaceinvasion.bitmeup.com/?locale=en"
            self.page_source = _LOGIN_HTML
            self.title = "BitMeUp"
            self._wire_login_dom()
        elif mode == "entrypoint_antibot":
            self.tab_urls["tab-0"] = "https://spaceinvasion.bitmeup.com/?locale=en"
            self.page_source = '<div class="cf-turnstile">Verify</div>'
            self.title = "Security Check"
        elif mode == "in_game":
            self._enter_game_state()
        else:
            self.tab_urls["tab-0"] = "about:blank"

    @property
    def current_url(self) -> str:
        return self.tab_urls.get(self.current_window_handle, "")

    @current_url.setter
    def current_url(self, val: str) -> None:
        self.tab_urls[self.current_window_handle] = val

    def _wire_login_dom(self) -> None:
        stay = _El(selected=True)
        btn = _El()

        def _submit() -> None:
            btn.clicked = True
            self.submitted_stay = stay.is_selected()
            self.current_url = "https://spaceinvasion.bitmeup.com/?sid=s1"
            self.page_source = _PORTAL_HTML
            self.title = "SpaceInvasion Portal"
            self.frame_els = {}
            self.elements = {(By.ID, "sip-tab-universe"): _El()}

        btn.click = _submit  # type: ignore[method-assign]
        self.elements = {
            (By.ID, "bitmeup.login.email"): _El(),
            (By.ID, "bitmeup.login.password"): _El(),
            (By.ID, "slideLoggedIn"): stay,
            (By.CSS_SELECTOR, ".loginbutton"): btn,
        }

    def _enter_game_state(self) -> None:
        self.tab_urls[self.current_window_handle] = "https://w1-spaceinvasion.bitmeup.com/indexGame.es?sid=s1"
        self.page_source = _GAME_HTML
        self.title = "SpaceInvasion"
        self.frame_els = {
            "F_planets": _El(),
            "F_Hauptframe": _El(),
            "F_Navi": _El(),
        }
        self.elements = {
            (By.ID, "F_planets"): self.frame_els["F_planets"],
            (By.ID, "F_Hauptframe"): self.frame_els["F_Hauptframe"],
            (By.ID, "F_Navi"): self.frame_els["F_Navi"],
            (By.ID, "json-container"): _El(text_content=_PLANETS_JSON),
        }

    def get(self, url: str) -> None:
        self.visited_urls.append(url)
        if "action=externalLogin" in url:
            self._enter_game_state()
        elif "spaceinvasion.bitmeup.com" in url:
            self.current_url = url
            self.page_source = _LOGIN_HTML
            self.title = "BitMeUp"
            self._wire_login_dom()

    def find_element(self, by: str, val: str) -> _El:
        if self.cur_frame == "F_planets" and val == "json-container":
            if (by, val) in self.elements:
                return self.elements[(by, val)]
            raise NoSuchElementException(val)
        if self.cur_frame is not None and val == "json-container":
            raise NoSuchElementException(val)
        if (by, val) not in self.elements:
            raise NoSuchElementException(val)
        return self.elements[(by, val)]

    def execute_script(self, script: str, *_args: object) -> Any:
        if "location.href" in script and self.cur_frame == "F_planets":
            return "indexInternal.es?page=internalPlanetsOverview"
        if "startPortal" in script and "SI_TPL.startPortal" in self.page_source:
            return {"sid": "s1", "instances": [{"id": 46, "name": "Sirius", "acc": {"title": "Sirius"}}]}
        if "SI_TPL" in script:
            return "SI_TPL.startPortal" in self.page_source or "F_Hauptframe" in self.page_source
        return False

    def execute_cdp_cmd(self, _cmd: str, _params: dict[str, object]) -> dict[str, object]:
        return {}

    def set_page_load_timeout(self, _t: float) -> None:
        return None

    def get_cookies(self) -> list[dict[str, object]]:
        return [{"name": "PHPSESSID", "value": "sess", "domain": ".bitmeup.com", "path": "/"}]

    def quit(self) -> None:
        return None


def test_entrypoint_tab_reused_when_login_form_visible_and_antibot_checked_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Attached fresh-login reuses the entrypoint landing tab once anti-bot clears, skipping duplicate `get()`."""
    creds = Credentials(email="pilot@example.com", password="secret", universe="Sirius", stay_logged_in=True)
    cfg = BrowserConfig(
        profile_dir=tmp_path / "profile",
        debug_port=19222,
        attach=True,
        detach=True,
        timeout=2.0,
        typing_delay_range=(0.0, 0.0),
    )

    drv_ready = _StubGameDriver(mode="entrypoint_login_form")
    monkeypatch.setattr("backend.session.browser.open_browser_session", lambda _c: (drv_ready, None, True))
    res = login_with_browser(
        creds=creds,
        config=cfg,
        session_dir=tmp_path / "sessions",
        require_in_game=True,
        fresh_login=True,
        expect_login_form=True,
    )
    assert res.entered_universe == "Sirius"
    assert res.already_logged_in is False
    assert drv_ready.submitted_stay is False
    assert drv_ready.visited_urls == ["https://spaceinvasion.bitmeup.com/?action=externalLogin&instance=46&sid=s1"]
    assert drv_ready.service.stopped == 1

    # Anti-bot gate already visible on entrypoint tab must raise immediately before any navigation/typing.
    drv_ab = _StubGameDriver(mode="entrypoint_antibot")
    monkeypatch.setattr("backend.session.browser.open_browser_session", lambda _c: (drv_ab, None, True))
    gate_prompts: list[str] = []
    with pytest.raises(AntiBotChallengeError):
        login_with_browser(
            creds=creds,
            config=BrowserConfig(
                profile_dir=tmp_path / "profile2",
                headless=False,
                debug_port=19222,
                attach=True,
                detach=True,
                timeout=2.0,
                typing_delay_range=(0.0, 0.0),
            ),
            session_dir=tmp_path / "sessions",
            wait_for_manual_gate=gate_prompts.append,
            fresh_login=True,
            expect_login_form=True,
        )
    assert drv_ab.visited_urls == []
    assert gate_prompts == []

    # Tab not yet on landing host (e.g. about:blank) still falls back cleanly to driver.get(landing_url).
    drv_blank = _StubGameDriver(mode="blank")
    monkeypatch.setattr("backend.session.browser.open_browser_session", lambda _c: (drv_blank, None, True))
    res_blank = login_with_browser(
        creds=creds,
        config=cfg,
        session_dir=tmp_path / "sessions",
        require_in_game=True,
        fresh_login=True,
        expect_login_form=True,
    )
    assert res_blank.entered_universe == "Sirius"
    assert drv_blank.visited_urls[0] == "https://spaceinvasion.bitmeup.com/?locale=en"
    assert len(drv_blank.visited_urls) == 2


def test_restart_and_self_restart_verify_frames_on_single_attached_driver_without_second_chromedriver(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restart & self-restart verify game frames/planets on the already-attached recovery driver (1 attach, not 2)."""
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    boot_id_path = sessions_dir / ".browser_container_boot_id_default"
    boot_id_path.write_text("boot-1\n", encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text(
        "SPACEINVASION_EMAIL=pilot@example.com\nSPACEINVASION_PASSWORD=secret\n"
        "SPACEINVASION_UNIVERSE=Sirius\nSPACEINVASION_STAY_LOGGED_IN=1\n",
        encoding="utf-8",
    )

    state_flags: dict[str, Any] = {"attach_calls": 0, "fresh_login_phase": True}
    drivers_created: list[_StubGameDriver] = []

    def _fake_attach(port: int = 19222, timeout: float = 20.0, host: str = "127.0.0.1") -> _StubGameDriver:
        _ = (port, timeout, host)
        state_flags["attach_calls"] += 1
        if state_flags["attach_calls"] == 1:
            drv = _StubGameDriver(mode="in_game")
        else:
            drv = _StubGameDriver(mode="entrypoint_login_form" if state_flags["fresh_login_phase"] else "in_game")
        drivers_created.append(drv)
        return drv

    monkeypatch.setattr("backend.session.browser.is_debug_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr("backend.runtime.bridge._helpers.is_debug_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr("backend.session.client.client.is_debug_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr("backend.session.browser.attach_chrome_driver", _fake_attach)
    monkeypatch.setattr("backend.session.client.client.attach_chrome_driver", _fake_attach)

    bridge = GameApiBridge(
        debug_port=19222,
        env_file=env_file,
        db_path=pg_dsn,
        db_backend="postgres",
        sessions_dir=sessions_dir,
        account="default",
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
    )
    try:
        bridge.handle_command({"command": "update_config", "config": {"browser_fresh_login_on_restart": True}})
        bridge.ctx.is_browser_port_open = lambda: True  # type: ignore[method-assign]
        now = time.time()
        bridge.ctx.browser_restart.boot_ts = now - 3600.0
        ws_cur = ["ws://before"]

        def _cdp_close_bounce() -> None:
            ws_cur[0] = "ws://after-restart"
            (sessions_dir / ".browser_restart_default.req").unlink(missing_ok=True)
            boot_id_path.write_text("boot-2\n", encoding="utf-8")

        # Pre-seed pooled driver before restart (mimics normal operation) -> 1 attach for pre-close.
        with bridge.ctx.client_factory(19222) as pre_client:
            pre_client.ensure_in_game()
            orig_cdp = pre_client.driver.execute_cdp_cmd  # type: ignore[attr-defined]
            pre_client.driver.execute_cdp_cmd = (  # type: ignore[attr-defined]
                lambda cmd, params: (_cdp_close_bounce(), orig_cdp(cmd, params))[1]
            )
        assert state_flags["attach_calls"] == 1

        attaches_before_restart = state_flags["attach_calls"]
        res = execute_browser_restart(
            bridge.ctx,
            bridge.state_cache,
            bridge.lifecycle,
            reason="manual",
            dry_run=False,
            wait_timeout_s=5.0,
            poll_s=0.01,
            sleep_fn=lambda _s: None,
            version_fn=lambda _p, _h: {"webSocketDebuggerUrl": ws_cur[0]},
            now_ts=now,
        )
        assert res["ok"] is True, res
        assert res["executed"] is True, res
        assert res["result"] == RESULT_RESTARTED
        assert res["fresh_login"] is True
        # Exactly ONE attach after container reopen (reused entrypoint tab + verified frames before detach!).
        assert state_flags["attach_calls"] - attaches_before_restart == 1
        assert drivers_created[-1].visited_urls == [
            "https://spaceinvasion.bitmeup.com/?action=externalLogin&instance=46&sid=s1"
        ]
        assert bridge.ctx.last_state is not None and bridge.ctx.last_state.planets[0].planet_id == 101
        assert bridge.ctx.browser_restart.last_known_boot_id == "boot-2"

        # Self-restart path (`ensure_session` after external container boot_id change) also uses 1 attach.
        attaches_before_self = state_flags["attach_calls"]
        boot_id_path.write_text("boot-3\n", encoding="utf-8")
        res_self = bridge.handle_command({"command": "ensure_session"})
        assert res_self["ok"] is True
        assert state_flags["attach_calls"] - attaches_before_self == 1
        assert bridge.ctx.browser_restart.last_known_boot_id == "boot-3"

        # Non-fresh restart path where browser is already in game also verifies frames on 1 attach cleanly.
        bridge.handle_command({"command": "update_config", "config": {"browser_fresh_login_on_restart": False}})
        state_flags["fresh_login_phase"] = False
        with bridge.ctx.client_factory(19222) as c2:
            c2.driver.execute_cdp_cmd = (  # type: ignore[attr-defined]
                lambda cmd, params: boot_id_path.write_text("boot-4\n", encoding="utf-8") or {}
            )
        attaches_before_warm = state_flags["attach_calls"]
        res_warm = execute_browser_restart(
            bridge.ctx,
            bridge.state_cache,
            bridge.lifecycle,
            reason="manual",
            dry_run=False,
            wait_timeout_s=5.0,
            poll_s=0.01,
            sleep_fn=lambda _s: None,
            version_fn=lambda _p, _h: {"webSocketDebuggerUrl": "ws://warm"},
            now_ts=time.time() + 1000.0,
        )
        assert res_warm["ok"] is True, res_warm
        assert res_warm["executed"] is True, res_warm
        assert state_flags["attach_calls"] - attaches_before_warm == 1
        assert bridge.ctx.browser_restart.last_known_boot_id == "boot-4"

        # Frame verification failure on the single attached driver fails restart & latches login gate (still 1 attach).
        def _bad_attach(port: int = 19222, timeout: float = 20.0, host: str = "127.0.0.1") -> _StubGameDriver:
            _ = (port, timeout, host)
            state_flags["attach_calls"] += 1
            drv = _StubGameDriver(mode="entrypoint_login_form")
            orig_enter = drv._enter_game_state

            def _enter_missing_planets() -> None:
                orig_enter()
                drv.elements.pop((By.ID, "json-container"), None)

            drv._enter_game_state = _enter_missing_planets  # type: ignore[method-assign]
            return drv

        bridge.handle_command({"command": "update_config", "config": {"browser_fresh_login_on_restart": True}})
        with bridge.ctx.client_factory(19222) as c3:
            c3.driver.execute_cdp_cmd = (  # type: ignore[attr-defined]
                lambda cmd, params: boot_id_path.write_text("boot-5\n", encoding="utf-8") or {}
            )
        monkeypatch.setattr("backend.session.browser.attach_chrome_driver", _bad_attach)
        monkeypatch.setattr("backend.session.client.client.attach_chrome_driver", _bad_attach)
        attaches_before_fail = state_flags["attach_calls"]
        res_fail = execute_browser_restart(
            bridge.ctx,
            bridge.state_cache,
            bridge.lifecycle,
            reason="manual",
            dry_run=False,
            wait_timeout_s=5.0,
            poll_s=0.01,
            sleep_fn=lambda _s: None,
            version_fn=lambda _p, _h: {"webSocketDebuggerUrl": "ws://fail"},
            now_ts=time.time() + 2000.0,
        )
        assert res_fail["ok"] is False
        assert res_fail["result"] == RESULT_FAILED
        assert bridge.ctx.bot_control.get("login_blocked") is True
        assert state_flags["attach_calls"] - attaches_before_fail == 1
    finally:
        bridge.close()
