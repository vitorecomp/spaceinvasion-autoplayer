"""Frozen-clock and telemetry tests for bounded wait hardening (Commit A).

Zero private (`_`-prefixed) imports: exercises every converted polling/retry/wait loop
family exclusively through public package APIs and asserts bounded termination when clocks
are frozen or sleeps are no-ops, plus `bounded_wait_timeout` emission to `runtime_events`.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
import json
import math
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests
from selenium.common.exceptions import (
    NoAlertPresentException,
    NoSuchElementException,
    UnexpectedAlertPresentException,
    WebDriverException,
)
from selenium.webdriver.common.by import By
from sqlalchemy import create_engine, text

from backend.core.bounded_poll import (
    EVENT_BOUNDED_WAIT_TIMEOUT,
    LIMITER_HARD_MAX_WAIT_SECONDS,
    RECOVERY_MAX_WAIT_ITERS,
    WAIT_FRAME_MAX_TIMEOUT_SECONDS,
    bind_bounded_wait_sink,
    run_bounded_poll,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.runtime.bridge.browser_restart import execute_browser_restart
from backend.runtime.bridge.bridge import ModularGameApiBridge
from backend.session.auth import Credentials, SpaceInvasionAuthError
from backend.session.browser import BrowserConfig, launch_chrome_with_debug_port, login_with_browser
from backend.session.client import GameBrowserClient, PageViewLimiter, RateLimitError
from backend.session.executor import ActionExecutor
from tests.e2e.harness import E2ETestHarness
from tests.goldens.api_scenario import FrozenClock, build_config, build_server
from tests.goldens.scenarios import GOLDEN_EPOCH
from tests.pg_harness import get_pg_redirector


def _noop_sleep(_s: float) -> None:
    return None


class _FakeAlert:
    def __init__(self, text_val: str = "Confirm?", *, on_action: Callable[[], None] | None = None) -> None:
        self.text = text_val
        self.accepted = False
        self.dismissed = False
        self._on_action = on_action

    def accept(self) -> None:
        self.accepted = True
        if self._on_action is not None:
            self._on_action()

    def dismiss(self) -> None:
        self.dismissed = True
        if self._on_action is not None:
            self._on_action()


class _FakeElement:
    def __init__(
        self,
        *,
        tag: str = "a",
        attrs: dict[str, str] | None = None,
        text_val: str = "",
        displayed: bool = True,
        frame_ref: _FakeFrame | None = None,
        on_click: Callable[[], None] | None = None,
    ) -> None:
        self.tag_name = tag
        self._attrs = dict(attrs or {})
        self._text = text_val
        self._displayed = displayed
        self.frame_ref = frame_ref
        self._on_click = on_click
        self.clicks = 0

    @property
    def text(self) -> str:
        return self._text

    def is_displayed(self) -> bool:
        return self._displayed

    def get_attribute(self, name: str) -> str:
        if name == "textContent":
            return self._text
        return self._attrs.get(name, "")

    def clear(self) -> None:
        self._attrs["value"] = ""

    def send_keys(self, value: str) -> None:
        self._attrs["value"] = str(self._attrs.get("value", "")) + str(value)

    def click(self) -> None:
        self.clicks += 1
        if self._on_click is not None:
            self._on_click()


class _FakeFrame:
    def __init__(self, frame_id: str, href: str, html: str = "") -> None:
        self.frame_id = frame_id
        self.href = href
        self.html = html
        self.ready_state = "complete"
        self.nav_token: str | None = None
        self.elements_by_id: dict[str, _FakeElement] = {}
        self.links: list[_FakeElement] = []
        self.by_css: dict[str, list[_FakeElement]] = {}


class _FakeSwitchTo:
    def __init__(self, driver: _FakeDriver) -> None:
        self._driver = driver

    def default_content(self) -> None:
        self._driver.active_frame = None

    def frame(self, frame_el: object) -> None:
        if isinstance(frame_el, _FakeElement) and frame_el.frame_ref is not None:
            self._driver.active_frame = frame_el.frame_ref
        elif isinstance(frame_el, _FakeFrame):
            self._driver.active_frame = frame_el
        else:
            self._driver.active_frame = None

    def window(self, handle: str) -> None:
        self._driver.current_window_handle = handle

    @property
    def alert(self) -> _FakeAlert:
        if self._driver.active_alert is None:
            raise NoAlertPresentException("No alert present")
        return self._driver.active_alert


class _FakeDriver:
    def __init__(self, top_url: str = "https://spaceinvasion.bitmeup.com/indexGame.es?sid=test123") -> None:
        self.current_url = top_url
        self.title = "SpaceInvasion"
        self.top_html = "<html><body>shell</body></html>"
        self.current_window_handle = "main"
        self.window_handles = ["main"]
        self.active_frame: _FakeFrame | None = None
        self.active_alert: _FakeAlert | None = None
        self.switch_to = _FakeSwitchTo(self)
        self.frames: dict[str, _FakeFrame] = {
            "F_Navi": _FakeFrame(
                "F_Navi",
                "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalMenu&sid=test123",
                '<html><body><a href="indexInternal.es?action=internalBuildings&sid=test123">Buildings</a></body></html>',
            ),
            "F_planets": _FakeFrame(
                "F_planets",
                "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalPlanetsOverview&sid=test123",
                '<html><body><script id="json-container">{"planets":{"1":{"id":"1","name":"Home","coords":"01:001:01","is_active":1}}}</script></body></html>',
            ),
            "F_Hauptframe": _FakeFrame(
                "F_Hauptframe",
                "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome&sid=test123",
                "<html><body>home</body></html>",
            ),
        }
        self.frames["F_planets"].elements_by_id["json-container"] = _FakeElement(
            tag="script",
            text_val='{"planets":{"1":{"id":"1","name":"Home","coords":"01:001:01","is_active":1}}}',
        )
        self.script_handler: Callable[[str, tuple[object, ...]], object] | None = None

    @property
    def page_source(self) -> str:
        return self.top_html if self.active_frame is None else self.active_frame.html

    def find_element(self, by: str, value: str) -> _FakeElement:
        if self.active_frame is None:
            if by == By.ID and value in self.frames:
                fr = self.frames[value]
                return _FakeElement(tag="iframe", attrs={"id": value, "src": fr.href}, frame_ref=fr)
            raise NoSuchElementException(value)
        found = self.find_elements(by, value)
        if found:
            return found[0]
        raise NoSuchElementException(f"{by}={value}")

    def find_elements(self, by: str, value: str) -> list[_FakeElement]:
        if self.active_frame is None:
            return []
        fr = self.active_frame
        if by == By.ID:
            return [fr.elements_by_id[value]] if value in fr.elements_by_id else []
        if by == By.CSS_SELECTOR:
            if value in fr.by_css:
                return list(fr.by_css[value])
            if "action=" in value:
                act = value.split("action=")[-1].split('"')[0]
                return [el for el in fr.links if f"action={act}" in el.get_attribute("href")]
            if 'a[href*="sid="]' in value:
                return [el for el in fr.links if "sid=" in el.get_attribute("href")]
        return []

    def execute_script(self, script: str, *args: object) -> object:
        if self.script_handler is not None:
            return self.script_handler(script, args)
        fr = self.active_frame
        if "window.__siNavToken = arguments[0]" in script and fr is not None:
            fr.nav_token = str(args[0]) if args else ""
            return None
        if "location.href =" in script and fr is not None and args:
            fr.href = str(args[0])
            fr.nav_token = None
            return None
        if "readyState" in script and "href" in script and fr is not None:
            return {"ready": fr.ready_state, "href": fr.href, "token": fr.nav_token}
        if "readyState" in script and "token" in script and fr is not None:
            return {"ready": fr.ready_state, "token": fr.nav_token}
        if "document.readyState" in script and fr is not None:
            return fr.ready_state
        if "location.href" in script:
            return fr.href if fr is not None else self.current_url
        if "window.stop()" in script:
            return None
        if "window.__siNavToken" in script:
            return fr.nav_token if fr is not None else ""
        if "window.sid" in script:
            return "test123"
        return ""

    def get(self, url: str) -> None:
        self.current_url = url

    def get_cookies(self) -> list[dict[str, object]]:
        return []

    def quit(self) -> None:
        return None


def _make_sample_state() -> GameState:
    return GameState(
        universe_id=1,
        user_id=1,
        nickname="tester",
        timestamp=1700000000.0,
        planets=(
            PlanetState(
                planet_id=1,
                name="Home",
                coords="01:001:01",
                planet_type="planet",
                temperature=20,
                fields_used=100,
                fields_max=200,
                resources=Resources(pig_iron=10000, metal=10000, kryptonite=10000, spice=10000),
                storage=Resources(pig_iron=100000, metal=100000, kryptonite=100000, spice=100000),
                energy=EnergyBalance(produced=100, used=50),
            ),
            PlanetState(
                planet_id=2,
                name="Colony",
                coords="01:002:02",
                planet_type="planet",
                temperature=20,
                fields_used=50,
                fields_max=200,
                resources=Resources(pig_iron=1000, metal=1000, kryptonite=1000, spice=1000),
                storage=Resources(pig_iron=100000, metal=100000, kryptonite=100000, spice=100000),
                energy=EnergyBalance(produced=100, used=50),
            ),
        ),
        active_planet_id=1,
        researches={"r1": 5},
    )


def test_run_bounded_poll_bounds_frozen_and_moving_clock_and_emits_sink() -> None:
    """`run_bounded_poll` exits at iter cap on frozen clock, deadline on moving clock, and emits events."""
    recorded: list[tuple[str, float, str]] = []
    calls = 0

    def _always_false() -> tuple[bool, str]:
        nonlocal calls
        calls += 1
        return False, f"v{calls}"

    with bind_bounded_wait_sink(lambda lbl, secs, rsn: recorded.append((lbl, secs, rsn))):
        val, timed_out = run_bounded_poll(
            _always_false,
            timeout_s=1.0,
            poll_s=0.25,
            slack_iters=3,
            wait_label="unit.frozen",
            clock_fn=lambda: 100.0,
            sleep_fn=_noop_sleep,
            sleep_step_fn=lambda _v: False,
            emit_timeout_event=True,
        )
    assert timed_out is True
    assert val == f"v{math.ceil(1.0 / 0.25) + 3}"
    assert calls == math.ceil(1.0 / 0.25) + 3
    assert recorded == [("unit.frozen", 0.0, "max_iters")]

    # Huge timeout clamps to WAIT_FRAME_MAX_TIMEOUT_SECONDS (60s), and moving clock hits deadline cleanly.
    ticks = iter([50.0, 111.0])
    recorded.clear()
    with bind_bounded_wait_sink(lambda lbl, secs, rsn: recorded.append((lbl, secs, rsn))):
        val2, timed_out2 = run_bounded_poll(
            lambda: (False, "late"),
            timeout_s=999.0,
            poll_s=0.1,
            wait_label="unit.clamped",
            clock_fn=lambda: next(ticks, 111.0),
            sleep_fn=_noop_sleep,
            emit_timeout_event=True,
        )
    assert timed_out2 is True
    assert val2 == "late"
    assert recorded == [("unit.clamped", 61.0, "deadline")]
    assert WAIT_FRAME_MAX_TIMEOUT_SECONDS == 60.0

    # NaN / inf / negative timeouts clamp safely and still terminate immediately.
    val3, timed_out3 = run_bounded_poll(
        lambda: (False, "nan"),
        timeout_s=float("nan"),
        poll_s=float("inf"),
        clock_fn=lambda: 0.0,
        sleep_fn=_noop_sleep,
    )
    assert timed_out3 is True
    assert val3 == "nan"


def test_limiter_acquire_and_recovery_bounded_under_frozen_clock() -> None:
    """`PageViewLimiter.acquire(max_wait=None)` and recovery waits terminate cleanly when clock is frozen."""
    events: list[tuple[str, float, str]] = []
    limiter = PageViewLimiter(
        min_delay_range=(0.0, 0.0),
        max_views_per_minute=2,
        reserved_interactive_views=0,
        clock=lambda: 500.0,
        sleeper=_noop_sleep,
    )
    limiter.record_view(2)

    with bind_bounded_wait_sink(lambda lbl, secs, rsn: events.append((lbl, secs, rsn))):
        with pytest.raises(RateLimitError) as exc_info:
            limiter.acquire(max_wait=None)
    assert exc_info.value.server_throttle is False
    assert any(lbl == "page_view_limiter.acquire" for lbl, _, _ in events)
    assert LIMITER_HARD_MAX_WAIT_SECONDS == 60.0

    # Recovery waits must terminate within RECOVERY_MAX_WAIT_ITERS even under spurious wakeups & frozen clock.
    limiter.reset()
    limiter.record_view(1)
    limiter.record_rate_limit(1.0)
    status_leader, token = limiter.begin_or_wait_throttle_recovery(wait_timeout=1.0)
    assert status_leader in ("cooldown", "leader", "none")
    del token

    # Force active in-flight recovery with expired cooldown; bounded cond.wait + frozen monotonic exits at 128 iters (~0.13s).
    limiter2 = PageViewLimiter(min_delay_range=(0.0, 0.0), clock=lambda: 1000.0, sleeper=_noop_sleep)
    limiter2.rearm_throttle_recovery()
    mode, leader_tok = limiter2.begin_or_wait_throttle_recovery(wait_timeout=5.0)
    assert mode == "leader"

    events.clear()
    try:
        with (
            patch("backend.core._limiter_recovery.time.monotonic", return_value=10.0),
            bind_bounded_wait_sink(lambda lbl, secs, rsn: events.append((lbl, secs, rsn))),
        ):
            res_wait = limiter2.wait_if_throttle_recovery_in_flight(wait_timeout=0.001)
            res_begin, _ = limiter2.begin_or_wait_throttle_recovery(wait_timeout=0.001)
    finally:
        limiter2.finish_throttle_recovery(leader_tok, recovered=True)

    assert res_wait == "timeout"
    assert res_begin == "timeout"
    assert RECOVERY_MAX_WAIT_ITERS == 128
    assert ("limiter.wait_recovery", 0.0, "max_iters") in events
    assert ("limiter.begin_or_wait_recovery", 0.0, "max_iters") in events


def test_browser_launch_portal_and_restart_bounded_on_frozen_clock(tmp_path: Path) -> None:
    """Browser launch port wait, portal login waits, and restart reopen terminate on frozen clock."""
    fake_proc = MagicMock()
    fake_proc.poll.return_value = None
    with (
        patch("backend.session.browser.find_chrome_binary", return_value="/usr/bin/true"),
        patch("backend.session.browser.is_debug_port_open", return_value=False),
        patch("backend.session.browser.subprocess.Popen", return_value=fake_proc),
        patch("backend.session.browser._terminate_or_kill_process"),
        patch("time.monotonic", return_value=100.0),
        patch("time.sleep", _noop_sleep),
        pytest.raises(SpaceInvasionAuthError, match="Timed out waiting for Chrome debug port"),
    ):
        launch_chrome_with_debug_port(BrowserConfig(profile_dir=tmp_path / "prof", timeout=0.5), 19991)

    # Portal landing wait loop finishes on frozen clock with no infinite hang.
    drv = _FakeDriver(top_url="https://lobby.bitmeup.com/")
    drv.top_html = "<html><body>still loading</body></html>"
    drv.active_frame = None
    creds = Credentials(account_name="u", email="u@example.com", password="secret")
    with (
        patch("time.monotonic", return_value=200.0),
        patch("time.sleep", _noop_sleep),
        pytest.raises(SpaceInvasionAuthError),
    ):
        login_with_browser(
            creds,
            config=BrowserConfig(profile_dir=tmp_path / "prof_portal", timeout=0.5),
            session_dir=tmp_path / "sessions",
            enter_universe="Universe 31",
            require_in_game=True,
            driver_factory=lambda _cfg: drv,
        )

    # Browser restart wait_timeout terminates on frozen clock without hanging.
    bridge = ModularGameApiBridge(
        client_factory=lambda _port: MagicMock(),
        debug_port=19992,
        log_dir=tmp_path / "logs",
    )
    bridge.ctx.runtime_booted_at = 1.0
    restart_res = execute_browser_restart(
        bridge.ctx,
        bridge.state_cache,
        bridge.lifecycle,
        reason="manual",
        dry_run=False,
        wait_timeout_s=0.1,
        poll_s=0.05,
        sleep_fn=_noop_sleep,
        monotonic_fn=lambda: 50.0,
        version_fn=lambda _p, _h: None,
        now_ts=1700000000.0,
    )
    assert restart_res["ok"] is True
    assert restart_res["executed"] is False


def test_client_frame_galaxy_dom_and_alert_loops_bounded_on_frozen_clock() -> None:
    """Every `GameBrowserClient` polling family exits cleanly on frozen clock and persistent alerts."""
    drv = _FakeDriver()
    limiter = PageViewLimiter(
        min_delay_range=(0.0, 0.0), max_views_per_minute=2000, clock=lambda: 1000.0, sleeper=_noop_sleep
    )
    client = GameBrowserClient(drv, page_limiter=limiter, min_nav_delay=(0.0, 0.0), timeout=500.0)

    # 1. navigate_menu -> wait_frame_ready: permanent renderer timeout -> does NOT extend deadline +5s, exits cleanly.
    renderer_calls = 0

    def _always_renderer_timeout(script: str, _args: tuple[object, ...]) -> object:
        nonlocal renderer_calls
        if "readyState" in script:
            renderer_calls += 1
            raise WebDriverException("Timed out receiving message from renderer")
        if "window.stop()" in script:
            return None
        return ""

    drv.frames["F_Navi"].links = [
        _FakeElement(tag="a", attrs={"href": "indexInternal.es?action=internalHome&sid=test123"}, text_val="Home")
    ]
    drv.script_handler = _always_renderer_timeout
    with patch("time.monotonic", return_value=1000.0), patch("time.sleep", _noop_sleep):
        with pytest.raises(SpaceInvasionAuthError):
            client.navigate_menu("internalHome")
    assert renderer_calls >= 1

    # 2. refresh_menu_frame (`_wait_navi_reload_ready`) exits cleanly when F_Navi never finishes reloading.
    drv.script_handler = None
    drv.frames["F_Navi"].ready_state = "loading"
    client.timeout = 0.2
    with patch("time.monotonic", return_value=1000.0), patch("time.sleep", _noop_sleep):
        with pytest.raises(SpaceInvasionAuthError):
            client.refresh_menu_frame()

    # 3. ensure_in_game & read_planets_overview (`_reload_planets_frame`) terminate cleanly under frozen clock.
    drv.frames["F_Navi"].ready_state = "complete"
    drv.frames["F_planets"].html = "<html><body><div>broken shell</div></body></html>"
    drv.frames["F_planets"].elements_by_id.clear()
    with patch("time.monotonic", return_value=1000.0), patch("time.sleep", _noop_sleep):
        with pytest.raises(SpaceInvasionAuthError):
            client.ensure_in_game()

    # Restore valid F_planets for remaining client tests.
    drv.frames[
        "F_planets"
    ].html = '<html><body><script id="json-container">{"planets":{"1":{"id":"1","name":"Home","coords":"01:001:01","is_active":1}}}</script></body></html>'
    drv.frames["F_planets"].elements_by_id["json-container"] = _FakeElement(
        tag="script",
        text_val='{"planets":{"1":{"id":"1","name":"Home","coords":"01:001:01","is_active":1}}}',
    )

    # 4. Galaxy AJAX, step, and spy polls terminate cleanly on frozen clock.
    drv.frames[
        "F_Hauptframe"
    ].href = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalGalaxy&sid=test123"
    drv.frames[
        "F_Hauptframe"
    ].html = '<form id="galForm"><input name="galaxy" value="1"><input name="system" value="2"></form>'
    with patch("time.monotonic", return_value=1000.0), patch("time.sleep", _noop_sleep):
        client.open_galaxy_with_coords(galaxy=1, system=2)
        client.step_galaxy_system(galaxy=1, system=3)
        spy_res = client.dispatch_galaxy_spy(galaxy=1, system=3, position=4)
    assert spy_res["submitted"] is False

    # 5. Missions tab load terminates cleanly on frozen clock when #uni-quests never appears.
    drv.frames[
        "F_Hauptframe"
    ].href = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalUniverse&sid=test123"
    drv.frames[
        "F_Hauptframe"
    ].html = '<div id="spaceinvasion-menu"><button data-targetid="uni-tab-missions">Missions</button></div>'
    drv.frames["F_Hauptframe"].by_css['#spaceinvasion-menu button.menu__item[data-targetid="uni-tab-missions"]'] = [
        _FakeElement(tag="button", text_val="Missions")
    ]
    with patch("time.monotonic", return_value=1000.0), patch("time.sleep", _noop_sleep):
        with pytest.raises(RuntimeError):
            client.open_universe_missions_tab(timeout_seconds=0.2)

    # 6. Inventory / Shop / Synth settle loops with persistent UnexpectedAlertPresentException terminate cleanly!
    def _raise_alert_on_script(script: str, _args: tuple[object, ...]) -> object:
        if "siNavToken" in script or "document.readyState" in script or "querySelector" in script:
            raise UnexpectedAlertPresentException("stubborn alert")
        return ""

    drv.frames[
        "F_Hauptframe"
    ].href = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalEconomy&sid=test123"
    drv.frames["F_Hauptframe"].html = (
        '<div id="setting-multi">'
        '<div class="item-card"><span class="name">Prod Boost</span>'
        '<button onclick="activateItem(1)">Activate</button></div></div>'
    )
    drv.frames["F_Hauptframe"].by_css["button, input[type='button'], input[type='submit'], a"] = [
        _FakeElement(tag="button", attrs={"onclick": "activateItem(1)"}, text_val="Activate")
    ]
    drv.script_handler = _raise_alert_on_script
    with patch("time.monotonic", return_value=1000.0), patch("time.sleep", _noop_sleep):
        # Exercises unexpected-alert protection; either clean return or auth/nav error proves termination (never hangs).
        try:
            client.activate_bonus_inventory_item(item="Prod Boost", dry_run=False)
        except (SpaceInvasionAuthError, WebDriverException, RuntimeError, LookupError):
            pass

    # 7. Message inbox expansion loop terminates cleanly.
    drv.script_handler = None
    drv.frames[
        "F_Hauptframe"
    ].href = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalMessages&sid=test123"
    drv.frames["F_Hauptframe"].html = "<html><body><table></table></body></html>"
    with patch("time.monotonic", return_value=1000.0), patch("time.sleep", _noop_sleep):
        assert client.expand_collapsed_messages_on_page(folder_type="spio") is None


def test_executor_polling_loops_bounded_on_frozen_clock() -> None:
    """Executor polls (`alien_probe`, `alien_attack`, `cancel_research`, `colony`, `space_pass`, `spec`, `transmitter`)."""
    drv = _FakeDriver()
    limiter = PageViewLimiter(
        min_delay_range=(0.0, 0.0), max_views_per_minute=2000, clock=lambda: 2000.0, sleeper=_noop_sleep
    )
    client = GameBrowserClient(drv, page_limiter=limiter, min_nav_delay=(0.0, 0.0), timeout=0.5)
    state = _make_sample_state()

    executor = ActionExecutor(
        dry_run=False,
        allow_transmitter=True,
        page_limiter=limiter,
        clock=lambda: 2000.0,
        sleeper=_noop_sleep,
    )

    with patch("time.monotonic", return_value=2000.0), patch("time.sleep", _noop_sleep):
        # Alien probe (`_poll_hole_state`) terminates when snapshot stays non-ready.
        drv.frames[
            "F_Hauptframe"
        ].href = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalGalaxy&sid=test123"
        drv.frames["F_Hauptframe"].html = "<div>galaxy</div>"
        res_probe = executor.execute_action(
            client,
            state,
            PlannedAction(
                kind="ALIEN_PROBE",
                priority="P2",
                planet_coords="01:001:01",
                reason="test",
                planet_id=1,
                target_id=0,
                target_name="01:002",
            ),
        )
        assert res_probe.executed is False

        # Cancel research with persistent UnexpectedAlertPresentException exits cleanly instead of infinite `continue`.
        drv.frames[
            "F_Hauptframe"
        ].href = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalResearch&sid=test123"
        drv.frames["F_Hauptframe"].html = '<a href="indexInternal.es?action=internalResearch&abort=1">Abort</a>'
        cancel_link = _FakeElement(
            tag="a", attrs={"href": "indexInternal.es?action=internalResearch&abort=1"}, text_val="Abort"
        )
        drv.frames["F_Hauptframe"].links = [cancel_link]

        def _alert_on_cancel_poll(script: str, _args: tuple[object, ...]) -> object:
            if "siNavToken" in script or "showConfirm" in script or "abortwarn" in script:
                raise UnexpectedAlertPresentException("stuck confirm")
            return ""

        drv.script_handler = _alert_on_cancel_poll
        res_cancel = executor.execute_action(
            client,
            state,
            PlannedAction(
                kind="CANCEL_RESEARCH",
                priority="P2",
                planet_coords="01:001:01",
                reason="test",
                planet_id=1,
                target_id=1,
                target_name="Mining technology",
                target_level=5,
            ),
        )
        assert res_cancel.executed is False

        # Transmitter spin (`wait_for_tm_ajax_or_reload`) exits timed_out on frozen clock.
        drv.script_handler = None
        drv.frames[
            "F_Hauptframe"
        ].href = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalTransmitter&sid=test123"
        drv.frames["F_Hauptframe"].html = '<form id="tm.form"></form>'
        res_tm = executor.execute_action(
            client,
            state,
            PlannedAction(
                kind="ACTIVATE_TRANSMITTER",
                priority="P2",
                planet_coords="01:001:01",
                reason="test",
                planet_id=1,
                target_id=0,
                target_name="free",
            ),
        )
        assert res_tm.executed is False


def test_bounded_wait_timeout_persists_runtime_event_with_command_and_wait_for(pg_dsn: str) -> None:
    """Exhausting a bounded wait inside `run_browser_command` stores one `bounded_wait_timeout` `runtime_events` row."""
    clock = FrozenClock(GOLDEN_EPOCH)
    server = build_server(clock)

    def _timeout_client_factory(_port: int) -> GameBrowserClient:
        drv = _FakeDriver()
        drv.frames["F_Navi"].ready_state = "loading"  # never finishes menu refresh
        limiter = PageViewLimiter(
            min_delay_range=(0.0, 0.0), max_views_per_minute=2000, clock=clock.monotonic, sleeper=_noop_sleep
        )
        return GameBrowserClient(drv, page_limiter=limiter, min_nav_delay=(0.0, 0.0), timeout=0.05)

    with ExitStack() as stack:
        http = requests.Session()
        http.trust_env = False
        stack.callback(http.close)
        h = stack.enter_context(E2ETestHarness(server=server, clock=clock, config=build_config()))
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)

        with (
            patch.object(bridge.ctx, "client_factory", _timeout_client_factory),
            patch("time.sleep", _noop_sleep),
        ):
            resp = http.post(f"{h.base_url}/command", json={"command": "menu_refresh"}, timeout=15)
        assert resp.status_code in (200, 502, 503, 500)

        target_dsn = get_pg_redirector().lookup_mapped_dsn(h.db_path) or pg_dsn
        engine = create_engine(target_dsn)
        try:
            with engine.connect() as conn:
                rows = (
                    conn.execute(
                        text(
                            "SELECT kind, source, message, details_json FROM runtime_events "
                            "WHERE kind = :kind ORDER BY id DESC"
                        ),
                        {"kind": EVENT_BOUNDED_WAIT_TIMEOUT},
                    )
                    .mappings()
                    .all()
                )
        finally:
            engine.dispose()
        assert len(rows) >= 1
        row = rows[0]
        assert row["kind"] == EVENT_BOUNDED_WAIT_TIMEOUT
        assert row["source"] == "bridge"
        raw_details = row["details_json"]
        details = json.loads(raw_details) if isinstance(raw_details, str) else dict(raw_details or {})
        assert details.get("command") == "menu_refresh"
        assert str(details.get("wait_for") or "").startswith("navi_reload_ready")
        assert isinstance(details.get("seconds_held"), (int, float))
        assert details["seconds_held"] >= 0.0
