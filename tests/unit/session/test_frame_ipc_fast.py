"""Unit tests for frame-ipc-fast: compound planets probe, frame focus cache, and early interactive DOM."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import re
from unittest.mock import MagicMock, patch

import pytest
from selenium.common.exceptions import (
    NoSuchElementException,
    NoSuchFrameException,
    StaleElementReferenceException,
    WebDriverException,
)
from selenium.webdriver.common.by import By

from backend.core.bounded_poll import SyncBudgetTimeoutError, bind_poll_deadline
from backend.core.page_purpose import note_requested_page
from backend.core.page_timing import PageLoadTimingSample, page_timing_session_scope
from backend.session.auth import AntiBotChallengeError, Credentials, SpaceInvasionAuthError
from backend.session.browser import BrowserConfig, attach_chrome_driver, login_with_browser, open_browser_session
from backend.session.client import GameBrowserClient, PageViewLimiter
from backend.session.client._frames_p0_fast import (
    can_accept_interactive_early,
    extract_json_container_from_html,
    frame_html_usable_after_probe,
    frame_ready_for_wait,
    get_tracked_frame,
    is_frame_switch_recovery_error,
    is_interactive_dom_usable,
    is_planets_interactive_html_usable,
    mark_tracked_frame,
    resolve_interactive_wait_action,
    resolve_wait_poll_interval,
)
from backend.session.limiter import RateLimitError


def _sample_planets_json(pid: int = 12476) -> str:
    return json.dumps(
        {
            "info": {"ts": 1700000000, "user": {"userID": 103603, "nickname": "u"}, "universe": {"id": 31}},
            "planets": [
                {
                    "id": pid,
                    "name": "Home",
                    "coords": "02:380:12",
                    "type": "normal",
                    "temperature": 31,
                    "fields": 230,
                    "resources": [1000, 1000, 1000, 500],
                    "storage": [10000, 10000, 10000, 10000],
                    "energy": {"produced": 200, "used": 100},
                    "buildings": {"b1": {"level": 5, "name": "Pig iron mine"}},
                    "ships": {},
                    "defense": {},
                }
            ],
            "researches": {},
            "specs": {},
        }
    )


class _SwitchRecorder:
    def __init__(self, driver: _SeleniumLikeFakeDriver) -> None:
        self._driver = driver

    def default_content(self) -> None:
        self._driver.switch_log.append(("default_content", None))
        self._driver.current_frame = None

    def frame(self, el: object) -> None:
        fid = el.get_attribute("id") if hasattr(el, "get_attribute") else str(el)
        self._driver.switch_log.append(("frame", fid))
        self._driver.current_frame = fid

    def parent_frame(self) -> None:
        self._driver.switch_log.append(("parent_frame", None))
        self._driver.current_frame = None

    def window(self, handle: str) -> None:
        self._driver.switch_log.append(("window", handle))
        self._driver.current_frame = None

    def new_window(self, kind: str = "tab") -> None:
        self._driver.switch_log.append(("new_window", kind))
        self._driver.current_frame = None


class _El:
    def __init__(
        self,
        *,
        eid: str = "",
        src: str = "",
        href: str = "",
        text: str = "",
        on_click: Callable[[], None] | None = None,
    ) -> None:
        self._attrs = {"id": eid, "src": src, "href": href}
        self._text = text
        self._on_click = on_click

    def get_attribute(self, name: str) -> str:
        return self._text if name == "textContent" else self._attrs.get(name, "")

    def click(self) -> None:
        if self._on_click is not None:
            self._on_click()


class _SeleniumLikeFakeDriver:
    __module__ = "selenium.webdriver.chrome.webdriver"

    def __init__(self) -> None:
        self.current_url = "https://spaceinvasion.bitmeup.com/indexGame.es?sid=t1"
        self.current_frame: str | None = None
        self.switch_to = _SwitchRecorder(self)
        self.switch_log: list[tuple[str, str | None]] = []
        self.exec_log: list[str] = []
        self.page_source_calls = 0
        self.find_json_calls = 0
        self.pending_reload = False
        self.planets_polls: list[dict[str, object]] = []
        self.probe_results: list[object] = []
        self.probe_exceptions: list[BaseException | None] = []
        self.nav_token: str | None = None
        self.frames: dict[str, dict[str, str]] = {
            "F_Navi": {
                "href": "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalNavi&sid=t1",
                "html": "<!doctype html><html><body>navi</body></html>",
            },
            "F_planets": {
                "href": "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalPlanetsOverview&sid=t1",
                "html": f"<!doctype html><html><body><div id='json-container'>{_sample_planets_json()}</div></body></html>",
            },
            "F_Hauptframe": {
                "href": "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome&sid=t1",
                "html": "<!doctype html><html><body><div class='planet-chooser'>Fadata</div></body></html>",
            },
        }

    @property
    def page_source(self) -> str:
        self.page_source_calls += 1
        return self.frames[self.current_frame]["html"] if self.current_frame else "<html></html>"

    def find_element(self, by: str, value: str) -> _El:
        if self.current_frame is None:
            return _El(eid=value, src=self.frames[value]["href"])
        if self.current_frame == "F_planets" and by == By.ID and value == "json-container":
            self.find_json_calls += 1
            return _El(
                eid="json-container", text=extract_json_container_from_html(self.frames["F_planets"]["html"]) or ""
            )
        if self.current_frame == "F_Navi" and by == By.CSS_SELECTOR and "action=" in value:
            m = re.search(r"action=([a-zA-Z0-9_]+)", value)
            act = m.group(1) if m else "internalHome"

            def _nav() -> None:
                self.frames["F_Hauptframe"]["href"] = (
                    f"https://spaceinvasion.bitmeup.com/indexInternal.es?action={act}&sid=t1"
                )
                self.nav_token = None

            return _El(href=f"indexInternal.es?action={act}&sid=t1", on_click=_nav)
        raise NoSuchFrameException(f"unexpected find {by}={value}")

    def find_elements(self, by: str, value: str) -> list[_El]:
        return [self.find_element(by, value)] if "action=" in value else []

    def execute_script(self, script: str, *args: object) -> object:
        self.exec_log.append(script)
        if "scrollIntoView" in script or "arguments[0].click" in script:
            if args and isinstance(args[0], _El):
                args[0].click()
            return None
        if "SI_TPL.menu.sid" in script:
            return "sid=t1"
        if "window.__siNavToken = arguments[0]" in script:
            if self.current_frame != "F_Hauptframe":
                raise StaleElementReferenceException("wrong frame for token")
            self.nav_token = str(args[0])
            return None
        if "location.reload()" in script or "location.replace" in script:
            self.pending_reload = True
            return None
        if "var jc=document.getElementById('json-container')" in script:
            if self.planets_polls:
                item = self.planets_polls.pop(0)
                return dict(item)
            self.pending_reload = False
            html = self.frames["F_planets"]["html"]
            has_json = bool(extract_json_container_from_html(html))
            return {
                "pending": False,
                "ready": "interactive" if has_json else "complete",
                "has_json": has_json,
                "nav": {"rs": 5.0, "re": 10.0, "di": 12.0, "dc": 0.0} if has_json else None,
                "html": html,
                "fid": self.current_frame or "__top__",
            }
        if "typeof window.__siNavToken" in script:
            if self.probe_exceptions:
                exc = self.probe_exceptions.pop(0)
                if exc is not None:
                    raise exc
            if self.probe_results:
                return self.probe_results.pop(0)
            return {
                "ready": "complete",
                "href": self.frames[self.current_frame or "F_Hauptframe"]["href"],
                "token": self.nav_token,
                "fid": self.current_frame or "__top__",
                "nav": {"rs": 4.0, "re": 9.0, "di": 11.0, "dc": 15.0},
            }
        if "location.href = arguments[0]" in script and args:
            fid = self.current_frame or "F_Hauptframe"
            if len(args) >= 2 and fid != str(args[1]):
                return {"ok": False, "fid": fid}
            self.frames[fid]["href"] = str(args[0])
            self.nav_token = None
            return {"ok": True, "fid": fid}
        if "location.href" in script:
            if self.current_frame:
                return self.frames[self.current_frame]["href"]
            return self.current_url
        return None


def _make_client(drv: object) -> GameBrowserClient:
    return GameBrowserClient(
        drv,  # type: ignore[arg-type]
        page_limiter=PageViewLimiter(max_views_per_minute=120, min_delay_range=(0.0, 0.0)),
        min_nav_delay=(0.0, 0.0),
        timeout=2.0,
    )


def test_planets_reload_compound_probe_uses_single_ipc_and_skips_redundant_reads() -> None:
    drv = _SeleniumLikeFakeDriver()
    client = _make_client(drv)
    updated = _sample_planets_json(pid=777)
    drv.planets_polls = [
        {"pending": True, "ready": "loading", "has_json": False, "nav": None, "html": "", "fid": "F_planets"},
        {
            "pending": False,
            "ready": "interactive",
            "has_json": True,
            "nav": {"rs": 3.0, "re": 7.0, "di": 9.0, "dc": 0.0},
            "html": f"<!doctype html><html><body><div id='json-container'>{updated}</div></body></html>",
            "fid": "F_planets",
        },
    ]

    samples: list[PageLoadTimingSample] = []
    with page_timing_session_scope(samples.append):
        state = client.read_planets_overview(refresh=True)

    assert len(state.planets) == 1
    assert state.planets[0].planet_id == 777
    assert drv.page_source_calls == 0
    assert drv.find_json_calls == 0
    assert sum("json-container" in s for s in drv.exec_log) == 2
    assert not any(s.strip() == "return document.readyState;" for s in drv.exec_log)
    # Only the initial read switches into F_planets; reload trigger and poll probes reuse tracked focus.
    assert drv.switch_log == [("default_content", None), ("frame", "F_planets")]
    assert any(s.page_kind == "F_planets" for s in samples)


def test_planets_reload_rejects_incomplete_interactive_and_checks_guards_on_complete() -> None:
    drv = _SeleniumLikeFakeDriver()
    client = _make_client(drv)
    drv.planets_polls = [
        {
            "pending": False,
            "ready": "interactive",
            "has_json": True,
            "nav": None,
            "html": "<html><body><div id='json-container'>{\"info\":",  # truncated before </html>
            "fid": "F_planets",
        },
        {
            "pending": False,
            "ready": "complete",
            "has_json": False,
            "nav": None,
            "html": "<html><body><div id='bitmeup-login'>Login</div></body></html>",
            "fid": "F_planets",
        },
    ]
    with pytest.raises(SpaceInvasionAuthError):
        client.read_planets_overview(refresh=True)

    assert is_planets_interactive_html_usable(has_json=True, html="<html><body><div id='json-container'>{bad") is False
    assert (
        is_planets_interactive_html_usable(
            has_json=True, html="<html><body><div id='json-container'>[]</div></body></html>"
        )
        is False
    )


def test_extract_json_container_ignores_empty_placeholder_for_fake_fallback() -> None:
    assert extract_json_container_from_html("<html><body><script id='json-container'></script></body></html>") is None
    assert (
        extract_json_container_from_html('<html><body><div id="json-container">{"a": 1}</div></body></html>')
        == '{"a": 1}'
    )

    class _PlainFakeDriver(_SeleniumLikeFakeDriver):
        __module__ = "tests.unit.session.fake"

        def __init__(self) -> None:
            super().__init__()
            self._json_payload = _sample_planets_json(pid=555)
            self.frames["F_planets"]["html"] = "<html><body><script id='json-container'></script></body></html>"

        def find_element(self, by: str, value: str) -> _El:
            if self.current_frame == "F_planets" and by == By.ID and value == "json-container":
                self.find_json_calls += 1
                return _El(eid="json-container", text=self._json_payload)
            return super().find_element(by, value)

        def execute_script(self, script: str, *args: object) -> object:
            if script.strip() == "return Boolean(window.__siReloadPending);":
                return False
            if script.strip() == "return document.readyState;":
                return "complete"
            if script.strip() == "return Boolean(document.getElementById('json-container'));":
                return True
            return super().execute_script(script, *args)

    plain = _PlainFakeDriver()
    client = _make_client(plain)
    st = client.read_planets_overview(refresh=True)
    assert st.planets[0].planet_id == 555
    assert plain.find_json_calls == 1


def test_frame_focus_tracking_invalidates_on_external_switches_and_driver_swap() -> None:
    @dataclass
    class _UnhashableState:
        driver: object
        items: list[str]

    drv = _SeleniumLikeFakeDriver()
    state = _UnhashableState(driver=drv, items=[])
    mark_tracked_frame(state, "F_Hauptframe")
    assert get_tracked_frame(state) == "F_Hauptframe"

    ext_calls: tuple[Callable[[], None], ...] = (
        lambda: drv.switch_to.default_content(),
        lambda: drv.switch_to.frame(_El(eid="F_Navi")),
        lambda: drv.switch_to.parent_frame(),
        lambda: drv.switch_to.window("win2"),
        lambda: drv.switch_to.new_window("tab"),
    )
    for ext_call in ext_calls:
        mark_tracked_frame(state, "F_Hauptframe")
        ext_call()
        assert get_tracked_frame(state) is None

    mark_tracked_frame(state, "F_planets")
    state.driver = _SeleniumLikeFakeDriver()
    assert get_tracked_frame(state) is None

    # Mock drivers and un-weakrefable slotted switch_to must fail closed (never cache frame).
    mock_state = _UnhashableState(driver=MagicMock(), items=[])
    mark_tracked_frame(mock_state, "F_Hauptframe")
    assert get_tracked_frame(mock_state) is None

    class _SlottedSwitch:
        __slots__ = ("_cur",)

        def default_content(self) -> None:
            return None

        def frame(self, _el: object) -> None:
            return None

    class _SlottedDriver:
        def __init__(self) -> None:
            self.switch_to = _SlottedSwitch()

    slotted_state = _UnhashableState(driver=_SlottedDriver(), items=[])
    mark_tracked_frame(slotted_state, "F_Hauptframe")
    assert get_tracked_frame(slotted_state) is None

    # Garbage-collecting an unhashable state must clean both state and hooked switch_to IDs.
    import gc

    shared_drv = _SeleniumLikeFakeDriver()
    temp_state = _UnhashableState(driver=shared_drv, items=[])
    mark_tracked_frame(temp_state, "F_Hauptframe")
    assert get_tracked_frame(temp_state) == "F_Hauptframe"
    live_state = _UnhashableState(driver=shared_drv, items=[])
    mark_tracked_frame(live_state, "F_planets")
    del temp_state
    gc.collect()
    assert get_tracked_frame(live_state) == "F_planets"
    shared_drv.switch_to.default_content()
    assert get_tracked_frame(live_state) is None


def test_navigate_menu_self_heals_on_recovery_error_and_fid_mismatch() -> None:
    drv = _SeleniumLikeFakeDriver()
    drv.frames["F_Hauptframe"]["html"] = (
        "<!doctype html><html><body><div class='buildings-panel'>Mine</div></body></html>"
    )
    client = _make_client(drv)
    # Prime tracked focus externally on wrong frame (F_Navi) to verify fid mismatch self-healing,
    # preceded by a stale/detached context exception while probing F_Hauptframe.
    drv.probe_exceptions = [WebDriverException("Execution context was destroyed."), None, None]
    drv.probe_results = [
        {
            "ready": "complete",
            "href": "https://uni/indexInternal.es?action=internalBuildings",
            "token": "bad",
            "fid": "F_Navi",
            "nav": None,
        },
        {
            "ready": "complete",
            "href": "https://uni/indexInternal.es?action=internalBuildings",
            "token": "ok",
            "fid": "F_Hauptframe",
            "nav": {"rs": 1.0, "re": 4.0, "di": 6.0, "dc": 8.0},
        },
    ]
    # Simulate navigate_menu switch count before/after.
    html = client.navigate_menu("internalBuildings")
    assert "buildings-panel" in html
    assert drv.switch_log.count(("frame", "F_Hauptframe")) >= 2
    assert is_frame_switch_recovery_error(StaleElementReferenceException("stale")) is True
    assert is_frame_switch_recovery_error(WebDriverException("cannot find context with specified id")) is True

    # mark_frame_navigation checks returned fid at 0 extra IPC and re-switches if drifted.
    token_calls = [0]
    orig_exec = drv.execute_script

    def _drift_token_exec(script: str, *args: object) -> object:
        if "window.__siNavToken = arguments[0]" in script:
            token_calls[0] += 1
            if token_calls[0] == 1:
                return "__top__"
            drv.nav_token = str(args[0])
            return "F_Hauptframe"
        return orig_exec(script, *args)

    drv.execute_script = _drift_token_exec  # type: ignore[method-assign]
    drv.switch_log.clear()
    drv.frames["F_Hauptframe"]["href"] = "https://uni/indexInternal.es?action=internalBuildings"
    html2 = client.navigate_menu("internalBuildings")
    assert "buildings-panel" in html2
    assert token_calls[0] == 2


def test_attach_chrome_driver_sets_page_load_strategy_none_and_interactive_dom_rules(tmp_path: object) -> None:
    from pathlib import Path

    attach_tmp_dir = Path(str(tmp_path))
    captured: list[object] = []

    class _FakeChrome:
        def __init__(self, *, options: object, service: object) -> None:
            captured.append(options)
            self.capabilities = {"pageLoadStrategy": getattr(options, "page_load_strategy", None)}

    with (
        patch("backend.session.browser.is_debug_port_open", return_value=True),
        patch("backend.session.client.client.is_debug_port_open", return_value=True),
        patch("selenium.webdriver.Chrome", side_effect=_FakeChrome),
        patch("selenium.webdriver.chrome.service.Service", return_value=object()),
        patch("backend.session._browser_driver.configure_driver_timeouts"),
    ):
        drv_default = attach_chrome_driver(port=19444, timeout=12.0)
        cli_attached = GameBrowserClient.attach(
            port=19444,
            timeout=12.0,
            page_limiter=PageViewLimiter(max_views_per_minute=120, min_delay_range=(0.0, 0.0)),
        )
        sess_drv, _proc, _opened = open_browser_session(
            BrowserConfig(profile_dir=attach_tmp_dir, attach=True, debug_port=19444)
        )

    assert len(captured) == 3
    assert getattr(captured[0], "debugger_address") == "127.0.0.1:19444"
    assert getattr(captured[0], "page_load_strategy") == "normal"
    assert drv_default.capabilities["pageLoadStrategy"] == "normal"
    assert getattr(captured[1], "page_load_strategy") == "none"
    assert getattr(cli_attached.driver, "capabilities")["pageLoadStrategy"] == "none"
    assert getattr(captured[2], "page_load_strategy") == "normal"
    assert getattr(sess_drv, "capabilities")["pageLoadStrategy"] == "normal"

    for action, html in (
        (
            "internalBuildings",
            "<!doctype html><html><body><div class='buildings-panel'>Pig iron mine</div></body></html>",
        ),
        (
            "internalHome",
            "<!doctype html><html><body><div class='planet-chooser'>Home fadata panel</div></body></html>",
        ),
        (
            "internalSendFleet",
            "<!doctype html><html><body><form action='indexInternal.es?action=internalSendFleet'><input type='submit' value='Go'/></form></body></html>",
        ),
        (
            "internalSendFleetFinish",
            "<!doctype html><html><body><table><tr><td>Fleet sent success</td></tr></table></body></html>",
        ),
        (
            "internalWeaponFactory",
            "<!doctype html><html><body><form><input name='ship_4' value='1'/></form></body></html>",
        ),
        (
            "internalFleet",
            "<!doctype html><html><body><form><input name='gal'/><input name='sun'/><input name='pla'/></form></body></html>",
        ),
    ):
        assert can_accept_interactive_early(action, "") is True
        assert (
            frame_ready_for_wait("interactive", recovered_timeout=False, p0_fast=False, allow_interactive=True) is True
        )
        assert is_interactive_dom_usable(action, "", html) is True
        assert (
            frame_html_usable_after_probe(
                "interactive", recovered_timeout=False, p0_fast=False, expected_action=action, href="", html=html
            )
            is True
        )

    # `internalMessages` must wait for "complete" so top-bar `.js-msg-all-top` (`data-bound`) / submit JS scripts bind.
    assert can_accept_interactive_early("internalMessages", "") is False

    # Missing </html> or required anchors must fall back cleanly to "complete".
    assert (
        is_interactive_dom_usable("internalBuildings", "", "<div class='buildings-panel'>partial" + "x" * 64) is False
    )
    assert (
        is_interactive_dom_usable(
            "internalBuildings", "", "<html><body><div>skeleton loading...</div>" + "x" * 64 + "</body></html>"
        )
        is False
    )
    assert (
        is_interactive_dom_usable(
            "internalFleet", "", "<html><body><form><input name='gal'/><input name='sun'/></form></body></html>"
        )
        is False
    )

    # Guards and portal redirect always fire even when interactive anchor/fallback matches.
    drv = _SeleniumLikeFakeDriver()
    drv.frames["F_Hauptframe"]["html"] = (
        "<!doctype html><html><body><div class='cf-turnstile'>Verify</div></body></html>"
    )
    drv.probe_results = [
        {
            "ready": "interactive",
            "href": "indexInternal.es?action=internalBuildings",
            "token": "x",
            "fid": "F_Hauptframe",
            "nav": None,
        }
    ]
    client = _make_client(drv)
    with pytest.raises(AntiBotChallengeError):
        client.navigate_menu("internalBuildings")

    drv2 = _SeleniumLikeFakeDriver()
    drv2.frames["F_Hauptframe"]["html"] = (
        "<!doctype html><html><body><div>You've made more than 30 page views at last minute!</div></body></html>"
    )
    drv2.probe_results = [
        {
            "ready": "interactive",
            "href": "indexInternal.es?action=internalBuildings",
            "token": "x",
            "fid": "F_Hauptframe",
            "nav": None,
        }
    ]
    with pytest.raises(RateLimitError):
        _make_client(drv2).navigate_menu("internalBuildings")


def test_live_gobutton_sendfleet_and_bare_post_sendfleetfinish_accept_interactive() -> None:
    live_step2_html = (
        "<!doctype html><html><body>"
        '<form id="fleet" action="indexInternal.es?action=internalSendFleetFinish&sid=tok" method="POST">'
        '<input type="radio" name="todo" value="TRANSPORT"/>'
        '<input type="radio" name="todo" value="SAVE"/>'
        '<input id="goButton" class="fleet-start-button ecoshadow" onclick="startFleet()" type="button" value="LAUNCH"/>'
        "</form></body></html>"
    )
    assert is_interactive_dom_usable("internalSendFleet", "", live_step2_html) is True

    blocked_step2_html = (
        "<!doctype html><html><body>"
        '<div class="error-box">Attack (forbidden): bash protection</div>'
        '<form id="fleet" action="indexInternal.es?action=internalSendFleetFinish&sid=tok">'
        '<input name="todo" type="radio" value="SAVE"/> Escape flight'
        "</form></body></html>"
    )
    assert is_interactive_dom_usable("internalSendFleet", "", blocked_step2_html) is True

    # Live #goButton Step 2 (no "submit" word) exits on the first "interactive" probe without waiting for "complete".
    drv_s2 = _SeleniumLikeFakeDriver()
    drv_s2.frames["F_Hauptframe"]["html"] = live_step2_html
    drv_s2.probe_results = [
        {
            "ready": "interactive",
            "href": "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalSendFleet",
            "token": None,
            "fid": "F_Hauptframe",
            "nav": {"rs": 120.0, "re": 180.0, "di": 220.0, "dc": 2500.0},
        }
    ]
    cli_s2 = _make_client(drv_s2)
    got_s2 = cli_s2._wait_frame_ready("F_Hauptframe", expected_action="internalSendFleet", nav_token="old-tok")
    assert 'id="goButton"' in got_s2
    assert drv_s2.page_source_calls == 1

    # Bare POST `indexInternal.es` with `expected_action=None` (Step 2 Launch confirm) resolves requested hint cleanly,
    # while unhinted bare `indexInternal.es` keeps waiting until "complete".
    assert resolve_interactive_wait_action(None, "https://uni/indexInternal.es", "F_Hauptframe") is None
    assert (
        resolve_interactive_wait_action(None, "https://uni/indexInternal.es", "internalSendFleetFinish")
        == "internalSendFleetFinish"
    )
    confirm_shell_html = (
        "<!doctype html><html><body><script>SI_TPL.headerLoad={planetID:12476};</script>"
        '<div id="planet-chooser"></div><div>Fleet sent!</div></body></html>'
    )
    assert is_interactive_dom_usable("internalSendFleetFinish", "", confirm_shell_html) is True

    drv_fin = _SeleniumLikeFakeDriver()
    drv_fin.frames["F_Hauptframe"]["html"] = confirm_shell_html
    drv_fin.probe_results = [
        {
            "ready": "interactive",
            "href": "https://spaceinvasion.bitmeup.com/indexInternal.es",
            "token": None,
            "fid": "F_Hauptframe",
            "nav": {"rs": 100.0, "re": 160.0, "di": 210.0, "dc": 2400.0},
        }
    ]
    note_requested_page("internalSendFleetFinish")
    got_fin = _make_client(drv_fin)._wait_frame_ready("F_Hauptframe", nav_token="old-tok")
    assert "Fleet sent!" in got_fin
    assert drv_fin.page_source_calls == 1

    # Unhinted `expected_action=None` on bare `indexInternal.es` does NOT accept `interactive` prematurely.
    drv_unhinted = _SeleniumLikeFakeDriver()
    drv_unhinted.frames["F_Hauptframe"]["html"] = confirm_shell_html
    drv_unhinted.probe_results = [
        {
            "ready": "interactive",
            "href": "https://spaceinvasion.bitmeup.com/indexInternal.es",
            "token": None,
            "fid": "F_Hauptframe",
            "nav": None,
        },
        {
            "ready": "complete",
            "href": "https://spaceinvasion.bitmeup.com/indexInternal.es",
            "token": None,
            "fid": "F_Hauptframe",
            "nav": None,
        },
    ]
    note_requested_page("")
    with patch("backend.session.client.time.sleep", return_value=None):
        got_u = _make_client(drv_unhinted)._wait_frame_ready("F_Hauptframe", nav_token="old-tok")
    assert got_u == confirm_shell_html
    assert drv_unhinted.page_source_calls == 1
    assert resolve_wait_poll_interval() == pytest.approx(0.05)


def test_frame_ipc_polish_1945_href_fid_check_focus_clearing_and_messages_complete() -> None:
    """Verify #1945 fixes: fid check before location.href/token, focus reset on exits/release, internalMessages complete."""

    class _HrefCheckingDriver(_SeleniumLikeFakeDriver):
        def __init__(self) -> None:
            super().__init__()
            self.token_by_frame: dict[str, str] = {}
            self.nav_attempts: list[tuple[str, str]] = []
            self.force_drift_on_href: str | None = None
            self.sticky_wrong_frame: str | None = None
            self.frames["F_Navi"]["href"] = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalMenu"

        def execute_script(self, script: str, *args: object) -> object:
            self.exec_log.append(script)
            fid = self.sticky_wrong_frame or self.current_frame or "__top__"
            if "window.__siNavToken = arguments[0]" in script:
                expected = str(args[1]) if len(args) > 1 else ""
                if expected and fid != expected:
                    return fid
                self.token_by_frame[fid] = str(args[0])
                self.nav_token = str(args[0])
                return fid
            if "location.href = arguments[0]" in script and len(args) >= 2:
                if self.force_drift_on_href is not None:
                    fid = self.force_drift_on_href
                    self.current_frame = None if fid == "__top__" else fid
                    self.force_drift_on_href = None
                expected = str(args[1])
                if fid != expected:
                    return {"ok": False, "fid": fid}
                target_url = str(args[0])
                self.nav_attempts.append((fid, target_url))
                self.frames[fid]["href"] = target_url
                if "internalGalaxy" in target_url:
                    self.frames[fid]["html"] = (
                        "<!doctype html><html><body><form><select name='galaxy'><option value='2'>2</option></select></form></body></html>"
                    )
                self.nav_token = None
                return {"ok": True, "fid": fid}
            return super().execute_script(script, *args)

    # 1) Wrong-frame focus before mark_frame_navigation AND before location.href re-switches instead of firing elsewhere.
    drv = _HrefCheckingDriver()
    cli = _make_client(drv)
    cli._switch_frame("F_Hauptframe")
    assert get_tracked_frame(cli._state) == "F_Hauptframe"
    # Silently drift WebDriver focus without touching hook cache; simulate drift again right at location.href.
    drv.current_frame = "F_Navi"
    drv.force_drift_on_href = "__top__"
    drv.probe_results = [
        {"ready": "complete", "href": drv.frames["F_Hauptframe"]["href"], "token": "keep", "fid": "F_Hauptframe"},
        {
            "ready": "complete",
            "href": "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalGalaxy&sid=t1",
            "token": None,
            "fid": "F_Hauptframe",
        },
    ]
    landed_html = cli._frames.open_frame_url_with_retry(
        "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalGalaxy&sid=t1",
        expected_action="internalGalaxy",
    )
    assert "name='galaxy'" in landed_html
    assert "F_Navi" not in drv.token_by_frame
    assert "__top__" not in drv.token_by_frame
    assert drv.nav_attempts == [
        ("F_Hauptframe", "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalGalaxy&sid=t1")
    ]
    assert get_tracked_frame(cli._state) == "F_Hauptframe"

    # Persistent wrong fid raises cleanly after 1 forced re-switch and NEVER executes location.href.
    drv_bad = _HrefCheckingDriver()
    cli_bad = _make_client(drv_bad)
    drv_bad.sticky_wrong_frame = "F_Navi"
    with pytest.raises(SpaceInvasionAuthError, match="Focused frame mismatch navigating F_Hauptframe"):
        cli_bad._frames.open_frame_url_with_retry(
            "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalGalaxy&sid=t1",
            expected_action="internalGalaxy",
        )
    assert drv_bad.nav_attempts == []
    assert get_tracked_frame(cli_bad._state) is None

    # 2) wait_frame_ready timeout, guard/budget errors, driver swap, release_pooled_checkout, and close clear focus.
    drv_to = _HrefCheckingDriver()
    cli_to = _make_client(drv_to)
    cli_to._switch_frame("F_Hauptframe")
    assert get_tracked_frame(cli_to._state) == "F_Hauptframe"
    drv_to.timeout = 0.05  # type: ignore[attr-defined]
    cli_to.timeout = 0.06
    drv_to.nav_token = "stuck-tok"
    with patch("backend.session.client.time.sleep", return_value=None):
        with pytest.raises(SpaceInvasionAuthError, match="Timed out waiting for frame F_Hauptframe"):
            cli_to._wait_frame_ready("F_Hauptframe", expected_action="internalBuildings", nav_token="stuck-tok")
    assert get_tracked_frame(cli_to._state) is None

    # SyncBudgetTimeoutError and RateLimitError inside wait_frame_ready also clear tracked frame.
    cli_to.timeout = 2.0
    cli_to._switch_frame("F_Hauptframe")
    drv_to.frames["F_Hauptframe"]["html"] = (
        "<!doctype html><html><body><div>You have made more than 25 page views in the last minute.</div></body></html>"
    )
    drv_to.probe_results = [
        {"ready": "complete", "href": drv_to.frames["F_Hauptframe"]["href"], "token": None, "fid": "F_Hauptframe"}
    ]
    with pytest.raises(RateLimitError):
        cli_to._wait_frame_ready("F_Hauptframe", expected_action="internalBuildings", nav_token="old")
    assert get_tracked_frame(cli_to._state) is None

    cli_to._switch_frame("F_Hauptframe")
    with bind_poll_deadline(-1.0, label="test_budget"), pytest.raises(SyncBudgetTimeoutError):
        cli_to._wait_frame_ready("F_Hauptframe", expected_action="internalBuildings", nav_token="stuck-tok")
    assert get_tracked_frame(cli_to._state) is None

    # release_pooled_checkout, driver swap, and close clear tracked frame even when reset_frame_on_close=False.
    cli_to._switch_frame("F_Hauptframe")
    assert get_tracked_frame(cli_to._state) == "F_Hauptframe"
    cli_to._state.reset_frame_on_close = False
    assert cli_to.release_pooled_checkout() is True
    assert get_tracked_frame(cli_to._state) is None

    cli_to._switch_frame("F_Hauptframe")
    cli_to.driver = _HrefCheckingDriver()  # type: ignore[assignment]
    assert get_tracked_frame(cli_to._state) is None

    cli_to._switch_frame("F_Hauptframe")
    cli_to._state.reset_frame_on_close = False
    cli_to.close()
    assert get_tracked_frame(cli_to._state) is None

    # 3) internalMessages waits past "interactive" for "complete" so top-bar `.js-msg-all-top` handlers finish binding.
    drv_msg = _HrefCheckingDriver()
    cli_msg = _make_client(drv_msg)
    msg_html = (
        "<!doctype html><html><body><form name='messages'>"
        "<input type='checkbox' name='checkTop' class='js-msg-all-top' data-bound='1'>"
        "<input type='checkbox' name='check_9901' value='1'>"
        "<select name='todo_top'><option value='DELETED'>Delete</option></select>"
        "<input type='submit' name='todoTopGo' value='Proceed'></form></body></html>"
    )
    drv_msg.frames["F_Hauptframe"]["href"] = (
        "https://uni.test/indexInternal.es?action=internalMessages&type=spio&sid=t1"
    )
    drv_msg.frames["F_Hauptframe"]["html"] = msg_html
    drv_msg.probe_results = [
        {"ready": "interactive", "href": drv_msg.frames["F_Hauptframe"]["href"], "token": None, "fid": "F_Hauptframe"},
        {"ready": "complete", "href": drv_msg.frames["F_Hauptframe"]["href"], "token": None, "fid": "F_Hauptframe"},
    ]
    with patch("backend.session.client.time.sleep", return_value=None):
        got_msg = cli_msg._wait_frame_ready("F_Hauptframe", expected_action="internalMessages", nav_token="old")
    assert got_msg == msg_html
    assert drv_msg.page_source_calls == 1
    assert drv_msg.probe_results == []


def test_messages_delete_live_select_all_verifies_row_checkboxes_before_submit() -> None:
    """When live `checkTop` fails to toggle row boxes, fall back to `#check` or abort instead of dead submit."""
    msg_html = (
        "<!doctype html><html><body><form name='messages'>"
        "<input type='checkbox' name='checkTop' class='js-msg-all-top'>"
        "<input type='checkbox' name='check_9901' value='1'>"
        "<input type='checkbox' id='check' name='check' value='Check'>"
        "<select name='todo_top'><option value='DELETED'>Delete</option></select>"
        "<input type='submit' name='todoTopGo' value='Proceed'></form></body></html>"
    )

    class _FakeCb:
        def __init__(self, attrs: dict[str, str], on_click: Callable[[], None] | None = None) -> None:
            self._attrs = attrs
            self._selected = False
            self._on_click = on_click
            self.clicks = 0

        def get_attribute(self, name: str) -> str:
            return self._attrs.get(name, "")

        def is_displayed(self) -> bool:
            return True

        def is_enabled(self) -> bool:
            return True

        def is_selected(self) -> bool:
            return self._selected

        def click(self) -> None:
            self.clicks += 1
            if self._attrs.get("type") == "checkbox":
                self._selected = not self._selected
            if self._on_click is not None:
                self._on_click()

    class _FakeSel(_FakeCb):
        @property
        def tag_name(self) -> str:
            return "select"

        def get_dom_attribute(self, name: str) -> str | None:
            return None

        def find_elements(self, by: str, val: str) -> list[object]:
            return [
                type(
                    "_Opt",
                    (),
                    {
                        "get_attribute": lambda _s, k: "DELETED" if k in ("value", "index") else "",
                        "text": "Delete",
                        "is_selected": lambda _s: True,
                        "is_enabled": lambda _s: True,
                        "click": lambda _s: None,
                    },
                )()
            ]

    cb_top = _FakeCb({"type": "checkbox", "name": "checkTop", "class": "js-msg-all-top"})
    cb_row = _FakeCb({"type": "checkbox", "name": "check_9901", "value": "1"})
    cb_bot = _FakeCb({"type": "checkbox", "id": "check", "name": "check"})
    sel_top = _FakeSel({"name": "todo_top"})
    btn_sub = _FakeCb({"type": "submit", "name": "todoTopGo"})

    class _Form:
        def is_displayed(self) -> bool:
            return True

        def find_elements(self, by: str, css: str) -> list[object]:
            if css == 'form[name="messages"]':
                return [self]
            if css == 'select[name="todo_top"], select[name="todo"]':
                return [sel_top]
            if css in ('input[name="checkTop"]', 'input[type="checkbox"][name="checkTop"]'):
                return [cb_top]
            if css in ('input[name^="check_"]', 'input[type="checkbox"][name="check_9901"]'):
                return [cb_row]
            if css in ("input#check", 'input[name="check"]'):
                return [cb_bot]
            if "todoTopGo" in css or "submit" in css:
                return [btn_sub]
            return []

    form = _Form()

    class _LiveMsgDrv(_SeleniumLikeFakeDriver):
        def __init__(self) -> None:
            super().__init__()
            self.frames["F_Hauptframe"]["html"] = msg_html
            self.frames["F_Hauptframe"]["href"] = "https://uni.test/indexInternal.es?action=internalMessages&type=spio"

        def find_elements(self, by: str, val: str) -> list[object]:
            if val == "F_Hauptframe":
                return [self.frames["F_Hauptframe"]["el"]]
            return form.find_elements(by, val)

    drv_live = _LiveMsgDrv()
    cli_live = _make_client(drv_live)
    with (
        patch("backend.session.client._messages_delete_dom.is_real_selenium_driver", return_value=True),
        patch("backend.session.client._messages_dom.is_real_selenium_driver", return_value=True),
    ):
        ok, post_html = cli_live.delete_messages_on_current_page(["9901"], all_on_page_persisted=True)
    assert ok is False
    assert post_html == msg_html
    assert cb_top.clicks == 1
    assert cb_bot.clicks == 1
    assert btn_sub.clicks == 0
    assert any("select_all did not check row checkboxes" in w for w in cli_live.last_message_ui_warnings)

    # When bottom `#check` fallback successfully toggles the row checkbox, delete proceeds to submit.
    cb_top2 = _FakeCb({"type": "checkbox", "name": "checkTop", "class": "js-msg-all-top"})
    cb_row2 = _FakeCb({"type": "checkbox", "name": "check_9901", "value": "1"})
    cb_bot2 = _FakeCb(
        {"type": "checkbox", "id": "check", "name": "check"},
        on_click=lambda: setattr(cb_row2, "_selected", True),
    )

    class _FormFallback(_Form):
        def find_elements(self, by: str, css: str) -> list[object]:
            if css in ('input[name="checkTop"]', 'input[type="checkbox"][name="checkTop"]'):
                return [cb_top2]
            if css in ('input[name^="check_"]', 'input[type="checkbox"][name="check_9901"]'):
                return [cb_row2]
            if css in ("input#check", 'input[name="check"]'):
                return [cb_bot2]
            return super().find_elements(by, css)

    drv_fb = _LiveMsgDrv()
    form = _FormFallback()
    drv_fb.probe_results = [
        {
            "ready": "complete",
            "href": "https://uni.test/indexInternal.es?action=internalMessages&type=spio",
            "token": None,
            "fid": "F_Hauptframe",
        }
    ]
    btn_sub._on_click = lambda: drv_fb.frames["F_Hauptframe"].update(
        {"html": "<!doctype html><html><body><form name='messages'>Empty</form></body></html>"}
    )
    cli_fb = _make_client(drv_fb)
    with (
        patch("backend.session.client._messages_delete_dom.is_real_selenium_driver", return_value=True),
        patch("backend.session.client._messages_dom.is_real_selenium_driver", return_value=True),
    ):
        ok2, _ = cli_fb.delete_messages_on_current_page(["9901"], all_on_page_persisted=True)
    assert ok2 is True
    assert cb_top2.clicks == 1
    assert cb_bot2.clicks == 1
    assert btn_sub.clicks == 1


def test_login_with_browser_resets_default_content_and_keeps_normal_strategy(tmp_path: object) -> None:
    """Verify #1948: login portal stays on `page_load_strategy='normal'` and resets frame focus before `driver.get`."""
    from pathlib import Path

    events: list[str] = []

    class _PortalDrv:
        def __init__(self) -> None:
            self.window_handles = ["tab-1"]
            self.current_window_handle = "tab-1"
            self.current_url = "https://spaceinvasion.bitmeup.com/indexGame.es?sid=stale"
            self.page_source = "<html><body>Portal Logged In</body></html>"
            self.title = "SpaceInvasion"
            self.switch_to = type(
                "_Sw",
                (),
                {
                    "default_content": lambda _s: events.append("default_content"),
                    "window": lambda _s, h: events.append(f"window:{h}"),
                },
            )()

        def get_cookies(self) -> list[dict[str, object]]:
            return [{"name": "PHPSESSID", "value": "abc", "domain": ".bitmeup.com", "path": "/"}]

        def get(self, url: str) -> None:
            events.append(f"get:{url}")
            self.current_url = "https://spaceinvasion.bitmeup.com/indexGame.es?sid=new"

        def find_element(self, by: str, val: str) -> object:
            raise NoSuchElementException(val)

        def find_elements(self, by: str, val: str) -> list[object]:
            return []

    drv = _PortalDrv()
    with (
        patch("backend.session._browser_portal.is_in_game_tab", return_value=False),
        patch("backend.session._browser_portal._is_portal_authenticated", return_value=True),
        patch("backend.session._browser_portal._wait_for_landing_ready", return_value=True),
        patch(
            "backend.session._browser_portal._resolve_and_enter_universe",
            side_effect=lambda *a, **kw: ("uni31", kw["cookie_path"], kw["cookie_names"]),
        ),
    ):
        login_with_browser(
            Credentials(email="a@example.com", password="pw"),
            config=BrowserConfig(profile_dir=Path(str(tmp_path)) / "prof"),
            session_dir=Path(str(tmp_path)),
            driver_factory=lambda _cfg: drv,
            require_in_game=False,
        )
    assert "default_content" in events
    assert any(e.startswith("get:") for e in events)
    get_idx = next(i for i, e in enumerate(events) if e.startswith("get:"))
    assert "default_content" in events[:get_idx]


def test_page_speed_2_send_fleet_finish_and_step2_form_dialects() -> None:
    """Verify Step 2 `name='fleet'` interactive readiness and `internalSendFleetFinish` early exit."""
    assert (
        resolve_interactive_wait_action(
            None,
            "https://uni.test/indexInternal.es?action=internalSendFleet&step=launch&sid=s1",
            "internalSendFleetFinish",
        )
        == "internalSendFleetFinish"
    )
    assert (
        resolve_interactive_wait_action(
            None,
            "https://uni.test/indexInternal.es?action=internalFleet&sid=s1",
            "internalSendFleetFinish",
        )
        == "internalSendFleetFinish"
    )
    assert (
        resolve_interactive_wait_action(
            None,
            "https://uni.test/fleeterr.es?msg=1",
            "internalSendFleetFinish",
        )
        == "internalSendFleetFinish"
    )
    assert (
        resolve_interactive_wait_action(
            None,
            "https://uni.test/indexInternal.es?action=internalBuildings&sid=s1",
            "internalSendFleetFinish",
        )
        is None
    )

    step2_name_fleet_html = (
        "<!doctype html><html><body>"
        "<form name='fleet' method='POST' action='indexInternal.es'>"
        "<input type='radio' name='todo' value='ATTACK'>"
        "<input id='goButton' type='submit' value='Start'>"
        "</form></body></html>"
    )
    assert is_interactive_dom_usable(
        "internalSendFleet",
        "https://uni.test/indexInternal.es?action=internalSendFleet&sid=s1",
        step2_name_fleet_html,
    )

    confirm_html = (
        "<!doctype html><html><body>"
        "<div class='success'>Fleet dispatched</div>"
        "<div class='planet-chooser'>P1</div>"
        "</body></html>"
    )
    drv = _SeleniumLikeFakeDriver()
    cli = _make_client(drv)
    fin_url = "https://uni.test/indexInternal.es?action=internalSendFleet&step=launch&sid=s1"
    drv.frames["F_Hauptframe"]["href"] = fin_url
    drv.frames["F_Hauptframe"]["html"] = confirm_html
    drv.probe_results = [
        {
            "ready": "interactive",
            "href": fin_url,
            "token": "new-tok",
            "fid": "F_Hauptframe",
            "nav": {"rs": 5, "re": 12, "di": 40, "dc": 0},
        }
    ]
    samples: list[PageLoadTimingSample] = []
    cli._switch_frame("F_Hauptframe")
    with page_timing_session_scope(samples.append):
        from backend.core.page_timing import begin_page_load, flush_active_page_load, page_nav_trigger_scope

        # Even if stale `note_requested_page("internalMessages")` precedes `internalSendFleetFinish`, active timing wins.
        note_requested_page("internalMessages")
        begin_page_load("internalSendFleetFinish")
        with page_nav_trigger_scope("internalSendFleetFinish"):
            pass
        got = cli._wait_frame_ready("F_Hauptframe", nav_token="old-tok")
        flush_active_page_load()
    note_requested_page("")
    assert got == confirm_html
    assert drv.probe_results == []
    assert drv.page_source_calls == 1
    assert len(samples) == 1 and samples[0].used_nav_timing is True
    assert samples[0].page_kind == "internalSendFleetFinish"
