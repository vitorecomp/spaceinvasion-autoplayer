"""Hermetic unit tests for b50 compact 2D Galaxy DOM IPC, prefilled input skip, and fast polling."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from backend.core.model import EnergyBalance, GameState, PlannedAction, PlanetState, Resources
from backend.parsing.galaxy import extract_galaxy_system_coords, parse_galaxy_system_html
from backend.session.auth import AntiBotChallengeError
from backend.session.client._galaxy_compact_dom import (
    CompactGalaxyProbe,
    can_use_compact_galaxy_html,
    parse_slot_event_flag_from_json,
    parse_slot_planet_id_from_html,
    parse_slot_planet_id_from_json,
    probe_compact_galaxy_dom,
    read_compact_or_full_galaxy_html,
    read_hauptframe_compact_or_full,
    synthesize_compact_galaxy_html,
)
from backend.session.client._galaxy_dom import GalaxyDomOps
from backend.session.client._galaxy_event import dispatch_galaxy_event_via_ui
from backend.session.client._galaxy_spy import dispatch_galaxy_spy_via_ui
from backend.session.client._galaxy_spy_poll import capture_spy_dom_snapshot, poll_spy_dom_outcome
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.client.galaxy import GalaxyNavigator
from backend.session.client.guards import PageGuardChecker
from backend.session.executor import ActionExecutor
from backend.session.limiter import PageViewLimiter, RateLimitError


class _TrackedEl:
    def __init__(
        self,
        *,
        displayed: bool = True,
        enabled: bool = True,
        text: str = "",
        attrs: dict[str, str] | None = None,
        on_click: Callable[[], None] | None = None,
    ) -> None:
        self.displayed = displayed
        self.enabled = enabled
        self.text = text
        self.attrs = dict(attrs or {})
        self.on_click = on_click
        self.click_calls = 0
        self.clear_calls = 0
        self.send_keys_calls: list[str] = []

    def is_displayed(self) -> bool:
        return self.displayed

    def is_enabled(self) -> bool:
        return self.enabled

    def get_attribute(self, name: str) -> str | None:
        return self.attrs.get(name)

    def click(self) -> None:
        self.click_calls += 1
        if self.on_click is not None:
            self.on_click()

    def clear(self) -> None:
        self.clear_calls += 1
        self.attrs["value"] = ""

    def send_keys(self, *vals: str) -> None:
        joined = "".join(vals)
        self.send_keys_calls.append(joined)
        self.attrs["value"] = joined


def _sample_raw_json(*, is_event: bool = True) -> str:
    payload = {
        "position": {"galaxy": 2, "system": 64},
        "planets": {
            "4": {
                "id": 20004,
                "position": 4,
                "name": "",
                "uname": "",
                "isEventPlanet": is_event,
                "image": "/img/planet/planet_71_small.gif" if is_event else "",
                "uid": 0,
                "rubblefield": [5_000_000, 4_000_000, 3_000_000, 2_000_000, 2] if is_event else [0, 0, 0, 0, 0],
            },
            "7": {
                "id": 20007,
                "position": 7,
                "name": "TargetBase",
                "uname": "Sleeper",
                "inactive": True,
                "uid": 55,
                "rubblefield": [0, 0, 0, 0, 0],
            },
        },
    }
    return json.dumps(payload)


class _Compact2DDriver:
    """Stub driver simulating real Chrome's compact JS probes while counting `page_source` IPC reads."""

    def __init__(
        self,
        *,
        mode: str = "event",
        prefilled_qty: str = "1",
        captcha_visible: bool = False,
        throttled: bool = False,
        portal_redirect: bool = False,
        is_2d: bool = True,
        support_compact_js: bool = True,
        support_poll_js: bool = True,
        support_resolve_pid_js: bool = True,
        live_json_element: str = "",
        hits_truncated: bool = False,
        hide_spy_bar_on_click: bool = False,
        full_page_source: str = "<html><body>FULL_432KB_FALLBACK</body></html>",
    ) -> None:
        self.mode = mode
        self.captcha_visible = captcha_visible
        self.throttled = throttled
        self.portal_redirect = portal_redirect
        self.is_2d = is_2d
        self.support_compact_js = support_compact_js
        self.support_poll_js = support_poll_js
        self.support_resolve_pid_js = support_resolve_pid_js
        self.live_json_element = live_json_element
        self.hits_truncated = hits_truncated
        self.hide_spy_bar_on_click = hide_spy_bar_on_click
        self.full_page_source = full_page_source
        self.page_source_reads = 0
        self.queried_css: list[str] = []
        self.compact_js_calls = 0
        self.poll_js_calls = 0
        self.resolve_pid_js_calls = 0
        self.slots_used = 1
        self.slots_max = 10
        self.ships_count = 15
        self.is_event_planet = True
        self.origin_coords = "02:064:01"
        self.g = 2
        self.s = 64
        self.hits_html = (
            '<div class="planet-hit" data-planet="20004"><div><span></span><div>4</div></div></div>'
            '<div class="planet-hit" data-planet="20007">'
            '<div id="astro-20007" name="astro"></div>'
            '<div><span style="color:#c9d324;"><b>TargetBase</b><br/>(Sleeper)</span><div>7</div></div></div>'
        )
        self.fa_pla = _TrackedEl(attrs={"value": "0"})
        self.fa_gal = _TrackedEl(attrs={"value": "2"})
        self.fa_sun = _TrackedEl(attrs={"value": "64"})
        self.planet_coords = _TrackedEl(text=self.origin_coords)
        self.planet_slots = _TrackedEl(text=f"{self.slots_used}/{self.slots_max}")
        self.event_bar = _TrackedEl(displayed=False, attrs={"title": "Santa-Flight"})
        self.event_ships = _TrackedEl(displayed=False, text=str(self.ships_count))
        self.event_qty = _TrackedEl(displayed=False, attrs={"value": prefilled_qty})
        self.event_btn = _TrackedEl(displayed=False, attrs={"title": "Santa-Flight"}, on_click=self._on_launch)
        self.spy_bar = _TrackedEl(displayed=False)
        self.spy_ships = _TrackedEl(displayed=False, text=str(self.ships_count))
        self.spy_qty = _TrackedEl(displayed=False, attrs={"value": prefilled_qty})
        self.spy_target = _TrackedEl(displayed=False, attrs={"value": "0"})
        self.spy_btn = _TrackedEl(displayed=False, on_click=self._on_launch)
        self.ms_ok = _TrackedEl(displayed=False)
        self.dot_4 = _TrackedEl(displayed=True, on_click=lambda: self._on_dot(4))
        self.dot_7 = _TrackedEl(displayed=True, on_click=lambda: self._on_dot(7))

    @property
    def page_source(self) -> str:
        self.page_source_reads += 1
        return self.full_page_source

    def _on_dot(self, pos: int) -> None:
        self.fa_pla.attrs["value"] = str(pos)
        if pos == 4 and self.is_event_planet:
            self.event_bar.displayed = True
            self.event_ships.displayed = True
            self.event_qty.displayed = True
            self.event_btn.displayed = True
        if pos == 7 and not self.hide_spy_bar_on_click:
            self.spy_bar.displayed = True
            self.spy_ships.displayed = True
            self.spy_qty.displayed = True
            self.spy_btn.displayed = True

    def _on_launch(self) -> None:
        qty_s = self.event_qty.attrs.get("value") if self.mode == "event" else self.spy_qty.attrs.get("value")
        qty = int(qty_s or "1")
        self.slots_used += 1
        self.ships_count = max(0, self.ships_count - qty)
        self.planet_slots.text = f"{self.slots_used}/{self.slots_max}"
        self.event_ships.text = str(self.ships_count)
        self.spy_ships.text = str(self.ships_count)
        self.ms_ok.displayed = True

    def execute_script(self, script: str, *args: object) -> object:
        if "location.href" in script and "is_2d" not in script:
            return "https://uni.example/indexInternal.es?action=internalGalaxy"
        if "captcha_visible" in script and self.support_compact_js:
            self.compact_js_calls += 1
            include_hits = bool(args[0]) if args else False
            return {
                "_ok": True,
                "is_2d": self.is_2d,
                "href": "https://uni.example/indexInternal.es?action=internalGalaxy",
                "g": self.g,
                "s": self.s,
                "max_g": 14,
                "max_s": 400,
                "origin_coords": self.origin_coords,
                "captcha_visible": self.captcha_visible,
                "throttled": self.throttled,
                "portal_redirect": self.portal_redirect,
                "raw_json": _sample_raw_json(is_event=self.is_event_planet) if self.is_2d else "",
                "hits_html": "" if self.hits_truncated else (self.hits_html if (include_hits and self.is_2d) else ""),
                "hits_truncated": bool(include_hits and self.hits_truncated),
                "has_non_2d_table": not self.is_2d,
            }
        if "window.si.result.planets" in script and "row.id" in script and "event_visible:" not in script:
            self.resolve_pid_js_calls += 1
            if not self.support_resolve_pid_js:
                return None
            pos = int(args[0]) if args and isinstance(args[0], int) else 0
            return 20004 if pos == 4 else (20007 if pos == 7 else None)
        if "spy_visible:" in script and self.support_poll_js:
            self.poll_js_calls += 1
            return {
                "_ok": True,
                "pageview_throttled": self.throttled,
                "error_text": "",
                "slots_text": self.planet_slots.text,
                "ships_text": self.spy_ships.text,
                "spy_visible": self.spy_bar.displayed,
                "ms_visible": self.ms_ok.displayed,
                "ms2_visible": False,
                "target_coords_text": "",
            }
        if "event_visible:" in script and self.support_poll_js:
            self.poll_js_calls += 1
            pos = int(args[0]) if args and isinstance(args[0], int) else 0
            want_meta = bool(args[1]) if len(args) > 1 else False
            out: dict[str, object] = {
                "_ok": True,
                "pageview_throttled": self.throttled,
                "error_text": "",
                "slots_text": self.planet_slots.text,
                "ships_text": self.event_ships.text,
                "event_visible": self.event_bar.displayed,
                "ms_visible": self.ms_ok.displayed,
                "ms2_visible": False,
                "target_coords_text": "",
            }
            if want_meta:
                out.update(
                    {
                        "origin_coords": self.origin_coords,
                        "fa_gal": str(self.g),
                        "fa_sun": str(self.s),
                        "event_label": "Santa-Flight" if self.event_bar.displayed else "",
                    }
                )
            if pos > 0:
                out.update(
                    {
                        "json_present": True,
                        "is_event_planet": bool(self.is_event_planet and pos == 4),
                        "planet_id": 20004 if pos == 4 else (20007 if pos == 7 else None),
                    }
                )
            return out
        if "SI_TPL.galaxy" in script or "window.si" in script:
            return True
        return None

    def find_elements(self, _by: object, css: str) -> list[_TrackedEl]:
        self.queried_css.append(css)
        mapping: dict[str, list[_TrackedEl]] = {
            "#fa-pla": [self.fa_pla],
            "#fa-gal": [self.fa_gal],
            "#fa-sun": [self.fa_sun],
            "#planet-coords": [self.planet_coords],
            "#planet-slots": [self.planet_slots],
            "#flight-event": [self.event_bar],
            "#flight-event-ships": [self.event_ships],
            "#fleet-event": [self.event_qty],
            "#flight-spy": [self.spy_bar],
            "#flight-spy-ships": [self.spy_ships],
            "#fleet-spy": [self.spy_qty],
            "#flight-spy-target": [self.spy_target],
            '.planet-hit[data-planet="20004"]': [self.dot_4],
            '.planet-hit[data-planet="20007"]': [self.dot_7],
            "#message-fleetstart, #message-fleetstart-mobile": [self.ms_ok],
        }
        if css in mapping:
            return mapping[css]
        if "fa-space-shuttle" in css:
            return [self.event_btn]
        if "fa-search" in css:
            return [self.spy_btn]
        if css == "#json-element":
            return [_TrackedEl(attrs={"value": self.live_json_element})]
        return []


def _make_session(drv: _Compact2DDriver) -> tuple[ClientSessionState, FrameNavigator, PageGuardChecker, GalaxyDomOps]:
    limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=100)
    c_state = ClientSessionState(
        driver=drv,  # type: ignore[arg-type]
        detach_on_close=True,
        page_limiter=limiter,
        min_nav_delay_override=(0.0, 0.0),
        min_nav_delay=(0.0, 0.0),
        timeout=5.0,
        max_limiter_wait=5.0,
    )
    frames = SimpleNamespace(switch_frame=lambda _name: None)
    guards = PageGuardChecker(c_state)
    dom = GalaxyDomOps(c_state, frames, guards)  # type: ignore[arg-type]
    return c_state, frames, guards, dom  # type: ignore[return-value]


def test_compact_galaxy_probe_synthesis_and_guard_fallbacks() -> None:
    """Compact probe synthesizes parseable ~1-2 KB HTML with 0 `page_source` reads and falls back on guards."""
    drv = _Compact2DDriver()
    c_state, _frames, guards, dom = _make_session(drv)

    probe = probe_compact_galaxy_dom(drv, include_hits=True)  # type: ignore[arg-type]
    assert probe is not None
    assert can_use_compact_galaxy_html(probe, require_json=True) is True
    synth = synthesize_compact_galaxy_html(probe)
    assert len(synth) < 4096
    assert extract_galaxy_system_coords(synth) == (2, 64)
    slots = parse_galaxy_system_html(synth, galaxy=2, system=64)
    by_pos = {s.position: s for s in slots}
    assert by_pos[4].is_event_planet is True and by_pos[4].is_special_rubble is True
    assert by_pos[7].has_asteroid is True and by_pos[7].status_color == "yellow"
    assert parse_slot_event_flag_from_json(probe.raw_json, 4) == (True, True)
    assert parse_slot_event_flag_from_json(probe.raw_json, 7) == (True, False)
    assert drv.page_source_reads == 0

    # Clean read_compact_or_full_galaxy_html avoids page_source and records universe bounds
    html_clean, got_probe = read_compact_or_full_galaxy_html(
        drv,  # type: ignore[arg-type]
        dom,
        guards,
        include_hits=True,
        require_json=True,
    )
    assert got_probe is not None and html_clean and drv.page_source_reads == 0
    assert c_state.last_galaxy_max_galaxies == 14 and c_state.last_galaxy_max_system == 400

    # read_hauptframe_compact_or_full skips page_source on clean 2D Galaxy
    url_c, html_hf = read_hauptframe_compact_or_full(drv)  # type: ignore[arg-type]
    assert "internalGalaxy" in url_c and 'id="planet-coords">02:064:01<' in html_hf
    assert drv.page_source_reads == 0

    # CAPTCHA visible -> MUST fall back to full page_source and trigger AntiBotChallengeError
    cap_html = '<html><body><div id="si-captcha-gate">Please confirm that you are not a bot</div></body></html>'
    drv_cap = _Compact2DDriver(captcha_visible=True, full_page_source=cap_html)
    _, _, guards_cap, dom_cap = _make_session(drv_cap)
    assert can_use_compact_galaxy_html(probe_compact_galaxy_dom(drv_cap), require_json=True) is False  # type: ignore[arg-type]
    with pytest.raises(AntiBotChallengeError):
        read_compact_or_full_galaxy_html(drv_cap, dom_cap, guards_cap, include_hits=True, require_json=True)  # type: ignore[arg-type]
    assert drv_cap.page_source_reads >= 1

    # Server rate-limit throttled -> MUST fall back to full page_source and trigger RateLimitError
    rl_html = "<html><body>You have made more than 300 page views in the last minute.</body></html>"
    drv_rl = _Compact2DDriver(throttled=True, full_page_source=rl_html)
    _, _, guards_rl, dom_rl = _make_session(drv_rl)
    with pytest.raises(RateLimitError):
        read_compact_or_full_galaxy_html(drv_rl, dom_rl, guards_rl, include_hits=True, require_json=True)  # type: ignore[arg-type]
    assert drv_rl.page_source_reads >= 1

    # Portal redirect, missing JSON, or truncated hits_html -> rejected by can_use_compact_galaxy_html
    assert (
        can_use_compact_galaxy_html(
            CompactGalaxyProbe(True, "", 2, 64, 14, 400, "02:064:01", False, False, True, _sample_raw_json()),
            require_json=True,
        )
        is False
    )
    assert (
        can_use_compact_galaxy_html(
            CompactGalaxyProbe(True, "", 2, 64, 14, 400, "02:064:01", False, False, False, ""),
            require_json=True,
        )
        is False
    )
    drv_trunc = _Compact2DDriver(hits_truncated=True)
    _, _, guards_tr, dom_tr = _make_session(drv_trunc)
    probe_tr = probe_compact_galaxy_dom(drv_trunc, include_hits=True)  # type: ignore[arg-type]
    assert probe_tr is not None and probe_tr.hits_truncated is True
    assert can_use_compact_galaxy_html(probe_tr, require_json=True) is False
    fb_html, fb_probe = read_compact_or_full_galaxy_html(
        drv_trunc,  # type: ignore[arg-type]
        dom_tr,
        guards_tr,
        include_hits=True,
        require_json=True,
    )
    assert fb_probe is None and "FULL_432KB_FALLBACK" in fb_html and drv_trunc.page_source_reads >= 1

    # Planet ID helpers handle both keyed dict and 0-indexed list JSON plus HTML textarea
    assert parse_slot_planet_id_from_json(_sample_raw_json(), 7) == 20007
    list_json = json.dumps({"position": {"galaxy": 2, "system": 64}, "planets": [None, None, None, {"id": 20004}]})
    assert parse_slot_planet_id_from_json(list_json, 4) == 20004
    assert parse_slot_planet_id_from_html(synth, 7) == 20007


def test_event_flight_and_quick_spy_zero_page_source_prefilled_skip_and_spy_js_poll() -> None:
    """2D Event-Flight & Quick-Spy avoid `page_source`, skip prefilled input typing, and use single-JS spy poll."""
    # 1. Event flight with prefilled value="1": 0 page_source reads, 0 sync_galaxy_json_textarea, 0 clear/send_keys
    drv_ev = _Compact2DDriver(mode="event", prefilled_qty="1")
    c_state, frames, guards, dom = _make_session(drv_ev)
    sync_calls = 0

    def _cnt_sync() -> None:
        nonlocal sync_calls
        sync_calls += 1

    dom.sync_galaxy_json_textarea = _cnt_sync  # type: ignore[method-assign]
    out_ev = dispatch_galaxy_event_via_ui(
        c_state,
        frames,
        guards,
        dom,
        lambda **kw: ("", kw["galaxy"], kw["system"]),
        galaxy=2,
        system=64,
        position=4,
        quantity=1,
        priority="interactive",
        expected_origin_coords="02:064:01",
    )
    assert out_ev["started"] is True
    assert out_ev["confirmation_reason"] == "slots_inc"
    assert drv_ev.page_source_reads == 0
    assert sync_calls == 0
    assert drv_ev.event_qty.click_calls == 0
    assert drv_ev.event_qty.clear_calls == 0
    assert drv_ev.event_qty.send_keys_calls == []
    assert drv_ev.event_btn.click_calls == 1

    # Non-matching prefilled value ("5" != "1") still performs native clear + send_keys
    drv_ev2 = _Compact2DDriver(mode="event", prefilled_qty="5")
    cs2, fr2, gd2, dom2 = _make_session(drv_ev2)
    out_ev2 = dispatch_galaxy_event_via_ui(
        cs2,
        fr2,
        gd2,
        dom2,
        lambda **kw: ("", kw["galaxy"], kw["system"]),
        galaxy=2,
        system=64,
        position=4,
        quantity=1,
        priority="interactive",
    )
    assert out_ev2["started"] is True
    assert drv_ev2.event_qty.clear_calls == 1
    assert drv_ev2.event_qty.send_keys_calls == ["1"]

    # 2. Quick-spy with single-JS poll fast path + 0 page_source reads + empty live #json-element + prefilled skip
    drv_spy = _Compact2DDriver(mode="spy", prefilled_qty="1", live_json_element="")
    cs_s, fr_s, gd_s, dom_s = _make_session(drv_spy)
    spy_sync_calls = 0

    def _cnt_spy_sync() -> None:
        nonlocal spy_sync_calls
        spy_sync_calls += 1

    dom_s.sync_galaxy_json_textarea = _cnt_spy_sync  # type: ignore[method-assign]
    out_spy = dispatch_galaxy_spy_via_ui(
        cs_s,
        fr_s,
        gd_s,
        dom_s,
        lambda **kw: ("", kw["galaxy"], kw["system"]),
        galaxy=2,
        system=64,
        position=7,
        quantity=1,
        is_asteroid=False,
        priority="interactive",
        expected_origin_coords="02:064:01",
    )
    assert out_spy["started"] is True and out_spy["slots_used"] == 2
    assert drv_spy.page_source_reads == 0 and spy_sync_calls == 0
    assert drv_spy.dot_7.click_calls == 1
    assert drv_spy.spy_qty.clear_calls == 0 and drv_spy.spy_qty.send_keys_calls == []
    assert drv_spy.poll_js_calls >= 2
    assert {"#planet-slots", "#flight-spy-ships", "#message-error", "#pageview-error", "#json-element"}.isdisjoint(
        set(drv_spy.queried_css)
    )

    # 3. Spy poll Selenium fallback when execute_script doesn't return compact dict
    drv_fb = _Compact2DDriver(mode="spy", support_poll_js=False)
    drv_fb.spy_bar.displayed = True
    drv_fb.spy_ships.displayed = True
    before_fb = capture_spy_dom_snapshot(drv_fb)  # type: ignore[arg-type]
    assert before_fb.slots == (1, 10) and before_fb.ships == 15
    drv_fb._on_launch()
    _, _, gd_fb, _ = _make_session(drv_fb)
    res_fb = poll_spy_dom_outcome(drv_fb, gd_fb, timeout_s=2.0, before=before_fb, qty=1)  # type: ignore[arg-type]
    assert res_fb["started"] is True and res_fb["slots_used"] == 2
    assert "#planet-slots" in drv_fb.queried_css


def test_wait_ajax_ready_step_and_executor_event_flight_skip_page_source() -> None:
    """`wait_galaxy_ajax_ready`, `step_galaxy_system`, and `execute_event_flight` avoid 432 KB `page_source`."""
    drv = _Compact2DDriver(mode="event")
    c_state, frames, guards, dom = _make_session(drv)
    html_ready = dom.wait_galaxy_ajax_ready_impl("<html><script>SI_TPL.galaxy={};</script></html>")
    assert 'id="json-element"' in html_ready and drv.page_source_reads == 0

    stepper = SimpleNamespace(
        probe_ajax_step_state=lambda: (True, 2, 63, 400, 14),
        step_via_system_arrows=lambda **_kw: (True, (2, 64)),
        step_via_galaxy_arrow=lambda **_kw: (False, None),
        step_via_si_navigate=lambda **_kw: (False, None),
    )
    nav = GalaxyNavigator(c_state, frames, guards, dom=dom, stepper=stepper)  # type: ignore[arg-type]
    step_html, g_out, s_out = nav.step_galaxy_system_impl(galaxy=2, system=64, pace=False)
    assert (g_out, s_out) == (2, 64) and 'id="json-element"' in step_html
    assert drv.page_source_reads == 0

    # ActionExecutor.execute_action for EVENT_FLIGHT uses compact hauptframe probe (0 page_source reads)
    now_ts = datetime(2026, 12, 3, 22, 0, 0, tzinfo=timezone.utc).timestamp()
    p1 = PlanetState(
        planet_id=101,
        name="Colony",
        coords="02:064:01",
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        resources=Resources(100_000, 100_000, 100_000, 100_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b10": 10},
        ships={"s10": 15},
    )
    state = GameState(
        timestamp=now_ts,
        universe_id=31,
        user_id=1,
        nickname="Tester",
        active_planet_id=101,
        planets=(p1,),
    )

    class _CompactClient:
        driver = drv
        page_limiter = c_state.page_limiter
        timeout = 5.0
        max_limiter_wait = 5.0
        last_galaxy_coords = (2, 64)
        last_home_daily_bonus_present = None

        def _switch_frame(self, _fid: str) -> None:
            return None

        def read_planets_overview(self, *, refresh: bool = False, priority: str = "normal") -> GameState:
            _ = (refresh, priority)
            return state

        def dispatch_galaxy_event(self, **kw: object) -> dict[str, object]:
            return dispatch_galaxy_event_via_ui(
                c_state,
                frames,
                guards,
                dom,
                lambda **skw: ("", skw["galaxy"], skw["system"]),
                galaxy=int(kw["galaxy"]),  # type: ignore[arg-type]
                system=int(kw["system"]),  # type: ignore[arg-type]
                position=int(kw["position"]),  # type: ignore[arg-type]
                quantity=int(kw.get("quantity", 1)),  # type: ignore[arg-type]
                priority=str(kw.get("priority", "interactive")),
                expected_origin_coords=str(kw.get("expected_origin_coords", "")),
                dry_run=bool(kw.get("dry_run", False)),
            )

    act = PlannedAction(
        priority="P1",
        kind="EVENT_FLIGHT",
        planet_id=101,
        planet_coords="02:064:01",
        target_id=10,
        target_level=1,
        target_name="02:064:04 (Event Planet)",
        reason="Santa/Event flight",
        executable_now=True,
    )
    executor = ActionExecutor(dry_run=False, action_delay_range=(0.0, 0.0), page_limiter=c_state.page_limiter)
    res = executor.execute_action(_CompactClient(), state, act)  # type: ignore[arg-type]
    assert res.executed is True
    assert drv.page_source_reads == 0
    assert len(executor.last_galaxy_slots) >= 2


def test_quick_spy_empty_stale_json_element_and_same_system_hits_preserved() -> None:
    """Quick-spy works with empty/stale live `#json-element`, and same-system dry_run/gone/abort preserve `hits_html`."""
    # 1. Stale live #json-element (from 01:001 with wrong planet_id=99999) + no data-pos attr on .planet-hit
    stale_json = json.dumps({"position": {"galaxy": 1, "system": 1}, "planets": {"7": {"id": 99999, "position": 7}}})
    drv_stale = _Compact2DDriver(mode="spy", live_json_element=stale_json)
    cs_st, fr_st, gd_st, dom_st = _make_session(drv_stale)
    out_stale = dispatch_galaxy_spy_via_ui(
        cs_st,
        fr_st,
        gd_st,
        dom_st,
        lambda **kw: ("", kw["galaxy"], kw["system"]),
        galaxy=2,
        system=64,
        position=7,
        quantity=1,
        is_asteroid=False,
        priority="interactive",
    )
    assert out_stale["started"] is True
    assert drv_stale.dot_7.click_calls == 1
    assert drv_stale.page_source_reads == 0

    # 2. Fallback when compact probe is disabled and live #json-element stays empty -> JS window.si.result.planets resolves pid
    drv_js_pid = _Compact2DDriver(
        mode="spy",
        support_compact_js=False,
        live_json_element="",
        full_page_source=(
            '<html><body><div id="flight-spy"></div>'
            '<input id="fa-gal" name="galaxy" value="2"/><input id="fa-sun" name="system" value="64"/>'
            "</body></html>"
        ),
    )
    cs_jp, fr_jp, gd_jp, dom_jp = _make_session(drv_js_pid)
    dom_jp.sync_galaxy_json_textarea = lambda: None  # type: ignore[method-assign]
    out_jp = dispatch_galaxy_spy_via_ui(
        cs_jp,
        fr_jp,
        gd_jp,
        dom_jp,
        lambda **kw: ("", kw["galaxy"], kw["system"]),
        galaxy=2,
        system=64,
        position=7,
        quantity=1,
        is_asteroid=False,
        priority="interactive",
    )
    assert out_jp["started"] is True
    assert drv_js_pid.resolve_pid_js_calls >= 1
    assert drv_js_pid.dot_7.click_calls == 1

    # 3. Same-system event dry_run=True preserves DOM-derived has_asteroid & status_color for pos 7
    drv_dry = _Compact2DDriver(mode="event")
    cs_d, fr_d, gd_d, dom_d = _make_session(drv_dry)
    out_dry = dispatch_galaxy_event_via_ui(
        cs_d,
        fr_d,
        gd_d,
        dom_d,
        lambda **kw: ("", kw["galaxy"], kw["system"]),
        galaxy=2,
        system=64,
        position=4,
        quantity=1,
        dry_run=True,
    )
    assert out_dry["dry_run"] is True and drv_dry.page_source_reads == 0
    dry_slots = {s.position: s for s in parse_galaxy_system_html(str(out_dry["html"]), galaxy=2, system=64)}
    assert dry_slots[7].has_asteroid is True and dry_slots[7].status_color == "yellow"

    # 4. Same-system event target_gone=True preserves DOM-derived has_asteroid & status_color for pos 7
    drv_gone = _Compact2DDriver(mode="event")
    drv_gone.is_event_planet = False
    cs_g, fr_g, gd_g, dom_g = _make_session(drv_gone)
    out_gone = dispatch_galaxy_event_via_ui(
        cs_g,
        fr_g,
        gd_g,
        dom_g,
        lambda **kw: ("", kw["galaxy"], kw["system"]),
        galaxy=2,
        system=64,
        position=4,
        quantity=1,
    )
    assert out_gone["target_gone"] is True and drv_gone.page_source_reads == 0
    gone_slots = {s.position: s for s in parse_galaxy_system_html(str(out_gone["html"]), galaxy=2, system=64)}
    assert gone_slots[7].has_asteroid is True and gone_slots[7].status_color == "yellow"

    # 5. Same-system quick-spy precheck abort preserves DOM-derived has_asteroid & status_color for pos 7
    drv_ab = _Compact2DDriver(mode="spy", hide_spy_bar_on_click=True)
    cs_a, fr_a, gd_a, dom_a = _make_session(drv_ab)
    out_ab = dispatch_galaxy_spy_via_ui(
        cs_a,
        fr_a,
        gd_a,
        dom_a,
        lambda **kw: ("", kw["galaxy"], kw["system"]),
        galaxy=2,
        system=64,
        position=7,
        quantity=1,
        is_asteroid=False,
        priority="interactive",
    )
    assert out_ab["started"] is False and drv_ab.page_source_reads == 0
    ab_slots = {s.position: s for s in parse_galaxy_system_html(str(out_ab["html"]), galaxy=2, system=64)}
    assert ab_slots[7].has_asteroid is True and ab_slots[7].status_color == "yellow"
