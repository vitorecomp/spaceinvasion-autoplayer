"""Visible-UI WebDriver 2D Galaxy quick-spy dispatch (`#galaxy-bar` -> `#flight-spy`)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
from contextvars import ContextVar
from typing import Final, Protocol, cast

from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support.ui import Select

from backend.core.coercion import coerce_int
from backend.core.coords import normalize_coords
from backend.core.page_purpose import note_galaxy_views
from backend.parsing.galaxy import extract_galaxy_system_coords
from backend.session.client import _galaxy_compact_dom as _gcd
from backend.session.client import _galaxy_spy_poll as _gsp
from backend.session.client._frames_focus import click_element_trusted_fast
from backend.session.client._galaxy_compact_dom import CompactGalaxyProbe
from backend.session.client._galaxy_dom import GalaxyDomOps
from backend.session.client._galaxy_event_dom import html_has_fresh_system_json
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    is_real_selenium_driver,
)
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.client.guards import PageGuardChecker

type OpenGalaxyFn = Callable[..., tuple[str, int, int]]


class _SupportsDriverExecute(Protocol):
    def execute(self, driver_command: str, params: dict[str, object] | None = None) -> object: ...


class StepGalaxyFn(Protocol):
    """Callable matching `GalaxyNavigator.step_galaxy_system`."""

    def __call__(
        self, *, galaxy: int, system: int, pace: bool = True, priority: str = "interactive"
    ) -> tuple[str, int, int]: ...


def _hover_driver_element(driver: WebDriverLike, el: WebElementLike) -> None:
    if is_real_selenium_driver(driver) and isinstance(el, WebElement):
        ActionChains(cast(WebDriver, driver)).move_to_element(el).perform()
        return
    with contextlib.suppress(AttributeError, *SELENIUM_NAV_ERRORS):
        cast(_SupportsDriverExecute, driver).execute("moveToElement", {"element": el})


def _type_input_native(el: WebElementLike, value: str) -> bool:
    try:
        if str(el.get_attribute("value") or "").strip() == value:
            return True
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            el.click()
        el.clear()
        el.send_keys(value)
        cur = str(el.get_attribute("value") or "").strip()
        if cur != value:
            el.send_keys(f"{Keys.CONTROL}a{Keys.BACKSPACE}")
            el.send_keys(value)
            cur = str(el.get_attribute("value") or "").strip()
        return cur == value
    except SELENIUM_NAV_ERRORS:
        return False


# Strictly read-only planet ID lookup from `window.si.result.planets` (zero clicks/mutations/dispatch).
_RESOLVE_PLANET_ID_JS: Final[str] = """var pos=Number(arguments[0]||0);if(!(pos>0))return null;
var pl=(window.si&&window.si.result&&window.si.result.planets&&typeof window.si.result.planets==='object')?window.si.result.planets:null;
if(!pl)return null;var row=null;
if(Array.isArray(pl)){var cand=pl[pos-1];
if(cand&&typeof cand==='object'&&(!cand.position||Number(cand.position)===pos)){row=cand;}
else{for(var i=0;i<pl.length;i++){var it=pl[i];if(it&&typeof it==='object'&&Number(it.position||(i+1))===pos){row=it;break;}}}}
else{row=pl[String(pos)];if(!row||typeof row!=='object'){var ks=Object.keys(pl);
for(var j=0;j<ks.length;j++){var obj=pl[ks[j]];if(obj&&typeof obj==='object'&&Number(obj.position||0)===pos){row=obj;break;}}}}
var pid=(row&&typeof row==='object')?Number(row.id||0):0;return (pid>0&&isFinite(pid))?pid:null;"""


def _resolve_position_planet_id(driver: WebDriverLike, pos: int) -> int | None:
    with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError, TypeError, ValueError):
        js_pid = driver.execute_script(_RESOLVE_PLANET_ID_JS, int(pos))
        pid_i = coerce_int(js_pid, 0) if isinstance(js_pid, (int, float, str)) and not isinstance(js_pid, bool) else 0
        if pid_i > 0:
            return int(pid_i)
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        for el in driver.find_elements(By.CSS_SELECTOR, "#json-element"):
            raw = str(el.get_attribute("value") or el.text or "").strip()
            pid = _gcd.parse_slot_planet_id_from_json(raw, pos)
            if pid is not None:
                return pid
    return None


_JS_IS_VIS_FN: Final[str] = """function _siVis(el){var c=el;while(c&&c.nodeType===1){
if(c.hidden||c.getAttribute('aria-hidden')==='true')return false;
var s=window.getComputedStyle?window.getComputedStyle(c):c.style;
if(s&&(s.display==='none'||s.visibility==='hidden'||s.visibility==='collapse'||s.opacity==='0'))return false;c=c.parentElement;}
var r=el.getBoundingClientRect?el.getBoundingClientRect():null;
if(r&&r.width===0&&r.height===0){var cr=el.getClientRects?el.getClientRects():null;if(!cr||!cr.length)return false;}return true;}
"""
_FIND_DISPLAYED_DOTS_JS: Final[str] = (
    _JS_IS_VIS_FN + "var out=[],seen=[];for(var i=0;i<arguments.length;i++){"
    "var nl=document.querySelectorAll(arguments[i]);for(var j=0;j<nl.length;j++){"
    "if(_siVis(nl[j])&&seen.indexOf(nl[j])===-1){seen.push(nl[j]);out.push(nl[j]);break;}}}return out;"
)
_READ_FA_PLA_JS: Final[str] = "var e=document.querySelector('#fa-pla');return e?String(e.value||''):'';"
_PREFLIGHT_2D_CACHE: ContextVar[tuple[object, CompactGalaxyProbe, str] | None] = ContextVar(
    "si_preflight_2d_cache", default=None
)


@contextlib.contextmanager
def preflight_2d_probe_scope(driver: object, probe: CompactGalaxyProbe | None, html: str) -> Iterator[None]:
    """Expose one preflight 2D probe briefly to `_ensure_2d_system_ready` on the same driver."""
    entry = (driver, probe, html) if (driver is not None and probe is not None and probe.is_2d and html) else None
    tok = _PREFLIGHT_2D_CACHE.set(entry)
    try:
        yield
    finally:
        _PREFLIGHT_2D_CACHE.reset(tok)


def _origin_coords_mismatch(shown: str, expected: str) -> bool:
    exp_n = normalize_coords(expected) if expected else ""
    shown_n = normalize_coords(shown) if shown else ""
    return bool(exp_n and shown_n and shown_n != exp_n)


def _consume_preflight_2d_probe(
    driver: object, *, galaxy: int, system: int, expected_origin_coords: str = ""
) -> tuple[CompactGalaxyProbe, str] | None:
    entry = _PREFLIGHT_2D_CACHE.get()
    if entry is None:
        return None
    _PREFLIGHT_2D_CACHE.set(None)
    cached_driver, probe, html = entry
    if (
        cached_driver is driver
        and probe.is_2d
        and (probe.g, probe.s) == (galaxy, system)
        and not _origin_coords_mismatch(probe.origin_coords, expected_origin_coords)
    ):
        return probe, html
    return None


def _fa_pla_matches(driver: WebDriverLike, pos: int, *, use_js: bool) -> bool:
    if use_js:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            return coerce_int(driver.execute_script(_READ_FA_PLA_JS), -1) == pos
        return False
    for el in driver.find_elements(By.CSS_SELECTOR, "#fa-pla"):
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            if coerce_int(el.get_attribute("value"), -1) == pos:
                return True
    return False


def _click_planet_dot(driver: WebDriverLike, pos: int, *, planet_id: int | None = None) -> bool:
    pid = planet_id if (planet_id is not None and planet_id > 0) else _resolve_position_planet_id(driver, pos)
    selectors = (
        [f'.planet-hit[data-planet="{pid}"]', f'.planet-hit[data-planet="{pid}"] div[onclick*="clickPlanet"]']
        if pid is not None
        else []
    ) + [f'.planet-hit[data-pos="{pos}"]', f'.planet-hit[data-position="{pos}"]']
    use_js, js_cands = False, []
    if is_real_selenium_driver(driver):
        with contextlib.suppress(*SELENIUM_NAV_ERRORS, TypeError):
            raw_cands = driver.execute_script(_FIND_DISPLAYED_DOTS_JS, *selectors)
            if isinstance(raw_cands, list):
                js_cands = [c for c in raw_cands if isinstance(c, WebElement)]
                use_js = True
    cands = js_cands if use_js else (el for css in selectors if (el := _gsp.first_displayed(driver, css)) is not None)
    seen_ids: set[int] = set()
    for dot_el in cands:
        if id(dot_el) in seen_ids:
            continue
        seen_ids.add(id(dot_el))
        try:
            click_element_trusted_fast(driver, dot_el)
        except SELENIUM_NAV_ERRORS:
            continue
        if _fa_pla_matches(driver, pos, use_js=use_js):
            return True
    return False


def _configure_spy_controls(
    driver: WebDriverLike,
    *,
    flight_spy_el: WebElementLike,
    qty: int,
    is_asteroid: bool,
) -> WebElementLike | None:
    qty_el = _gsp.first_displayed(driver, "#fleet-spy")
    if qty_el is None or not qty_el.is_enabled():
        return None
    if not _type_input_native(qty_el, str(qty)):
        return None

    desired_target = "1" if is_asteroid else "0"
    target_els = driver.find_elements(By.CSS_SELECTOR, "#flight-spy-target")
    if target_els:
        t_el = target_els[0]
        cur_tval = str(t_el.get_attribute("value") or "")
        if not cur_tval:
            with contextlib.suppress(*SELENIUM_NAV_ERRORS):
                cur_tval = str(Select(t_el).first_selected_option.get_attribute("value") or "")  # type: ignore[arg-type]
        if cur_tval != desired_target:
            _hover_driver_element(driver, flight_spy_el)
            if not t_el.is_displayed():
                return None
            try:
                Select(t_el).select_by_value(desired_target)  # type: ignore[arg-type]
            except SELENIUM_NAV_ERRORS:
                return None
            if str(t_el.get_attribute("value") or "") != desired_target:
                return None

    return _gsp.first_displayed(driver, "#flight-spy span.fa-search, #flight-spy [onclick*=\"startFlight('spy'\"]")


def _record_probe_bounds(dom: GalaxyDomOps, probe: CompactGalaxyProbe) -> None:
    if (probe.max_g is not None or probe.max_s is not None) and isinstance(dom, _gcd._HasRecordBoundsProto):
        dom.record_universe_bounds(max_galaxies=probe.max_g, max_system=probe.max_s)


def _ensure_2d_system_ready(
    driver: WebDriverLike,
    dom: GalaxyDomOps,
    step_fn: StepGalaxyFn,
    *,
    galaxy: int,
    system: int,
    priority: str,
    expected_origin_coords: str = "",
    open_galaxy_fn: OpenGalaxyFn | None = None,
) -> tuple[bool, str, int, int]:
    exp = expected_origin_coords

    def _run_nav(fn: OpenGalaxyFn, **kw: object) -> tuple[bool, str, int, int]:
        h_out, ag, asys = fn(galaxy=galaxy, system=system, priority=priority, **kw)
        return _gsp.has_2d_galaxy_dom(driver, h_out), h_out, ag, asys

    cached = _consume_preflight_2d_probe(driver, galaxy=galaxy, system=system, expected_origin_coords=exp)
    if cached is not None:
        _record_probe_bounds(dom, cached[0])
        return True, cached[1], cached[0].g, cached[0].s
    probe = _gcd.probe_compact_galaxy_dom(driver, include_hits=True)
    if probe is not None:
        _record_probe_bounds(dom, probe)
        if not probe.is_2d and (probe.has_non_2d_table or "internalgalaxy" in probe.href.lower()):
            return False, (driver.page_source or ""), galaxy, system
        if probe.is_2d and _origin_coords_mismatch(probe.origin_coords, exp):
            if open_galaxy_fn is not None:
                return _run_nav(open_galaxy_fn)
        elif probe.is_2d and _gcd.can_use_compact_galaxy_html(probe, require_json=True):
            if (probe.g, probe.s) == (galaxy, system):
                return True, _gcd.synthesize_compact_galaxy_html(probe), probe.g, probe.s
            return _run_nav(step_fn, pace=True)
    cur_html = driver.page_source or ""
    cur_url = probe.href if probe is not None else ""
    if not cur_url:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            cur_url = str(driver.execute_script("return location.href;") or "")
    if _gsp.is_non_2d_galaxy_page(cur_url, cur_html, driver):
        return False, cur_html, galaxy, system
    if _gsp.has_2d_galaxy_dom(driver, cur_html):
        if open_galaxy_fn is not None and exp:
            dom_orig = (probe.origin_coords if probe is not None else "") or _gsp.read_visible_text(
                driver, "#planet-coords"
            )
            if _origin_coords_mismatch(dom_orig, exp):
                return _run_nav(open_galaxy_fn)
        dom.sync_galaxy_json_textarea()
        cur_html = driver.page_source or cur_html
        cur_g, cur_s = extract_galaxy_system_coords(cur_html, url=cur_url, default=(0, 0))
        if (cur_g, cur_s) == (galaxy, system):
            return True, cur_html, cur_g, cur_s
    return _run_nav(step_fn, pace=True)


def _spy_fail(actual_gal: int, actual_sys: int, html: str, msg: str, *, supported: bool = True) -> dict[str, object]:
    return {
        "supported": supported,
        "submitted": False,
        "started": False,
        "error": msg,
        "html": html,
        "galaxy": actual_gal,
        "system": actual_sys,
    }


def _precheck_spy_bar(
    driver: WebDriverLike,
    actual_gal: int,
    actual_sys: int,
    position: int,
    quantity: int,
    is_asteroid: bool,
    expected_origin_coords: str,
    html: str,
) -> tuple[WebElementLike | None, dict[str, object] | None]:
    shown = normalize_coords(_gsp.read_visible_text(driver, "#planet-coords")) if expected_origin_coords else ""
    exp = normalize_coords(expected_origin_coords) if expected_origin_coords else ""
    if shown and exp and shown != exp:
        msg_o = f"2D Galaxy active colony [{shown}] differs from requested [{exp}]"
        return None, _spy_fail(actual_gal, actual_sys, html, msg_o)
    gal_inps = driver.find_elements(By.CSS_SELECTOR, "#fa-gal")
    sun_inps = driver.find_elements(By.CSS_SELECTOR, "#fa-sun")
    if (gal_inps and coerce_int(gal_inps[0].get_attribute("value"), -1) != actual_gal) or (
        sun_inps and coerce_int(sun_inps[0].get_attribute("value"), -1) != actual_sys
    ):
        msg_h = f"Galaxy view header mismatch for {actual_gal:02d}:{actual_sys:03d}"
        return None, _spy_fail(actual_gal, actual_sys, html, msg_h)
    fresh = html_has_fresh_system_json(html, actual_gal, actual_sys)
    pid = _gcd.parse_slot_planet_id_from_html(html, position) if fresh else None
    if not _click_planet_dot(driver, position, planet_id=pid):
        msg_d = f"2D Galaxy planet dot [{actual_gal:02d}:{actual_sys:03d}:{position:02d}] unavailable"
        return None, _spy_fail(actual_gal, actual_sys, html, msg_d)
    flight_spy_el = _gsp.first_displayed(driver, "#flight-spy")
    if flight_spy_el is None:
        return None, _spy_fail(actual_gal, actual_sys, html, "2D Galaxy #flight-spy bar hidden or unavailable")
    spy_icon = _configure_spy_controls(driver, flight_spy_el=flight_spy_el, qty=quantity, is_asteroid=is_asteroid)
    if spy_icon is None:
        return None, _spy_fail(actual_gal, actual_sys, html, "2D Galaxy spy input/target/icon controls unavailable")
    return spy_icon, None


def dispatch_galaxy_spy_via_ui(
    state: ClientSessionState,
    frames: FrameNavigator,
    guards: PageGuardChecker,
    dom: GalaxyDomOps,
    step_fn: StepGalaxyFn,
    *,
    galaxy: int,
    system: int,
    position: int,
    quantity: int,
    is_asteroid: bool,
    priority: str,
    expected_origin_coords: str = "",
    open_galaxy_fn: OpenGalaxyFn | None = None,
) -> dict[str, object]:
    """Operate visible `#galaxy-bar` -> `#flight-spy` controls natively without injected dispatch scripts."""
    driver = state.driver
    frames.switch_frame("F_Hauptframe")
    exp = expected_origin_coords
    ok_2d, html, actual_gal, actual_sys = _ensure_2d_system_ready(
        driver,
        dom,
        step_fn,
        galaxy=galaxy,
        system=system,
        priority=priority,
        expected_origin_coords=exp,
        open_galaxy_fn=open_galaxy_fn,
    )
    frames.switch_frame("F_Hauptframe")
    if not ok_2d:
        return _spy_fail(actual_gal, actual_sys, html, "2D Galaxy controls unavailable", supported=False)
    if not html_has_fresh_system_json(html, actual_gal, actual_sys):
        dom.sync_galaxy_json_textarea()
    spy_icon, err_dict = _precheck_spy_bar(driver, actual_gal, actual_sys, position, quantity, is_asteroid, exp, html)
    if err_dict is not None or spy_icon is None:
        return err_dict or {}

    before_snap = _gsp.capture_spy_dom_snapshot(driver)
    state.pace(priority=priority)
    frames.switch_frame("F_Hauptframe")
    try:
        click_element_trusted_fast(driver, spy_icon)
        note_galaxy_views(1)
    except SELENIUM_NAV_ERRORS as exc:
        return _spy_fail(actual_gal, actual_sys, driver.page_source or html, str(exc))

    outcome = _gsp.poll_spy_dom_outcome(driver, guards, timeout_s=state.timeout, before=before_snap, qty=quantity)
    frames.switch_frame("F_Hauptframe")
    post_html, _ = _gcd.read_compact_or_full_galaxy_html(driver, dom, guards, include_hits=True, require_json=True)
    outcome.update({"html": post_html or html, "galaxy": actual_gal, "system": actual_sys})
    return outcome
