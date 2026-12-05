"""Hermetic & real-Chrome tests for bounded CAPTCHA/2FA-safe stuck-login/portal refresh recovery."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
from pathlib import Path
import shutil
import threading
from typing import Any

import pytest
from selenium.common.exceptions import NoSuchElementException, StaleElementReferenceException, WebDriverException
from selenium.webdriver.common.by import By

from backend.session._browser_login_refresh import (
    MAX_STUCK_LOGIN_REFRESHES,
    assert_no_login_blocker,
    enter_universe_with_refresh,
    extract_portal_universes_with_refresh,
    fill_and_submit_login_form,
    is_clean_login_form_visible,
    read_visible_login_error,
    reload_stuck_login_page,
    submit_login_and_wait_with_refresh,
    wait_for_landing_ready_with_refresh,
)
from backend.session._browser_portal_dom import PORTAL_DOM_PROBE_JS
from backend.session._browser_tabs import element_if_visible, is_in_game_tab
from backend.session.auth import (
    AntiBotChallengeError,
    Credentials,
    LoginRejectedError,
    SpaceInvasionAuthError,
    TwoFactorRequiredError,
    UniverseOption,
)
from backend.session.browser import BrowserConfig, login_with_browser

_STALE_SID = "SECRET_STALE_SID_111999"
_FRESH_SID = "SECRET_FRESH_SID_222888"
_LANDING_URL = "https://spaceinvasion.bitmeup.com/"


def _portal_html(sid: str, *, include_instances: bool = True) -> str:
    instances = (
        '[{id:31,si2:false,name:"RETRO",descr:"Classic",acc:{title:"RETRO"},speed:1,flightSpeed:1},'
        '{id:46,si2:false,name:"Sirius",descr:"Endless",acc:{title:"Sirius"},speed:1.5,flightSpeed:2}]'
        if include_instances
        else "[]"
    )
    return (
        "<!DOCTYPE html><html><head><title>SpaceInvasion Portal</title></head><body>"
        '<div id="sip-tab-universe">UNIVERSE SELECTION</div>'
        f"<script>SI_TPL.startPortal={{SID:'sid={sid}',instances:{instances},campaign:{{available:false}}}};</script>"
        "</body></html>"
    )


_SPINNER_HTML = '<!DOCTYPE html><html><body><div class="loading-spinner">Loading...</div></body></html>'
_LOGIN_HTML = '<!DOCTYPE html><html><body><div id="bitmeup-login">Sign in</div></body></html>'
_GAME_HTML = '<!DOCTYPE html><html><body><iframe id="F_Hauptframe"></iframe></body></html>'
_CAPTCHA_HTML = '<!DOCTYPE html><html><body><div class="cf-turnstile">Verify you are human</div></body></html>'


class _FakeEl:
    def __init__(
        self,
        *,
        tag: str = "div",
        el_id: str = "",
        cls: str = "",
        text: str = "",
        displayed: bool = True,
        selected: bool = True,
        on_click: Any = None,
    ) -> None:
        self.tag_name = tag
        self._id = el_id
        self._cls = cls
        self.text = text
        self._displayed = displayed
        self._selected = selected
        self._on_click = on_click
        self.typed: list[str] = []
        self.clicks = 0

    def is_displayed(self) -> bool:
        return self._displayed

    def is_selected(self) -> bool:
        return self._selected

    def get_attribute(self, name: str) -> str:
        return {"id": self._id, "class": self._cls, "href": "", "onclick": "", "title": "", "aria-label": ""}.get(
            name, ""
        )

    def clear(self) -> None:
        self.typed.clear()

    def send_keys(self, val: str) -> None:
        self.typed.append(val)

    def click(self) -> None:
        self.clicks += 1
        if callable(self._on_click):
            self._on_click()


class _FakeSwitchTo:
    def __init__(self, drv: _StuckLoginFakeDriver) -> None:
        self._drv = drv

    def default_content(self) -> None:
        return None

    def frame(self, _ref: object) -> None:
        return None

    def window(self, handle: str) -> None:
        self._drv.current_window_handle = handle


class _StuckLoginFakeDriver:
    """Configurable hermetic fake WebDriver modeling stuck login/portal screens and refresh recovery."""

    def __init__(
        self,
        *,
        scenario: str,
        initial_url: str = _LANDING_URL,
        fail_refresh: bool = False,
    ) -> None:
        self.scenario = scenario
        self.fail_refresh = fail_refresh
        self.current_url = initial_url
        self.page_source = _SPINNER_HTML
        self.title = "SpaceInvasion"
        self.elements: dict[tuple[str, str], _FakeEl] = {}
        self.window_handles = ["tab-1"]
        self.current_window_handle = "tab-1"
        self.switch_to = _FakeSwitchTo(self)
        self.refresh_calls = 0
        self.get_calls: list[str] = []
        self.window_stop_calls = 0
        self.login_submissions = 0
        self.play_clicks = 0
        self.delete_cookies_calls = 0
        self.stay_uncheck_clicks = 0
        self.play_visible = False
        self.play_el = _FakeEl(tag="div", cls="sip-playbig", text="play", on_click=self._enter_game)
        self._apply_initial_state()

    def _enter_game(self) -> None:
        self.play_clicks += 1
        self.current_url = f"https://uni31.spaceinvasion.bitmeup.com/indexGame.es?sid={_FRESH_SID}"
        self.page_source = _GAME_HTML
        self.elements = {(By.ID, "F_Hauptframe"): _FakeEl(tag="iframe", el_id="F_Hauptframe")}
        self.play_visible = False

    def _set_spinner(self, url: str | None = None) -> None:
        if url is not None:
            self.current_url = url
        self.page_source = _SPINNER_HTML
        self.elements = {}
        self.play_visible = False

    def _set_login_form(self, url: str = _LANDING_URL) -> None:
        self.current_url = url
        self.page_source = _LOGIN_HTML
        email = _FakeEl(tag="input", el_id="bitmeup.login.email")
        pwd = _FakeEl(tag="input", el_id="bitmeup.login.password")
        stay = _FakeEl(
            tag="input",
            el_id="slideLoggedIn",
            selected=True,
            on_click=lambda: setattr(self, "stay_uncheck_clicks", self.stay_uncheck_clicks + 1),
        )
        submit = _FakeEl(tag="button", cls="loginbutton", on_click=self._on_submit)
        self.elements = {
            (By.ID, "bitmeup.login.email"): email,
            (By.ID, "bitmeup.login.password"): pwd,
            (By.ID, "slideLoggedIn"): stay,
            (By.CSS_SELECTOR, ".loginbutton"): submit,
        }
        self.play_visible = False

    def _set_portal(self, sid: str, *, include_instances: bool = True, play_visible: bool = False) -> None:
        self.current_url = f"https://spaceinvasion.bitmeup.com/?sid={sid}"
        self.page_source = _portal_html(sid, include_instances=include_instances)
        self.elements = {(By.ID, "sip-tab-universe"): _FakeEl(tag="div", el_id="sip-tab-universe")}
        self.play_visible = play_visible

    def _set_blocker(self, kind: str) -> None:
        if kind == "captcha":
            self.page_source = _CAPTCHA_HTML
            self.elements = {}
        elif kind == "2fa":
            self.page_source = '<!DOCTYPE html><html><body><input id="2fa-bitmeup-code"></body></html>'
            self.elements = {(By.ID, "2fa-bitmeup-code"): _FakeEl(tag="input", el_id="2fa-bitmeup-code")}
        elif kind == "login_error":
            self.page_source = (
                '<!DOCTYPE html><html><body><div id="form.error.login">Invalid credentials</div></body></html>'
            )
            self.elements = {
                (By.ID, "form.error.login"): _FakeEl(tag="div", el_id="form.error.login", text="Invalid credentials")
            }
        self.play_visible = False

    def _apply_initial_state(self) -> None:
        if self.scenario in ("landing_stuck_then_login", "always_stuck_landing", "refresh_error_fallback"):
            self._set_spinner()
        elif self.scenario in (
            "post_submit_stuck_then_portal",
            "post_submit_stuck_then_form_then_portal",
            "post_submit_stuck_form_repeats",
        ):
            self._set_login_form()
        elif self.scenario in ("portal_overlay_then_play", "portal_always_stuck", "portal_refresh_to_login"):
            self._set_portal(_STALE_SID, include_instances=True, play_visible=False)
        elif self.scenario == "empty_universes_then_retro":
            self._set_portal(_STALE_SID, include_instances=False, play_visible=False)
        elif self.scenario.startswith("blocker_"):
            self._set_blocker(self.scenario.removeprefix("blocker_"))

    def _on_submit(self) -> None:
        self.login_submissions += 1
        if self.scenario == "landing_stuck_then_login":
            self._set_portal(_FRESH_SID, include_instances=True, play_visible=True)
        elif self.scenario == "post_submit_stuck_then_portal":
            self._set_spinner()
        elif self.scenario == "post_submit_stuck_then_form_then_portal":
            if self.login_submissions == 1:
                self._set_spinner()
            else:
                self._set_portal(_FRESH_SID, include_instances=True, play_visible=True)
        elif self.scenario == "post_submit_stuck_form_repeats":
            self._set_spinner()

    def delete_all_cookies(self) -> None:
        self.delete_cookies_calls += 1

    def get_cookies(self) -> list[dict[str, object]]:
        return [{"name": "PHPSESSID", "value": "sess", "domain": "spaceinvasion.bitmeup.com", "path": "/"}]

    def get(self, url: str) -> None:
        self.get_calls.append(url)
        if "action=externalLogin" in url:
            if self.scenario in (
                "landing_stuck_then_login",
                "post_submit_stuck_then_portal",
                "post_submit_stuck_then_form_then_portal",
                "empty_universes_then_retro",
            ):
                self._enter_game()
            else:
                # Simulate BitMeUp portal bounce staying on portal page without game entry.
                self.current_url = f"https://spaceinvasion.bitmeup.com/?sid={_STALE_SID}"
            return
        if self.scenario == "refresh_error_fallback" and len(self.get_calls) >= 1 and self.refresh_calls >= 1:
            self._set_login_form(url)
            return
        if self.scenario == "landing_stuck_then_login" and self.refresh_calls == 0:
            self._set_spinner(url)
            return
        self.current_url = url

    def refresh(self) -> None:
        self.refresh_calls += 1
        if self.fail_refresh:
            raise WebDriverException(f"renderer hung at sid={_STALE_SID}")
        if self.scenario == "landing_stuck_then_login":
            self._set_login_form()
        elif self.scenario == "post_submit_stuck_then_portal":
            self._set_portal(_FRESH_SID, include_instances=True, play_visible=True)
        elif self.scenario == "post_submit_stuck_then_form_then_portal":
            self._set_login_form()
        elif self.scenario == "post_submit_stuck_form_repeats":
            self._set_login_form()
        elif self.scenario == "portal_overlay_then_play":
            self._set_portal(_FRESH_SID, include_instances=True, play_visible=True)
        elif self.scenario == "portal_refresh_to_login":
            self._set_login_form()
        elif self.scenario == "empty_universes_then_retro":
            self._set_portal(_FRESH_SID, include_instances=True, play_visible=True)

    def find_element(self, by: str, value: str) -> _FakeEl:
        if (by, value) in self.elements:
            return self.elements[(by, value)]
        raise NoSuchElementException(f"Missing {(by, value)}")

    def execute_script(self, script: str, *args: object) -> object:
        if "window.stop()" in script:
            self.window_stop_calls += 1
            return None
        if script == PORTAL_DOM_PROBE_JS:
            mode = str(args[0]) if args else ""
            if mode == "find_play" and self.play_visible:
                return {
                    "el": self.play_el,
                    "reason": "play_unique",
                    "tag": "div",
                    "id": "",
                    "cls": "sip-playbig",
                    "text": "play",
                    "href": "",
                }
            return {"el": None, "reason": "no_play_match" if mode == "find_play" else "no_universe_card"}
        if "startPortal" in script:
            if "instances" in script:
                if "instances:[]" in self.page_source or "SI_TPL.startPortal" not in self.page_source:
                    return None
                sid = _FRESH_SID if _FRESH_SID in self.page_source else _STALE_SID
                return {
                    "sid": f"sid={sid}",
                    "instances": [
                        {"id": 31, "si2": False, "name": "RETRO", "acc": {"title": "RETRO"}},
                        {"id": 46, "si2": False, "name": "Sirius", "acc": {"title": "Sirius"}},
                    ],
                }
            return "SI_TPL.startPortal" in self.page_source
        if "scrollIntoView" in script:
            return None
        return False


def _creds() -> Credentials:
    return Credentials(email="pilot@example.com", password="secret", universe="RETRO")


def _cfg(tmp_path: Path, *, timeout: float = 0.25) -> BrowserConfig:
    return BrowserConfig(profile_dir=tmp_path / "prof", headless=True, timeout=timeout, typing_delay_range=(0.0, 0.0))


def test_landing_stuck_spinner_refreshes_and_logs_in_for_normal_and_fresh_login(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Stuck loading spinner on landing recovers via 1 bounded refresh (for both normal and `fresh_login=True`)."""
    caplog.set_level(logging.WARNING)
    for fresh in (False, True):
        drv = _StuckLoginFakeDriver(scenario="landing_stuck_then_login")
        res = login_with_browser(
            creds=_creds(),
            config=_cfg(tmp_path),
            session_dir=tmp_path / "sessions",
            enter_universe="RETRO",
            require_in_game=True,
            fresh_login=fresh,
            driver_factory=lambda _c, d=drv: d,
        )
        assert res.entered_universe == "RETRO"
        assert drv.refresh_calls == 1
        assert drv.window_stop_calls >= 1
        assert drv.login_submissions == 1
        if fresh:
            assert res.cookie_names == ()
            assert drv.stay_uncheck_clicks == 1
        else:
            assert drv.stay_uncheck_clicks == 0
    assert "landing_ready" in caplog.text
    assert "refresh 1/2" in caplog.text
    assert _STALE_SID not in caplog.text and _FRESH_SID not in caplog.text


def test_post_submit_stuck_spinner_recovers_via_portal_or_single_resubmit_and_caps_resubmits(tmp_path: Path) -> None:
    """Post-submit stall refreshes cleanly: 0 re-submits if already authed, <=1 re-submit if login form returns."""
    # (a) Refresh lands directly on authenticated portal -> 0 re-submits.
    drv_authed = _StuckLoginFakeDriver(scenario="post_submit_stuck_then_portal")
    res_authed = login_with_browser(
        creds=_creds(),
        config=_cfg(tmp_path),
        session_dir=tmp_path / "s1",
        enter_universe="RETRO",
        require_in_game=True,
        driver_factory=lambda _c: drv_authed,
    )
    assert res_authed.entered_universe == "RETRO"
    assert drv_authed.refresh_calls == 1
    assert drv_authed.login_submissions == 1

    # (b) Refresh returns clean login form -> re-submits once -> enters RETRO cleanly.
    drv_resub = _StuckLoginFakeDriver(scenario="post_submit_stuck_then_form_then_portal")
    res_resub = login_with_browser(
        creds=_creds(),
        config=_cfg(tmp_path),
        session_dir=tmp_path / "s2",
        enter_universe="RETRO",
        require_in_game=True,
        driver_factory=lambda _c: drv_resub,
    )
    assert res_resub.entered_universe == "RETRO"
    assert drv_resub.refresh_calls == 1
    assert drv_resub.login_submissions == 2

    # (c) Clean login form reappears a second time after refresh -> hard stop without a 3rd submit!
    drv_repeat = _StuckLoginFakeDriver(scenario="post_submit_stuck_form_repeats")
    with pytest.raises(SpaceInvasionAuthError, match="reappeared"):
        login_with_browser(
            creds=_creds(),
            config=_cfg(tmp_path),
            session_dir=tmp_path / "s3",
            enter_universe="RETRO",
            require_in_game=True,
            driver_factory=lambda _c: drv_repeat,
        )
    assert drv_repeat.login_submissions == 2
    assert drv_repeat.refresh_calls == 2


def test_portal_overlay_stuck_refreshes_reextracts_sid_and_clicks_sip_playbig(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Stuck portal SPA (`no_play_match`) refreshes, re-extracts fresh `sid=`, clicks `.sip-playbig`, and enters."""
    caplog.set_level(logging.WARNING)
    drv = _StuckLoginFakeDriver(scenario="portal_overlay_then_play")
    stale_retro = UniverseOption(
        label="RETRO",
        url=f"https://spaceinvasion.bitmeup.com/?action=externalLogin&instance=31&sid={_STALE_SID}",
        universe_id=31,
        has_account=True,
    )
    entered, updated = enter_universe_with_refresh(
        drv,
        stale_retro,
        _cfg(tmp_path),
        None,
        landing_url=_LANDING_URL,
        target_uni="RETRO",
        sibling_labels=("Sirius",),
    )
    assert entered is True
    assert drv.refresh_calls == 1
    assert drv.play_clicks == 1
    assert _FRESH_SID in updated.url
    assert "indexgame.es" in drv.current_url.lower()
    assert "portal_universe_entry" in caplog.text
    assert _STALE_SID not in caplog.text and _FRESH_SID not in caplog.text


def test_empty_universes_on_stuck_portal_refreshes_once_and_enters_game(tmp_path: Path) -> None:
    """Empty portal universes on `require_in_game=True` trigger 1 refresh, extract RETRO, and enter game."""
    drv = _StuckLoginFakeDriver(scenario="empty_universes_then_retro")
    res = login_with_browser(
        creds=_creds(),
        config=_cfg(tmp_path),
        session_dir=tmp_path / "s_empty",
        enter_universe="RETRO",
        require_in_game=True,
        driver_factory=lambda _c: drv,
    )
    assert res.entered_universe == "RETRO"
    assert drv.refresh_calls == 1

    # Portal-only (`require_in_game=False`) and clean login form never trigger an unnecessary refresh.
    drv_no_req = _StuckLoginFakeDriver(scenario="empty_universes_then_retro")
    assert extract_portal_universes_with_refresh(drv_no_req, _cfg(tmp_path), None, require_in_game=False) == ()
    assert drv_no_req.refresh_calls == 0

    drv_form = _StuckLoginFakeDriver(scenario="post_submit_stuck_then_portal")
    assert is_clean_login_form_visible(drv_form) is True
    assert extract_portal_universes_with_refresh(drv_form, _cfg(tmp_path), None, require_in_game=True) == ()
    assert drv_form.refresh_calls == 0


@pytest.mark.parametrize(
    ("blocker", "exc_cls"),
    [
        ("captcha", AntiBotChallengeError),
        ("2fa", TwoFactorRequiredError),
        ("login_error", LoginRejectedError),
    ],
)
def test_blockers_never_trigger_refresh_across_all_login_and_portal_stages(
    tmp_path: Path, blocker: str, exc_cls: type[Exception]
) -> None:
    """CAPTCHA/Turnstile, 2FA prompt, and `#form.error.login` MUST perform 0 refreshes across every stage."""
    cfg = _cfg(tmp_path, timeout=0.2)
    retro = UniverseOption(
        label="RETRO", url=f"{_LANDING_URL}?action=externalLogin&instance=31", universe_id=31, has_account=True
    )

    # 1. Direct blocker guard
    drv0 = _StuckLoginFakeDriver(scenario=f"blocker_{blocker}")
    with pytest.raises(exc_cls):
        assert_no_login_blocker(drv0, cfg, None)
    assert drv0.refresh_calls == 0

    # 2. Landing ready stage
    drv1 = _StuckLoginFakeDriver(scenario=f"blocker_{blocker}")
    with pytest.raises(exc_cls):
        wait_for_landing_ready_with_refresh(drv1, cfg, None, landing_url=_LANDING_URL)
    assert drv1.refresh_calls == 0

    # 3. Post-submit outcome stage
    drv2 = _StuckLoginFakeDriver(scenario=f"blocker_{blocker}")
    with pytest.raises(exc_cls):
        submit_login_and_wait_with_refresh(
            drv2,
            _creds(),
            cfg,
            None,
            None,
            landing_url=_LANDING_URL,
            submit_fn=lambda *_a: None,
            wait_outcome_fn=lambda d, _cr, c, _tf, g: assert_no_login_blocker(d, c, g),
        )
    assert drv2.refresh_calls == 0

    # 4. Portal universe extraction stage
    drv3 = _StuckLoginFakeDriver(scenario=f"blocker_{blocker}")
    with pytest.raises(exc_cls):
        extract_portal_universes_with_refresh(drv3, cfg, None, landing_url=_LANDING_URL, require_in_game=True)
    assert drv3.refresh_calls == 0

    # 5. Portal universe entry stage
    drv4 = _StuckLoginFakeDriver(scenario=f"blocker_{blocker}")
    with pytest.raises(exc_cls):
        enter_universe_with_refresh(drv4, retro, cfg, None, landing_url=_LANDING_URL)
    assert drv4.refresh_calls == 0


def test_refresh_cap_fallback_get_and_login_bounce_no_loop(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Refresh counts never exceed `max_refreshes`; `refresh()` errors fall back to `get()`; login bounce stops."""
    caplog.set_level(logging.WARNING)
    cfg = _cfg(tmp_path, timeout=0.2)
    retro = UniverseOption(
        label="RETRO", url=f"{_LANDING_URL}?action=externalLogin&instance=31", universe_id=31, has_account=True
    )

    # 1. Permanently stuck landing respects MAX_STUCK_LOGIN_REFRESHES == 2.
    drv_land = _StuckLoginFakeDriver(scenario="always_stuck_landing")
    with pytest.raises(SpaceInvasionAuthError):
        wait_for_landing_ready_with_refresh(drv_land, cfg, None, landing_url=_LANDING_URL)
    assert drv_land.refresh_calls == MAX_STUCK_LOGIN_REFRESHES == 2

    # 2. Permanently stuck portal entry respects max_refreshes == 2.
    drv_port = _StuckLoginFakeDriver(scenario="portal_always_stuck")
    ok_port, _ = enter_universe_with_refresh(drv_port, retro, cfg, None, landing_url=_LANDING_URL)
    assert ok_port is False
    assert drv_port.refresh_calls == MAX_STUCK_LOGIN_REFRESHES

    # 3. Failing `driver.refresh()` logs redacted warning and falls back to `driver.get(fallback_url)`.
    drv_fb = _StuckLoginFakeDriver(scenario="refresh_error_fallback", fail_refresh=True)
    assert wait_for_landing_ready_with_refresh(drv_fb, cfg, None, landing_url=_LANDING_URL, max_refreshes=1) is False
    assert drv_fb.refresh_calls == 1
    assert _LANDING_URL in drv_fb.get_calls
    assert _STALE_SID not in caplog.text

    # 4. Blank `about:blank` skips `driver.refresh()` and navigates via `fallback_url`.
    drv_blank = _StuckLoginFakeDriver(scenario="always_stuck_landing", initial_url="about:blank")
    reload_stuck_login_page(drv_blank, fallback_url=_LANDING_URL, stage="unit", attempt=1, max_attempts=1)
    assert drv_blank.refresh_calls == 0
    assert drv_blank.get_calls == [_LANDING_URL]

    # 5. Refreshing stuck portal landing on clean login form exits cleanly after 1 refresh (no 2nd refresh!).
    drv_bounce = _StuckLoginFakeDriver(scenario="portal_refresh_to_login")
    ok_bounce, _ = enter_universe_with_refresh(drv_bounce, retro, cfg, None, landing_url=_LANDING_URL)
    assert ok_bounce is False
    assert drv_bounce.refresh_calls == 1


def test_real_chrome_stuck_portal_refresh_clicks_sip_playbig_and_respects_antibot(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Real headless Chrome on `127.0.0.1:0`: stuck landing + stuck portal `.sip-playbig` + 0-refresh Turnstile."""
    chrome_bin = shutil.which("google-chrome") or shutil.which("chromium")
    cached_drivers = sorted((Path.home() / ".cache" / "selenium" / "chromedriver").glob("**/chromedriver"))
    if not chrome_bin or not cached_drivers:
        pytest.skip("google-chrome or cached chromedriver not present in environment")
    try:
        uid_map = Path("/proc/self/uid_map").read_text(encoding="utf-8").splitlines()
        if uid_map and (parts := uid_map[0].split()) and len(parts) >= 2 and parts[0] == "0" and parts[1] != "0":
            pytest.skip("Headless Chrome cannot start inside rootless user namespace (podman unshare)")
    except OSError:
        pass

    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service

    state: dict[str, int] = {"landing_hits": 0, "portal_hits": 0, "gate_hits": 0, "game_hits": 0}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path
            if path.startswith("/landing"):
                state["landing_hits"] += 1
                if state["landing_hits"] == 1:
                    body = b"<!doctype html><html><body><div class='spinner'>Loading...</div></body></html>"
                else:
                    body = (
                        b"<!doctype html><html><body>"
                        b'<input id="bitmeup.login.email" style="width:120px;height:24px;" />'
                        b'<input id="bitmeup.login.password" style="width:120px;height:24px;" />'
                        b"</body></html>"
                    )
            elif path.startswith("/portal") or "action=externalLogin" in path:
                state["portal_hits"] += 1
                if state["portal_hits"] <= 2:
                    # Hit 1 (initial load) + Hit 2 (direct externalLogin bounce): stuck overlay, no Play button.
                    body = (
                        "<!doctype html><html><body><div id='sip-tab-universe'>RETRO</div>"
                        f"<script>window.SI_TPL={{startPortal:{{SID:'sid={_STALE_SID}',"
                        "instances:[{id:31,si2:false,name:'RETRO',descr:'Classic',acc:{title:'RETRO'},speed:1,flightSpeed:1}]}};"
                        "</script><div class='loading'>Loading portal...</div></body></html>"
                    ).encode()
                else:
                    # Hit 3 (after driver.refresh()): fresh SID + delayed <div class="sip-playbig">play</div> (JS listener only).
                    body = (
                        "<!doctype html><html><body><div id='sip-tab-universe'>UNIVERSE SELECTION</div>"
                        f"<script>window.SI_TPL={{startPortal:{{SID:'sid={_FRESH_SID}',"
                        "instances:[{id:31,si2:false,name:'RETRO',descr:'Classic',acc:{title:'RETRO'},speed:1,flightSpeed:1}]}};"
                        "setTimeout(function(){"
                        "  var card=document.createElement('div'); card.className='uni-card';"
                        "  var lbl=document.createElement('span'); lbl.textContent='RETRO'; card.appendChild(lbl);"
                        "  var btn=document.createElement('div'); btn.className='sip-playbig';"
                        "  btn.style.cssText='display:inline-block;padding:8px 20px;'; btn.textContent='play';"
                        f"  btn.addEventListener('click',function(){{window.location.href='/indexGame.es?sid={_FRESH_SID}';}});"
                        "  card.appendChild(btn); document.body.appendChild(card);"
                        "}, 120);</script></body></html>"
                    ).encode()
            elif path.startswith("/indexGame.es"):
                state["game_hits"] += 1
                body = (
                    b"<!doctype html><html><body>"
                    b'<iframe id="F_Hauptframe" src="about:blank" style="width:200px;height:100px;"></iframe>'
                    b"</body></html>"
                )
            elif path.startswith("/gate"):
                state["gate_hits"] += 1
                body = b'<!doctype html><html><body><div class="cf-turnstile">Verify you are human</div></body></html>'
            else:
                body = b"<!doctype html><html><body>ok</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    opts = Options()
    opts.binary_location = chrome_bin
    for arg in ("--headless=new", "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"):
        opts.add_argument(arg)
    try:
        driver = webdriver.Chrome(service=Service(str(cached_drivers[-1])), options=opts)
    except WebDriverException as exc:
        server.shutdown()
        server.server_close()
        pytest.skip(f"Headless Chrome cannot start in restricted namespace: {exc}")

    caplog.set_level(logging.WARNING)
    try:
        base = f"http://127.0.0.1:{port}"
        cfg = _cfg(tmp_path, timeout=3.0)

        # 1. Stuck landing spinner -> 1 refresh -> login form renders.
        driver.get(f"{base}/landing")
        assert wait_for_landing_ready_with_refresh(driver, cfg, None, landing_url=f"{base}/landing") is False
        assert state["landing_hits"] == 2

        # 2. Stuck portal loading overlay -> 1 refresh -> delayed <div class="sip-playbig">play</div> -> /indexGame.es.
        driver.get(f"{base}/portal")
        stale_uni = UniverseOption(
            label="RETRO",
            url=f"{base}/portal?action=externalLogin&instance=31&sid={_STALE_SID}",
            universe_id=31,
            has_account=True,
        )
        entered, updated = enter_universe_with_refresh(
            driver, stale_uni, cfg, None, landing_url=f"{base}/portal", target_uni="RETRO"
        )
        assert entered is True
        assert state["portal_hits"] == 3
        assert state["game_hits"] == 1
        assert _FRESH_SID in updated.url
        assert "/indexGame.es" in driver.current_url
        assert _STALE_SID not in caplog.text and _FRESH_SID not in caplog.text

        # 3. Turnstile gate -> raises AntiBotChallengeError with 0 refreshes!
        driver.get(f"{base}/gate")
        with pytest.raises(AntiBotChallengeError):
            wait_for_landing_ready_with_refresh(driver, cfg, None, landing_url=f"{base}/gate")
        assert state["gate_hits"] == 1
    finally:
        driver.quit()
        server.shutdown()
        server.server_close()


class _StaleEl:
    """Fake WebElement whose selected methods raise StaleElementReferenceException."""

    def __init__(
        self,
        *,
        stale_displayed: bool = False,
        stale_text: bool = False,
        stale_click: bool = False,
        stale_selected: bool = False,
        stale_send_keys: bool = False,
        text: str = "",
        selected: bool = True,
        on_stale: Any = None,
    ) -> None:
        self._stale_displayed = stale_displayed
        self._stale_text = stale_text
        self._stale_click = stale_click
        self._stale_selected = stale_selected
        self._stale_send_keys = stale_send_keys
        self._text = text
        self._selected = selected
        self._on_stale = on_stale

    def _boom(self) -> StaleElementReferenceException:
        if callable(self._on_stale):
            self._on_stale()
        return StaleElementReferenceException("stale element not found")

    def is_displayed(self) -> bool:
        if self._stale_displayed:
            raise self._boom()
        return True

    @property
    def text(self) -> str:
        if self._stale_text:
            raise self._boom()
        return self._text

    def is_selected(self) -> bool:
        if self._stale_selected:
            raise self._boom()
        return self._selected

    def click(self) -> None:
        if self._stale_click:
            raise self._boom()

    def clear(self) -> None:
        return None

    def send_keys(self, _val: str) -> None:
        if self._stale_send_keys:
            raise self._boom()


def test_element_if_visible_and_is_in_game_tab_survive_stale_element_detach() -> None:
    """`element_if_visible` returns `None` and `is_in_game_tab` returns `False` on detached stale nodes."""

    class _StaleSwitch:
        def default_content(self) -> None:
            return None

        def frame(self, _el: object) -> None:
            raise StaleElementReferenceException("frame detached")

    class _StaleQueryDriver:
        current_url = "https://uni31.spaceinvasion.bitmeup.com/indexGame.es"
        switch_to = _StaleSwitch()

        def __init__(self, *, stale_on_find: bool = False) -> None:
            self._stale_on_find = stale_on_find

        def find_element(self, _by: str, _value: str) -> _StaleEl:
            if self._stale_on_find:
                raise StaleElementReferenceException("find detached")
            return _StaleEl(stale_displayed=True)

    assert element_if_visible(_StaleQueryDriver(stale_on_find=False), By.ID, "bitmeup-login") is None
    assert element_if_visible(_StaleQueryDriver(stale_on_find=True), By.ID, "bitmeup-login") is None
    assert is_in_game_tab(_StaleQueryDriver(stale_on_find=False)) is False
    assert is_in_game_tab(_StaleQueryDriver(stale_on_find=True)) is False


def test_login_transition_stale_bitmeup_login_and_error_text_complete_cleanly_without_refresh(tmp_path: Path) -> None:
    """Stale `bitmeup-login` / `form.error.login` during fresh-login transition never trip login failure or refresh."""

    class _TransitionStaleDriver(_StuckLoginFakeDriver):
        def __init__(self) -> None:
            super().__init__(scenario="post_submit_stuck_then_portal")
            self.stale_polls_remaining = 0

        def _on_submit(self) -> None:
            self.login_submissions += 1
            # Simulate mid-navigation DOM: bitmeup-login + form.error.login detach on tick 1, portal ready on tick 2.
            self.stale_polls_remaining = 1
            self.current_url = f"https://spaceinvasion.bitmeup.com/?sid={_FRESH_SID}"
            self.page_source = _SPINNER_HTML
            self.elements = {}

        def find_element(self, by: str, value: str) -> Any:
            if self.stale_polls_remaining > 0 and by == By.ID:
                if value == "bitmeup-login":
                    return _StaleEl(stale_displayed=True)
                if value == "form.error.login":
                    self.stale_polls_remaining -= 1
                    self._set_portal(_FRESH_SID, include_instances=True, play_visible=True)
                    return _StaleEl(stale_text=True)
            return super().find_element(by, value)

    drv = _TransitionStaleDriver()
    res = login_with_browser(
        creds=_creds(),
        config=_cfg(tmp_path, timeout=1.0),
        session_dir=tmp_path / "s_stale_trans",
        enter_universe="RETRO",
        require_in_game=True,
        fresh_login=True,
        driver_factory=lambda _c: drv,
    )
    assert res.entered_universe == "RETRO"
    assert drv.login_submissions == 1
    assert drv.refresh_calls == 0

    # Direct `assert_no_login_blocker` & `read_visible_login_error` survive detached `form.error.login.text`.
    drv_err = _StuckLoginFakeDriver(scenario="landing_stuck_then_login")
    drv_err.elements[(By.ID, "form.error.login")] = _StaleEl(stale_text=True)  # type: ignore[assignment]
    assert read_visible_login_error(drv_err) == ""
    assert_no_login_blocker(drv_err, _cfg(tmp_path), None)


def test_fill_and_submit_login_form_stale_retry_authed_skip_and_post_click_detach(tmp_path: Path) -> None:
    """`fill_and_submit_login_form` survives 1 stale re-render, skips if authed, and tolerates post-click detach."""
    cfg = _cfg(tmp_path, timeout=0.6)

    # (a) Single mid-fill stale element on email -> cleanly re-finds & submits once.
    drv_rerender = _StuckLoginFakeDriver(scenario="landing_stuck_then_login")
    drv_rerender._set_login_form()
    fresh_email = drv_rerender.elements[(By.ID, "bitmeup.login.email")]
    orig_find = drv_rerender.find_element
    stale_returned = [False]

    def _find_stale_once(by: str, value: str) -> Any:
        if by == By.ID and value == "bitmeup.login.email" and not stale_returned[0]:
            stale_returned[0] = True
            return _StaleEl(stale_click=True)
        return orig_find(by, value)

    drv_rerender.find_element = _find_stale_once  # type: ignore[method-assign]
    fill_and_submit_login_form(drv_rerender, _creds(), cfg)
    assert fresh_email.clicks == 1
    assert drv_rerender.login_submissions == 1

    # (b) Mid-fill stale when browser ALREADY reached authenticated portal -> 0 submissions!
    drv_authed = _StuckLoginFakeDriver(scenario="landing_stuck_then_login")
    drv_authed._set_login_form()
    drv_authed.elements[(By.ID, "bitmeup.login.email")] = _StaleEl(  # type: ignore[assignment]
        stale_click=True,
        on_stale=lambda: drv_authed._set_portal(_FRESH_SID, include_instances=True, play_visible=True),
    )
    fill_and_submit_login_form(drv_authed, _creds(), cfg)
    assert drv_authed.login_submissions == 0

    # (c) Stale `slideLoggedIn` once -> re-finds & unchecks properly (`stay_logged_in=False`), submits once.
    drv_stay = _StuckLoginFakeDriver(scenario="landing_stuck_then_login")
    drv_stay._set_login_form()
    fresh_stay = drv_stay.elements[(By.ID, "slideLoggedIn")]
    stay_calls = [0]
    orig_stay_find = drv_stay.find_element

    def _find_stay_stale_once(by: str, value: str) -> Any:
        if by == By.ID and value == "slideLoggedIn":
            stay_calls[0] += 1
            if stay_calls[0] == 1:
                return _StaleEl(stale_selected=True)
            return fresh_stay
        return orig_stay_find(by, value)

    drv_stay.find_element = _find_stay_stale_once  # type: ignore[method-assign]
    fill_and_submit_login_form(
        drv_stay, Credentials(email="pilot@example.com", password="secret", stay_logged_in=False), cfg
    )
    assert stay_calls[0] == 2
    assert drv_stay.stay_uncheck_clicks == 1
    assert drv_stay.login_submissions == 1

    # (d) `submit_btn.click()` triggers navigation immediately & raises StaleElementReferenceException -> 0 re-submits!
    drv_post_click = _StuckLoginFakeDriver(scenario="landing_stuck_then_login")
    drv_post_click._set_login_form()

    def _submit_nav_detach() -> None:
        drv_post_click.login_submissions += 1
        drv_post_click._set_portal(_FRESH_SID, include_instances=True, play_visible=True)

    drv_post_click.elements[(By.CSS_SELECTOR, ".loginbutton")] = _StaleEl(  # type: ignore[assignment]
        stale_click=True, on_stale=_submit_nav_detach
    )
    fill_and_submit_login_form(drv_post_click, _creds(), cfg)
    assert drv_post_click.login_submissions == 1

    # (e) Persistently stale submit button while clean login form stays visible -> capped at 1 retry & raises!
    drv_perm_stale = _StuckLoginFakeDriver(scenario="landing_stuck_then_login")
    drv_perm_stale._set_login_form()
    submit_tries = [0]
    drv_perm_stale.elements[(By.CSS_SELECTOR, ".loginbutton")] = _StaleEl(  # type: ignore[assignment]
        stale_click=True, on_stale=lambda: submit_tries.__setitem__(0, submit_tries[0] + 1)
    )
    with pytest.raises(SpaceInvasionAuthError, match="stale"):
        fill_and_submit_login_form(drv_perm_stale, _creds(), cfg)
    assert submit_tries[0] == 2


@pytest.mark.parametrize(
    ("blocker", "exc_cls"),
    [
        ("captcha", AntiBotChallengeError),
        ("2fa", TwoFactorRequiredError),
        ("login_error", LoginRejectedError),
    ],
)
def test_stale_fill_never_retries_past_real_captcha_2fa_or_login_rejected(
    tmp_path: Path, blocker: str, exc_cls: type[Exception]
) -> None:
    """When a real CAPTCHA/2FA/login-error replaces the form mid-fill, raise immediately with 0 retries/refreshes."""
    drv = _StuckLoginFakeDriver(scenario="landing_stuck_then_login")
    drv._set_login_form()
    email_clicks = [0]
    pass_el = drv.elements[(By.ID, "bitmeup.login.password")]

    def _on_stale_click() -> None:
        email_clicks[0] += 1
        drv._set_blocker(blocker)

    drv.elements[(By.ID, "bitmeup.login.email")] = _StaleEl(  # type: ignore[assignment]
        stale_click=True, on_stale=_on_stale_click
    )
    with pytest.raises(exc_cls):
        fill_and_submit_login_form(drv, _creds(), _cfg(tmp_path))
    assert email_clicks[0] == 1
    assert pass_el.clicks == 0
    assert drv.refresh_calls == 0
    assert drv.login_submissions == 0
