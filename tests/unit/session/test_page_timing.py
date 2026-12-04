"""Deterministic unit tests for per-page-load 4-phase `(a)-(d)` timing instrumentation."""

from __future__ import annotations

import json
import logging
import re

import pytest
from selenium.common.exceptions import NoSuchElementException
from selenium.webdriver.common.by import By

from backend.core.hostile_fast import p0_escape_fast_scope
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
)
from backend.core.page_timing import (
    PageLoadTimingSample,
    begin_page_load,
    dom_ipc_scope,
    flush_active_page_load,
    nav_wait_scope,
    normalize_page_kind,
    page_timing_session_scope,
    pause_nav_wait_for_dom_read,
    register_timing_clock,
    timed_deliberate_sleep,
)
from backend.planner.heuristics import FUSION_PLANT
from backend.session.client import (
    GameBrowserClient,
    PageViewLimiter,
    SpaceInvasionAuthError,
    clear_last_frame_wait_timeout_diag,
    consume_last_frame_wait_timeout_diag,
    reset_default_page_view_limiter,
)
from backend.session.executor import ActionExecutor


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


class _TimingEl:
    def __init__(self, *, tag: str = "a", attrs: dict[str, str] | None = None, text: str = "", on_click=None) -> None:
        self.tag_name = tag
        self._attrs = dict(attrs or {})
        self._text = text
        self._on_click = on_click
        self.clicks = 0
        self.value = self._attrs.get("value", "")

    def get_attribute(self, name: str) -> str:
        if name == "textContent":
            return self._text
        if name == "value":
            return self.value
        return self._attrs.get(name, "")

    @property
    def text(self) -> str:
        return self._text

    def is_displayed(self) -> bool:
        return True

    def click(self) -> None:
        self.clicks += 1
        if self._on_click is not None:
            self._on_click(self)


class _TimingFrame:
    def __init__(self, frame_id: str, href: str, html: str) -> None:
        self.frame_id = frame_id
        self.href = href
        self.html = html
        self.ready_state = "complete"
        self.nav_token: str | None = None
        self.reload_pending = False
        self.si_sid = "abc123"
        self.nav_timing: dict[str, float] | None = None
        self.elements_by_id: dict[str, _TimingEl] = {}
        self.links: list[_TimingEl] = []
        self.selects: list[_TimingEl] = []
        self.on_poll = None
        self.poll_count = 0


class _TimingSwitchTo:
    def __init__(self, drv: _TimingFakeDriver) -> None:
        self._drv = drv

    def default_content(self) -> None:
        self._drv.active_frame = None

    def frame(self, frame_el) -> None:
        if hasattr(frame_el, "_frame_ref"):
            self._drv.active_frame = frame_el._frame_ref  # type: ignore[attr-defined]
        else:
            self._drv.active_frame = None


class _TimingFakeDriver:
    def __init__(self, clock: _FakeClock) -> None:
        self._clock = clock
        self.current_url = "https://spaceinvasion.bitmeup.com/indexGame.es?sid=abc123"
        self.top_html = "<html><body>shell</body></html>"
        self.frames: dict[str, _TimingFrame] = {
            "F_Navi": _TimingFrame(
                "F_Navi",
                "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalMenu",
                "<html><body>menu</body></html>",
            ),
            "F_planets": _TimingFrame(
                "F_planets",
                "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalPlanetsOverview",
                f"<html><body><div id='json-container'>{_planets_json()}</div></body></html>",
            ),
            "F_Hauptframe": _TimingFrame(
                "F_Hauptframe",
                "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome",
                "<html><body>home</body></html>",
            ),
        }
        self.frames["F_planets"].elements_by_id["json-container"] = _TimingEl(tag="div", text=_planets_json())
        self._register_menu_link("internalBuildings")
        self._register_menu_link("internalResearch")
        self.active_frame: _TimingFrame | None = None
        self.switch_to = _TimingSwitchTo(self)
        self.navigated_urls: list[str] = []
        self.galaxy_polls = 0
        self.galaxy_status_seq: list[dict[str, object]] = []
        self.read_source_delay_s = 0.0

    def _register_menu_link(self, action: str) -> None:
        navi = self.frames["F_Navi"]
        hf = self.frames["F_Hauptframe"]

        def _on_menu_click(_el: _TimingEl) -> None:
            hf.href = f"https://spaceinvasion.bitmeup.com/indexInternal.es?action={action}&sid=abc123"
            hf.nav_token = None
            hf.poll_count = 0
            self.navigated_urls.append(hf.href)
            if callable(hf.on_poll):
                hf.on_poll("navigate", hf)

        navi.links.append(
            _TimingEl(
                tag="a",
                attrs={"href": f"indexInternal.es?action={action}&sid=abc123"},
                on_click=_on_menu_click,
            )
        )

    @property
    def page_source(self) -> str:
        if self.read_source_delay_s > 0.0:
            self._clock.now += self.read_source_delay_s
        return self.top_html if self.active_frame is None else self.active_frame.html

    def find_element(self, by: str, value: str):
        if self.active_frame is None:
            if by == By.ID and value in self.frames:
                fr = self.frames[value]
                el = _TimingEl(tag="iframe", attrs={"id": value, "src": fr.href})
                el._frame_ref = fr  # type: ignore[attr-defined]
                return el
            raise NoSuchElementException(f"Missing frame {value}")
        found = self.find_elements(by, value)
        if found:
            return found[0]
        raise NoSuchElementException(f"Missing {by}={value}")

    def find_elements(self, by: str, value: str) -> list[_TimingEl]:
        fr = self.active_frame
        if fr is None:
            return []
        if by == By.ID and value in fr.elements_by_id:
            return [fr.elements_by_id[value]]
        if by == By.CSS_SELECTOR:
            if "internalBuildItem" in value:
                return [el for el in fr.links if "internalBuildItem" in el.get_attribute("href")]
            if "action=" in value:
                m = re.search(r"action=([a-zA-Z0-9_]+)", value)
                act = m.group(1) if m else ""
                return [el for el in fr.links if f"action={act}" in el.get_attribute("href")]
        return []

    def execute_script(self, script: str, *args):
        fr = self.active_frame
        if "scrollIntoView" in script:
            return None
        if "arguments[0].click()" in script and args:
            args[0].click()
            return None
        if "window.__siNavToken = arguments[0]" in script and fr is not None:
            fr.nav_token = args[0]
            return None
        if "window.__siReloadPending = 1" in script and fr is not None:
            if "location.replace" in script and args:
                fr.href = str(args[0])
            self.navigated_urls.append(fr.href)
            fr.reload_pending = False
            return None
        if "SI_TPL.menu.sid" in script:
            return self.frames["F_Navi"].si_sid
        if "location.href = arguments[0]" in script and fr is not None and args:
            fr.href = str(args[0])
            fr.nav_token = None
            fr.poll_count = 0
            self.navigated_urls.append(fr.href)
            if callable(fr.on_poll):
                fr.on_poll("navigate", fr)
            return None
        if "typeof window.__siNavToken" in script and fr is not None:
            fr.poll_count += 1
            if callable(fr.on_poll):
                fr.on_poll("poll", fr)
            out: dict[str, object] = {"ready": fr.ready_state, "href": fr.href, "token": fr.nav_token}
            if fr.nav_timing is not None:
                out["nav"] = dict(fr.nav_timing)
            return out
        if "return Boolean(window.__siReloadPending)" in script and fr is not None:
            return fr.reload_pending
        if "return Boolean(document.getElementById('json-container'))" in script and fr is not None:
            return "json-container" in fr.elements_by_id
        if "return document.readyState" in script and fr is not None:
            return fr.ready_state
        if "return String(location.href" in script or "return location.href" in script:
            return fr.href if fr is not None else self.current_url
        if "resG" in script and "animating" in script:
            idx = min(self.galaxy_polls, len(self.galaxy_status_seq) - 1)
            self.galaxy_polls += 1
            return dict(self.galaxy_status_seq[idx]) if idx >= 0 else {"missing": True}
        if "maxS" in script or "SI_TPL.galaxy" in script:
            return {"ok": True, "g": 1, "s": 19, "maxS": 400, "maxG": 4, "busy": False}
        if "p_galaxy" in script:
            return True
        return None


def _planets_json() -> str:
    return json.dumps(
        {
            "info": {"ts": 1700000000, "user": {"userID": 103603, "nickname": "ventkx86"}, "universe": {"id": 31}},
            "planets": [
                {
                    "id": 12476,
                    "name": "Colony",
                    "coords": "02:380:12",
                    "type": "normal",
                    "temperature": 31,
                    "fields": 230,
                    "resources": [5000, 3000, 4000, 1000],
                    "storage": [100000, 100000, 100000, 100000],
                    "energy": {"produced": 200, "used": 100},
                    "buildings": {"b5": {"level": 0, "name": "Fusion plant"}},
                    "ships": {"s1": {"level": 2}},
                    "defense": {},
                }
            ],
            "researches": {"r1": {"level": 1, "name": "Mining technology"}},
            "specs": {},
        }
    )


def _bind_client_clock(monkeypatch: pytest.MonkeyPatch, clk: _FakeClock) -> None:
    register_timing_clock(clk.monotonic)
    monkeypatch.setattr("backend.session.client.time.monotonic", clk.monotonic)
    monkeypatch.setattr("backend.session.client.time.sleep", clk.sleep)


@pytest.fixture(autouse=True)
def _reset_timing_clock() -> object:
    try:
        yield
    finally:
        register_timing_clock(None)


def test_navigation_timing_split_and_probe_absence_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_default_page_view_limiter()
    clk = _FakeClock()
    _bind_client_clock(monkeypatch, clk)

    drv = _TimingFakeDriver(clk)
    drv.read_source_delay_s = 0.03
    hf = drv.frames["F_Hauptframe"]

    def _on_poll_nt(phase: str, fr: _TimingFrame) -> None:
        if phase == "navigate":
            fr.ready_state = "loading"
            fr.nav_timing = {"rs": 120.0, "re": 180.0, "di": 280.0, "dc": 360.0}
            fr.html = "<html><body>buildings</body></html>"
        elif phase == "poll" and fr.poll_count >= 2:
            fr.ready_state = "complete"
        elif phase == "poll":
            clk.now += 0.25

    hf.on_poll = _on_poll_nt
    limiter = PageViewLimiter(
        max_views_per_minute=20,
        min_delay_range=(0.0, 0.0),
        clock=clk.monotonic,
        sleeper=clk.sleep,
    )
    client = GameBrowserClient(drv, min_nav_delay=(0.0, 0.0), page_limiter=limiter)

    samples: list[PageLoadTimingSample] = []
    with page_timing_session_scope(samples.append):
        client.navigate_menu("internalBuildings")
        # Trigger fallback without Chrome PerformanceNavigationTiming (`nav: None`).
        hf.nav_timing = None

        def _on_poll_fb(phase: str, fr: _TimingFrame) -> None:
            if phase == "navigate":
                clk.now += 0.12  # simulated pre-response click/redirect time
                fr.ready_state = "loading"
                fr.html = "<html><body>research</body></html>"
            elif phase == "poll" and fr.poll_count >= 2:
                fr.ready_state = "complete"

        hf.on_poll = _on_poll_fb
        client.navigate_menu("internalResearch")
        flush_active_page_load()

    assert [s.page_kind for s in samples] == ["internalBuildings", "internalResearch"]
    nt_s, fb_s = samples[0], samples[1]
    assert nt_s.used_nav_timing is True
    assert nt_s.nav_to_response_s == pytest.approx(0.18)
    assert nt_s.response_to_ready_s == pytest.approx(0.12, abs=0.01)  # 0.25s poll + 0.05s sleep - 0.18s re
    assert nt_s.dom_ipc_s >= 0.03
    assert nt_s.total_s >= nt_s.nav_to_response_s + nt_s.response_to_ready_s + nt_s.dom_ipc_s + nt_s.deliberate_delay_s

    assert fb_s.used_nav_timing is False
    assert fb_s.response_to_ready_s > 0.0
    assert fb_s.nav_to_response_s == pytest.approx(0.12)
    assert fb_s.total_s >= fb_s.nav_to_response_s + fb_s.response_to_ready_s + fb_s.dom_ipc_s + fb_s.deliberate_delay_s
    assert len(drv.navigated_urls) == 2


def test_limiter_pacing_and_executor_click_delay_attribution(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_default_page_view_limiter()
    clk = _FakeClock()
    _bind_client_clock(monkeypatch, clk)

    drv = _TimingFakeDriver(clk)
    buildings_html = (
        "<table><tr>"
        '<td><a href="indexInternal.es?action=internalDetail&type=building&id=5">Fusion plant</a></td>'
        "<td>Required: 80 Pig iron 35 Kryptonite</td>"
        '<td><a class="bau" href="indexInternal.es?action=internalBuildItem&buildingID=5#5">Build level 1</a></td>'
        "</tr></table>"
    )
    in_prog_html = "<div>Fusion plant in construction ... Cancel</div>"
    hf = drv.frames["F_Hauptframe"]

    def _on_build_click(_el: _TimingEl) -> None:
        clk.now += 0.05
        hf.href = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalBuildings"
        hf.html = in_prog_html
        hf.nav_token = None
        hf.nav_timing = {"rs": 40.0, "re": 50.0, "di": 60.0, "dc": 70.0}
        hf.ready_state = "complete"

    def _on_poll_menu(phase: str, fr: _TimingFrame) -> None:
        if phase == "navigate":
            fr.ready_state = "complete"
            fr.html = buildings_html
            fr.nav_timing = {"rs": 30.0, "re": 40.0, "di": 50.0, "dc": 60.0}
            fr.links = [
                _TimingEl(
                    tag="a",
                    attrs={"href": "indexInternal.es?action=internalBuildItem&buildingID=5#5"},
                    on_click=_on_build_click,
                )
            ]

    hf.on_poll = _on_poll_menu

    # Deliberately pace >= 1.25s between consecutive page views (dyadic float exact under FakeClock).
    limiter = PageViewLimiter(
        max_views_per_minute=20,
        min_delay_range=(1.25, 1.25),
        clock=clk.monotonic,
        sleeper=clk.sleep,
    )
    client = GameBrowserClient(drv, min_nav_delay=(1.25, 1.25), page_limiter=limiter)
    executor = ActionExecutor(
        dry_run=False,
        page_limiter=limiter,
        action_delay_range=(0.5, 0.5),
        rng=lambda lo, hi: lo,
        clock=clk.monotonic,
        sleeper=clk.sleep,
    )

    offer = BuildingOffer(
        building_id=FUSION_PLANT,
        name="Fusion plant",
        current_level=0,
        target_level=1,
        cost=Resources(80, 0, 35, 0),
        can_build=True,
        status_text="Build level 1",
        build_href="indexInternal.es?action=internalBuildItem&buildingID=5#5",
    )
    planet = PlanetState(
        planet_id=12476,
        name="Colony",
        coords="02:380:12",
        planet_type="normal",
        temperature=31,
        fields_used=0,
        fields_max=230,
        resources=Resources(1200, 0, 800, 0),
        storage=Resources(100000, 100000, 100000, 100000),
        energy=EnergyBalance(0, 0),
        buildings={"b5": 0},
        building_offers=(offer,),
    )
    state = GameState(
        universe_id=31, user_id=103603, nickname="ventkx86", timestamp=0.0, planets=(planet,), active_planet_id=12476
    )
    action = PlannedAction(
        priority="P2",
        kind="BUILD",
        planet_id=12476,
        planet_coords="02:380:12",
        target_name="Fusion plant",
        reason="Test build",
        target_id=FUSION_PLANT,
        target_level=1,
        cost=Resources(80, 0, 35, 0),
        executable_now=True,
        action_href=offer.build_href,
    )

    samples: list[PageLoadTimingSample] = []
    with page_timing_session_scope(samples.append):
        res = executor.execute_action(client, state, action)

    assert res.executed is True
    assert len(samples) >= 3  # internalBuildings, build submit -> internalBuildings, F_planets
    submit_sample = samples[1]
    assert submit_sample.page_kind == "internalBuildings"
    assert submit_sample.deliberate_delay_s == pytest.approx(1.0)  # interactive limiter 0.5s + 0.5s click delay
    assert submit_sample.nav_to_response_s == pytest.approx(0.05)

    # Normal-priority navigation respects the full configured `min_delay_range=(1.25, 1.25)`.
    norm_samples: list[PageLoadTimingSample] = []
    with page_timing_session_scope(norm_samples.append):
        client.navigate_menu("internalResearch", priority="normal")
        flush_active_page_load()
    assert norm_samples[0].page_kind == "internalResearch"
    assert norm_samples[0].deliberate_delay_s == pytest.approx(1.25)

    # P0 escape fast skips non-P0 action delay and sleeps cleanly with zero delay inflation.
    p0_samples: list[PageLoadTimingSample] = []
    with page_timing_session_scope(p0_samples.append), p0_escape_fast_scope(True):
        begin_page_load("internalSendFleetFinish")
        timed_deliberate_sleep(clk.sleep, 0.0, clock_fn=clk.monotonic)
        with nav_wait_scope("internalSendFleetFinish", clock_fn=clk.monotonic) as nst:
            clk.now += 0.02
            nst.succeeded = True
    assert p0_samples[0].deliberate_delay_s == 0.0


def test_galaxy_step_planets_reload_and_zero_emission_on_reuse_or_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_default_page_view_limiter()
    clk = _FakeClock()
    _bind_client_clock(monkeypatch, clk)

    drv = _TimingFakeDriver(clk)
    limiter = PageViewLimiter(
        max_views_per_minute=20, min_delay_range=(0.0, 0.0), clock=clk.monotonic, sleeper=clk.sleep
    )
    client = GameBrowserClient(drv, min_nav_delay=(0.0, 0.0), page_limiter=limiter)

    samples: list[PageLoadTimingSample] = []
    with page_timing_session_scope(samples.append):
        st1 = client.read_planets_overview(refresh=True)
        assert len(st1.planets) == 1
        flush_active_page_load()
        nav_count_after_refresh = len(drv.navigated_urls)
        assert nav_count_after_refresh == 1

        # Cache hit (`refresh=False`) emits 0 samples and navigates 0 times.
        st_cached = client.read_planets_overview(refresh=False)
        flush_active_page_load()
        assert st_cached.active_planet_id == 12476
        assert len(drv.navigated_urls) == nav_count_after_refresh
        assert len(samples) == 1
        assert samples[0].page_kind == "F_planets"

        # Galaxy AJAX arrow step (`busy -> !busy, animating -> landed`) splits XHR wait into (a) and animation into (b).
        drv.frames["F_Hauptframe"].href = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalGalaxy"
        drv.frames["F_Hauptframe"].html = (
            "<script>var SI_TPL={galaxy:{maxGalaxy:4}};</script>"
            "<table><a onclick='return SI_TPL.galaxy.setCoords(1, 20);'>x</a></table>"
        )
        drv.galaxy_polls = 0
        drv.galaxy_status_seq = [
            {"busy": True, "animating": False, "g": 1, "s": 19, "resG": 1, "resS": 19},
            {"busy": False, "animating": True, "g": 1, "s": 19, "resG": 1, "resS": 19},
            {"busy": False, "animating": False, "g": 1, "s": 20, "resG": 1, "resS": 20},
        ]
        html_g, g_out, s_out = client.step_galaxy_system(galaxy=1, system=20, pace=False)
        flush_active_page_load()

    assert (g_out, s_out) == (1, 20) and html_g
    assert len(samples) == 2
    step_s = samples[1]
    assert step_s.page_kind == "galaxy_step"
    assert step_s.nav_to_response_s > 0.0
    assert step_s.response_to_ready_s > 0.0
    assert step_s.total_s >= step_s.nav_to_response_s + step_s.response_to_ready_s


def test_real_selenium_command_executor_ipc_wrapper_and_normalize_page_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_default_page_view_limiter()
    clk = _FakeClock()
    _bind_client_clock(monkeypatch, clk)

    class _FakeExec:
        def __init__(self) -> None:
            self.calls = 0

        def execute(self, cmd: str, params: dict[str, object] | None = None) -> dict[str, object]:
            self.calls += 1
            clk.now += 0.04
            return {"value": cmd}

    _SeleniumFakeDriver = type(
        "_SeleniumFakeDriver",
        (),
        {"__module__": "selenium.webdriver.remote.webdriver"},
    )
    exec_obj = _FakeExec()
    drv = _SeleniumFakeDriver()
    drv.command_executor = exec_obj  # type: ignore[attr-defined]
    drv.current_url = "https://spaceinvasion.bitmeup.com/indexGame.es"  # type: ignore[attr-defined]
    drv.page_source = "<html></html>"  # type: ignore[attr-defined]

    limiter = PageViewLimiter(clock=clk.monotonic, sleeper=clk.sleep)
    client = GameBrowserClient(drv, min_nav_delay=(0.0, 0.0), page_limiter=limiter)  # type: ignore[arg-type]
    # Re-assigning `.driver` must remain idempotent and never double-wrap `execute`.
    client.driver = drv  # type: ignore[assignment]

    samples: list[PageLoadTimingSample] = []
    with page_timing_session_scope(samples.append):
        begin_page_load("internalBuildings")
        with nav_wait_scope("internalBuildings", clock_fn=clk.monotonic) as nst:
            exec_obj.execute("executeScript", {})  # Inside nav-wait -> NOT counted in (c)
            with pause_nav_wait_for_dom_read():
                exec_obj.execute("getPageSource", {})  # Paused nav-wait -> counted in (c)
            nst.succeeded = True
        with dom_ipc_scope():
            exec_obj.execute("findElements", {})  # Nested inside dom_ipc_scope -> NOT double counted
        exec_obj.execute("getTitle", {})  # Standalone real Selenium IPC -> counted in (c)

    assert len(samples) == 1
    s = samples[0]
    assert s.page_kind == "internalBuildings"
    assert s.dom_ipc_s == pytest.approx(0.12, abs=1e-6)  # 3 counted calls * 0.04s
    assert (
        normalize_page_kind("https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalGalaxy&sid=xyz")
        == "internalGalaxy"
    )


def test_read_battle_hover_keeps_01s_sleep_outside_dom_ipc_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deliberate `0.1s` hover-reset sleep stays in `(d)` `deliberate_delay_s`, not double-counted into `(c)`."""
    from unittest import mock

    from backend.session.client._messages_dom import read_battle_hover
    from backend.session.client._messages_plan import MessageExpandTask
    from backend.session.client._state import ClientSessionState
    from backend.session.client.frames import FrameNavigator
    from backend.session.client.guards import PageGuardChecker

    reset_default_page_view_limiter()
    clk = _FakeClock()
    _bind_client_clock(monkeypatch, clk)

    class _HoverFakeEl:
        def __init__(self, html: str = "") -> None:
            self._html = html

        def get_attribute(self, name: str) -> str:
            return self._html if name == "outerHTML" else ""

    class _HoverDrv:
        def __init__(self) -> None:
            self.overlay_calls = 0

    drv = _HoverDrv()
    limiter = PageViewLimiter(clock=clk.monotonic, sleeper=clk.sleep)
    state = ClientSessionState(
        drv,  # type: ignore[arg-type]
        detach_on_close=True,
        page_limiter=limiter,
        min_nav_delay_override=None,
        min_nav_delay=(0.0, 0.0),
        timeout=1.0,
        max_limiter_wait=1.0,
    )
    frames = mock.create_autospec(FrameNavigator, instance=True)
    guards = mock.create_autospec(PageGuardChecker, instance=True)

    def _fake_first_visible(_drv: object, *selectors: str) -> object | None:
        if "#battle-overlay" in selectors:
            drv.overlay_calls += 1
            if drv.overlay_calls == 1:
                return _HoverFakeEl('<div id="battle-overlay" class="bsum__head">old</div>')
            if drv.overlay_calls == 2:
                return None
            return _HoverFakeEl('<div id="battle-overlay" class="bsum__head">new rounds: 2</div>')
        return _HoverFakeEl("<span>cell</span>")

    samples: list[PageLoadTimingSample] = []
    with (
        mock.patch("backend.session.client._messages_dom.first_visible_element", side_effect=_fake_first_visible),
        mock.patch("backend.session.client._messages_dom.hover_element", return_value=None),
        mock.patch("backend.session.client._messages_dom.scroll_into_view", return_value=None),
        page_timing_session_scope(samples.append),
    ):
        html_out, warn = read_battle_hover(
            state,
            frames,
            guards,
            task=MessageExpandTask(
                kind="battle_hover",
                target_id="m1",
                server_msg_id="m1",
                selector="td[data-bsum='1']",
            ),
            priority="normal",
        )
        flush_active_page_load()

    assert warn == "" and "new rounds: 2" in html_out
    assert len(samples) == 1
    s = samples[0]
    assert s.page_kind == "messages_hover"
    assert s.deliberate_delay_s == pytest.approx(0.1, abs=1e-6)
    assert s.dom_ipc_s < 0.05


def test_step_galaxy_system_pace_attributes_deliberate_delay_to_galaxy_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """`step_galaxy_system(pace=True)` calls `begin_page_load('galaxy_step')` before pacing into `(d)`."""
    reset_default_page_view_limiter()
    clk = _FakeClock()
    _bind_client_clock(monkeypatch, clk)

    drv = _TimingFakeDriver(clk)
    drv.frames["F_Hauptframe"].href = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalGalaxy"
    drv.frames["F_Hauptframe"].html = (
        "<script>var SI_TPL={galaxy:{maxGalaxy:4}};</script>"
        "<table><a onclick='return SI_TPL.galaxy.setCoords(1, 20);'>x</a></table>"
    )
    drv.galaxy_status_seq = [
        {"busy": False, "animating": False, "g": 1, "s": 20, "resG": 1, "resS": 20},
    ]
    limiter = PageViewLimiter(clock=clk.monotonic, sleeper=clk.sleep)
    client = GameBrowserClient(drv, min_nav_delay=(0.25, 0.25), page_limiter=limiter)  # type: ignore[arg-type]

    samples: list[PageLoadTimingSample] = []
    with page_timing_session_scope(samples.append):
        client.read_planets_overview(refresh=True)
        html_g, g_out, s_out = client.step_galaxy_system(galaxy=1, system=20, pace=True)
        flush_active_page_load()

    assert (g_out, s_out) == (1, 20) and html_g
    assert len(samples) == 2
    assert samples[0].page_kind == "F_planets"
    assert samples[1].page_kind == "galaxy_step"
    assert samples[1].deliberate_delay_s >= 0.25


def test_wait_frame_ready_timeout_diagnostics_and_portal_url_fast_fail(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Timeout paths record redacted `frame_wait.timeout` diagnostics and portal URLs fail fast."""
    reset_default_page_view_limiter()
    clear_last_frame_wait_timeout_diag()
    clk = _FakeClock()
    _bind_client_clock(monkeypatch, clk)

    drv = _TimingFakeDriver(clk)
    hf = drv.frames["F_Hauptframe"]
    limiter = PageViewLimiter(
        max_views_per_minute=200,
        min_delay_range=(0.0, 0.0),
        clock=clk.monotonic,
        sleeper=clk.sleep,
    )
    client = GameBrowserClient(drv, min_nav_delay=(0.0, 0.0), page_limiter=limiter, timeout=0.35)

    with caplog.at_level(logging.WARNING):
        # 1) Token unchanged (e.g. ignored F_Navi click or zero navigation)
        hf.href = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome&sid=SECRET_TOK"
        hf.ready_state = "complete"
        hf.nav_token = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome&sid=SECRET_TOK|12"
        with pytest.raises(SpaceInvasionAuthError, match=r"Timed out waiting for frame F_Hauptframe"):
            client._wait_frame_ready("F_Hauptframe", expected_action="internalWeaponFactory", nav_token=hf.nav_token)
        d_tok = consume_last_frame_wait_timeout_diag()
        assert d_tok is not None
        assert d_tok["stage"] == "token_unchanged"
        assert d_tok["token_same"] is True
        assert d_tok["ready"] == "complete"
        assert "SECRET_TOK" not in repr(d_tok) and "sid=REDACTED" in str(d_tok["href"])
        assert consume_last_frame_wait_timeout_diag() is None

        # 2) Not ready (`loading`) after token changes
        hf.href = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalBuildings&sid=SECRET_WAIT"
        hf.ready_state = "loading"
        hf.nav_token = "changed-tok|1"
        with pytest.raises(SpaceInvasionAuthError, match=r"Timed out waiting for frame F_Hauptframe"):
            client._wait_frame_ready("F_Hauptframe", expected_action="internalBuildings", nav_token="old-tok|1")
        d_wait = consume_last_frame_wait_timeout_diag()
        assert d_wait is not None
        assert d_wait["stage"] == "not_ready"
        assert d_wait["token_same"] is False
        assert d_wait["ready"] == "loading"
        assert "SECRET_WAIT" not in repr(d_wait) and "sid=REDACTED" in str(d_wait["href"])

        # 3) Wrong DOM action landed (`action_mismatch`) with preview redaction
        hf.href = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome&sid=SECRET_DOM"
        hf.html = "<html><body><div>Home Page sid=SECRET_BODY</div></body></html>"
        hf.ready_state = "complete"
        with pytest.raises(SpaceInvasionAuthError, match=r"Timed out waiting for frame F_Hauptframe"):
            client._wait_frame_ready("F_Hauptframe", expected_action="internalBuildings", nav_token="old-tok|1")
        d_act = consume_last_frame_wait_timeout_diag()
        assert d_act is not None
        assert d_act["stage"] == "action_mismatch"
        assert d_act["html_len"] == len(hf.html)
        assert "Home Page" in str(d_act["preview"]) and "SECRET_BODY" not in str(d_act["preview"])
        assert "SECRET_DOM" not in repr(d_act)

        # 4) Root-relative `?action=internal...` URL does NOT trigger false portal redirect;
        # real BitMeUp logout/portal URL fails fast even when ready_state is still `loading`.
        hf.href = "https://spaceinvasion.bitmeup.com/?action=internalResearch&newPlanet=200&sid=abc123"
        hf.html = "<html><body><div>Research Lab</div></body></html>"
        hf.ready_state = "complete"
        hf.nav_token = "rel-tok|1"
        got_rel = client._wait_frame_ready("F_Hauptframe", expected_action="internalResearch", nav_token="old-tok|1")
        assert "Research Lab" in got_rel

        hf.poll_count = 0
        hf.ready_state = "loading"
        hf.nav_token = "logout-tok|1"
        hf.href = "https://spaceinvasion.bitmeup.com/index.es?action=logout&sid=SECRET_LOGOUT"
        with pytest.raises(SpaceInvasionAuthError, match=r"portal/login"):
            client._wait_frame_ready("F_Hauptframe", expected_action="internalFleet", nav_token="old-tok|1")
        assert hf.poll_count == 1
        assert consume_last_frame_wait_timeout_diag() is None

    joined = "\n".join(rec.getMessage() for rec in caplog.records)
    assert joined.count("frame_wait.timeout") == 3
    assert "frame_wait.portal_redirect" in joined
    assert "SECRET_" not in joined
