"""Unit tests for frame-ipc-fast: compound planets probe, frame focus cache, and early interactive DOM."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import re
from unittest.mock import MagicMock, patch

import pytest
from selenium.common.exceptions import NoSuchFrameException, StaleElementReferenceException, WebDriverException
from selenium.webdriver.common.by import By

from backend.core.page_timing import PageLoadTimingSample, page_timing_session_scope
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.browser import attach_chrome_driver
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


def test_attach_chrome_driver_sets_page_load_strategy_none_and_interactive_dom_rules() -> None:
    captured: list[object] = []

    class _FakeChrome:
        def __init__(self, *, options: object, service: object) -> None:
            captured.append(options)
            self.capabilities = {"pageLoadStrategy": getattr(options, "page_load_strategy", None)}

    with (
        patch("backend.session.browser.is_debug_port_open", return_value=True),
        patch("selenium.webdriver.Chrome", side_effect=_FakeChrome),
        patch("selenium.webdriver.chrome.service.Service", return_value=object()),
        patch("backend.session._browser_driver.configure_driver_timeouts"),
    ):
        drv = attach_chrome_driver(port=19444, timeout=12.0)

    assert len(captured) == 1
    assert getattr(captured[0], "debugger_address") == "127.0.0.1:19444"
    assert getattr(captured[0], "page_load_strategy") == "none"
    assert drv.capabilities["pageLoadStrategy"] == "none"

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
        (
            "internalMessages",
            "<!doctype html><html><body><table class='messages'><tr><td>Spying msg</td></tr></table></body></html>",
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
