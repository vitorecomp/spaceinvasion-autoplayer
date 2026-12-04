"""Hermetic Phase-2 tests for b55: textContent probes, non-truncating planet hits, slow logs, and F_Navi skip."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import json
import logging
import subprocess
from types import SimpleNamespace

import pytest
from selenium.webdriver.common.by import By

from backend.core.model import EnergyBalance, GameState, PlannedAction, PlanetState, Resources
from backend.parsing.galaxy import parse_galaxy_system_html
from backend.session.client._galaxy_compact_dom import (
    can_use_compact_galaxy_html,
    probe_compact_galaxy_dom,
    read_compact_or_full_galaxy_html,
    synthesize_compact_galaxy_html,
)
from backend.session.client._galaxy_dom import GalaxyDomOps
from backend.session.client._galaxy_event import dispatch_galaxy_event_via_ui
from backend.session.client._galaxy_event_dom import inspect_event_dom_snapshot
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.client.galaxy import GalaxyNavigator
from backend.session.client.guards import PageGuardChecker
from backend.session.executor import ActionExecutor
from backend.session.executor._planet_state import skip_menu_overlay_scope
from backend.session.executor._protocols import ExecutorContext
from backend.session.executor.planet_select import PlanetSelector
from backend.session.limiter import PageViewLimiter


class _El:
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

    def get_attribute(self, name: str, /) -> str | None:
        return self.attrs.get(name)

    def click(self) -> None:
        self.click_calls += 1
        if self.on_click is not None:
            self.on_click()

    def clear(self) -> None:
        self.clear_calls += 1
        self.attrs["value"] = ""

    def send_keys(self, value: str, /) -> None:
        self.send_keys_calls.append(value)
        self.attrs["value"] = value

    def find_element(self, _by: str, _value: str, /) -> _El:
        raise KeyError("unused")

    def find_elements(self, _by: str, _value: str, /) -> list[_El]:
        return []

    def is_selected(self) -> bool:
        return False


def _sample_json(*, is_event: bool = True) -> str:
    return json.dumps(
        {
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
                    "rubblefield": [5000, 4000, 3000, 2000, 1],
                },
                "7": {
                    "id": 20007,
                    "position": 7,
                    "name": "Target",
                    "uname": "Sleepy",
                    "uid": 7,
                    "isInactive": True,
                    "hasAsteroid": True,
                },
            },
        }
    )


class _ProbeDriver:
    """Fake WebDriver recording executed JS probes and driving `#flight-event` / `#flight-spy` flows."""

    def __init__(
        self,
        *,
        mode: str = "event",
        prefilled_qty: str = "1",
        hits_truncated: bool = False,
    ) -> None:
        self.mode = mode
        self.hits_truncated = hits_truncated
        self.scripts: list[str] = []
        self.event_dom_snap_calls = 0
        self.snaps_before_launch: int | None = None
        self.page_source_reads = 0
        self.bar_visible = False
        self.ms_visible = False
        self.slots_used = 1
        self.ships = 15
        self.is_event = True
        self.fa_pla = _El(attrs={"value": "0"})
        self.spy_target = _El(attrs={"value": "0"})
        self.qty_el = _El(attrs={"value": prefilled_qty})
        self.dot_4 = _El(on_click=lambda: self._open_bar(4))
        self.dot_7 = _El(on_click=lambda: self._open_bar(7))
        self.launch_el = _El(on_click=self._launch)

    def _open_bar(self, pos: int) -> None:
        self.fa_pla.attrs["value"] = str(pos)
        self.bar_visible = True

    def _launch(self) -> None:
        self.snaps_before_launch = self.event_dom_snap_calls
        self.slots_used += 1
        self.ships -= 1
        self.ms_visible = True

    @property
    def page_source(self) -> str:
        self.page_source_reads += 1
        return (
            '<html><body><div id="galaxy-bar"></div><div id="flight-event"></div>'
            '<input id="fa-gal" value="2"/><input id="fa-sun" value="64"/>'
            f'<span id="planet-coords">02:064:01</span><textarea id="json-element">{_sample_json()}</textarea>'
            "<div>FULL_FALLBACK</div></body></html>"
        )

    @property
    def current_url(self) -> str:
        return "https://uni.example/game.php?action=internalGalaxy&galaxy=2&system=64"

    def find_elements(self, by: str, value: str) -> list[_El]:
        if by != By.CSS_SELECTOR:
            return []
        if "20004" in value or "galaxyClickSlot" in value:
            return [self.dot_4, self.dot_7] if "20004" not in value else [self.dot_4]
        if "20007" in value:
            return [self.dot_7]
        if value == "#fa-pla":
            return [self.fa_pla]
        if value == "#fleet-event":
            return [self.qty_el] if self.mode == "event" else []
        if value == "#fleet-spy":
            return [self.qty_el] if self.mode == "spy" else []
        if value == "#flight-spy":
            return [_El(displayed=self.bar_visible)] if self.mode == "spy" else []
        if value == "#flight-spy-target":
            return [self.spy_target]
        if "startFlight" in value or "fa-space-shuttle" in value or "fa-search" in value or "fa-eye" in value:
            return [self.launch_el]
        if value in ("#galaxy-bar", "#galaxy-2d"):
            return [_El()]
        if value == "#planet-coords":
            return [_El(text="02:064:01")]
        return []

    def find_element(self, by: str, value: str) -> _El:
        els = self.find_elements(by, value)
        if not els:
            raise KeyError(value)
        return els[0]

    def execute_script(self, script: str, *args: object) -> object:
        self.scripts.append(script)
        if "hits_truncated" in script:
            include_hits = bool(args[0]) if args else False
            hits_html = ""
            if include_hits and not self.hits_truncated:
                hits_html = (
                    '<div class="planet-hit"><div>4</div><span>Event</span></div>'
                    '<div class="planet-hit"><span class="inactive" color="#ffff00">7</span>'
                    '<a name="astro" id="astro-7"></a></div>'
                )
            return {
                "_ok": True,
                "is_2d": True,
                "href": self.current_url,
                "g": 2,
                "s": 64,
                "max_g": 14,
                "max_s": 400,
                "origin_coords": "02:064:01",
                "captcha_visible": False,
                "throttled": False,
                "portal_redirect": False,
                "raw_json": _sample_json(is_event=self.is_event),
                "hits_html": hits_html,
                "hits_truncated": bool(include_hits and self.hits_truncated),
                "has_non_2d_table": False,
            }
        if "event_visible:" in script and "fa_gal" in script:
            self.event_dom_snap_calls += 1
            return {
                "_ok": True,
                "slots_text": f"{self.slots_used}/10",
                "ships_text": str(self.ships),
                "event_visible": self.bar_visible,
                "ms_visible": self.ms_visible,
                "ms2_visible": False,
                "target_coords_text": "",
                "pageview_throttled": False,
                "error_text": "",
                "event_label": "Christmas Event",
                "json_present": True,
                "is_event_planet": self.is_event,
                "planet_id": 20004,
                "origin_coords": "02:064:01",
                "fa_gal": 2,
                "fa_sun": 64,
            }
        if "spy_visible:" in script:
            return {
                "_ok": True,
                "slots_text": f"{self.slots_used}/10",
                "ships_text": str(self.ships),
                "spy_visible": self.bar_visible,
                "ms_visible": self.ms_visible,
                "ms2_visible": False,
                "target_coords_text": "",
                "pageview_throttled": False,
                "error_text": "",
                "cant_attack": False,
                "cant_attack_text": "",
                "json_present": True,
                "is_asteroid": False,
                "planet_id": 20007,
                "origin_coords": "02:064:01",
                "fa_gal": 2,
                "fa_sun": 64,
            }
        if "window.si.result.planets" in script:
            return 20007
        if "location.href" in script:
            return self.current_url
        return {"ok": True, "maxG": 14, "maxS": 400}


def _make_session(drv: _ProbeDriver) -> tuple[ClientSessionState, FrameNavigator, PageGuardChecker, GalaxyDomOps]:
    limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=300)
    state = ClientSessionState(
        driver=drv,  # type: ignore[arg-type]
        detach_on_close=True,
        page_limiter=limiter,
        min_nav_delay_override=(0.0, 0.0),
        min_nav_delay=(0.0, 0.0),
        timeout=5.0,
        max_limiter_wait=5.0,
    )
    frames = SimpleNamespace(switch_frame=lambda _name: None)
    guards = PageGuardChecker(state)
    dom = GalaxyDomOps(state, frames, guards)  # type: ignore[arg-type]
    return state, frames, guards, dom  # type: ignore[return-value]


def _make_state() -> GameState:
    now_ts = datetime(2026, 12, 3, 22, 0, 0, tzinfo=timezone.utc).timestamp()
    p1 = PlanetState(
        planet_id=101,
        name="Home",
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
    return GameState(
        timestamp=now_ts,
        universe_id=31,
        user_id=1,
        nickname="Tester",
        active_planet_id=101,
        planets=(p1,),
        unread_messages={"messages": 3},
        account_points=12_345,
        account_rank=7,
    )


def test_js_probes_avoid_innertext_and_strip_bloated_svg_canvas_without_truncation() -> None:
    """Both JS probes avoid `innerText`, strip `<svg>/<canvas>/<script>/<style>` bloat, and keep parser parity."""
    drv = _ProbeDriver()
    _, _, guards, dom = _make_session(drv)
    assert probe_compact_galaxy_dom(drv, include_hits=True) is not None  # type: ignore[arg-type]
    inspect_event_dom_snapshot(drv, position=4, include_meta=True)  # type: ignore[arg-type]

    compact_js = next(s for s in drv.scripts if "hits_truncated" in s)
    event_js = next(s for s in drv.scripts if "ms_visible" in s and "fa_gal" in s)
    for label, js in (("compact_probe", compact_js), ("event_dom_probe", event_js)):
        assert "innerText" not in js, f"{label} must not touch innerText"
        assert "textContent" in js, f"{label} should use textContent"

    # Run real _COMPACT_GALAXY_PROBE_JS inside Node with a tiny tree DOM modeling 16 bloated hits (> 160 KB raw)
    svg_blob = "<svg viewBox='0 0 100 100'>" + ("<circle cx='1' cy='1' r='1'></circle>" * 350) + "</svg>"
    slot_specs = []
    planets_json: dict[str, object] = {}
    for pos in range(1, 17):
        keep_html = f"<div>{pos}</div><span>Colony {pos}</span>"
        extra_tags = [("svg", svg_blob)]
        if pos == 4:
            keep_html = (
                f"<div>{pos}</div>"
                "<span class='planet-ev'><a href='#' onclick=\"startFlight('event', 2, 64, 4);\" "
                "title='Event World'><img src='/img/planet/planet_71_small.gif' alt='Ev'><b>Event</b></a></span>"
            )
            extra_tags.append(("style", "<style>.ev{color:red}</style>"))
            planets_json[str(pos)] = {
                "id": 20004,
                "position": 4,
                "name": "",
                "uname": "",
                "isEventPlanet": True,
                "image": "/img/planet/planet_71_small.gif",
                "uid": 0,
                "rubblefield": [5000, 4000, 3000, 2000, 1],
            }
        elif pos == 6:
            keep_html = (
                f"<div>{pos}</div><div class='spacia-planet' style='color:#ff0000' data-status='active'>"
                "<b>SpaciaAlpha</b></div>"
            )
            extra_tags.append(("canvas", "<canvas width='200' height='200'>c</canvas>"))
            planets_json[str(pos)] = {"id": 20006, "position": 6, "name": "SpaciaAlpha", "uname": "Spacia", "uid": 2}
        elif pos == 7:
            keep_html = (
                f"<div>{pos}</div><span class='inactive' color='#ffff00' data-color='yellow'>"
                "<a name='astro' id='astro-7' href='#' title='Astro7'><b>Sleepy</b></a></span>"
                "<div class='rubble-orbit rubble-glow-special' name='rubblefield' style='display:block'></div>"
            )
            extra_tags.append(("script", "<script>window.__noop = 1;</script>"))
            planets_json[str(pos)] = {
                "id": 20007,
                "position": 7,
                "name": "Sleepy",
                "uname": "Nap",
                "uid": 7,
                "isInactive": True,
                "hasAsteroid": True,
            }
        else:
            planets_json[str(pos)] = {
                "id": 20000 + pos,
                "position": pos,
                "name": f"P{pos}",
                "uname": f"U{pos}",
                "uid": 100 + pos,
            }
        slot_specs.append({"pos": pos, "keep": keep_html, "extra": extra_tags})

    raw_json = json.dumps({"position": {"galaxy": 2, "system": 64}, "planets": planets_json})
    full_hits = "".join(
        f'<div class="planet-hit" data-pos="{sp["pos"]}">{sp["keep"]}{"".join(b for _, b in sp["extra"])}</div>'
        for sp in slot_specs
    )
    assert len(full_hits) > 150_000
    full_html = (
        '<html><body><div id="galaxy-bar"></div><div id="galaxy-2d">'
        '<span id="planet-coords">02:064:01</span><input id="fa-gal" value="2"/><input id="fa-sun" value="64"/>'
        f'{full_hits}<textarea id="json-element">{raw_json}</textarea></div></body></html>'
    )

    node_runner = """
const fs = require('fs');
const [probeJs, specsJson, rawJson] = JSON.parse(fs.readFileSync(0, 'utf8'));
const specs = JSON.parse(specsJson);
function makeHit(sp) {
  const children = [{ tag: 'keep', html: sp.keep, parentNode: null }].concat(
    sp.extra.map(([tag, html]) => ({ tag, html, parentNode: null }))
  );
  children.forEach(c => { c.parentNode = hit; });
  var hit = {
    children,
    querySelector(sel) {
      const want = new Set(sel.split(',').map(s => s.trim().toLowerCase()));
      return this.children.find(c => want.has(c.tag)) || null;
    },
    querySelectorAll(sel) {
      const want = new Set(sel.split(',').map(s => s.trim().toLowerCase()));
      return this.children.filter(c => want.has(c.tag));
    },
    cloneNode(deep) {
      return makeHit({ pos: sp.pos, keep: sp.keep, extra: deep ? [...sp.extra] : [] });
    },
    removeChild(child) {
      this.children = this.children.filter(c => c !== child);
    },
    get outerHTML() {
      return `<div class='planet-hit' data-pos='${sp.pos}'>` + this.children.map(c => c.html).join('') + '</div>';
    }
  };
  hit.children.forEach(c => { c.parentNode = hit; });
  return hit;
}
const hitEls = specs.map(makeHit);
const bySel = {
  '#galaxy-bar': { textContent: '' },
  '#galaxy-2d': { style: { display: 'block' }, textContent: '' },
  '#fa-gal': { value: '2' },
  '#fa-sun': { value: '64' },
  '#planet-coords': { textContent: '02:064:01' },
  '#json-element': { value: rawJson, textContent: rawJson },
};
const document = {
  body: {
    textContent:
      "galaxy ready You've made more than  page views at last minute. Sicherheitsprüfung Confirm that you are not a bot"
  },
  querySelectorAll(sel) {
    if (sel === 'div.planet-hit') return hitEls;
    if (sel.includes('fa-angle-double-right')) return [];
    return [];
  },
  querySelector(sel) {
    if (sel.indexOf('#galaxy-bar') !== -1) return bySel['#galaxy-bar'];
    return bySel[sel] || null;
  },
};
const window = { getComputedStyle: () => ({ display: 'block', visibility: 'visible' }), SI_TPL: { galaxy: {} } };
const location = { href: 'https://uni.example/game.php?action=internalGalaxy&galaxy=2&system=64' };
const res = Function('document', 'window', 'location', 'arguments', probeJs)(document, window, location, [true]);
process.stdout.write(JSON.stringify(res));
"""
    proc = subprocess.run(
        ["node", "-e", node_runner],
        input=json.dumps([compact_js, json.dumps(slot_specs), raw_json]),
        capture_output=True,
        text=True,
        check=True,
    )
    node_probe = json.loads(proc.stdout)
    assert node_probe["is_2d"] is True
    assert node_probe["hits_truncated"] is False
    assert "data-pos='16'" in node_probe["hits_html"]
    for bad in ("<svg", "<canvas", "<script", "<style"):
        assert bad not in node_probe["hits_html"].lower()

    probe_obj = probe_compact_galaxy_dom(
        SimpleNamespace(
            execute_script=lambda _js, *_a: node_probe,  # type: ignore[arg-type]
        ),
        include_hits=True,
    )
    assert probe_obj is not None
    synth_html = synthesize_compact_galaxy_html(probe_obj)
    parsed_synth = parse_galaxy_system_html(synth_html, galaxy=2, system=64)
    assert parsed_synth == parse_galaxy_system_html(full_html, galaxy=2, system=64)
    by_pos = {s.position: s for s in parsed_synth}
    assert len(by_pos) == 16 and by_pos[4].is_event_planet and by_pos[6].is_spacia
    assert by_pos[7].has_asteroid and by_pos[7].status_color == "yellow" and by_pos[7].is_special_rubble

    meta_clean: dict[str, bool] = {}
    _, p_ok = read_compact_or_full_galaxy_html(
        drv, dom, guards, include_hits=True, require_json=True, probe_meta=meta_clean
    )  # type: ignore[arg-type]
    assert p_ok is not None and meta_clean == {"compact": True, "hits_trunc": False}

    drv_trunc = _ProbeDriver(hits_truncated=True)
    _, _, guards_tr, dom_tr = _make_session(drv_trunc)
    meta_trunc: dict[str, bool] = {}
    fb_html, p_fb = read_compact_or_full_galaxy_html(
        drv_trunc,  # type: ignore[arg-type]
        dom_tr,
        guards_tr,
        include_hits=True,
        require_json=True,
        probe_meta=meta_trunc,
    )
    assert p_fb is None and "FULL_FALLBACK" in fb_html and meta_trunc == {"compact": False, "hits_trunc": True}


def test_skip_menu_overlay_skips_f_navi_for_event_flight_and_quick_spy() -> None:
    """`EVENT_FLIGHT` and `QUICK_SPY` skip `F_Navi` `read_menu_status()`, while normal actions keep reading it."""
    state = _make_state()

    class _CountingClient:
        def __init__(self, drv: _ProbeDriver, c_state: ClientSessionState) -> None:
            self.driver = drv
            self.page_limiter = c_state.page_limiter
            self.timeout = 2.0
            self.max_limiter_wait = 2.0
            self.last_galaxy_coords = (2, 64)
            self.last_home_daily_bonus_present = None
            self.read_menu_calls = 0

        def _switch_frame(self, _fid: str) -> None:
            return None

        def read_planets_overview(self, *, refresh: bool = False, priority: str = "normal") -> GameState:
            _ = (refresh, priority)
            return state

        def read_menu_status(self) -> tuple[dict[str, int], int | None, int | None]:
            self.read_menu_calls += 1
            return {"messages": 9}, 99_999, 1

        def click_build_item(self, *_a: object, **_kw: object) -> dict[str, object]:
            return {"started": True, "page_html": ""}

    # 1. Direct PlanetSelector.build_updated_state(skip_menu_overlay=True vs False)
    drv_sel = _ProbeDriver()
    cs_sel, _, _, _ = _make_session(drv_sel)
    cli_sel = _CountingClient(drv_sel, cs_sel)
    selector = PlanetSelector(ExecutorContext(action_delay_range=(0.0, 0.0)))
    ev_act = PlannedAction(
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
    skipped = selector.build_updated_state(
        cli_sel,  # type: ignore[arg-type]
        state,
        ev_act,
        state,
        is_fleet=True,
        skip_menu_overlay=True,
    )
    assert skipped is not None and cli_sel.read_menu_calls == 0
    assert skipped.unread_messages == {"messages": 3} and skipped.account_points == 12_345 and skipped.account_rank == 7

    with skip_menu_overlay_scope(True):
        scoped = selector.build_updated_state(cli_sel, state, ev_act, state, is_fleet=True)  # type: ignore[arg-type]
    assert scoped is not None and cli_sel.read_menu_calls == 0

    refreshed = selector.build_updated_state(cli_sel, state, ev_act, state, is_fleet=True)  # type: ignore[arg-type]
    assert refreshed is not None and cli_sel.read_menu_calls == 1
    assert refreshed.unread_messages == {"messages": 9} and refreshed.account_points == 99_999

    # 2. ActionExecutor for EVENT_FLIGHT -> 0 read_menu_status() calls
    drv_ev = _ProbeDriver(mode="event")
    cs_ev, fr_ev, gd_ev, dom_ev = _make_session(drv_ev)
    cli_ev = _CountingClient(drv_ev, cs_ev)
    cli_ev.dispatch_galaxy_event = lambda **kw: dispatch_galaxy_event_via_ui(  # type: ignore[attr-defined]
        cs_ev,
        fr_ev,
        gd_ev,
        dom_ev,
        lambda **skw: ("", skw["galaxy"], skw["system"]),
        galaxy=int(kw["galaxy"]),
        system=int(kw["system"]),
        position=int(kw["position"]),
        quantity=int(kw.get("quantity", 1)),
        priority=str(kw.get("priority", "interactive")),
        expected_origin_coords=str(kw.get("expected_origin_coords", "")),
        dry_run=bool(kw.get("dry_run", False)),
    )
    executor = ActionExecutor(
        dry_run=False,
        action_delay_range=(0.0, 0.0),
        page_limiter=cs_ev.page_limiter,
        spy_via_galaxy_bar=True,
    )
    res_ev = executor.execute_action(cli_ev, state, ev_act)  # type: ignore[arg-type]
    assert res_ev.executed is True and cli_ev.read_menu_calls == 0
    assert res_ev.updated_state is not None and res_ev.updated_state.unread_messages == {"messages": 3}

    # 3. ActionExecutor for SPY (2D quick-spy) -> 0 read_menu_status() calls
    drv_spy = _ProbeDriver(mode="spy")
    cs_sp, fr_sp, gd_sp, dom_sp = _make_session(drv_spy)
    stepper = SimpleNamespace(
        probe_ajax_step_state=lambda: (True, 2, 64, 400, 14),
        step_via_system_arrows=lambda **_kw: (False, None),
        step_via_galaxy_arrow=lambda **_kw: (False, None),
        step_via_si_navigate=lambda **_kw: (False, None),
    )
    nav = GalaxyNavigator(cs_sp, fr_sp, gd_sp, dom=dom_sp, stepper=stepper)  # type: ignore[arg-type]
    cli_sp = _CountingClient(drv_spy, cs_sp)
    cli_sp.dispatch_galaxy_spy = nav.dispatch_galaxy_spy  # type: ignore[attr-defined]
    spy_act = PlannedAction(
        priority="P2",
        kind="SPY",
        planet_id=101,
        planet_coords="02:064:01",
        target_id=10,
        target_level=1,
        target_name="02:064:07",
        reason="Scan 02:064:07",
        executable_now=True,
    )
    res_sp = executor.execute_action(cli_sp, state, spy_act)  # type: ignore[arg-type]
    assert res_sp.executed is True and cli_sp.read_menu_calls == 0
    assert res_sp.updated_state is not None and res_sp.updated_state.account_rank == 7


def test_event_flight_deduplicates_before_snapshot_and_logs_slow_phases(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Prefilled `#fleet-event` skips redundant pre-click snapshot; `>=4s`/`>=8s` dispatches log phase breakdown."""
    # 1. Prefilled value=="1" -> 2 event-DOM snapshot probes before launch (no duplicate before launch)
    drv_pre = _ProbeDriver(mode="event", prefilled_qty="1")
    cs1, fr1, gd1, dom1 = _make_session(drv_pre)
    stamps_fast = iter([10.0, 10.2, 10.21, 10.26, 10.3, 10.35, 10.4, 10.45, 10.5, 10.6])
    monkeypatch.setattr("backend.session.client._galaxy_event.client_monotonic", lambda: next(stamps_fast))
    with caplog.at_level(logging.INFO, logger="backend.session.client._galaxy_event"):
        out_fast = dispatch_galaxy_event_via_ui(
            cs1,
            fr1,
            gd1,
            dom1,
            lambda **kw: ("", kw["galaxy"], kw["system"]),
            galaxy=2,
            system=64,
            position=4,
            quantity=1,
        )
    assert out_fast["started"] is True
    assert drv_pre.snaps_before_launch == 2
    assert drv_pre.qty_el.clear_calls == 0 and drv_pre.qty_el.send_keys_calls == []
    assert not [r for r in caplog.records if "event_flight.slow" in r.message]

    # 2. Differing prefilled value=="3" -> re-reads fresh before_snap (3 calls) + logs INFO at 5.5s
    caplog.clear()
    drv_edit = _ProbeDriver(mode="event", prefilled_qty="3")
    cs2, fr2, gd2, dom2 = _make_session(drv_edit)
    stamps_info = iter([100.0, 101.0, 101.1, 101.4, 101.5, 101.55, 101.7, 102.0, 104.7, 105.5])
    monkeypatch.setattr("backend.session.client._galaxy_event.client_monotonic", lambda: next(stamps_info))
    with caplog.at_level(logging.INFO, logger="backend.session.client._galaxy_event"):
        out_info = dispatch_galaxy_event_via_ui(
            cs2,
            fr2,
            gd2,
            dom2,
            lambda **kw: ("", kw["galaxy"], kw["system"]),
            galaxy=2,
            system=64,
            position=4,
            quantity=1,
        )
    assert out_info["started"] is True
    assert drv_edit.snaps_before_launch == 3
    assert drv_edit.qty_el.clear_calls == 1 and drv_edit.qty_el.send_keys_calls == ["1"]
    info_recs = [r for r in caplog.records if "event_flight.slow" in r.message]
    assert len(info_recs) == 1 and info_recs[0].levelno == logging.INFO
    assert (
        "event_flight.slow target=02:064:04 total_ms=5500 ensure2d_ms=1000 precheck_ms=500 "
        "dot_ms=300 pace_ms=50 click_ms=150 poll_ms=3000 post_probe_ms=800 compact=True hits_trunc=False"
    ) == info_recs[0].message

    # 3. >= 8.0s with hits_truncated fallback -> WARNING log with compact=False hits_trunc=True
    caplog.clear()
    drv_warn = _ProbeDriver(mode="event", prefilled_qty="1", hits_truncated=True)
    cs3, fr3, gd3, dom3 = _make_session(drv_warn)
    stamps_warn = iter([200.0, 202.0, 202.1, 202.7, 203.0, 203.04, 203.2, 204.0, 207.2, 209.2])
    monkeypatch.setattr("backend.session.client._galaxy_event.client_monotonic", lambda: next(stamps_warn))
    with caplog.at_level(logging.INFO, logger="backend.session.client._galaxy_event"):
        out_warn = dispatch_galaxy_event_via_ui(
            cs3,
            fr3,
            gd3,
            dom3,
            lambda **kw: ("", kw["galaxy"], kw["system"]),
            galaxy=2,
            system=64,
            position=4,
            quantity=1,
        )
    assert out_warn["started"] is True and drv_warn.page_source_reads >= 1
    warn_recs = [r for r in caplog.records if "event_flight.slow" in r.message]
    assert len(warn_recs) == 1 and warn_recs[0].levelno == logging.WARNING
    assert (
        "event_flight.slow target=02:064:04 total_ms=9200 ensure2d_ms=2000 precheck_ms=1000 "
        "dot_ms=600 pace_ms=40 click_ms=160 poll_ms=4000 post_probe_ms=2000 compact=False hits_trunc=True"
    ) == warn_recs[0].message


def test_hidden_pageview_modal_and_hidden_captcha_do_not_false_trigger_compact_probe() -> None:
    """Hidden `#pageview-error`/`#si-captcha-gate` keep compact probe active; positive throttle & visible gates fall back."""
    drv = _ProbeDriver()
    probe_compact_galaxy_dom(drv, include_hits=False)  # type: ignore[arg-type]
    compact_js = next(s for s in drv.scripts if "hits_truncated" in s)
    raw_json = _sample_json()

    node_harness = """
const fs = require('fs');
const [probeJs, rawJson] = JSON.parse(fs.readFileSync(0, 'utf8'));
function runCase(cfg) {
  const pvEl = {
    nodeType: 1, hidden: !cfg.pvVis, style: { display: cfg.pvVis ? 'block' : 'none', visibility: 'visible' },
    getAttribute: () => null, parentElement: null,
    getBoundingClientRect: () => ({ width: cfg.pvVis ? 100 : 0, height: cfg.pvVis ? 20 : 0 }),
    getClientRects: () => (cfg.pvVis ? [{}] : []),
    textContent: "You've made more than " + cfg.pvAmt + " page views at last minute."
  };
  const amtEl = {
    nodeType: 1, hidden: !cfg.pvVis, style: { display: cfg.pvVis ? 'inline' : 'none', visibility: 'visible' },
    getAttribute: () => null, parentElement: pvEl,
    getBoundingClientRect: () => ({ width: cfg.pvVis ? 20 : 0, height: cfg.pvVis ? 10 : 0 }),
    getClientRects: () => (cfg.pvVis ? [{}] : []),
    textContent: cfg.pvAmt
  };
  const capEl = {
    nodeType: 1, hidden: !cfg.capVis, style: { display: cfg.capVis ? 'block' : 'none', visibility: 'visible' },
    getAttribute: () => null, parentElement: null,
    getBoundingClientRect: () => ({ width: cfg.capVis ? 200 : 0, height: cfg.capVis ? 100 : 0 }),
    getClientRects: () => (cfg.capVis ? [{}] : []),
    textContent: 'Sicherheitsprüfung Confirm that you are not a bot'
  };
  const bySel = {
    '#galaxy-bar': cfg.is2d ? { textContent: '' } : null,
    '#fa-gal': { value: '2' },
    '#fa-sun': { value: '64' },
    '#planet-coords': { textContent: '02:064:01' },
    '#json-element': { value: rawJson, textContent: rawJson },
  };
  const document = {
    title: '',
    body: { textContent: cfg.bodyText },
    querySelectorAll(sel) {
      if (sel === '#pageview-error') return [pvEl];
      if (sel === '#pageview-amount') return [amtEl];
      if (sel === '#si-captcha-gate') return [capEl];
      return [];
    },
    querySelector(sel) {
      if (sel.indexOf('#galaxy-bar') !== -1) return bySel['#galaxy-bar'];
      return bySel[sel] || null;
    },
  };
  const window = { getComputedStyle: (el) => el.style || { display: 'block', visibility: 'visible' }, SI_TPL: { galaxy: {} } };
  const location = { href: 'https://uni.example/game.php?action=internalGalaxy&galaxy=2&system=64' };
  return Function('document', 'window', 'location', 'arguments', probeJs)(document, window, location, [false]);
}
const hiddenBody = "You've made more than  page views at last minute. Sicherheitsprüfung Confirm that you are not a bot";
process.stdout.write(JSON.stringify({
  hidden2d: runCase({ is2d: true, pvVis: false, pvAmt: '', capVis: false, bodyText: hiddenBody }),
  visThrottle: runCase({ is2d: true, pvVis: true, pvAmt: '300', capVis: false, bodyText: "You've made more than 300 page views at last minute." }),
  textThrottle: runCase({ is2d: true, pvVis: false, pvAmt: '', capVis: false, bodyText: 'You have made more than 300 page views in the last minute.' }),
  visCap2d: runCase({ is2d: true, pvVis: false, pvAmt: '', capVis: true, bodyText: hiddenBody }),
  interstitialCap: runCase({ is2d: false, pvVis: false, pvAmt: '', capVis: false, bodyText: 'Please confirm that you are not a bot.' }),
}));
"""
    proc = subprocess.run(
        ["node", "-e", node_harness],
        input=json.dumps([compact_js, raw_json]),
        capture_output=True,
        text=True,
        check=True,
    )
    cases = json.loads(proc.stdout)

    p_hidden = probe_compact_galaxy_dom(
        SimpleNamespace(execute_script=lambda _js, *_a: cases["hidden2d"]),  # type: ignore[arg-type]
        include_hits=False,
    )
    assert p_hidden is not None
    assert p_hidden.throttled is False and p_hidden.captcha_visible is False
    assert can_use_compact_galaxy_html(p_hidden, require_json=True) is True

    for key in ("visThrottle", "textThrottle"):
        p_thr = probe_compact_galaxy_dom(
            SimpleNamespace(execute_script=lambda _js, *_a, raw=cases[key]: raw),  # type: ignore[arg-type]
            include_hits=False,
        )
        assert p_thr is not None and p_thr.throttled is True
        assert can_use_compact_galaxy_html(p_thr, require_json=True) is False

    for key in ("visCap2d", "interstitialCap"):
        p_cap = probe_compact_galaxy_dom(
            SimpleNamespace(execute_script=lambda _js, *_a, raw=cases[key]: raw),  # type: ignore[arg-type]
            include_hits=False,
        )
        assert p_cap is not None and p_cap.captcha_visible is True
        assert can_use_compact_galaxy_html(p_cap, require_json=True) is False
