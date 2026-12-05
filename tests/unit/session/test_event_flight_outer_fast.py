"""Hermetic tests for b59: eliminating outer `EVENT_FLIGHT`/`QUICK_SPY` frame switches & double probes."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import json
import logging
import time
from types import SimpleNamespace

import pytest
from selenium.webdriver.common.by import By

from backend.core.model import EnergyBalance, GameState, PlannedAction, PlanetState, Resources
from backend.session.client._galaxy_compact_dom import CompactGalaxyProbe
from backend.session.client._galaxy_spy import preflight_2d_probe_scope
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.client.galaxy import GalaxyNavigator
from backend.session.client.guards import PageGuardChecker
from backend.session.client._galaxy_dom import GalaxyDomOps
from backend.session.executor import ActionExecutor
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

    def is_displayed(self) -> bool:
        return self.displayed

    def is_enabled(self) -> bool:
        return self.enabled

    def get_attribute(self, name: str, /) -> str | None:
        return self.attrs.get(name)

    def click(self) -> None:
        if self.on_click is not None:
            self.on_click()

    def clear(self) -> None:
        self.attrs["value"] = ""

    def send_keys(self, value: str, /) -> None:
        self.attrs["value"] = value

    def find_element(self, _by: str, _value: str, /) -> _El:
        raise KeyError("unused")

    def find_elements(self, _by: str, _value: str, /) -> list[_El]:
        return []

    def is_selected(self) -> bool:
        return False


def _sample_json() -> str:
    return json.dumps(
        {
            "position": {"galaxy": 2, "system": 314},
            "planets": {
                "7": {
                    "id": 30007,
                    "position": 7,
                    "name": "",
                    "uname": "",
                    "isEventPlanet": True,
                    "image": "/img/planet/planet_71_small.gif",
                    "uid": 0,
                    "rubblefield": [5000, 4000, 3000, 2000, 1],
                },
                "14": {
                    "id": 30014,
                    "position": 14,
                    "name": "Target14",
                    "uname": "Sleepy",
                    "uid": 14,
                    "isInactive": True,
                },
            },
        }
    )


class _WarmGalaxyDriver:
    def __init__(
        self, *, mode: str = "event", gal: int = 2, sys_num: int = 314, origin_coords: str = "02:314:01"
    ) -> None:
        self.mode = mode
        self.gal = gal
        self.sys_num = sys_num
        self.origin_coords = origin_coords
        self.compact_probe_calls = 0
        self.page_source_reads = 0
        self.bar_visible = False
        self.ms_visible = False
        self.slots_used = 1
        self.ships = 15
        self.fa_pla = _El(attrs={"value": "0"})
        self.qty_el = _El(attrs={"value": "1"})
        self.spy_target = _El(attrs={"value": "0"})
        self.dot_7 = _El(on_click=lambda: self._open_bar(7))
        self.dot_14 = _El(on_click=lambda: self._open_bar(14))
        self.launch_el = _El(on_click=self._launch)

    def _open_bar(self, pos: int) -> None:
        self.fa_pla.attrs["value"] = str(pos)
        self.bar_visible = True

    def _launch(self) -> None:
        self.slots_used += 1
        self.ships -= 1
        self.ms_visible = True

    @property
    def page_source(self) -> str:
        self.page_source_reads += 1
        return f'<html><body><div id="galaxy-bar"></div><textarea id="json-element">{_sample_json()}</textarea></body></html>'

    @property
    def current_url(self) -> str:
        return f"https://uni.example/game.php?action=internalGalaxy&galaxy={self.gal}&system={self.sys_num}"

    def find_elements(self, by: str, value: str) -> list[_El]:
        if by != By.CSS_SELECTOR:
            return []
        if "30007" in value:
            return [self.dot_7]
        if "30014" in value:
            return [self.dot_14]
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
        if "startFlight" in value or "fa-space-shuttle" in value or "fa-search" in value:
            return [self.launch_el]
        if value in ("#galaxy-bar", "#galaxy-2d"):
            return [_El()]
        if value == "#planet-coords":
            return [_El(text=self.origin_coords)]
        return []

    def execute_script(self, script: str, *args: object) -> object:
        if "hits_truncated" in script:
            self.compact_probe_calls += 1
            include_hits = bool(args[0]) if args else False
            hits_html = (
                '<div class="planet-hit"><div>7</div><span>Ev</span></div>'
                '<div class="planet-hit"><div>14</div><span><b>Target14</b> (Sleepy)</span></div>'
                if include_hits
                else ""
            )
            return {
                "_ok": True,
                "is_2d": True,
                "href": self.current_url,
                "g": self.gal,
                "s": self.sys_num,
                "max_g": 14,
                "max_s": 400,
                "origin_coords": self.origin_coords,
                "captcha_visible": False,
                "throttled": False,
                "portal_redirect": False,
                "raw_json": _sample_json(),
                "hits_html": hits_html,
                "hits_truncated": False,
                "has_non_2d_table": False,
            }
        if "event_visible:" in script:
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
                "event_label": "Santa-Flight",
                "json_present": True,
                "is_event_planet": True,
                "planet_id": 30007,
                "origin_coords": self.origin_coords,
                "fa_gal": self.gal,
                "fa_sun": self.sys_num,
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
                "planet_id": 30014,
                "origin_coords": self.origin_coords,
                "fa_gal": self.gal,
                "fa_sun": self.sys_num,
            }
        if "window.si.result.planets" in script:
            pos = int(args[0]) if args and isinstance(args[0], int) else 0
            return 30007 if pos == 7 else (30014 if pos == 14 else None)
        if "location.href" in script:
            return self.current_url
        return {"ok": True, "maxG": 14, "maxS": 400}


def _make_state(*, with_planets: bool = True) -> GameState:
    now_ts = datetime(2026, 12, 4, 5, 40, 0, tzinfo=timezone.utc).timestamp()
    p1 = PlanetState(
        planet_id=101,
        name="Home",
        coords="02:314:01",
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
        active_planet_id=101 if with_planets else None,
        planets=(p1,) if with_planets else (),
        unread_messages={"messages": 4},
        account_points=50_000,
        account_rank=5,
    )


def _make_nav(
    drv: _WarmGalaxyDriver,
) -> tuple[ClientSessionState, FrameNavigator, PageGuardChecker, GalaxyDomOps, GalaxyNavigator]:
    limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=300)
    cs = ClientSessionState(
        driver=drv,  # type: ignore[arg-type]
        detach_on_close=True,
        page_limiter=limiter,
        min_nav_delay_override=(0.0, 0.0),
        min_nav_delay=(0.0, 0.0),
        timeout=5.0,
        max_limiter_wait=5.0,
    )
    guards = PageGuardChecker(cs)
    frames = FrameNavigator(cs, guards)
    frames.switch_frame = lambda _fid: None  # type: ignore[method-assign]
    dom = GalaxyDomOps(cs, frames, guards)
    stepper = SimpleNamespace(
        probe_ajax_step_state=lambda: (True, drv.gal, drv.sys_num, 400, 14),
        step_via_system_arrows=lambda **_kw: (True, (drv.gal, drv.sys_num)),
        step_via_galaxy_arrow=lambda **_kw: (False, None),
        step_via_si_navigate=lambda **_kw: (False, None),
    )
    nav = GalaxyNavigator(cs, frames, guards, dom=dom, stepper=stepper)  # type: ignore[arg-type]
    return cs, frames, guards, dom, nav


def test_event_flight_and_quick_spy_skip_f_planets_and_double_probe_on_warm_state() -> None:
    """Same-system `EVENT_FLIGHT` and `QUICK_SPY` keep `F_Hauptframe` active, skip `read_planets_overview`, and reuse preflight probe."""
    state = _make_state(with_planets=True)

    class _TrackedClient:
        def __init__(self, drv: _WarmGalaxyDriver, cs: ClientSessionState, nav: GalaxyNavigator) -> None:
            self.driver = drv
            self.page_limiter = cs.page_limiter
            self.timeout = 5.0
            self.max_limiter_wait = 5.0
            self.last_galaxy_coords = (2, 314)
            self.last_home_daily_bonus_present = None
            self.frame_switches: list[str] = []
            self.read_overview_calls = 0
            self.read_menu_calls = 0
            self.dispatch_galaxy_event = nav.dispatch_galaxy_event
            self.dispatch_galaxy_spy = nav.dispatch_galaxy_spy

        def _switch_frame(self, fid: str) -> None:
            self.frame_switches.append(fid)

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def navigate_menu(self, *_a: object, **_kw: object) -> str:
            return '<select name="planet"><option value="newPlanet=101" selected>02:314:01</option></select>'

        def read_planets_overview(self, *, refresh: bool = False, priority: str = "normal") -> GameState:
            _ = (refresh, priority)
            self.read_overview_calls += 1
            return state

        def read_menu_status(self) -> tuple[dict[str, int], int | None, int | None]:
            self.read_menu_calls += 1
            return {"messages": 99}, 99_999, 1

    # 1. Warm EVENT_FLIGHT: 0 read_planets_overview, 0 F_planets switch, 0 read_menu_status, only 2 compact probes (1 pre + 1 post)
    drv_ev = _WarmGalaxyDriver(mode="event")
    cs_ev, _, _, _, nav_ev = _make_nav(drv_ev)
    cli_ev = _TrackedClient(drv_ev, cs_ev, nav_ev)
    executor = ActionExecutor(
        dry_run=False, action_delay_range=(0.0, 0.0), page_limiter=cs_ev.page_limiter, spy_via_galaxy_bar=True
    )
    ev_act = PlannedAction(
        priority="P1",
        kind="EVENT_FLIGHT",
        planet_id=101,
        planet_coords="02:314:01",
        target_id=10,
        target_level=1,
        target_name="02:314:07 (Event Planet)",
        reason="Santa/Event flight",
        executable_now=True,
    )
    res_ev = executor.execute_action(cli_ev, state, ev_act)  # type: ignore[arg-type]
    assert res_ev.executed is True
    assert cli_ev.read_overview_calls == 0
    assert cli_ev.read_menu_calls == 0
    assert "F_planets" not in cli_ev.frame_switches
    assert drv_ev.compact_probe_calls == 2
    assert drv_ev.page_source_reads == 0
    assert res_ev.updated_state is not None
    assert res_ev.updated_state.planets[0].ships["s10"] == 14
    assert res_ev.updated_state.unread_messages == {"messages": 4}
    assert len(res_ev.updated_state.active_queues) == 1

    # 2. Warm QUICK_SPY: 0 read_planets_overview, 0 F_planets switch, only 2 compact probes (1 pre + 1 post)
    drv_sp = _WarmGalaxyDriver(mode="spy")
    cs_sp, _, _, _, nav_sp = _make_nav(drv_sp)
    cli_sp = _TrackedClient(drv_sp, cs_sp, nav_sp)
    spy_act = PlannedAction(
        priority="P2",
        kind="SPY",
        planet_id=101,
        planet_coords="02:314:01",
        target_id=10,
        target_level=1,
        target_name="02:314:14",
        reason="Scan 02:314:14",
        executable_now=True,
    )
    res_sp = executor.execute_action(cli_sp, state, spy_act)  # type: ignore[arg-type]
    assert res_sp.executed is True
    assert cli_sp.read_overview_calls == 0
    assert cli_sp.read_menu_calls == 0
    assert "F_planets" not in cli_sp.frame_switches
    assert drv_sp.compact_probe_calls == 2
    assert res_sp.updated_state is not None
    assert res_sp.updated_state.planets[0].ships["s10"] == 14
    assert res_sp.updated_state.account_rank == 5

    # 3. Missing origin planet in state -> fallback to read_planets_overview(refresh=False) preserved
    empty_state = _make_state(with_planets=False)
    drv_fb = _WarmGalaxyDriver(mode="event")
    cs_fb, _, _, _, nav_fb = _make_nav(drv_fb)
    cli_fb = _TrackedClient(drv_fb, cs_fb, nav_fb)
    res_fb = executor.execute_action(cli_fb, empty_state, ev_act)  # type: ignore[arg-type]
    assert res_fb.executed is True
    assert cli_fb.read_overview_calls == 1
    assert res_fb.updated_state is not None and res_fb.updated_state.planets[0].planet_id == 101

    # 4. Preflight cache is single-use and rejects mismatched system
    probe_2_314 = CompactGalaxyProbe(True, "", 2, 314, 14, 400, "02:314:01", False, False, False, _sample_json())
    drv_sys = _WarmGalaxyDriver(mode="event", gal=2, sys_num=315)
    _, _, _, _, nav_sys = _make_nav(drv_sys)
    with preflight_2d_probe_scope(drv_sys, probe_2_314, "<html>cached</html>"):
        out_sys = nav_sys.dispatch_galaxy_event(galaxy=2, system=315, position=7, quantity=1)
    assert out_sys["started"] is True
    assert drv_sys.compact_probe_calls >= 2


def test_execute_event_flight_slow_outer_breakdown_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`execute_event_flight` logs `execute_event_flight.slow` on real Selenium drivers when elapsed `>= 4s`."""
    state = _make_state(with_planets=True)
    drv = _WarmGalaxyDriver(mode="event")
    cs, _, _, _, nav = _make_nav(drv)
    cli = SimpleNamespace(
        driver=drv,
        page_limiter=cs.page_limiter,
        timeout=5.0,
        max_limiter_wait=5.0,
        last_galaxy_coords=(2, 314),
        last_home_daily_bonus_present=None,
        _switch_frame=lambda _fid: None,
        read_planets_overview=lambda **_kw: state,
        dispatch_galaxy_event=nav.dispatch_galaxy_event,
    )
    executor = ActionExecutor(
        dry_run=False, action_delay_range=(0.0, 0.0), page_limiter=cs.page_limiter, spy_via_galaxy_bar=True
    )
    ev_act = PlannedAction(
        priority="P1",
        kind="EVENT_FLIGHT",
        planet_id=101,
        planet_coords="02:314:01",
        target_id=10,
        target_level=1,
        target_name="02:314:07 (Event Planet)",
        reason="Santa/Event flight",
        executable_now=True,
    )
    monkeypatch.setattr("backend.session.executor._missions_event_flight.is_real_selenium_driver", lambda _d: True)
    stamps = iter([10.0, 11.2, 16.5, 16.6])
    monkeypatch.setattr(
        "backend.session.executor._missions_event_flight.time",
        SimpleNamespace(monotonic=lambda: next(stamps), time=time.time),
    )
    with caplog.at_level(logging.INFO, logger="backend.session.executor._missions_event_flight"):
        res = executor.execute_action(cli, state, ev_act)  # type: ignore[arg-type]
    assert res.executed is True
    recs = [r for r in caplog.records if "execute_event_flight.slow" in r.message]
    assert len(recs) == 1 and recs[0].levelno == logging.INFO
    assert (
        "execute_event_flight.slow target=02:314:07 total_ms=6600 prep_ms=1200 dispatch_ms=5300 finalize_ms=100 started=True"
        == recs[0].message
    )


def test_execute_event_flight_colony_switch_clears_stale_html_and_reloads_2d_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Colony switch never passes stale pre-switch `cur_html` and reloads 2D Galaxy when `#planet-coords` mismatches."""
    p_old = PlanetState(
        planet_id=101,
        name="Colony Old",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        resources=Resources(100_000, 100_000, 100_000, 50_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 100),
        buildings={"b1": 10},
        ships={"s10": 10},
    )
    p_new = PlanetState(
        planet_id=102,
        name="Colony New",
        coords="02:379:06",
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        resources=Resources(100_000, 100_000, 100_000, 50_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 100),
        buildings={"b1": 10},
        ships={"s10": 15},
    )
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        active_planet_id=101,
        planets=(p_old, p_new),
        researches={"r4": 8},
        timestamp=datetime(2026, 12, 5, 14, 0, 0, tzinfo=timezone.utc).timestamp(),
    )

    # 1. Colony switch on EVENT_FLIGHT: stale pre-switch cur_html (02:380:12) is NOT passed into preflight_2d_probe_scope;
    #    even if 2D Galaxy DOM still momentarily shows 02:380:12, _ensure_2d_system_ready triggers full open_galaxy_with_coords
    #    so #planet-coords updates to 02:379:06 and dispatch succeeds cleanly.
    drv = _WarmGalaxyDriver(mode="event", gal=2, sys_num=314, origin_coords="02:380:12")
    cs, _, _, _, nav = _make_nav(drv)
    open_calls: list[tuple[int | None, int | None]] = []

    def _reload_galaxy(
        *, galaxy: int | None = None, system: int | None = None, priority: str = "interactive"
    ) -> tuple[str, int, int]:
        _ = priority
        open_calls.append((galaxy, system))
        drv.origin_coords = "02:379:06"
        return drv.page_source, int(galaxy or 2), int(system or 314)

    nav.open_galaxy_with_coords = _reload_galaxy  # type: ignore[method-assign]
    scope_seen: list[tuple[object, str]] = []
    real_scope = preflight_2d_probe_scope

    def _spy_scope(driver: object, probe: CompactGalaxyProbe | None, html: str) -> object:
        scope_seen.append((probe, html))
        return real_scope(driver, probe, html)

    monkeypatch.setattr("backend.session.executor._missions_event_flight.preflight_2d_probe_scope", _spy_scope)

    switch_calls: list[int] = []

    def _nav_menu(menu_action: str, **_kw: object) -> str:
        if menu_action == "internalHome":
            switch_calls.append(102)
            return '<select name="planet"><option value="indexInternal.es?newplanet=102" selected>Colony New</option></select>'
        return ""

    cli = SimpleNamespace(
        driver=drv,
        page_limiter=cs.page_limiter,
        timeout=5.0,
        max_limiter_wait=5.0,
        last_galaxy_coords=(2, 314),
        last_home_daily_bonus_present=None,
        _switch_frame=lambda _fid: None,
        ensure_in_game=lambda **_kw: None,
        navigate_menu=_nav_menu,
        read_planets_overview=lambda **_kw: state,
        dispatch_galaxy_event=nav.dispatch_galaxy_event,
    )
    executor = ActionExecutor(
        dry_run=False, action_delay_range=(0.0, 0.0), page_limiter=cs.page_limiter, spy_via_galaxy_bar=True
    )
    ev_act = PlannedAction(
        priority="P2",
        kind="EVENT_FLIGHT",
        planet_id=102,
        planet_coords="02:379:06",
        target_id=10,
        target_level=1,
        target_name="02:314:07 (Event Planet)",
        reason="Santa/Event flight",
        executable_now=True,
    )
    res = executor.execute_action(cli, state, ev_act)  # type: ignore[arg-type]
    assert res.executed is True
    assert switch_calls == [102]
    assert scope_seen == [(None, "")]
    assert open_calls == [(2, 314)]
    assert drv.origin_coords == "02:379:06"

    # 2. Quick-spy colony switch also clears stale cur_html in preflight_2d_probe_scope (incl. bracketed #planet-coords).
    drv_sp = _WarmGalaxyDriver(mode="spy", gal=2, sys_num=314, origin_coords="[02:380:12]")
    cs_sp, _, _, _, nav_sp = _make_nav(drv_sp)
    spy_scope_seen: list[tuple[object, str]] = []

    def _spy_qscope(driver: object, probe: CompactGalaxyProbe | None, html: str) -> object:
        spy_scope_seen.append((probe, html))
        return real_scope(driver, probe, html)

    monkeypatch.setattr("backend.session.executor._missions_quick_spy.preflight_2d_probe_scope", _spy_qscope)
    cli_sp = SimpleNamespace(
        driver=drv_sp,
        page_limiter=cs_sp.page_limiter,
        timeout=5.0,
        max_limiter_wait=5.0,
        last_galaxy_coords=(2, 314),
        last_home_daily_bonus_present=None,
        _switch_frame=lambda _fid: None,
        ensure_in_game=lambda **_kw: None,
        navigate_menu=_nav_menu,
        read_planets_overview=lambda **_kw: state,
        dispatch_galaxy_spy=nav_sp.dispatch_galaxy_spy,
    )
    spy_act = PlannedAction(
        priority="P2",
        kind="SPY",
        planet_id=102,
        planet_coords="02:379:06",
        target_id=10,
        target_level=1,
        target_name="02:314:14",
        reason="Spy target",
        executable_now=True,
    )
    res_sp = executor.execute_action(cli_sp, state, spy_act)  # type: ignore[arg-type]
    assert res_sp.executed is True
    assert spy_scope_seen == [(None, "")]

    # 3. Direct mismatch safety preserved: if full reload STILL shows wrong colony 02:380:12, abort cleanly!
    drv_bad = _WarmGalaxyDriver(mode="event", gal=2, sys_num=314, origin_coords="02:380:12")
    _, _, _, _, nav_bad = _make_nav(drv_bad)
    reloads_bad: list[int] = []
    nav_bad.open_galaxy_with_coords = lambda *, galaxy=None, system=None, priority="interactive": (  # type: ignore[method-assign]
        reloads_bad.append(1) or (drv_bad.page_source, int(galaxy or 2), int(system or 314))
    )
    out_bad = nav_bad.dispatch_galaxy_event(
        galaxy=2, system=314, position=7, quantity=1, expected_origin_coords="02:379:06"
    )
    assert out_bad["started"] is False
    assert reloads_bad == [1]
    assert "02:380:12" in str(out_bad["error"]) and "02:379:06" in str(out_bad["error"])
