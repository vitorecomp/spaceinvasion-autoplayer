"""Hermetic unit tests for BitMeUp portal SPA universe selection, Play button click, and new-tab entry."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
from selenium.common.exceptions import ElementClickInterceptedException, NoSuchElementException
from selenium.webdriver.common.by import By

from backend.session._browser_portal_dom import (
    PORTAL_DOM_PROBE_JS,
    format_portal_click_diag,
    is_entered_game_url,
    is_excluded_portal_text,
    matches_uid_in_attr,
)
from backend.session._browser_universe import click_portal_universe_dom, wait_for_universe_entry
from backend.session.auth import AntiBotChallengeError, Credentials, UniverseOption
from backend.session.browser import BrowserConfig, login_with_browser

_SECRET_SID = "SECRET_PORTAL_SID_884422"

_BITMEUP_PORTAL_HTML = f"""<!DOCTYPE html><html><head><title>SpaceInvasion Portal</title></head><body>
<div id="sip-tab-universe">UNIVERSE SELECTION RETRO Sirius GeNeSIS 2527 SI2 Endless Nexus Infinity</div>
<script>
SI_TPL.startPortal={{SID:"sid={_SECRET_SID}",instances:[
  {{id:31,si2:false,name:"RETRO",descr:"Classic",acc:{{title:"RETRO"}},speed:1,flightSpeed:1}},
  {{id:46,si2:false,name:"Sirius",descr:"Endless",acc:{{title:"Sirius"}},speed:1.5,flightSpeed:2}}
],campaign:{{available:false}}}};
</script>
</body></html>"""

_GAME_SHELL_HTML = (
    '<!DOCTYPE html><html><head><title>RETRO</title></head><body><iframe id="F_Hauptframe"></iframe></body></html>'
)


class _FakePortalEl:
    def __init__(
        self,
        *,
        tag: str = "button",
        el_id: str = "",
        cls: str = "",
        text: str = "",
        href: str = "",
        onclick: str = "",
        title: str = "",
        aria_label: str = "",
        displayed: bool = True,
        intercept_click: bool = False,
        on_click: Any = None,
    ) -> None:
        self.tag_name = tag
        self._id = el_id
        self._cls = cls
        self.text = text
        self._href = href
        self._onclick = onclick
        self._title = title
        self._aria_label = aria_label
        self._displayed = displayed
        self._intercept_click = intercept_click
        self._on_click = on_click
        self.native_clicks = 0
        self.js_clicks = 0

    def is_displayed(self) -> bool:
        return self._displayed

    def get_attribute(self, name: str) -> str:
        mapping = {
            "id": self._id,
            "class": self._cls,
            "href": self._href,
            "onclick": self._onclick,
            "title": self._title,
            "aria-label": self._aria_label,
        }
        return mapping.get(name, "")

    def click(self) -> None:
        if self._intercept_click:
            raise ElementClickInterceptedException("Overlay intercepts click")
        self.native_clicks += 1
        if callable(self._on_click):
            self._on_click("native")

    def trigger_js_click(self) -> None:
        self.js_clicks += 1
        if callable(self._on_click):
            self._on_click("js")

    def meta(self, reason: str) -> dict[str, object]:
        return {
            "el": self,
            "reason": reason,
            "tag": self.tag_name,
            "id": self._id,
            "cls": self._cls,
            "text": self.text.lower(),
            "href": self._href,
        }


class _FakeSwitchTo:
    def __init__(self, drv: _PortalSpaFakeDriver) -> None:
        self._drv = drv

    def default_content(self) -> None:
        self._drv.in_planets = False

    def frame(self, _ref: object) -> None:
        self._drv.in_planets = True

    def window(self, handle: str) -> None:
        self._drv.current_window_handle = handle


class _PortalSpaFakeDriver:
    """Fake WebDriver simulating the BitMeUp SPA probe responses, tabs, and fallback clicks."""

    def __init__(self, *, selected_uni: str = "RETRO", allow_switch: bool = True, open_new_tab: bool = False) -> None:
        self.selected_uni = selected_uni
        self.allow_switch = allow_switch
        self.open_new_tab = open_new_tab
        self.tabs: dict[str, dict[str, Any]] = {
            "portal": {
                "url": f"https://spaceinvasion.bitmeup.com/?sid={_SECRET_SID}",
                "html": _BITMEUP_PORTAL_HTML,
                "elements": {(By.ID, "sip-tab-universe"): _FakePortalEl(tag="aside", el_id="sip-tab-universe")},
            }
        }
        self.window_handles = ["portal"]
        self.current_window_handle = "portal"
        self.switch_to = _FakeSwitchTo(self)
        self.in_planets = False
        self.events: list[tuple[str, str, str]] = []
        self.scroll_calls = 0
        self.title = "SpaceInvasion Portal"

        self.switch_btn = _FakePortalEl(
            el_id="btn-switch",
            text="Switch",
            title="Switch",
            on_click=lambda how: self.events.append(("switch", "", how)),
        )
        self.retro_card = _FakePortalEl(
            tag="div",
            cls="uni-item",
            text="RETRO",
            on_click=self._on_select_retro,
        )
        self.play_btn = _FakePortalEl(
            el_id="hero-play",
            cls="btn-primary",
            text="Play",
            href=f"https://spaceinvasion.bitmeup.com/?action=externalLogin&instance=31&sid={_SECRET_SID}",
            on_click=self._on_play,
        )
        self.probe_calls: list[tuple[str, str, str]] = []
        self.switch_delay_polls = 0
        self._polls_since_select = 0
        self._pending_switch = False

    def _on_select_retro(self, how: str) -> None:
        self.events.append(("select", "RETRO", how))
        if self.allow_switch:
            if self.switch_delay_polls > 0:
                self._pending_switch = True
                self._polls_since_select = 0
            else:
                self.selected_uni = "RETRO"

    def _on_play(self, how: str) -> None:
        self.events.append(("play", self.selected_uni, how))
        if self.open_new_tab:
            self.tabs["game"] = {
                "url": f"https://uni31.spaceinvasion.bitmeup.com/indexGame.es?sid={_SECRET_SID}",
                "html": _GAME_SHELL_HTML,
                "elements": {
                    (By.ID, "F_planets"): _FakePortalEl(tag="iframe", el_id="F_planets"),
                    (By.ID, "F_Hauptframe"): _FakePortalEl(tag="iframe", el_id="F_Hauptframe"),
                    (By.ID, "F_Navi"): _FakePortalEl(tag="iframe", el_id="F_Navi"),
                },
            }
            self.window_handles.append("game")

    @property
    def current_url(self) -> str:
        return str(self.tabs[self.current_window_handle]["url"])

    @property
    def page_source(self) -> str:
        return str(self.tabs[self.current_window_handle]["html"])

    def get(self, url: str) -> None:
        # Simulate live BitMeUp bouncing externalLogin back to authenticated portal SPA!
        if "action=externalLogin" in url:
            self.tabs[self.current_window_handle]["url"] = f"https://spaceinvasion.bitmeup.com/?sid={_SECRET_SID}"
            self.tabs[self.current_window_handle]["html"] = _BITMEUP_PORTAL_HTML
            return
        self.tabs[self.current_window_handle]["url"] = url

    def find_element(self, by: str, value: str) -> _FakePortalEl:
        if self.in_planets and by == By.ID and value == "json-container":
            return _FakePortalEl(tag="div", el_id="json-container")
        els = self.tabs[self.current_window_handle]["elements"]
        if (by, value) not in els:
            raise NoSuchElementException(f"Missing {(by, value)}")
        return els[(by, value)]

    def execute_script(self, script: str, *args: object) -> object:
        if "scrollIntoView" in script:
            self.scroll_calls += 1
            return None
        if script.strip() == "arguments[0].click();" and args and isinstance(args[0], _FakePortalEl):
            args[0].trigger_js_click()
            return None
        if "document.readyState" in script:
            return "complete"
        if "SI_TPL" in script and "instances" in script and "PORTAL_DOM_PROBE" not in script and len(args) == 0:
            if "SI_TPL.startPortal" not in self.page_source:
                return None
            return {
                "sid": f"sid={_SECRET_SID}",
                "instances": [
                    {"id": 31, "name": "RETRO", "acc": {"title": "RETRO"}},
                    {"id": 46, "name": "Sirius", "acc": {"title": "Sirius"}},
                ],
            }
        if "SI_TPL" in script and len(args) == 0:
            return "SI_TPL.startPortal" in self.page_source
        if script == PORTAL_DOM_PROBE_JS:
            mode, needle, uid_str = str(args[0]), str(args[1]), str(args[2])
            self.probe_calls.append((mode, needle, uid_str))
            if mode == "find_play":
                if self._pending_switch:
                    self._polls_since_select += 1
                    if self._polls_since_select >= self.switch_delay_polls:
                        self.selected_uni = "RETRO"
                        self._pending_switch = False
                if self.selected_uni.lower() == needle:
                    return self.play_btn.meta("play_scoped_card")
                return {"el": None, "reason": "wrong_universe_play"}
            if mode == "find_card":
                return self.retro_card.meta("universe_card")
        return False

    def get_cookies(self) -> list[dict[str, object]]:
        return [{"name": "bitmeup_id", "value": "123", "domain": ".bitmeup.com", "path": "/", "secure": True}]

    def quit(self) -> None:
        return None


def test_portal_dom_helpers_exclusion_uid_url_and_redaction() -> None:
    """Verify excluded non-play labels, exact UID matching, game URL check, and zero sid= leakage."""
    for bad in (
        "Switch",
        "Wiki",
        "Universe forum",
        "Statistics",
        "Privacy",
        "Terms",
        "Support",
        "Logout",
        "Campaigns",
        "Patch Log",
        "Account Transfer",
        "BitMeUp App",
    ):
        assert is_excluded_portal_text(bad) is True, bad

    for ok_lbl in ("Play", "Spielen", "Jouer", "Jogar", "Jugar", "Gioca", "Grać", "Start", "RETRO", "PLAYTIME 12h"):
        assert is_excluded_portal_text(ok_lbl) is False, ok_lbl

    assert matches_uid_in_attr(f"?action=externalLogin&instance=31&sid={_SECRET_SID}", 31) is True
    assert matches_uid_in_attr(f"?action=externalLogin&instance=31&sid={_SECRET_SID}", 3) is False
    assert matches_uid_in_attr("launchUni(31, true)", 31) is True
    assert matches_uid_in_attr("launchUni(31, true)", 3) is False

    assert is_entered_game_url(f"https://w1-spaceinvasion.bitmeup.com/indexGame.es?sid={_SECRET_SID}") is True
    assert is_entered_game_url("https://uni46.spaceinvasion.bitmeup.com/") is True
    assert is_entered_game_url("https://spaceinvasion.bitmeup.com/?tab=universe") is False
    assert is_entered_game_url("https://community.bitmeup.com/") is False

    uni = UniverseOption(
        label=f"RETRO ?sid={_SECRET_SID}",
        url=f"https://spaceinvasion.bitmeup.com/?action=externalLogin&instance=31&sid={_SECRET_SID}",
        universe_id=31,
        has_account=True,
    )
    diag = format_portal_click_diag(
        uni,
        {
            "reason": "direct_uid_launch",
            "tag": "a",
            "id": "play-31",
            "cls": "btn-play",
            "text": "play",
            "href": f"https://spaceinvasion.bitmeup.com/?action=externalLogin&instance=31&sid={_SECRET_SID}",
        },
    )
    assert _SECRET_SID not in diag
    assert "REDACTED" in diag
    assert "play-31" in diag

    # Structural invariants on PORTAL_DOM_PROBE_JS: never calls untrusted el.click() in JS; has localized play words & exclusions.
    assert ".click(" not in PORTAL_DOM_PROBE_JS
    for token in ("spielen", "jouer", "jogar", "jugar", "gioca", "switch", "wiki", "forum", "patch log", "bitmeup app"):
        assert token in PORTAL_DOM_PROBE_JS


def test_click_portal_universe_dom_two_step_switch_overlay_fallback_and_log_redaction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Switching Sirius->RETRO clicks RETRO card, polls for RETRO Play, never clicks Switch/Sirius, redacts logs."""
    retro = UniverseOption(
        label="RETRO",
        url=f"https://spaceinvasion.bitmeup.com/?action=externalLogin&instance=31&sid={_SECRET_SID}",
        universe_id=31,
        has_account=True,
    )

    # 1. RETRO already selected -> clicks Play directly in 1 step (0 clicks on Switch or RETRO card).
    drv_ready = _PortalSpaFakeDriver(selected_uni="RETRO")
    with caplog.at_level(logging.INFO, logger="backend.session._browser_universe"):
        assert click_portal_universe_dom(drv_ready, retro) is True
    assert drv_ready.events == [("play", "RETRO", "native")]
    assert drv_ready.switch_btn.native_clicks == 0
    assert drv_ready.retro_card.native_clicks == 0
    assert drv_ready.scroll_calls == 1

    # 2. Sirius initially selected with async SPA update -> clicks RETRO card, polls, then clicks RETRO Play!
    drv_switch = _PortalSpaFakeDriver(selected_uni="Sirius", allow_switch=True)
    drv_switch.switch_delay_polls = 2
    assert click_portal_universe_dom(drv_switch, retro, poll_timeout_s=1.0) is True
    assert drv_switch.events == [("select", "RETRO", "native"), ("play", "RETRO", "native")]
    assert drv_switch.switch_btn.native_clicks == 0

    # 3. Stuck on Sirius (SPA fails to switch) -> MUST NOT click Sirius's Play and returns False!
    drv_stuck = _PortalSpaFakeDriver(selected_uni="Sirius", allow_switch=False)
    assert click_portal_universe_dom(drv_stuck, retro, poll_timeout_s=0.15) is False
    assert drv_stuck.events == [("select", "RETRO", "native")]
    assert drv_stuck.play_btn.native_clicks == 0
    assert drv_stuck.play_btn.js_clicks == 0

    # 4. Overlay interception -> falls back cleanly to JS click ONLY on ElementClickInterceptedException.
    drv_overlay = _PortalSpaFakeDriver(selected_uni="RETRO")
    drv_overlay.play_btn._intercept_click = True
    assert click_portal_universe_dom(drv_overlay, retro) is True
    assert drv_overlay.events == [("play", "RETRO", "js")]
    assert drv_overlay.play_btn.native_clicks == 0
    assert drv_overlay.play_btn.js_clicks == 1

    # 5. Zero sid= leakage across all INFO/WARNING logs.
    assert _SECRET_SID not in caplog.text
    assert "Portal universe entry:" in caplog.text


def test_click_portal_universe_dom_uses_trusted_cdp_mouse_on_real_selenium_driver() -> None:
    """On a real CDP-capable Selenium driver, `click_portal_universe_dom` uses 3-step CDP trusted mouse events."""
    retro = UniverseOption(label="RETRO", url="https://spaceinvasion.bitmeup.com/", universe_id=31, has_account=True)
    play_el = _FakePortalEl(el_id="hero-play", cls="btn-primary", text="Play")
    cdp_cmds: list[tuple[str, dict[str, object]]] = []

    def _exec_script(self: object, script: str, *args: object) -> object:
        _ = self
        if script == PORTAL_DOM_PROBE_JS and args and args[0] == "find_play":
            return play_el.meta("play_scoped_card")
        if "elementFromPoint" in script:
            return {"ok": True, "x": 420.0, "y": 310.0}
        return None

    def _exec_cdp(self: object, cmd: str, params: dict[str, object]) -> dict[str, object]:
        _ = self
        cdp_cmds.append((cmd, dict(params)))
        return {}

    fake_cls = type(
        "Chrome",
        (),
        {
            "__module__": "selenium.webdriver.chrome.webdriver",
            "execute_script": _exec_script,
            "execute_cdp_cmd": _exec_cdp,
        },
    )
    drv = fake_cls()
    assert click_portal_universe_dom(drv, retro) is True
    assert play_el.native_clicks == 0
    assert [c[0] for c in cdp_cmds] == ["Input.dispatchMouseEvent"] * 3
    assert [c[1]["type"] for c in cdp_cmds] == ["mouseMoved", "mousePressed", "mouseReleased"]


def test_click_portal_universe_dom_non_js_fallback_filters_hidden_wrong_uid_and_excluded() -> None:
    """Non-JS fake drivers only click visible direct launch links for the exact UID, never hidden/excluded links."""
    retro = UniverseOption(label="RETRO", url="https://spaceinvasion.bitmeup.com/", universe_id=31, has_account=True)

    class _NonJsDriver:
        def __init__(self, elements: dict[str, _FakePortalEl]) -> None:
            self._els = elements

        def execute_script(self, _script: str) -> bool:
            return False

        def find_element(self, _by: str, selector: str) -> _FakePortalEl:
            if selector not in self._els:
                raise NoSuchElementException(selector)
            return self._els[selector]

    # Hidden link + excluded Switch link + wrong-boundary instance=310 must all be skipped; visible valid link clicked.
    hidden_el = _FakePortalEl(
        tag="a", href="https://spaceinvasion.bitmeup.com/?action=externalLogin&instance=31", displayed=False
    )
    bad_boundary = _FakePortalEl(
        tag="a", href="https://spaceinvasion.bitmeup.com/?action=externalLogin&instance=310", text="Play"
    )
    switch_link = _FakePortalEl(
        tag="a", href="https://spaceinvasion.bitmeup.com/?instance=31", text="Switch", title="Switch"
    )
    good_link = _FakePortalEl(tag="a", href="https://spaceinvasion.bitmeup.com/?instance=31", text="Spielen")

    drv_skip = _NonJsDriver(
        {
            'a[href*="externalLogin"][href*="instance=31"]': hidden_el,
            'a[href*="instance=31"]': bad_boundary,
            '[onclick*="externalLogin"][onclick*="instance=31"]': switch_link,
        }
    )
    assert click_portal_universe_dom(drv_skip, retro) is False
    assert hidden_el.native_clicks == 0 and bad_boundary.native_clicks == 0 and switch_link.native_clicks == 0

    drv_ok = _NonJsDriver({'a[href*="instance=31"]': good_link})
    assert click_portal_universe_dom(drv_ok, retro) is True
    assert good_link.native_clicks == 1


def test_login_with_browser_portal_bounce_clicks_play_and_switches_to_new_game_tab(tmp_path: Path) -> None:
    """When `externalLogin` bounces to portal SPA, Play opens a new `indexGame.es` tab and login switches to it."""
    drv = _PortalSpaFakeDriver(selected_uni="Sirius", allow_switch=True, open_new_tab=True)
    res = login_with_browser(
        creds=Credentials(email="pilot@example.com", password="secret", universe="RETRO"),
        config=BrowserConfig(profile_dir=tmp_path / "prof", timeout=0.6, typing_delay_range=(0.0, 0.0)),
        session_dir=tmp_path / "sessions",
        enter_universe="RETRO",
        require_in_game=True,
        driver_factory=lambda _c: drv,
    )
    assert res.entered_universe == "RETRO"
    assert drv.current_window_handle == "game"
    assert "indexgame.es" in res.final_url.lower()
    assert drv.events == [("select", "RETRO", "native"), ("play", "RETRO", "native")]


def test_wait_for_universe_entry_ignores_community_url_restores_tab_and_raises_antibot() -> None:
    """`wait_for_universe_entry` ignores non-game tabs (`community`), switches to new game tab, and checks antibot."""
    cfg = BrowserConfig(headless=True, timeout=0.4)

    # 1. Extra tab on `community.bitmeup.com` (contains substring "uni") must NOT false-match; game tab still picked up!
    drv = _PortalSpaFakeDriver(selected_uni="RETRO")
    drv.tabs["comm"] = {"url": "https://community.bitmeup.com/forum", "html": "<html>community</html>", "elements": {}}
    drv.window_handles.append("comm")
    assert wait_for_universe_entry(drv, cfg, None, previous_handles=["portal"]) is False
    assert drv.current_window_handle == "portal"

    # 2. Newly opened tab with Turnstile raises AntiBotChallengeError immediately.
    drv.tabs["gate"] = {
        "url": "https://spaceinvasion.bitmeup.com/?action=externalLogin&instance=31",
        "html": '<div class="cf-turnstile">Verify</div>',
        "elements": {},
    }
    drv.window_handles.append("gate")
    with pytest.raises(AntiBotChallengeError):
        wait_for_universe_entry(drv, cfg, None, previous_handles=["portal", "comm"])
