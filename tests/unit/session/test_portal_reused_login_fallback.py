"""Unit tests for reused-portal cookie bounce login fallback and `_is_portal_authenticated` hardening."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from selenium.common.exceptions import NoSuchElementException
from selenium.webdriver.common.by import By

from backend.session.auth import AntiBotChallengeError, Credentials, SpaceInvasionAuthError, TwoFactorRequiredError
from backend.session.browser import BrowserConfig, login_with_browser

_PORTAL_HTML = """<!DOCTYPE html><html><head><title>SpaceInvasion Portal</title></head><body>
<div id="sip-tab-universe">universe selection</div>
<script>
SI_TPL.startPortal={SID:"sid=fresh999",instances:[
  {id:31,si2:false,name:"RETRO",descr:"Classic",acc:{title:"RETRO"},speed:1,flightSpeed:1}
],campaign:{available:false}};
</script>
</body></html>"""

_STALE_PORTAL_HTML = """<!DOCTYPE html><html><head><title>SpaceInvasion Portal</title></head><body>
<div id="sip-tab-universe">universe selection</div>
<script>
SI_TPL.startPortal={SID:"sid=stale111",instances:[
  {id:31,si2:false,name:"RETRO",descr:"Classic",acc:{title:"RETRO"},speed:1,flightSpeed:1}
],campaign:{available:false}};
</script>
</body></html>"""

_BOUNCE_HTML = (
    '<!DOCTYPE html><html><head><title>SpaceInvasion</title></head><body><div class="banner"></div></body></html>'
)
_LOGIN_HTML = (
    '<!DOCTYPE html><html><head><title>SpaceInvasion</title></head><body><div id="bitmeup-login"></div></body></html>'
)
_GAME_HTML = (
    '<!DOCTYPE html><html><head><title>RETRO</title></head><body><iframe id="F_Hauptframe"></iframe></body></html>'
)


class _El:
    def __init__(self, *, displayed: bool = True, selected: bool = True, text: str = "") -> None:
        self._displayed = displayed
        self._selected = selected
        self.text = text
        self.typed: list[str] = []
        self.clicked = 0
        self.on_click: object | None = None

    def is_displayed(self) -> bool:
        return self._displayed

    def is_selected(self) -> bool:
        return self._selected

    def click(self) -> None:
        self.clicked += 1
        if callable(self.on_click):
            self.on_click()

    def clear(self) -> None:
        self.typed.clear()

    def send_keys(self, val: str) -> None:
        self.typed.append(val)


class _FakeSwitchTo:
    def __init__(self, driver: _BounceDriver) -> None:
        self._drv = driver

    def default_content(self) -> None:
        self._drv.in_planets_frame = False

    def frame(self, _ref: object) -> None:
        self._drv.in_planets_frame = True

    def window(self, handle: str) -> None:
        self._drv.current_window_handle = handle


class _BounceDriver:
    def __init__(
        self,
        *,
        mode: str,
        initial_url: str = "about:blank",
        initial_html: str = "",
        initial_elements: dict[tuple[str, str], _El] | None = None,
    ) -> None:
        self.mode = mode
        self.current_url = initial_url
        self.page_source = initial_html
        self.title = "SpaceInvasion"
        self.elements: dict[tuple[str, str], _El] = dict(initial_elements or {})
        self.window_handles = ["tab-1"]
        self.current_window_handle = "tab-1"
        self.switch_to = _FakeSwitchTo(self)
        self.in_planets_frame = False
        self.cookies_wiped = False
        self.delete_cookie_calls = 0
        self.login_submissions = 0
        self.stay_logged_in_selected_on_submit: list[bool] = []
        self.visited_urls: list[str] = []

    def execute_script(self, script: str, *_args: object) -> object:
        if "startPortal" in script:
            if "instances" in script:
                return None
            return "SI_TPL.startPortal" in self.page_source
        return False

    def find_element(self, by: str, value: str) -> _El:
        if self.in_planets_frame and by == By.ID and value == "json-container":
            return _El()
        if (by, value) not in self.elements:
            raise NoSuchElementException(f"Missing {(by, value)}")
        return self.elements[(by, value)]

    def delete_all_cookies(self) -> None:
        self.delete_cookie_calls += 1
        self.cookies_wiped = True

    def get_cookies(self) -> list[dict[str, object]]:
        return [{"name": "sid", "value": "cookie1", "domain": ".bitmeup.com", "path": "/", "secure": True}]

    def quit(self) -> None:
        return None

    def _set_login_form(self) -> None:
        self.current_url = "https://spaceinvasion.bitmeup.com/?locale=en"
        self.page_source = _LOGIN_HTML
        email_el = _El()
        pass_el = _El()
        stay_el = _El(selected=True)
        btn_el = _El()

        def _submit() -> None:
            self.login_submissions += 1
            self.stay_logged_in_selected_on_submit.append(stay_el.is_selected())
            self.current_url = "https://spaceinvasion.bitmeup.com/?sid=fresh999"
            self.page_source = _PORTAL_HTML
            self.elements = {(By.ID, "sip-tab-universe"): _El(text="RETRO")}

        stay_el.on_click = lambda: setattr(stay_el, "_selected", not stay_el._selected)
        btn_el.on_click = _submit
        self.elements = {
            (By.ID, "bitmeup.login.email"): email_el,
            (By.ID, "bitmeup.login.password"): pass_el,
            (By.ID, "slideLoggedIn"): stay_el,
            (By.CSS_SELECTOR, ".loginbutton"): btn_el,
        }

    def get(self, url: str) -> None:
        self.visited_urls.append(url)
        if "action=externalLogin" in url:
            if self.mode == "reused_bounce_ok" and self.cookies_wiped and "sid=fresh999" in url:
                self.current_url = "https://uni31.spaceinvasion.bitmeup.com/indexGame.es?sid=fresh999"
                self.page_source = _GAME_HTML
                self.elements = {
                    (By.ID, "F_planets"): _El(),
                    (By.ID, "F_Hauptframe"): _El(),
                    (By.ID, "F_Navi"): _El(),
                }
                return
            if self.mode == "antibot_on_bounce":
                self.current_url = "https://spaceinvasion.bitmeup.com/?sid=stale111"
                self.page_source = '<div class="cf-turnstile"></div>'
                self.elements = {}
                return
            if self.mode == "twofa_on_bounce":
                self.current_url = "https://spaceinvasion.bitmeup.com/?sid=stale111"
                self.page_source = _BOUNCE_HTML
                self.elements = {(By.ID, "2fa-bitmeup-code"): _El()}
                return
            self.current_url = "https://spaceinvasion.bitmeup.com/?sid=stale111"
            self.page_source = _BOUNCE_HTML
            self.elements = {}
            return

        if self.mode == "reused_bounce_ok":
            if not self.cookies_wiped:
                self.current_url = "https://spaceinvasion.bitmeup.com/?sid=stale111"
                self.page_source = _STALE_PORTAL_HTML
                self.elements = {(By.ID, "sip-tab-universe"): _El(text="RETRO")}
            else:
                self._set_login_form()
            return
        if self.mode in ("antibot_on_bounce", "twofa_on_bounce"):
            self.current_url = "https://spaceinvasion.bitmeup.com/?sid=stale111"
            self.page_source = _STALE_PORTAL_HTML
            self.elements = {(By.ID, "sip-tab-universe"): _El(text="RETRO")}
            return
        if self.mode == "form_login_bounce":
            self._set_login_form()
            return
        if self.mode == "expired_sid_tab":
            self._set_login_form()


def test_bounced_portal_reused_wipes_cookies_submits_login_once_and_enters_retro(tmp_path: Path) -> None:
    """Expired `portal_reused` bounce at `/?sid=...` wipes cookies once, submits form (`stay_logged_in=False`), enters `RETRO`."""
    drv = _BounceDriver(mode="reused_bounce_ok")
    res = login_with_browser(
        creds=Credentials(email="pilot@example.com", password="secret", universe="RETRO", stay_logged_in=True),
        config=BrowserConfig(profile_dir=tmp_path / "profile", timeout=0.3, typing_delay_range=(0.0, 0.0)),
        session_dir=tmp_path / "sessions",
        enter_universe="RETRO",
        require_in_game=True,
        fresh_login=True,
        driver_factory=lambda _cfg: drv,
    )
    assert drv.delete_cookie_calls == 1
    assert drv.login_submissions == 1
    assert drv.stay_logged_in_selected_on_submit == [False]
    assert res.already_logged_in is False
    assert res.entered_universe == "RETRO"
    assert "indexgame.es" in res.final_url.lower()


def test_attached_expired_sid_or_visible_login_email_not_treated_as_authenticated(tmp_path: Path) -> None:
    """Attached tab at `https://spaceinvasion.bitmeup.com/?sid=...` without shell markers or with visible email input is NOT authenticated."""
    # Case 1: `/?sid=EXPIRED123` with visible email input AND even stale SI_TPL text must NOT reuse portal auth
    drv = _BounceDriver(
        mode="expired_sid_tab",
        initial_url="https://spaceinvasion.bitmeup.com/?sid=EXPIRED123",
        initial_html=_STALE_PORTAL_HTML,
        initial_elements={
            (By.ID, "bitmeup.login.email"): _El(displayed=True),
            (By.ID, "bitmeup.login.password"): _El(displayed=True),
            (By.ID, "slideLoggedIn"): _El(selected=True),
            (By.CSS_SELECTOR, ".loginbutton"): _El(),
        },
    )

    def _submit_direct() -> None:
        drv.login_submissions += 1
        drv.current_url = "https://spaceinvasion.bitmeup.com/?sid=fresh999"
        drv.page_source = _PORTAL_HTML
        drv.elements = {(By.ID, "sip-tab-universe"): _El(text="RETRO")}

    drv.elements[(By.CSS_SELECTOR, ".loginbutton")].on_click = _submit_direct
    orig_get = drv.get

    def _get_enter(url: str) -> None:
        if "action=externalLogin" in url and "sid=fresh999" in url:
            drv.current_url = "https://uni31.spaceinvasion.bitmeup.com/indexGame.es?sid=fresh999"
            drv.page_source = _GAME_HTML
            drv.elements = {
                (By.ID, "F_planets"): _El(),
                (By.ID, "F_Hauptframe"): _El(),
                (By.ID, "F_Navi"): _El(),
            }
            return
        orig_get(url)

    drv.get = _get_enter  # type: ignore[method-assign]
    with patch("backend.session.browser.open_browser_session", return_value=(drv, None, True)):
        res = login_with_browser(
            creds=Credentials(email="pilot@example.com", password="secret", universe="RETRO"),
            config=BrowserConfig(
                profile_dir=tmp_path / "profile",
                attach=True,
                detach=True,
                timeout=0.3,
                typing_delay_range=(0.0, 0.0),
            ),
            session_dir=tmp_path / "sessions",
            enter_universe="RETRO",
            require_in_game=True,
        )
    assert drv.delete_cookie_calls == 0
    assert drv.login_submissions == 1
    assert res.already_logged_in is False
    assert res.entered_universe == "RETRO"

    # Case 2: Blank `/?sid=EXPIRED456` bounce page without `#bitmeup-login` or shell markers ALSO returns False -> gets landing & logs in
    drv_blank = _BounceDriver(
        mode="form_login_bounce",
        initial_url="https://spaceinvasion.bitmeup.com/?sid=EXPIRED456",
        initial_html=_BOUNCE_HTML,
        initial_elements={},
    )
    orig_blank_get = drv_blank.get

    def _get_blank(url: str) -> None:
        if "action=externalLogin" in url and "sid=fresh999" in url:
            drv_blank.current_url = "https://uni31.spaceinvasion.bitmeup.com/indexGame.es?sid=fresh999"
            drv_blank.page_source = _GAME_HTML
            drv_blank.elements = {
                (By.ID, "F_planets"): _El(),
                (By.ID, "F_Hauptframe"): _El(),
                (By.ID, "F_Navi"): _El(),
            }
            return
        orig_blank_get(url)

    drv_blank.get = _get_blank  # type: ignore[method-assign]
    with patch("backend.session.browser.open_browser_session", return_value=(drv_blank, None, True)):
        res_blank = login_with_browser(
            creds=Credentials(email="pilot@example.com", password="secret", universe="RETRO"),
            config=BrowserConfig(
                profile_dir=tmp_path / "profile2",
                attach=True,
                detach=True,
                timeout=0.3,
                typing_delay_range=(0.0, 0.0),
            ),
            session_dir=tmp_path / "sessions2",
            enter_universe="RETRO",
            require_in_game=True,
        )
    assert drv_blank.login_submissions == 1
    assert drv_blank.delete_cookie_calls == 0
    assert res_blank.already_logged_in is False
    assert res_blank.entered_universe == "RETRO"


def test_antibot_and_twofa_on_bounced_portal_never_wipe_cookies_or_retry_login(tmp_path: Path) -> None:
    """CAPTCHA/anti-bot and 2FA prompts on bounced portal immediately raise with 0 cookie-wipes and 0 login retries."""
    drv_captcha = _BounceDriver(mode="antibot_on_bounce")
    with pytest.raises(AntiBotChallengeError):
        login_with_browser(
            creds=Credentials(email="pilot@example.com", password="secret", universe="RETRO"),
            config=BrowserConfig(profile_dir=tmp_path / "profile", timeout=0.3, typing_delay_range=(0.0, 0.0)),
            session_dir=tmp_path / "sessions",
            enter_universe="RETRO",
            require_in_game=True,
            driver_factory=lambda _cfg: drv_captcha,
        )
    assert drv_captcha.delete_cookie_calls == 0
    assert drv_captcha.login_submissions == 0

    drv_twofa = _BounceDriver(mode="twofa_on_bounce")
    with pytest.raises(TwoFactorRequiredError):
        login_with_browser(
            creds=Credentials(email="pilot@example.com", password="secret", universe="RETRO"),
            config=BrowserConfig(profile_dir=tmp_path / "profile", timeout=0.3, typing_delay_range=(0.0, 0.0)),
            session_dir=tmp_path / "sessions",
            enter_universe="RETRO",
            require_in_game=True,
            driver_factory=lambda _cfg: drv_twofa,
        )
    assert drv_twofa.delete_cookie_calls == 0
    assert drv_twofa.login_submissions == 0


def test_already_submitted_form_login_does_not_double_submit_on_entry_failure(tmp_path: Path) -> None:
    """When credentials were already submitted (`already_logged_in=False`), entry failure does NOT retry login."""
    drv = _BounceDriver(mode="form_login_bounce")
    with pytest.raises(SpaceInvasionAuthError, match="Could not enter universe"):
        login_with_browser(
            creds=Credentials(email="pilot@example.com", password="secret", universe="RETRO"),
            config=BrowserConfig(profile_dir=tmp_path / "profile", timeout=0.3, typing_delay_range=(0.0, 0.0)),
            session_dir=tmp_path / "sessions",
            enter_universe="RETRO",
            require_in_game=True,
            driver_factory=lambda _cfg: drv,
        )
    assert drv.login_submissions == 1
    assert drv.delete_cookie_calls == 0
