"""Unit tests for b58: socat TCP_NODELAY, async setTimeout nav trigger, zero-switch SID, safe ID frame switch, and CDP trusted click."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import re
from unittest.mock import patch

import pytest
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    NoSuchElementException,
    StaleElementReferenceException,
    WebDriverException,
)
from selenium.webdriver.common.by import By

from backend.session.auth import SpaceInvasionAuthError
from backend.session.browser import BrowserConfig, create_chrome_driver, open_browser_session
from backend.session.client import GameBrowserClient, PageViewLimiter
from backend.session.client._frames_focus import (
    click_element_trusted_fast,
    get_tracked_frame,
    is_cdp_fast_click_driver,
    navigate_frame_url_checked,
    try_read_shell_sid_without_switch,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]


class _FakeEl:
    def __init__(
        self,
        *,
        eid: str = "",
        href: str = "",
        on_click: Callable[[], None] | None = None,
        click_exc: BaseException | None = None,
    ) -> None:
        self._attrs = {"id": eid, "href": href}
        self._on_click = on_click
        self._click_exc = click_exc
        self.native_clicks = 0

    def get_attribute(self, name: str) -> str:
        return self._attrs.get(name, "")

    def click(self) -> None:
        self.native_clicks += 1
        if self._click_exc is not None:
            raise self._click_exc
        if self._on_click is not None:
            self._on_click()


class _SwitchToRec:
    def __init__(self, drv: _CdpChromeFake) -> None:
        self._drv = drv

    def default_content(self) -> None:
        self._drv.switch_calls.append(("default_content", None))
        self._drv.current_frame = None

    def frame(self, target: object) -> None:
        if isinstance(target, int) and not isinstance(target, bool):
            self._drv.switch_calls.append(("frame_idx", target))
            names = ("F_Navi", "F_planets", "F_Hauptframe")
            self._drv.current_frame = names[target] if 0 <= target < len(names) else f"idx:{target}"
            return
        fid = target.get_attribute("id") if isinstance(target, _FakeEl) else str(target)
        self._drv.switch_calls.append(("frame_el", fid))
        self._drv.current_frame = fid

    def parent_frame(self) -> None:
        self._drv.current_frame = None

    def window(self, _handle: str) -> None:
        self._drv.current_frame = None

    def new_window(self, _kind: str = "tab") -> None:
        self._drv.current_frame = None


class _CdpChromeFake:
    __module__ = "selenium.webdriver.chrome.webdriver"

    def __init__(self, *, sid: str = "tok58", shell_sid_ok: bool = True) -> None:
        self.sid = sid
        self.shell_sid_ok = shell_sid_ok
        self.current_url = f"https://uni.test/indexGame.es?sid={sid}" if sid else "https://uni.test/indexGame.es"
        self.current_frame: str | None = None
        self.switch_to = _SwitchToRec(self)
        self.switch_calls: list[tuple[str, object]] = []
        self.exec_scripts: list[str] = []
        self.cdp_calls: list[tuple[str, dict[str, object]]] = []
        self.nav_token: str | None = None
        self.direct_urls: list[str] = []
        self.frame_index_override: object = "auto"
        self.click_point_override: object = {"ok": True, "x": 120.5, "y": 240.25}
        self.click_point_exc: BaseException | None = None
        self.cdp_fail_on_event: str | None = None
        self.on_cdp_release: Callable[[], None] | None = None
        self.frames: dict[str, dict[str, str]] = {
            "F_Navi": {
                "href": f"https://uni.test/indexInternal.es?action=internalNavi&sid={sid}",
                "html": "<!doctype html><html><body>navi</body></html>",
            },
            "F_planets": {
                "href": "https://uni.test/indexInternal.es?action=internalPlanets",
                "html": "<!doctype html><html><body><div id='json-container'>{}</div></body></html>",
            },
            "F_Hauptframe": {
                "href": "https://uni.test/indexInternal.es?action=internalHome",
                "html": "<!doctype html><html><body><div class='planet-chooser'>Home</div></body></html>",
            },
        }
        self.last_link_el: _FakeEl | None = None

    @property
    def page_source(self) -> str:
        return self.frames[self.current_frame]["html"] if self.current_frame else "<html></html>"

    def execute_cdp_cmd(self, cmd: str, params: dict[str, object]) -> object:
        self.cdp_calls.append((cmd, dict(params)))
        ev_type = str(params.get("type") or "")
        if self.cdp_fail_on_event and ev_type == self.cdp_fail_on_event:
            raise WebDriverException(f"cdp failed on {ev_type}")
        if cmd == "Input.dispatchMouseEvent" and ev_type == "mouseReleased" and self.on_cdp_release is not None:
            self.on_cdp_release()
        return {}

    def find_element(self, by: str, value: str) -> _FakeEl:
        if self.current_frame is None and by == By.ID:
            if value in self.frames:
                return _FakeEl(eid=value)
            raise NoSuchElementException(f"no frame {value}")
        if by == By.CSS_SELECTOR and "action=" in value:
            m = re.search(r"action=([A-Za-z0-9_]+)", value)
            act = m.group(1) if m else "internalHome"

            def _land() -> None:
                self.frames["F_Hauptframe"]["href"] = f"https://uni.test/indexInternal.es?action={act}"
                self.frames["F_Hauptframe"]["html"] = (
                    f"<!doctype html><html><body><div class='planet-chooser'>{act} landed</div></body></html>"
                )
                self.nav_token = None

            self.on_cdp_release = _land
            self.last_link_el = _FakeEl(href=f"indexInternal.es?action={act}", on_click=_land)
            return self.last_link_el
        raise NoSuchElementException(f"unexpected {by}={value} in {self.current_frame}")

    def find_elements(self, by: str, value: str) -> list[_FakeEl]:
        if "action=" in value:
            return [self.find_element(by, value)]
        return []

    def execute_script(self, script: str, *args: object) -> object:
        self.exec_scripts.append(script)
        if "window.frames" in script and args:
            if self.frame_index_override != "auto":
                return self.frame_index_override
            order = {"F_Navi": 0, "F_planets": 1, "F_Hauptframe": 2}
            return order.get(str(args[0]), -1)
        if "window.top && window.top.document" in script and "F_Navi" in script:
            return f"sid={self.sid}" if (self.shell_sid_ok and self.sid) else ""
        if "elementFromPoint" in script:
            if self.click_point_exc is not None:
                raise self.click_point_exc
            return self.click_point_override
        if "scrollIntoView" in script:
            return None
        if "arguments[0].click()" in script and args and isinstance(args[0], _FakeEl):
            args[0].click()
            return None
        if "SI_TPL.menu.sid" in script:
            return f"sid={self.sid}" if self.sid else ""
        if "window.__siNavToken = arguments[0]" in script:
            self.nav_token = str(args[0])
            return self.current_frame or "__top__"
        if "location.href = arguments[0]" in script and args:
            fid = self.current_frame or "__top__"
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
                "nav": {"rs": 10.0, "re": 20.0, "di": 35.0, "dc": 45.0},
            }
        if "location.href" in script:
            return self.frames[self.current_frame]["href"] if self.current_frame else self.current_url
        return ""


class _NonCdpFake:
    __module__ = "tests.unit.session.fake"

    def __init__(self) -> None:
        self.switch_calls: list[object] = []

        class _Sw:
            def __init__(self, outer: _NonCdpFake) -> None:
                self._outer = outer

            def frame(self, target: object) -> None:
                self._outer.switch_calls.append(target)

        self.switch_to = _Sw(self)

    def find_element(self, _by: str, value: str) -> _FakeEl:
        return _FakeEl(eid=value)

    def execute_script(self, _script: str, *_args: object) -> object:
        raise AssertionError("non-CDP fake should not run CDP-only scripts")


def test_browser_entrypoint_socat_enables_tcp_nodelay() -> None:
    """CDP forwarder `socat` sets `nodelay` on both TCP endpoints to eliminate 40ms Nagle/Delayed-ACK stalls."""
    src = (_REPO_ROOT / "docker" / "browser-entrypoint.sh").read_text(encoding="utf-8")
    assert "TCP-LISTEN:9222,fork,reuseaddr,nodelay,bind=0.0.0.0 TCP:127.0.0.1:9223,nodelay" in src
    assert "--no-sandbox" not in src or "without --no-sandbox" in src


def test_browser_config_propagates_page_load_strategy_cleanly(tmp_path: Path) -> None:
    """`BrowserConfig.page_load_strategy` defaults to `normal` and propagates `none`/`eager` across session helpers."""
    assert BrowserConfig().page_load_strategy == "normal"

    attach_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def _rec_attach(*args: object, **kwargs: object) -> object:
        attach_calls.append((args, dict(kwargs)))
        return object()

    with (
        patch("backend.session.browser.is_debug_port_open", return_value=True),
        patch("backend.session.browser.attach_chrome_driver", side_effect=_rec_attach),
    ):
        open_browser_session(BrowserConfig(profile_dir=tmp_path / "p1", attach=True, debug_port=19555))
        open_browser_session(
            BrowserConfig(profile_dir=tmp_path / "p2", attach=True, debug_port=19555, page_load_strategy="none")
        )
        open_browser_session(BrowserConfig(profile_dir=tmp_path / "p3", debug_port=19555, page_load_strategy="eager"))

    assert attach_calls[0][1] == {}
    assert attach_calls[1][1] == {"page_load_strategy": "none"}
    assert attach_calls[2][1] == {"page_load_strategy": "eager"}

    captured_opts: list[object] = []

    class _FakeChrome:
        def __init__(self, *, options: object, service: object) -> None:
            _ = service
            captured_opts.append(options)

    with (
        patch("selenium.webdriver.Chrome", side_effect=_FakeChrome),
        patch("selenium.webdriver.chrome.service.Service", return_value=object()),
        patch("backend.session._browser_driver.configure_driver_timeouts"),
    ):
        create_chrome_driver(BrowserConfig(profile_dir=tmp_path / "p4", page_load_strategy="none"))

    assert len(captured_opts) == 1
    assert getattr(captured_opts[0], "page_load_strategy") == "none"


def test_navigate_frame_url_uses_async_settimeout_with_fid_check() -> None:
    """`navigate_frame_url_checked` schedules `setTimeout(() => { location.href = arguments[0]; }, 0)` after `fid` check."""
    drv = _CdpChromeFake()
    drv.current_frame = "F_Navi"
    switches: list[str] = []

    def _switch(fid: str) -> None:
        switches.append(fid)
        if len(switches) >= 2:
            drv.current_frame = fid

    class _State:
        def __init__(self, d: object) -> None:
            self.driver = d

    st = _State(drv)
    navigate_frame_url_checked(
        st,
        drv,  # type: ignore[arg-type]
        _switch,
        "F_Hauptframe",
        "https://uni.test/indexInternal.es?action=internalHome&sid=tok58",
        "internalHome",
    )
    assert switches == ["F_Hauptframe", "F_Hauptframe"]
    assert drv.direct_urls == ["https://uni.test/indexInternal.es?action=internalHome&sid=tok58"]
    nav_js = [s for s in drv.exec_scripts if "location.href = arguments[0]" in s]
    assert nav_js and "setTimeout(() => { location.href = arguments[0]; }, 0)" in nav_js[0]

    # Persistent mismatch raises cleanly without navigating
    drv_bad = _CdpChromeFake()
    drv_bad.current_frame = "F_Navi"
    with pytest.raises(SpaceInvasionAuthError, match="Focused frame mismatch navigating F_Hauptframe"):
        navigate_frame_url_checked(
            _State(drv_bad),
            drv_bad,  # type: ignore[arg-type]
            lambda _fid: None,
            "F_Hauptframe",
            "https://uni.test/indexInternal.es?action=internalHome&sid=tok58",
            "internalHome",
        )
    assert drv_bad.direct_urls == []


def test_shell_sid_read_without_frame_switch_and_fallback() -> None:
    """CDP Chrome reads `F_Navi` SID via `window.top` with zero `F_Navi` frame switches; falls back cleanly."""
    drv = _CdpChromeFake(sid="abc_99")
    assert try_read_shell_sid_without_switch(drv) == "sid=abc_99"  # type: ignore[arg-type]
    assert drv.switch_calls == []

    # Non-CDP fake returns empty without executing CDP-only script
    assert try_read_shell_sid_without_switch(_NonCdpFake()) == ""  # type: ignore[arg-type]

    # Navigate twice from F_Hauptframe: ZERO F_Navi switch and ZERO switch_to.frame on the second nav!
    lim = PageViewLimiter(max_views_per_minute=10_000, min_delay_range=(0.0, 0.0))
    cli = GameBrowserClient(drv, page_limiter=lim, min_nav_delay=(0.0, 0.0), timeout=2.0)  # type: ignore[arg-type]
    html1 = cli.navigate_menu("internalHome")
    assert "internalHome direct" in html1
    assert get_tracked_frame(cli._state) == "F_Hauptframe"
    assert all(val != 0 and val != "F_Navi" for _kind, val in drv.switch_calls)

    drv.switch_calls.clear()
    html2 = cli.navigate_menu("internalFleet")
    assert "internalFleet direct" in html2
    assert drv.switch_calls == []

    # When cross-frame shell SID returns empty, resolve_sid_query falls back to F_Navi switch cleanly
    drv_fb = _CdpChromeFake(sid="fb77", shell_sid_ok=False)
    cli_fb = GameBrowserClient(drv_fb, page_limiter=lim, min_nav_delay=(0.0, 0.0), timeout=2.0)  # type: ignore[arg-type]
    assert cli_fb._frames.resolve_sid_query() == "sid=fb77"
    assert ("frame_el", "F_Navi") in drv_fb.switch_calls


def test_switch_frame_uses_element_id_immune_to_injected_cmp_iframes() -> None:
    """`switch_frame` ALWAYS resolves via `find_element(By.ID, frame_id)`, never integer index (`googlefcLoaded` guard)."""
    drv = _CdpChromeFake(sid="tok58")
    # Simulate dynamically injected Google Funding Choices / CMP iframes shifting integer frame indices!
    drv.frames = {
        "googlefcLoaded": {"href": "about:blank", "html": "<html></html>"},
        "googlefcPresent": {"href": "about:blank", "html": "<html></html>"},
        "__tcfapiLocator": {"href": "about:blank", "html": "<html></html>"},
        **drv.frames,
    }
    lim = PageViewLimiter(max_views_per_minute=10_000, min_delay_range=(0.0, 0.0))
    cli = GameBrowserClient(drv, page_limiter=lim, min_nav_delay=(0.0, 0.0), timeout=2.0)  # type: ignore[arg-type]
    html = cli.navigate_menu("internalHome")
    assert "internalHome direct" in html
    assert drv.current_frame == "F_Hauptframe"
    assert all(kind != "frame_idx" for kind, _val in drv.switch_calls)
    assert ("frame_el", "F_Hauptframe") in drv.switch_calls
    assert is_cdp_fast_click_driver(drv) is True
    assert is_cdp_fast_click_driver(_NonCdpFake()) is False


def test_click_element_trusted_fast_cdp_mouse_sequence_and_safe_fallbacks() -> None:
    """`click_element_trusted_fast` dispatches 3-step trusted CDP mouse events and falls back safely without double-click."""
    # 1. Happy path: 1 JS hit-test (including parent/top document elementFromPoint guard) + 3 CDP mouse events
    drv = _CdpChromeFake()
    el = _FakeEl(eid="btn")
    click_element_trusted_fast(drv, el)  # type: ignore[arg-type]
    assert el.native_clicks == 0
    assert [p["type"] for _c, p in drv.cdp_calls] == ["mouseMoved", "mousePressed", "mouseReleased"]
    assert all(p["x"] == 120.5 and p["y"] == 240.25 for _c, p in drv.cdp_calls)
    hit_scripts = [s for s in drv.exec_scripts if "elementFromPoint" in s]
    assert hit_scripts and "top_intercepted" in hit_scripts[0] and "pdoc.elementFromPoint" in hit_scripts[0]

    # 2. Non-CDP driver calls native el.click() directly
    el_non = _FakeEl(eid="btn")
    click_element_trusted_fast(_NonCdpFake(), el_non)  # type: ignore[arg-type]
    assert el_non.native_clicks == 1

    # 3. Non-ok hit-test (intercepted, top_intercepted, zero_box, disabled, offscreen, xorigin) or bad coords fall back
    for bad_pt in (
        {"ok": False, "reason": "intercepted"},
        {"ok": False, "reason": "top_intercepted"},
        {"ok": False, "reason": "zero_box"},
        {"ok": False, "reason": "offscreen"},
        {"ok": False, "reason": "disabled"},
        {"ok": True, "x": True, "y": 10.0},
        {"ok": True, "x": float("nan"), "y": 10.0},
        None,
    ):
        drv_fb = _CdpChromeFake()
        drv_fb.click_point_override = bad_pt
        el_fb = _FakeEl(eid="btn")
        click_element_trusted_fast(drv_fb, el_fb)  # type: ignore[arg-type]
        assert el_fb.native_clicks == 1
        assert drv_fb.cdp_calls == []

    # 4. StaleElementReferenceException from JS re-raises directly without extra click
    drv_stale = _CdpChromeFake()
    drv_stale.click_point_exc = StaleElementReferenceException("stale")
    el_stale = _FakeEl(eid="btn")
    with pytest.raises(StaleElementReferenceException):
        click_element_trusted_fast(drv_stale, el_stale)  # type: ignore[arg-type]
    assert el_stale.native_clicks == 0

    # 5. Pre-press CDP error (mouseMoved) falls back cleanly to el.click()
    drv_pre = _CdpChromeFake()
    drv_pre.cdp_fail_on_event = "mouseMoved"
    el_pre = _FakeEl(eid="btn")
    click_element_trusted_fast(drv_pre, el_pre)  # type: ignore[arg-type]
    assert el_pre.native_clicks == 1

    # 6. Post-press CDP error (mouseReleased) NEVER double-clicks via el.click()
    drv_post = _CdpChromeFake()
    drv_post.cdp_fail_on_event = "mouseReleased"
    el_post = _FakeEl(eid="btn")
    with pytest.raises(WebDriverException, match="mouseReleased"):
        click_element_trusted_fast(drv_post, el_post)  # type: ignore[arg-type]
    assert el_post.native_clicks == 0


def test_navigate_menu_fallback_and_building_detail_use_trusted_cdp_click() -> None:
    """Menu click fallback (non-allowlisted action) and building-detail click fallback use CDP trusted click."""
    lim = PageViewLimiter(max_views_per_minute=10_000, min_delay_range=(0.0, 0.0))
    drv = _CdpChromeFake(sid="tok58")
    cli = GameBrowserClient(drv, page_limiter=lim, min_nav_delay=(0.0, 0.0), timeout=2.0)  # type: ignore[arg-type]
    html = cli.navigate_menu("internalCustomPage")
    assert "internalCustomPage landed" in html
    assert [p["type"] for _c, p in drv.cdp_calls] == ["mouseMoved", "mousePressed", "mouseReleased"]
    assert drv.last_link_el is not None and drv.last_link_el.native_clicks == 0

    # Intercepted click on fallback triggers native click -> ElementClickInterceptedException -> JS click fallback
    drv_ic = _CdpChromeFake(sid="tok58")
    drv_ic.click_point_override = {"ok": False, "reason": "intercepted"}
    orig_find = drv_ic.find_element

    def _intercepted_find(by: str, value: str) -> _FakeEl:
        el = orig_find(by, value)
        if by == By.CSS_SELECTOR and "action=" in value:
            orig_click = el._on_click
            state = {"first": True}

            def _wrapped() -> None:
                if state["first"]:
                    state["first"] = False
                    raise ElementClickInterceptedException("covered")
                if orig_click is not None:
                    orig_click()

            el._on_click = _wrapped
        return el

    drv_ic.find_element = _intercepted_find  # type: ignore[method-assign]
    cli_ic = GameBrowserClient(drv_ic, page_limiter=lim, min_nav_delay=(0.0, 0.0), timeout=2.0)  # type: ignore[arg-type]
    html_ic = cli_ic.navigate_menu("internalCustomPage")
    assert "internalCustomPage landed" in html_ic
