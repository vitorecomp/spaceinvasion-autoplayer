"""Unit tests for b54: trigger+wait slow-frame diagnostics and direct-URL `navigate_menu` fast path."""

from __future__ import annotations

from collections.abc import Callable
import logging
import re
from types import SimpleNamespace

import pytest
from selenium.common.exceptions import NoSuchFrameException, WebDriverException
from selenium.webdriver.common.by import By

from backend.core.page_timing import (
    PageLoadTimingSample,
    begin_page_load,
    flush_active_page_load,
    nav_wait_scope,
    page_nav_trigger_scope,
    page_timing_session_scope,
    register_timing_clock,
)
from backend.session.auth import AntiBotChallengeError
from backend.session.client import GameBrowserClient, PageViewLimiter
from backend.session.client._frames_nav_fast import DIRECT_URL_MENU_ACTIONS
from backend.session.client._frames_p0_fast import log_slow_frame_timing_if_needed
from backend.session.client._page_timing_hooks import run_timed_frame_wait
from backend.session.client._state import ClientSessionState
from backend.session.limiter import RateLimitError


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = float(start)
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, secs: float) -> None:
        dt = max(0.0, float(secs))
        self.sleeps.append(dt)
        self.now += dt


class _CountingLimiter(PageViewLimiter):
    def __init__(self, *, clock_fn: Callable[[], float], sleeper_fn: Callable[[float], None]) -> None:
        super().__init__(max_views_per_minute=10_000, min_delay_range=(0.5, 0.5), clock=clock_fn, sleeper=sleeper_fn)
        self.acquire_calls = 0

    def acquire(
        self,
        *,
        cost: int = 1,
        priority: str = "normal",
        delay_range: tuple[float, float] | None = None,
        max_wait: float | None = None,
    ) -> float:
        self.acquire_calls += 1
        return super().acquire(cost=cost, priority=priority, delay_range=delay_range, max_wait=max_wait)


class _NavEl:
    def __init__(self, *, eid: str = "", href: str = "", on_click: Callable[[], None] | None = None) -> None:
        self._attrs = {"id": eid, "href": href}
        self._on_click = on_click
        self.clicks = 0

    def get_attribute(self, name: str) -> str:
        return self._attrs.get(name, "")

    def click(self) -> None:
        self.clicks += 1
        if self._on_click is not None:
            self._on_click()


class _SwitchTo:
    def __init__(self, drv: _BaseNavDriver) -> None:
        self._drv = drv

    def default_content(self) -> None:
        self._drv.current_frame = None

    def frame(self, el: object) -> None:
        self._drv.current_frame = el.get_attribute("id") if isinstance(el, _NavEl) else str(el)

    def parent_frame(self) -> None:
        self._drv.current_frame = None

    def window(self, _handle: str) -> None:
        self._drv.current_frame = None

    def new_window(self, _kind: str = "tab") -> None:
        self._drv.current_frame = None


class _BaseNavDriver:
    def __init__(self, *, sid: str = "tok99") -> None:
        self.sid = sid
        self.current_url = f"https://uni.test/indexGame.es?{f'sid={sid}' if sid else ''}"
        self.current_frame: str | None = None
        self.switch_to = _SwitchTo(self)
        self.nav_token: str | None = None
        self.direct_urls: list[str] = []
        self.clicked_actions: list[str] = []
        self.fail_sid_exc: BaseException | None = None
        self.frames: dict[str, dict[str, str]] = {
            "F_Navi": {
                "href": f"https://uni.test/indexInternal.es?action=internalNavi{f'&sid={sid}' if sid else ''}",
                "html": "<!doctype html><html><body>navi</body></html>",
            },
            "F_Hauptframe": {
                "href": "https://uni.test/indexInternal.es?action=internalHome",
                "html": "<!doctype html><html><body><div class='planet-chooser'>Home</div></body></html>",
            },
        }

    @property
    def page_source(self) -> str:
        return self.frames[self.current_frame]["html"] if self.current_frame else "<html></html>"

    def find_element(self, by: str, value: str) -> _NavEl:
        if self.current_frame is None and by == By.ID and value in self.frames:
            return _NavEl(eid=value)
        if self.current_frame == "F_Navi" and by == By.CSS_SELECTOR and "action=" in value:
            m = re.search(r"action=([A-Za-z0-9_]+)", value)
            act = m.group(1) if m else "internalHome"

            def _click() -> None:
                self.clicked_actions.append(act)
                self.frames["F_Hauptframe"]["href"] = f"https://uni.test/indexInternal.es?action={act}"
                self.frames["F_Hauptframe"]["html"] = (
                    f"<!doctype html><html><body><div class='planet-chooser'>{act} clicked</div></body></html>"
                )
                self.nav_token = None

            return _NavEl(href=f"indexInternal.es?action={act}", on_click=_click)
        raise NoSuchFrameException(f"unexpected find {by}={value} in frame={self.current_frame}")

    def find_elements(self, by: str, value: str) -> list[_NavEl]:
        if self.current_frame == "F_Navi" and "action=" in value:
            return [self.find_element(by, value)]
        return []

    def execute_script(self, script: str, *args: object) -> object:
        if "scrollIntoView" in script:
            return None
        if "arguments[0].click()" in script and args and isinstance(args[0], _NavEl):
            args[0].click()
            return None
        if "SI_TPL.menu.sid" in script:
            if self.fail_sid_exc is not None:
                exc = self.fail_sid_exc
                self.fail_sid_exc = None
                raise exc
            return f"sid={self.sid}" if self.sid else ""
        if "window.__siNavToken = arguments[0]" in script:
            self.nav_token = str(args[0])
            return self.current_frame or "__top__"
        if "location.href = arguments[0]" in script and args:
            fid = self.current_frame or "F_Hauptframe"
            if len(args) >= 2 and fid != str(args[1]):
                return {"ok": False, "fid": fid}
            url = str(args[0])
            self.direct_urls.append(url)
            self.frames[fid]["href"] = url
            m = re.search(r"action=([A-Za-z0-9_]+)", url)
            act = m.group(1) if m else "unknown"
            self.frames[fid]["html"] = (
                f"<!doctype html><html><body><div class='planet-chooser'>{act} direct</div></body></html>"
            )
            self.nav_token = None
            return {"ok": True, "fid": fid}
        if "typeof window.__siNavToken" in script:
            fid = self.current_frame or "F_Hauptframe"
            return {
                "ready": "complete",
                "href": self.frames[fid]["href"],
                "token": self.nav_token,
                "fid": fid,
                "nav": {"rs": 20.0, "re": 40.0, "di": 80.0, "dc": 100.0},
            }
        if "location.href" in script:
            return self.frames[self.current_frame]["href"] if self.current_frame else self.current_url
        return ""


class _RealChromeNavDriver(_BaseNavDriver):
    __module__ = "selenium.webdriver.chrome.webdriver"


@pytest.fixture(autouse=True)
def _reset_clock() -> object:
    try:
        yield
    finally:
        register_timing_clock(None)


def test_nav_wait_scope_exposes_trigger_elapsed_and_load_wall_with_and_without_session() -> None:
    """`nav_wait_scope` exposes `trigger_elapsed_s` and `load_wall_s` cleanly both with and without an active session."""
    clk = _FakeClock(start=500.0)
    register_timing_clock(clk.monotonic)

    # 1. With active page_timing_session_scope
    samples: list[PageLoadTimingSample] = []
    with page_timing_session_scope(samples.append):
        begin_page_load("internalSendFleet")
        with page_nav_trigger_scope("internalSendFleet", clock_fn=clk.monotonic):
            clk.now += 2.20
        with nav_wait_scope("internalSendFleet", clock_fn=clk.monotonic) as nav_st:
            assert nav_st.trigger_elapsed_s == pytest.approx(2.20)
            clk.now += 0.20
            nav_st.succeeded = True
        assert nav_st.load_wall_s == pytest.approx(2.40)
        # Extension wait does NOT steal trigger elapsed time
        with nav_wait_scope("internalSendFleet", clock_fn=clk.monotonic, extend_existing=True) as ext_st:
            assert ext_st.trigger_elapsed_s == pytest.approx(0.0)
            clk.now += 0.10
            ext_st.succeeded = True
        assert ext_st.load_wall_s == pytest.approx(0.10)
        flush_active_page_load()
    assert len(samples) == 1
    assert samples[0].nav_to_response_s + samples[0].response_to_ready_s == pytest.approx(2.50)

    # 2. Without page_timing_session_scope (standalone nav_wait_scope)
    with page_nav_trigger_scope("internalHome", clock_fn=clk.monotonic):
        clk.now += 1.65
    with nav_wait_scope("internalHome", clock_fn=clk.monotonic) as standalone_st:
        assert standalone_st.trigger_elapsed_s == pytest.approx(1.65)
        clk.now += 0.15
        standalone_st.succeeded = True
    assert standalone_st.load_wall_s == pytest.approx(1.80)

    # 3. Failed trigger or begin_page_load clears stale trigger cleanly
    with pytest.raises(RuntimeError, match="click boom"):
        with page_nav_trigger_scope("internalHome", clock_fn=clk.monotonic):
            clk.now += 3.0
            raise RuntimeError("click boom")
    with nav_wait_scope("internalHome", clock_fn=clk.monotonic) as after_err:
        assert after_err.trigger_elapsed_s == pytest.approx(0.0)

    with page_nav_trigger_scope("internalHome", clock_fn=clk.monotonic):
        clk.now += 2.0
    begin_page_load("internalBuildings")
    with nav_wait_scope("internalBuildings", clock_fn=clk.monotonic) as after_reset:
        assert after_reset.trigger_elapsed_s == pytest.approx(0.0)


def test_slow_frame_wait_logs_trig_ms_and_wait_ms_when_click_blocks(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Slow `click()` inside `page_nav_trigger_scope` triggers `frame_wait.slow` with `trig_ms` and `wait_ms`."""
    monkeypatch.setattr("backend.session.client._frames_p0_fast.is_real_selenium_driver", lambda _d: True)
    clk = _FakeClock(start=1000.0)
    register_timing_clock(clk.monotonic)

    pad = "<!-- " + ("x" * 70) + " -->"
    step2_html = (
        f"<!doctype html><html><body><form name='fleet'>"
        f"<input name='todo' value='ATTACK'><input id='goButton' type='submit'>{pad}</form></body></html>"
    )
    drv = SimpleNamespace(page_source=step2_html)
    state = ClientSessionState(
        driver=drv,  # type: ignore[arg-type]
        timeout=10.0,
        detach_on_close=True,
        page_limiter=PageViewLimiter(max_views_per_minute=10_000, min_delay_range=(0.0, 0.0)),
        min_nav_delay_override=False,
        min_nav_delay=(0.0, 0.0),
        max_limiter_wait=10.0,
    )

    def _run_click_and_wait(click_s: float, wait_s: float) -> str:
        probes = [
            (
                "loading",
                "https://uni.test/indexInternal.es?action=internalSendFleet",
                "tok-1",
                {"re": 0, "di": 0, "dc": 0},
            ),
            (
                "interactive",
                "https://uni.test/indexInternal.es?action=internalSendFleet",
                "tok-2",
                {"re": 150, "di": 180, "dc": 0},
            ),
        ]
        idx = [0]

        def _probe(_fid: str) -> tuple[object, str, object, dict[str, int]]:
            cur = min(idx[0], len(probes) - 1)
            idx[0] += 1
            if cur == 1:
                clk.now += max(0.0, wait_s - 0.05)
            return probes[cur]

        with page_nav_trigger_scope("internalSendFleet", clock_fn=clk.monotonic):
            clk.now += click_s
        return run_timed_frame_wait(
            state,
            frame_id="F_Hauptframe",
            expected_action="internalSendFleet",
            nav_token="tok-1",
            max_wait_seconds=5.0,
            probe_with_nav_fn=_probe,
            frame_matches_fn=lambda _a, _h, _html: True,
            check_guards_fn=lambda _html: None,
            check_portal_redirect_fn=lambda *_a, **_kw: None,
            recover_timeout_fn=lambda: None,
            try_landed_fn=lambda *_a, **_kw: None,
            clock_fn=clk.monotonic,
            sleep_fn=clk.sleep,
        )

    with caplog.at_level(logging.INFO, logger="backend.session.client._frames_p0_fast"):
        # Case A: fast load (0.02s click + 0.20s wait = 0.22s) -> zero logs
        _run_click_and_wait(0.02, 0.20)
        assert not caplog.records

        # Case B: click blocks 1.40s + wait 0.25s = 1.65s -> INFO with trig_ms=1400 wait_ms=250
        _run_click_and_wait(1.40, 0.25)
        assert len(caplog.records) == 1
        assert caplog.records[0].levelno == logging.INFO
        msg_info = caplog.records[0].message
        assert "wall_ms=1650" in msg_info and "trig_ms=1400" in msg_info and "wait_ms=250" in msg_info

        # Case C: click blocks 2.20s + wait 0.20s = 2.40s -> WARNING with trig_ms=2200 wait_ms=200
        _run_click_and_wait(2.20, 0.20)
        assert len(caplog.records) == 2
        assert caplog.records[1].levelno == logging.WARNING
        msg_warn = caplog.records[1].message
        assert "frame_wait.slow page=internalSendFleet" in msg_warn
        assert "wall_ms=2400" in msg_warn
        assert "trig_ms=2200" in msg_warn
        assert "wait_ms=200" in msg_warn
        assert "re_ms=150" in msg_warn and "di_ms=180" in msg_warn and "sleep_ms=50" in msg_warn

        # Case D: backward-compatible 7-arg call still logs trig_ms=0 and wait_ms=wall_ms
        log_slow_frame_timing_if_needed(
            drv, "internalBuildings", "complete", True, {"re": 100, "di": 200, "dc": 220}, 2.10, 0.05
        )
        assert len(caplog.records) == 3
        assert "wall_ms=2100 trig_ms=0 wait_ms=2100" in caplog.records[2].message


def test_navigate_menu_direct_url_fast_path_and_clean_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real Chrome uses direct `location.href` for allowlisted actions and falls back cleanly otherwise."""
    expected_actions = {
        "internalHome",
        "internalBuildings",
        "internalResearch",
        "internalWeaponFactory",
        "internalEconomy",
        "internalMessages",
        "internalFleet",
        "internalEventShop",
        "internalShop",
        "internalUniverse",
        "internalTransmitter",
        "internalSpacePass",
        "internalSynth",
        "internalSpecs",
        "internalTrade",
        "internalToplist",
        "internalSettings",
    }
    assert DIRECT_URL_MENU_ACTIONS == expected_actions
    assert "internalGalaxy" not in DIRECT_URL_MENU_ACTIONS
    assert "internalGoldShop" not in DIRECT_URL_MENU_ACTIONS
    assert "internalDetail" not in DIRECT_URL_MENU_ACTIONS

    clk = _FakeClock(start=200.0)
    register_timing_clock(clk.monotonic)
    monkeypatch.setattr("backend.session.client.time.monotonic", clk.monotonic)
    monkeypatch.setattr("backend.session.client.time.sleep", clk.sleep)

    # 1. Real Chrome driver + allowlisted actions -> direct URL (zero F_Navi link clicks, 1 pace per nav)
    drv_real = _RealChromeNavDriver(sid="tok99")
    lim_real = _CountingLimiter(clock_fn=clk.monotonic, sleeper_fn=clk.sleep)
    cli_real = GameBrowserClient(drv_real, page_limiter=lim_real, min_nav_delay=(0.5, 0.5), timeout=2.0)  # type: ignore[arg-type]
    samples: list[PageLoadTimingSample] = []
    with page_timing_session_scope(samples.append):
        for act in ("internalHome", "internalBuildings", "internalEconomy", "internalEventShop", "internalMessages"):
            html = cli_real.navigate_menu(act, priority="normal")
            assert f"{act} direct" in html
        flush_active_page_load()
    assert drv_real.clicked_actions == []
    assert len(drv_real.direct_urls) == 5
    assert drv_real.direct_urls[0] == "https://uni.test/indexInternal.es?action=internalHome&sid=tok99"
    assert drv_real.direct_urls[3] == "https://uni.test/indexInternal.es?action=internalEventShop&sid=tok99"
    assert lim_real.acquire_calls == 5
    assert [s.page_kind for s in samples] == [
        "internalHome",
        "internalBuildings",
        "internalEconomy",
        "internalEventShop",
        "internalMessages",
    ]
    assert samples[1].deliberate_delay_s == pytest.approx(0.5)

    # 2. Fake non-Selenium driver -> keeps exercising F_Navi link-click path unchanged
    drv_fake = _BaseNavDriver(sid="tok99")
    lim_fake = _CountingLimiter(clock_fn=clk.monotonic, sleeper_fn=clk.sleep)
    cli_fake = GameBrowserClient(drv_fake, page_limiter=lim_fake, min_nav_delay=(0.0, 0.0), timeout=2.0)  # type: ignore[arg-type]
    html_fake = cli_fake.navigate_menu("internalHome")
    assert "internalHome clicked" in html_fake
    assert drv_fake.direct_urls == [] and drv_fake.clicked_actions == ["internalHome"] and lim_fake.acquire_calls == 1

    # 3. Real Chrome driver with empty sid -> falls back cleanly to F_Navi link-click (no double pace!)
    drv_nosid = _RealChromeNavDriver(sid="")
    lim_nosid = _CountingLimiter(clock_fn=clk.monotonic, sleeper_fn=clk.sleep)
    cli_nosid = GameBrowserClient(drv_nosid, page_limiter=lim_nosid, min_nav_delay=(0.0, 0.0), timeout=2.0)  # type: ignore[arg-type]
    html_nosid = cli_nosid.navigate_menu("internalHome")
    assert "internalHome clicked" in html_nosid
    assert (
        drv_nosid.direct_urls == [] and drv_nosid.clicked_actions == ["internalHome"] and lim_nosid.acquire_calls == 1
    )

    # 4. Real Chrome driver with non-allowlisted action -> falls back cleanly to F_Navi link-click
    drv_other = _RealChromeNavDriver(sid="tok99")
    lim_other = _CountingLimiter(clock_fn=clk.monotonic, sleeper_fn=clk.sleep)
    cli_other = GameBrowserClient(drv_other, page_limiter=lim_other, min_nav_delay=(0.0, 0.0), timeout=2.0)  # type: ignore[arg-type]
    html_other = cli_other.navigate_menu("internalCustomPage")
    assert "internalCustomPage clicked" in html_other
    assert drv_other.direct_urls == [] and drv_other.clicked_actions == ["internalCustomPage"]
    assert lim_other.acquire_calls == 1

    # 5. Transient WebDriverException during SID lookup falls back to F_Navi click; guard/rate errors propagate!
    drv_err = _RealChromeNavDriver(sid="tok99")
    lim_err = _CountingLimiter(clock_fn=clk.monotonic, sleeper_fn=clk.sleep)
    cli_err = GameBrowserClient(drv_err, page_limiter=lim_err, min_nav_delay=(0.0, 0.0), timeout=2.0)  # type: ignore[arg-type]

    def _raise_sid(exc: BaseException) -> Callable[[], str]:
        def _fn() -> str:
            raise exc

        return _fn

    monkeypatch.setattr(cli_err._frames, "resolve_sid_query", _raise_sid(WebDriverException("transient frame hiccup")))
    assert "internalHome clicked" in cli_err.navigate_menu("internalHome")
    assert drv_err.clicked_actions == ["internalHome"] and lim_err.acquire_calls == 1

    monkeypatch.setattr(cli_err._frames, "resolve_sid_query", _raise_sid(AntiBotChallengeError("Turnstile")))
    with pytest.raises(AntiBotChallengeError):
        cli_err.navigate_menu("internalHome")

    monkeypatch.setattr(
        cli_err._frames, "resolve_sid_query", _raise_sid(RateLimitError("throttled", server_throttle=True))
    )
    with pytest.raises(RateLimitError):
        cli_err.navigate_menu("internalHome")
