"""Unit tests for b60: trusted 6-CDP clicks across 2D Galaxy dot/event/spy and executor DOM click helpers."""

from __future__ import annotations

from collections.abc import Callable
import json
from types import SimpleNamespace

import pytest
from selenium.common.exceptions import ElementClickInterceptedException, WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webelement import WebElement

from backend.session.client._galaxy_event import dispatch_galaxy_event_via_ui
from backend.session.client._galaxy_spy import dispatch_galaxy_spy_via_ui
from backend.session.client._state import ClientSessionState
from backend.session.executor._dom import click_visible_element, safe_click
from backend.session.limiter import PageViewLimiter


class _FakeWebEl(WebElement):
    """Lightweight `WebElement` subclass for hermetic unit tests without a live browser."""

    def __init__(
        self,
        *,
        eid: str = "",
        value: str = "",
        displayed: bool = True,
        enabled: bool = True,
        on_click: Callable[[], None] | None = None,
        click_exc: BaseException | None = None,
    ) -> None:
        self._id = eid or "el"
        self._attrs: dict[str, str] = {"id": eid, "value": value}
        self._displayed = displayed
        self._enabled = enabled
        self._on_click = on_click
        self._click_exc = click_exc
        self.native_clicks = 0

    @property
    def text(self) -> str:
        return self._attrs.get("value", "")

    def get_attribute(self, name: str) -> str:
        return self._attrs.get(name, "")

    def is_displayed(self) -> bool:
        return self._displayed

    def is_enabled(self) -> bool:
        return self._enabled

    def click(self) -> None:
        self.native_clicks += 1
        if self._click_exc is not None:
            raise self._click_exc
        if self._on_click is not None:
            self._on_click()

    def clear(self) -> None:
        self._attrs["value"] = ""

    def send_keys(self, *value: str) -> None:
        self._attrs["value"] = "".join(str(v) for v in value)


class _DummyFrames:
    def switch_frame(self, _frame_id: str) -> None:
        return


class _DummyGuards:
    def check_page_guards(self, _html: str) -> None:
        return


class _DummyDom:
    def sync_galaxy_json_textarea(self) -> None:
        return


class _Galaxy2DCdpFake:
    __module__ = "selenium.webdriver.chrome.webdriver"

    def __init__(self, *, mode: str = "event", fail_first_fa_pla: bool = False) -> None:
        self.mode = mode
        self.fail_first_fa_pla = fail_first_fa_pla
        self.fa_pla_reads = 0
        self.cdp_calls: list[tuple[str, dict[str, object]]] = []
        self.exec_scripts: list[str] = []
        self.scroll_calls = 0
        self.selected_pos = 0
        self.slots_used = 1
        self.ships_left = 10
        self.launched = 0
        self.last_hit_target: _FakeWebEl | None = None
        self.click_point_override: object = None
        self.payload = {
            "position": {"galaxy": 2, "system": 314},
            "planets": {
                "7": {
                    "id": 7707,
                    "position": 7,
                    "name": "EventTarget" if mode == "event" else "SpyTarget",
                    "isEventPlanet": mode == "event",
                    "image": "/img/planet/planet_71_small.gif" if mode == "event" else "/img/planet/planet_1_small.gif",
                }
            },
        }
        self.raw_json = json.dumps(self.payload)
        self.dot_el_1 = _FakeWebEl(eid="dot7-a", on_click=self._select_dot_1)
        self.dot_el_2 = _FakeWebEl(eid="dot7-b", on_click=self._select_dot_2)
        self.qty_el = _FakeWebEl(eid="fleet-event" if mode == "event" else "fleet-spy", value="1")
        self.launch_el = _FakeWebEl(
            eid="launch-event" if mode == "event" else "launch-spy",
            on_click=self._launch_flight,
        )
        self.flight_spy_el = _FakeWebEl(eid="flight-spy")
        self.fa_gal_el = _FakeWebEl(eid="fa-gal", value="2")
        self.fa_sun_el = _FakeWebEl(eid="fa-sun", value="314")
        self.fa_pla_el = _FakeWebEl(eid="fa-pla", value="")
        self.coords_el = _FakeWebEl(eid="planet-coords", value="02:380:12")

    def _select_dot_1(self) -> None:
        self.selected_pos = 7
        self.fa_pla_el._attrs["value"] = "7"

    def _select_dot_2(self) -> None:
        self.selected_pos = 7
        self.fa_pla_el._attrs["value"] = "7"

    def _launch_flight(self) -> None:
        self.launched += 1
        self.slots_used += 1
        self.ships_left -= 1

    @property
    def page_source(self) -> str:
        return (
            f"<html><body><textarea id='json-element'>{self.raw_json}</textarea>"
            f"<div id='galaxy-bar'></div><input id='fa-gal' value='2'/><input id='fa-sun' value='314'/>"
            f"<input id='fa-pla' value='{self.selected_pos or ''}'/></body></html>"
        )

    def execute_cdp_cmd(self, cmd: str, params: dict[str, object]) -> object:
        self.cdp_calls.append((cmd, dict(params)))
        if cmd == "Input.dispatchMouseEvent" and params.get("type") == "mouseReleased":
            if self.last_hit_target is not None and self.last_hit_target._on_click is not None:
                self.last_hit_target._on_click()
        return {}

    def find_elements(self, _by: str, selector: str) -> list[_FakeWebEl]:
        if "#planet-coords" in selector:
            return [self.coords_el]
        if "#fa-gal" in selector:
            return [self.fa_gal_el]
        if "#fa-sun" in selector:
            return [self.fa_sun_el]
        if "#fa-pla" in selector:
            return [self.fa_pla_el]
        if "data-planet=" in selector or "data-pos=" in selector:
            return [self.dot_el_1]
        if selector == "#flight-spy":
            return [self.flight_spy_el]
        if selector == "#fleet-spy" or selector == "#fleet-event":
            return [self.qty_el]
        if "startFlight('spy'" in selector or "startFlight('event'" in selector:
            return [self.launch_el]
        if selector == "#flight-spy-target":
            return []
        return []

    def execute_script(self, script: str, *args: object) -> object:
        self.exec_scripts.append(script)
        if "arguments[0].scrollIntoView" in script and "elementFromPoint" not in script:
            self.scroll_calls += 1
            return None
        if "arguments[0].click()" in script and args and isinstance(args[0], _FakeWebEl):
            args[0].click()
            return None
        if "elementFromPoint" in script and args and isinstance(args[0], _FakeWebEl):
            self.last_hit_target = args[0]
            if self.click_point_override is not None:
                return self.click_point_override
            return {"ok": True, "x": 310.0, "y": 420.0}
        if "var out=[],seen=[]" in script and "querySelectorAll" in script:
            return [self.dot_el_1, self.dot_el_2] if self.fail_first_fa_pla else [self.dot_el_1]
        if "document.querySelector('#fa-pla')" in script:
            self.fa_pla_reads += 1
            if self.fail_first_fa_pla and self.fa_pla_reads == 1:
                raise WebDriverException("transient fa-pla read failure")
            return str(self.selected_pos or "")
        if "function fv(sel)" in script and "return[q,b" in script:
            return [self.qty_el, self.launch_el, True, self.qty_el.get_attribute("value")]
        if "window.si.result.planets" in script and "return (pid>0" in script:
            return 7707
        if "hits_trunc" in script or ("is_2d" in script and "raw_json" in script):
            return {
                "href": "https://uni.test/indexInternal.es?action=internalGalaxy",
                "is_2d": True,
                "has_non_2d_table": False,
                "g": 2,
                "s": 314,
                "max_g": 14,
                "max_s": 400,
                "raw_json": self.raw_json,
                "hits_html": "<div class='planet-hit' data-planet='7707' data-pos='7'></div>",
                "hits_trunc": False,
            }
        if "event_visible" in script or "flight-event" in script or "spy_visible" in script:
            return {
                "_ok": True,
                "event_visible": self.selected_pos == 7,
                "spy_visible": self.selected_pos == 7,
                "slots_text": f"{self.slots_used}/16",
                "ships_text": str(self.ships_left),
                "ms_visible": self.launched > 0,
                "ms2_visible": False,
                "target_coords_text": "02:314:07" if self.launched > 0 else "",
                "error_text": "",
                "pageview_throttled": False,
                "event_label": "Treasure Hunt",
                "origin_coords": "02:380:12",
                "fa_gal": "2",
                "fa_sun": "314",
                "planet_id": 7707,
                "json_present": True,
                "is_event_planet": True,
            }
        if "return location.href" in script:
            return "https://uni.test/indexInternal.es?action=internalGalaxy"
        return {}


class _NonCdpGalaxyFake(_Galaxy2DCdpFake):
    __module__ = "tests.unit.session.fake"


def _make_state(drv: object) -> ClientSessionState:
    lim = PageViewLimiter(max_views_per_minute=10_000, min_delay_range=(0.0, 0.0))
    return ClientSessionState(
        driver=drv,  # type: ignore[arg-type]
        detach_on_close=True,
        page_limiter=lim,
        min_nav_delay_override=(0.0, 0.0),
        min_nav_delay=(0.0, 0.0),
        timeout=2.0,
        max_limiter_wait=1.0,
    )


def test_dispatch_galaxy_event_uses_trusted_cdp_click_for_dot_and_launch() -> None:
    """2D Galaxy event dispatch clicks both planet dot and `#flight-event` launch via 6-CDP mouse events on Chrome."""
    drv = _Galaxy2DCdpFake(mode="event")
    res = dispatch_galaxy_event_via_ui(
        _make_state(drv),
        _DummyFrames(),  # type: ignore[arg-type]
        _DummyGuards(),  # type: ignore[arg-type]
        _DummyDom(),  # type: ignore[arg-type]
        lambda **_kw: (drv.page_source, 2, 314),
        galaxy=2,
        system=314,
        position=7,
        quantity=1,
    )
    assert res["started"] is True
    assert drv.dot_el_1.native_clicks == 0
    assert drv.launch_el.native_clicks == 0
    assert [p["type"] for _c, p in drv.cdp_calls] == [
        "mouseMoved",
        "mousePressed",
        "mouseReleased",
        "mouseMoved",
        "mousePressed",
        "mouseReleased",
    ]

    # Non-CDP fake driver keeps using ordinary native .click() cleanly
    fake = _NonCdpGalaxyFake(mode="event")
    res_fake = dispatch_galaxy_event_via_ui(
        _make_state(fake),
        _DummyFrames(),  # type: ignore[arg-type]
        _DummyGuards(),  # type: ignore[arg-type]
        _DummyDom(),  # type: ignore[arg-type]
        lambda **_kw: (fake.page_source, 2, 314),
        galaxy=2,
        system=314,
        position=7,
        quantity=1,
    )
    assert res_fake["started"] is True
    assert fake.dot_el_1.native_clicks == 1
    assert fake.launch_el.native_clicks == 1
    assert fake.cdp_calls == []


def test_dispatch_galaxy_spy_uses_trusted_cdp_click_and_suppresses_fa_pla_js_error() -> None:
    """2D Galaxy spy dispatch clicks dot + `#flight-spy` icon via CDP and suppresses transient `#fa-pla` JS errors."""
    drv = _Galaxy2DCdpFake(mode="spy", fail_first_fa_pla=True)
    res = dispatch_galaxy_spy_via_ui(
        _make_state(drv),
        _DummyFrames(),  # type: ignore[arg-type]
        _DummyGuards(),  # type: ignore[arg-type]
        _DummyDom(),  # type: ignore[arg-type]
        lambda **_kw: (drv.page_source, 2, 314),
        galaxy=2,
        system=314,
        position=7,
        quantity=1,
        is_asteroid=False,
        priority="interactive",
    )
    assert res["started"] is True
    # First dot's #fa-pla JS read raised WebDriverException (suppressed), so second dot + spy_icon succeeded via CDP!
    assert drv.fa_pla_reads == 2
    assert drv.dot_el_1.native_clicks == 0
    assert drv.dot_el_2.native_clicks == 0
    assert drv.launch_el.native_clicks == 0
    assert [p["type"] for _c, p in drv.cdp_calls] == ["mouseMoved", "mousePressed", "mouseReleased"] * 3

    # Non-CDP fake driver falls back to ordinary .click() cleanly
    fake = _NonCdpGalaxyFake(mode="spy")
    res_fake = dispatch_galaxy_spy_via_ui(
        _make_state(fake),
        _DummyFrames(),  # type: ignore[arg-type]
        _DummyGuards(),  # type: ignore[arg-type]
        _DummyDom(),  # type: ignore[arg-type]
        lambda **_kw: (fake.page_source, 2, 314),
        galaxy=2,
        system=314,
        position=7,
        quantity=1,
        is_asteroid=False,
        priority="interactive",
    )
    assert res_fake["started"] is True
    assert fake.dot_el_1.native_clicks == 1
    assert fake.launch_el.native_clicks == 1
    assert fake.cdp_calls == []


def test_executor_safe_click_and_click_visible_element_cdp_fast_and_fallbacks() -> None:
    """`safe_click` and `click_visible_element` use 6-CDP clicks (skipping redundant scrollIntoView) and preserve fallbacks."""
    # 1. CDP Chrome: safe_click skips redundant scrollIntoView and dispatches 3 CDP mouse events
    drv = _Galaxy2DCdpFake(mode="event")
    cli = SimpleNamespace(driver=drv)
    hits: list[str] = []
    btn = _FakeWebEl(eid="submit-fleet", on_click=lambda: hits.append("clicked"))
    safe_click(cli, btn)  # type: ignore[arg-type]
    assert hits == ["clicked"]
    assert btn.native_clicks == 0
    assert drv.scroll_calls == 0
    assert [p["type"] for _c, p in drv.cdp_calls] == ["mouseMoved", "mousePressed", "mouseReleased"]

    # 2. CDP Chrome intercepted: falls back to el.click() -> ElementClickInterceptedException -> JS click fallback in safe_click
    drv_ic = _Galaxy2DCdpFake(mode="event")
    drv_ic.click_point_override = {"ok": False, "reason": "top_intercepted"}
    ic_state = {"first": True, "js_clicks": 0}

    def _ic_click() -> None:
        if ic_state["first"]:
            ic_state["first"] = False
            raise ElementClickInterceptedException("top overlay")
        ic_state["js_clicks"] += 1

    btn_ic = _FakeWebEl(eid="submit-fleet", on_click=_ic_click)
    safe_click(SimpleNamespace(driver=drv_ic), btn_ic)  # type: ignore[arg-type]
    assert ic_state["js_clicks"] == 1
    assert drv_ic.cdp_calls == []

    # 3. CDP Chrome click_visible_element: uses CDP fast click (no redundant scroll), raises on interception (never JS click!)
    drv_vis = _Galaxy2DCdpFake(mode="event")
    vis_hits: list[str] = []
    cell = _FakeWebEl(eid="planet-cell", on_click=lambda: vis_hits.append("cell"))
    click_visible_element(SimpleNamespace(driver=drv_vis), cell)  # type: ignore[arg-type]
    assert vis_hits == ["cell"] and cell.native_clicks == 0 and drv_vis.scroll_calls == 0

    drv_vis_ic = _Galaxy2DCdpFake(mode="event")
    drv_vis_ic.click_point_override = {"ok": False, "reason": "intercepted"}
    cell_ic = _FakeWebEl(eid="planet-cell", click_exc=ElementClickInterceptedException("blocked"))
    with pytest.raises(ElementClickInterceptedException, match="blocked"):
        click_visible_element(SimpleNamespace(driver=drv_vis_ic), cell_ic)  # type: ignore[arg-type]
    assert cell_ic.native_clicks == 1

    # 4. Non-CDP fake driver keeps scrollIntoView + ordinary el.click()
    fake = _NonCdpGalaxyFake(mode="event")
    el_fake1 = _FakeWebEl(eid="btn1")
    el_fake2 = _FakeWebEl(eid="btn2")
    safe_click(SimpleNamespace(driver=fake), el_fake1)  # type: ignore[arg-type]
    click_visible_element(SimpleNamespace(driver=fake), el_fake2)  # type: ignore[arg-type]
    assert el_fake1.native_clicks == 1 and el_fake2.native_clicks == 1
    assert fake.scroll_calls == 2
    assert fake.cdp_calls == []
