"""Tests for read-only operator ``inventory_inspect`` command (`bonus-inventory`, #1199)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import logging
import re
import time

from bs4 import BeautifulSoup, Tag
import pytest
from selenium.common.exceptions import NoSuchElementException, TimeoutException
from selenium.webdriver.common.by import By

from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, Resources
from backend.parsing import parse_bonus_inventory_panel, parse_eco_overview_timers
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import ModularGameApiBridge
from backend.runtime.bridge.universe_guard import UniverseMismatchError
import backend.session.client as client_pkg
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, PageViewLimiter
from tests.pg_harness import run_pg_query


def _render_live_retro_planet_chooser(
    active_pid: int, planet_ids: tuple[int, ...] = (12472, 12476), *, sid: str = "DRIVER_SID"
) -> str:
    if not planet_ids:
        return ""
    trs: list[str] = []
    opts: list[str] = []
    active_label = f"02:380:06 P{active_pid}"
    for idx, pid in enumerate(planet_ids):
        coords = f"02:38{idx}:06"
        lbl = f"[{coords}] Planet {pid}"
        url = f"indexInternal.es?action=internalEconomy&amp;newPlanet={pid}&amp;sid={sid}"
        if pid == active_pid:
            active_label = f"{coords} Planet {pid}"
        trs.append(f'<tr style="cursor:pointer;"><td onclick="location.href=\'{url}\';">{lbl}</td></tr>')
        sel = ' selected="selected"' if pid == active_pid else ""
        opts.append(f'<option value="{url}"{sel}>{lbl}</option>')
    return (
        '<table cellpadding="0" cellspacing="0" '
        "onmouseover=\"document.getElementById('planet-chooser').style.display='block';\" "
        "onmouseout=\"document.getElementById('planet-chooser').style.display='none';\">"
        f'<tbody><tr><td><div class="ecoshadow chat_background"> {active_label} </div></td></tr>'
        '<tr><td><div style="position:relative;">'
        '<div id="planet-chooser" class="ecoshadow" style="position:absolute;z-index:99;display:none;">'
        f"<table><tbody>{''.join(trs)}</tbody></table></div></div></td></tr></tbody></table>"
        '<div style="display:none;"><form name="fselect" style="display:inline">'
        f'<select name="planet" onchange="location.href=this.options[this.selectedIndex].value;">{"".join(opts)}</select>'
        "</form></div>"
    )


_EMPTY_NOV23_STOCK_INNER = (
    "<center>"
    '<div style="width: 400px;"><div>multi production stock <span>Capacity 0/10</span></div>'
    "<div>no multi productions available</div></div>"
    '<div style="width: 400px;"><div>alien bonus stock <span>Capacity 0/10</span></div>'
    "<div>no alien bonus items in inventory</div></div>"
    "</center>"
)

_POPULATED_STOCK_INNER = (
    "<center>"
    '<div style="width: 480px;">'
    "<div>multi production stock <span>Capacity 2/10</span></div>"
    "<div><table><tbody>"
    "<tr>"
    "<td>5x Multi-Production (24 hours)</td>"
    "<td>Expires in 2d 04:00:00</td>"
    '<td><a href="indexInternal.es?action=internalEconomy&amp;useMulti=1&amp;sid=SECRET_SID_1&amp;key=SECRET_KEY_1">Activate</a></td>'
    "</tr>"
    "<tr>"
    "<td>2x 3x Multi-Production (12 hours)</td>"
    "<td>Converted: 05:30:00 remaining</td>"
    '<td><button type="button" onclick="activateMulti(2, \'token=SECRET_TOK_2\')">Activate</button></td>'
    "</tr>"
    "</tbody></table></div>"
    "</div>"
    '<div style="width: 480px;">'
    "<div>alien bonus stock <span>Capacity 10/10</span></div>"
    "<div><table><tbody>"
    "<tr>"
    "<td>3x +30% Alien Spice Bonus (48h)</td>"
    "<td>active for 1d 12:00:00</td>"
    '<td><button type="button" disabled="disabled">max</button></td>'
    "</tr>"
    "<tr>"
    "<td>1x +10% Research Bonus (24h)</td>"
    "<td>remaining 18:10:05</td>"
    '<td><a href="indexInternal.es?action=internalEconomy&amp;useAlien=9&amp;sid=SECRET_SID_3&amp;auth=SECRET_AUTH_3">Activate</a></td>'
    "</tr>"
    "</tbody></table></div>"
    "</div>"
    "</center>"
)


def _render_economy_page(
    *,
    active_pid: int = 12472,
    planet_ids: tuple[int, ...] = (12472, 12476),
    tab_present: bool = True,
    tab_visible: bool = True,
    tab_active: bool = False,
    collapsed: bool = True,
    loading: bool = False,
    inner_html: str = _EMPTY_NOV23_STOCK_INNER,
    eco_sid: str = "SECRET_ECO_SID_999",
    prod_left: object = None,
    event_left: object = None,
) -> str:
    switcher = _render_live_retro_planet_chooser(active_pid, planet_ids, sid=eco_sid)
    pl_js = "null" if prod_left is None else str(prod_left)
    ev_js = "null" if event_left is None else str(event_left)
    btn_cls = "menu__item is-active" if tab_active else "menu__item"
    btn_style = "" if tab_visible else ' style="display:none;"'
    tab_btn = (
        f'<button class="{btn_cls}" data-targetid="setting-multi" data-uid="4"{btn_style}>Bonus Inventory</button>'
        if tab_present
        else ""
    )
    panel_style = "display: block; max-height: 0px;" if collapsed else "display: block;"
    panel_cls = "menu-panel" if collapsed else "menu-panel is-open is-visible"
    body_html = "<div>Loading inventory ...</div>" if loading else inner_html
    return (
        "<html><head><title>Industry</title></head><body>"
        f"{switcher}"
        "<script>window.SI_TPL=window.SI_TPL||{};"
        f'SI_TPL.ecoOverview={{globalTime:60,sid:"{eco_sid}",prodLeft:{pl_js},eventLeft:{ev_js}}};</script>'
        '<nav class="ecoshadow rows-1" data-odd="" id="spaceinvasion-menu">'
        f'<button class="menu__item is-active" data-targetid="setting-settings" data-uid="1">Production Settings</button>'
        f"{tab_btn}</nav>"
        f'<form id="ress" action="indexInternal.es?action=internalEconomy&amp;sid={eco_sid}" method="POST">'
        '<select name="resource1"><option selected="selected" value="100">100%</option></select>'
        '<input type="submit" value="Calculate"/></form>'
        f'<div class="{panel_cls}" id="setting-multi" style="{panel_style}">{body_html}</div>'
        "</body></html>"
    )


class _TrackingLock:
    def __init__(self) -> None:
        self.acquire_count = 0
        self.release_count = 0

    def __enter__(self) -> _TrackingLock:
        self.acquire_count += 1
        return self

    def __exit__(self, *_args: object) -> None:
        self.release_count += 1


class _FakeClockController:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now

    def sleep(self, sec: float) -> None:
        self.sleeps.append(sec)
        self.now += max(0.0, float(sec))


@dataclass(frozen=True)
class _FrameRef:
    frame_id: str

    def get_attribute(self, name: str) -> str:
        return self.frame_id if name in ("id", "name") else ""


class _InventoryElement:
    def __init__(self, driver: _InventoryDriver, frame: str, tag: Tag) -> None:
        self._driver = driver
        self._frame = frame
        self._tag = tag
        self.text = " ".join(tag.get_text(" ", strip=True).split())

    def get_attribute(self, name: str) -> str | None:
        val = self._tag.get(name)
        if val is None:
            return None
        return " ".join(str(x) for x in val) if isinstance(val, list) else str(val)

    def is_displayed(self) -> bool:
        style = str(self._tag.get("style") or "").replace(" ", "").lower()
        return "display:none" not in style

    def is_enabled(self) -> bool:
        return not self._tag.has_attr("disabled")

    def is_selected(self) -> bool:
        return self._tag.has_attr("selected")

    def clear(self) -> None:
        return None

    def send_keys(self, _value: str) -> None:
        return None

    def find_element(self, by: str, value: str) -> _InventoryElement:
        hits = self.find_elements(by, value)
        if not hits:
            raise NoSuchElementException(f"Element not found: {by}={value}")
        return hits[0]

    def find_elements(self, by: str, value: str) -> list[_InventoryElement]:
        tags = self._tag.select(value) if by == By.CSS_SELECTOR else self._tag.find_all(value)
        return [_InventoryElement(self._driver, self._frame, t) for t in tags if isinstance(t, Tag)]

    def click(self) -> None:
        if self._tag.find_parent(id="setting-multi") is not None:
            raise AssertionError(f"FORBIDDEN activation/use click inside #setting-multi: {self.text!r}")
        if self._frame == "F_Navi":
            href = str(self._tag.get("href") or "")
            m_act = re.search(r"action=([^&]+)", href)
            act = m_act.group(1) if m_act else self.text
            self._driver.native_clicks.append(("F_Navi", act))
            if act == "internalEconomy":
                self._driver.load_economy_initial()
                return
            raise AssertionError(f"Unexpected F_Navi click: {act}")
        if self._frame == "F_Hauptframe":
            tid = str(self._tag.get("data-targetid") or "")
            if self._tag.name == "button" and tid == "setting-multi":
                self._driver.native_clicks.append(("F_Hauptframe", "setting-multi"))
                self._driver.tab_clicked = True
                return
            target_str = str(self._tag.get("onclick") or self._tag.get("value") or "")
            if not target_str and self._tag.name == "tr":
                td = self._tag.find("td")
                if isinstance(td, Tag):
                    target_str = str(td.get("onclick") or "")
            m_np = re.search(r"newPlanet=(\d+)", target_str)
            if m_np:
                pid = int(m_np.group(1))
                self._driver.native_clicks.append(("F_Hauptframe", f"planet-chooser:{pid}"))
                self._driver.active_planet_id = pid
                self._driver.refresh_main_html()
                return
        raise AssertionError(f"Unexpected click in {self._frame}: {self._tag.name} {self.text!r}")


class _SwitchTo:
    def __init__(self, driver: _InventoryDriver) -> None:
        self._driver = driver

    def default_content(self) -> None:
        self._driver.current_frame = ""

    def frame(self, ref: object) -> None:
        self._driver.current_frame = ref.frame_id if isinstance(ref, _FrameRef) else str(ref or "")


class _InventoryDriver:
    """Hermetic Selenium-compatible driver for `inventory_inspect` lifecycle tests."""

    def __init__(
        self,
        *,
        include_navi_economy: bool = True,
        include_tab_btn: bool = True,
        tab_visible: bool = True,
        planet_ids: tuple[int, ...] = (12472, 12476),
        loaded_after_polls: int = 1,
        stay_loading: bool = False,
        loaded_inner_html: str = _POPULATED_STOCK_INNER,
        prod_left: object = 43200,
        event_left: object = 86400,
    ) -> None:
        self.include_navi_economy = include_navi_economy
        self.include_tab_btn = include_tab_btn
        self.tab_visible = tab_visible
        self.planet_ids = planet_ids
        self.active_planet_id = planet_ids[0] if planet_ids else 12472
        self.loaded_after_polls = loaded_after_polls
        self.stay_loading = stay_loading
        self.loaded_inner_html = loaded_inner_html
        self.prod_left = prod_left
        self.event_left = event_left
        self.tab_clicked = False
        self.post_click_polls = 0
        self.native_clicks: list[tuple[str, str]] = []
        self.current_window_handle = "win-main"
        self.window_handles = ["win-main"]
        self.current_frame = ""
        self.switch_to = _SwitchTo(self)
        navi_econ = (
            '<a href="indexInternal.es?action=internalEconomy&amp;sid=DRIVER_SID">Industry</a>'
            if include_navi_economy
            else ""
        )
        self.frames: dict[str, dict[str, str]] = {
            "F_Navi": {
                "url": "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalNavi",
                "html": (
                    "<html><body>"
                    '<a href="indexInternal.es?action=internalHome&amp;sid=DRIVER_SID">Command central</a>'
                    f"{navi_econ}"
                    "</body></html>"
                ),
            },
            "F_Hauptframe": {
                "url": "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome&sid=DRIVER_SID",
                "html": f"<html><body>{_render_live_retro_planet_chooser(self.active_planet_id, self.planet_ids)}</body></html>",
            },
        }

    def load_economy_initial(self) -> None:
        self.tab_clicked = False
        self.post_click_polls = 0
        self.frames["F_Hauptframe"]["url"] = (
            "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalEconomy&sid=DRIVER_SID"
        )
        self.refresh_main_html()

    def refresh_main_html(self) -> None:
        is_ready = self.tab_clicked and not self.stay_loading and self.post_click_polls >= self.loaded_after_polls
        loading_now = self.tab_clicked and not is_ready
        self.frames["F_Hauptframe"]["html"] = _render_economy_page(
            active_pid=self.active_planet_id,
            planet_ids=self.planet_ids,
            tab_present=self.include_tab_btn,
            tab_visible=self.tab_visible,
            tab_active=is_ready,
            collapsed=not is_ready,
            loading=loading_now,
            inner_html=self.loaded_inner_html if is_ready else _EMPTY_NOV23_STOCK_INNER,
            prod_left=self.prod_left,
            event_left=self.event_left,
        )

    @property
    def current_url(self) -> str:
        if not self.current_frame:
            return "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalMain"
        return self.frames[self.current_frame]["url"]

    @property
    def page_source(self) -> str:
        if self.current_frame == "F_Hauptframe" and self.tab_clicked:
            self.post_click_polls += 1
            self.refresh_main_html()
        if not self.current_frame:
            return (
                "<html><frameset>"
                '<frame id="F_Navi" name="F_Navi"/>'
                '<frame id="F_Hauptframe" name="F_Hauptframe"/>'
                "</frameset></html>"
            )
        return self.frames[self.current_frame]["html"]

    def execute_script(self, script: str, *_args: object) -> object:
        if "location.href = arguments[0]" in script:
            raise AssertionError("inventory_inspect must never inject location.href URLs")
        if "return {" in script and "document.readyState" in script and self.current_frame in self.frames:
            return {"ready": "complete", "href": self.frames[self.current_frame]["url"], "token": None}
        if "frameElement" in script:
            if not self.current_frame:
                return []
            keys = list(self.frames.keys())
            return [{"id": self.current_frame, "name": self.current_frame, "index": keys.index(self.current_frame)}]
        if "return document.readyState;" in script:
            return "complete"
        if "location.href" in script and self.current_frame in self.frames:
            return self.frames[self.current_frame]["url"]
        return None

    def find_elements(self, by: str, value: str) -> list[_InventoryElement]:
        if not self.current_frame:
            if by in (By.ID, By.NAME) and value in self.frames:
                return [_FrameRef(value)]  # type: ignore[list-item]
            if by == By.CSS_SELECTOR:
                for fn in self.frames:
                    if fn in value:
                        return [_FrameRef(fn)]  # type: ignore[list-item]
            return []
        soup = BeautifulSoup(self.frames[self.current_frame]["html"], "html.parser")
        if by == By.CSS_SELECTOR:
            tags = soup.select(value)
        elif by == By.TAG_NAME:
            tags = soup.find_all(value)
        else:
            tags = []
        return [_InventoryElement(self, self.current_frame, t) for t in tags if isinstance(t, Tag)]

    def find_element(self, by: str, value: str) -> _InventoryElement:
        hits = self.find_elements(by, value)
        if not hits:
            raise NoSuchElementException(f"Missing element in {self.current_frame}: {by}={value}")
        return hits[0]

    def quit(self) -> None:
        return None


@dataclass
class _CountingClientFactory:
    client: object | None
    calls: int = 0

    def __call__(self, _priority: str = "interactive") -> object:
        self.calls += 1
        assert self.client is not None
        return self.client


@contextmanager
def _open_bridge(
    pg_dsn: str,
    *,
    client: object | None,
    limiter: PageViewLimiter,
    bot_control: dict[str, object] | None = None,
    last_state: GameState | None = None,
) -> Iterator[tuple[ModularGameApiBridge, _CountingClientFactory]]:
    factory = _CountingClientFactory(client)
    br = ModularGameApiBridge(
        db_url=pg_dsn,
        log_dir=None,
        page_limiter=limiter,
        client_factory=factory,  # type: ignore[arg-type]
    )
    try:
        br.ctx.bot_control.update(dict(bot_control or {"paused": False, "captcha_blocked": False}))
        br.ctx.last_state = last_state
        yield br, factory
    finally:
        br.close()


def _sample_state(*, universe_id: int = 31, fleet_alerts: tuple[FleetAlert, ...] = ()) -> GameState:
    planet = PlanetState(
        planet_id=12472,
        name="Home",
        coords="02:380:06",
        planet_type="planet",
        temperature=20,
        fields_used=10,
        fields_max=200,
        resources=Resources(pig_iron=1000, metal=500, kryptonite=300, spice=100),
        storage=Resources(pig_iron=100_000, metal=100_000, kryptonite=100_000, spice=100_000),
        energy=EnergyBalance(produced=100, used=50),
    )
    return GameState(
        universe_id=universe_id,
        user_id=100,
        nickname="tester",
        timestamp=time.time(),
        planets=(planet,),
        active_planet_id=12472,
        fleet_alerts=fleet_alerts,
    )


def test_parse_bonus_inventory_empty_nov23_capture_and_redaction() -> None:
    html = _render_economy_page(
        tab_active=False,
        collapsed=True,
        inner_html=_EMPTY_NOV23_STOCK_INNER,
        eco_sid="SECRET_ECO_99",
        prod_left=None,
        event_left=None,
    )
    parsed = parse_bonus_inventory_panel(html)
    assert parsed.has_panel is True
    assert parsed.is_collapsed is True
    assert parsed.is_loading is False
    assert parsed.tab_active is False
    assert parsed.eco_overview.found is True
    assert parsed.eco_overview.global_time == 60
    assert parsed.eco_overview.prod_left is None
    assert parsed.eco_overview.event_left is None
    assert "SECRET_ECO_99" not in parsed.eco_overview.raw_redacted_js
    assert 'sid:"REDACTED"' in parsed.eco_overview.raw_redacted_js
    assert parsed.multi_production_stock.capacity_used == 0
    assert parsed.multi_production_stock.capacity_max == 10
    assert "no multi productions available" in parsed.multi_production_stock.empty_text
    assert parsed.alien_bonus_stock.capacity_used == 0
    assert parsed.alien_bonus_stock.capacity_max == 10
    assert "no alien bonus items in inventory" in parsed.alien_bonus_stock.empty_text
    assert parsed.rows == ()
    assert parse_eco_overview_timers("<html><body>plain</body></html>").found is False


def test_parse_bonus_inventory_populated_multi_and_alien_bonus_rows() -> None:
    html = _render_economy_page(
        tab_active=True,
        collapsed=False,
        inner_html=_POPULATED_STOCK_INNER,
        eco_sid="SECRET_ECO_POP",
        prod_left=43200,
        event_left=86400,
    )
    parsed = parse_bonus_inventory_panel(html)
    assert parsed.has_panel is True
    assert parsed.is_collapsed is False
    assert parsed.tab_active is True
    assert parsed.eco_overview.prod_left == 43200
    assert parsed.eco_overview.event_left == 86400
    assert "SECRET_ECO_POP" not in parsed.eco_overview.raw_redacted_js
    assert parsed.multi_production_stock.capacity_used == 2
    assert parsed.multi_production_stock.capacity_max == 10
    assert parsed.alien_bonus_stock.capacity_used == 10
    assert parsed.alien_bonus_stock.capacity_max == 10
    assert len(parsed.multi_production_stock.rows) == 2
    assert len(parsed.alien_bonus_stock.rows) == 2
    assert len(parsed.rows) == 4

    r0, r1 = parsed.multi_production_stock.rows
    assert r0.kind == "multi_production"
    assert r0.factor == 5.0 and r0.quantity == 1 and r0.hours == 24.0
    assert (
        r0.control_text == "Activate"
        and "SECRET_SID_1" not in r0.control_target
        and "SECRET_KEY_1" not in r0.control_target
    )
    assert "2d 04:00:00" in r0.timer_text
    assert r1.factor == 3.0 and r1.quantity == 2 and r1.hours == 12.0
    assert "SECRET_TOK_2" not in r1.control_target

    a0, a1 = parsed.alien_bonus_stock.rows
    assert a0.kind == "alien_bonus"
    assert a0.percent == 30 and a0.quantity == 3 and a0.hours == 48.0 and a0.at_max is True
    assert a1.percent == 10 and a1.quantity == 1 and a1.hours == 24.0 and a1.at_max is False
    assert "SECRET_SID_3" not in a1.control_target and "SECRET_AUTH_3" not in a1.control_target


def test_inventory_inspect_happy_path_live_planet_chooser_and_populated_rows(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_clk = _FakeClockController(100.0)
    monkeypatch.setattr(client_pkg, "time", fake_clk)
    registry = build_command_registry()
    spec = registry.get("inventory_inspect")
    assert spec is not None and spec.needs_browser is True and spec.mutates is False

    driver = _InventoryDriver(loaded_after_polls=2)
    lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
    client = GameBrowserClient(driver, page_limiter=lim, detach_on_close=True)  # type: ignore[arg-type]

    with _open_bridge(pg_dsn, client=client, limiter=lim, last_state=_sample_state()) as (br, factory):
        res = registry.dispatch(br._facade, {"command": "inventory_inspect"}, browser_lock=_TrackingLock())
        assert factory.calls == 1
        assert driver.native_clicks == [
            ("F_Navi", "internalEconomy"),
            ("F_Hauptframe", "setting-multi"),
            ("F_Navi", "internalEconomy"),
            ("F_Hauptframe", "planet-chooser:12476"),
            ("F_Hauptframe", "planet-chooser:12472"),
        ]
        assert lim.views_last_60s() == 4
        assert fake_clk.sleeps == [0.05]
        assert res["ok"] is True and res["critical_alert"] is False and res["warning"] == ""
        assert res["cleanup_ok"] is True and res["cleanup_method"] == "frame_reload"
        assert res["planet_switch_verified"] is True and driver.active_planet_id == 12472
        assert res["eco_overview"]["prod_left"] == 43200  # type: ignore[index]
        assert res["eco_overview"]["event_left"] == 86400  # type: ignore[index]
        assert len(res["rows"]) == 4  # type: ignore[arg-type]
        assert int(res["redacted_count"]) >= 1  # type: ignore[arg-type]
        for secret in ("SECRET_SID_1", "SECRET_KEY_1", "SECRET_AUTH_3", "SECRET_ECO_SID_999", "DRIVER_SID"):
            assert secret not in str(res["panel_html"])
            assert secret not in str(res["panel_text"])
            assert secret not in str(res["raw_redacted_html"])
        assert res["action_recorded"] is True and res["notification_id"] is not None
        assert br.ctx.db is not None
        acts = run_pg_query(
            br.ctx.db,
            "SELECT kind, source, command, executed, dry_run, details_json FROM action_history WHERE kind = 'INVENTORY_INSPECT'",
        )
        assert len(acts) == 1
        assert acts[0]["source"] == "operator" and acts[0]["command"] == "inventory_inspect"
        assert int(acts[0]["executed"]) == 1 and int(acts[0]["dry_run"]) == 0
        notifs = br.ctx.db.get_notifications(limit=10)
        assert any(n["category"] == "inventory_inspect" and n["severity"] == "info" for n in notifs)


def test_inventory_inspect_timeout_missing_tab_and_missing_navi(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_clk = _FakeClockController(500.0)
    monkeypatch.setattr(client_pkg, "time", fake_clk)
    registry = build_command_registry()

    # 1) #setting-multi stays loading until 10s timeout -> 504 + finally cleanup & DB telemetry.
    drv_to = _InventoryDriver(stay_loading=True)
    lim_to = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_to = GameBrowserClient(drv_to, page_limiter=lim_to, detach_on_close=True)  # type: ignore[arg-type]
    with _open_bridge(pg_dsn, client=cli_to, limiter=lim_to, last_state=_sample_state()) as (br_to, _f_to):
        with pytest.raises(ApiRequestError) as err_to:
            registry.dispatch(br_to._facade, {"command": "inventory_inspect"}, browser_lock=_TrackingLock())
        assert err_to.value.status_code == 504 and err_to.value.error_code == "inventory_load_timeout"
        assert pytest.approx(fake_clk.now - 500.0, abs=0.2) == 10.0
        assert drv_to.native_clicks[:2] == [("F_Navi", "internalEconomy"), ("F_Hauptframe", "setting-multi")]
        assert br_to.ctx.db is not None
        acts = run_pg_query(br_to.ctx.db, "SELECT kind FROM action_history WHERE kind = 'INVENTORY_INSPECT'")
        assert len(acts) == 1
        notifs = br_to.ctx.db.get_notifications(limit=10)
        assert any(n["category"] == "inventory_inspect" and n["severity"] == "error" for n in notifs)

    # 2) Hidden Bonus Inventory tab fails cleanly without extra clicks, and still runs cleanup + DB log.
    drv_miss = _InventoryDriver(tab_visible=False)
    lim_miss = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_miss = GameBrowserClient(drv_miss, page_limiter=lim_miss, detach_on_close=True)  # type: ignore[arg-type]
    with _open_bridge(pg_dsn, client=cli_miss, limiter=lim_miss, last_state=_sample_state()) as (br_m, _f_m):
        with pytest.raises(ApiRequestError) as err_m:
            registry.dispatch(br_m._facade, {"command": "inventory_inspect"}, browser_lock=_TrackingLock())
        assert err_m.value.error_code == "inventory_tab_not_found"
        assert all(c[1] != "setting-multi" for c in drv_miss.native_clicks)
        assert br_m.ctx.db is not None
        assert len(run_pg_query(br_m.ctx.db, "SELECT kind FROM action_history WHERE kind = 'INVENTORY_INSPECT'")) == 2

    # 3) Missing internalEconomy F_Navi link stops cleanly before panel open (0 new INVENTORY_INSPECT rows).
    drv_nav = _InventoryDriver(include_navi_economy=False)
    lim_nav = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_nav = GameBrowserClient(drv_nav, page_limiter=lim_nav, detach_on_close=True)  # type: ignore[arg-type]
    with _open_bridge(pg_dsn, client=cli_nav, limiter=lim_nav, last_state=_sample_state()) as (br_n, _f_n):
        with pytest.raises(ApiRequestError) as err_n:
            registry.dispatch(br_n._facade, {"command": "inventory_inspect"}, browser_lock=_TrackingLock())
        assert err_n.value.error_code == "economy_menu_link_not_found"
        assert br_n.ctx.db is not None
        assert len(run_pg_query(br_n.ctx.db, "SELECT kind FROM action_history WHERE kind = 'INVENTORY_INSPECT'")) == 2


def test_inventory_inspect_post_tab_error_and_unverified_switch_loud_critical(
    pg_dsn: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry = build_command_registry()

    # Case A: Clean read but only 1 planet in chooser -> planet_switch_verified=False -> ok=False + CRITICAL!
    drv_unv = _InventoryDriver(planet_ids=(12472,))
    lim_unv = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_unv = GameBrowserClient(drv_unv, page_limiter=lim_unv, detach_on_close=True)  # type: ignore[arg-type]
    with caplog.at_level(logging.CRITICAL):
        with _open_bridge(pg_dsn, client=cli_unv, limiter=lim_unv, last_state=_sample_state()) as (br_u, _f_u):
            res = registry.dispatch(br_u._facade, {"command": "inventory_inspect"}, browser_lock=_TrackingLock())
            assert res["ok"] is False and res["critical_alert"] is True
            assert res["planet_switch_verified"] is False
            assert "CRITICAL:" in str(res["warning"]) and "CRITICAL:" in str(res["message"])
            assert br_u.ctx.db is not None
            notifs = br_u.ctx.db.get_notifications(limit=10)
            assert any(
                n["category"] == "inventory_inspect" and n["severity"] == "error" and "CRITICAL:" in n["message"]
                for n in notifs
            )
    assert any("CRITICAL:" in rec.message for rec in caplog.records)

    # Case B: Post-tab click browser TimeoutException -> finally still cleans up & logs CRITICAL + raw HTML.
    class _PostTabCrashClient:
        def __init__(self, inner: GameBrowserClient) -> None:
            self._inner = inner
            self.driver = None
            self.main_window_handle = "win-main"

        def __enter__(self) -> _PostTabCrashClient:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def navigate_menu(self, action: str, *, priority: str = "normal") -> str:
            return self._inner.navigate_menu(action, priority=priority)

        def open_economy_bonus_inventory_tab(self, *, timeout_seconds: float = 10.0) -> str:
            raise TimeoutException(f"simulated post-tab wait failure ({timeout_seconds}s)")

        def cleanup_economy_inventory_page(self, *, preferred_planet_id: int | None = None) -> object:
            return self._inner.cleanup_economy_inventory_page(preferred_planet_id=preferred_planet_id)

    drv_crash = _InventoryDriver(planet_ids=(12472, 12476))
    lim_crash = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_crash = _PostTabCrashClient(GameBrowserClient(drv_crash, page_limiter=lim_crash, detach_on_close=True))  # type: ignore[arg-type]
    with _open_bridge(pg_dsn, client=cli_crash, limiter=lim_crash, last_state=_sample_state()) as (br_c, _f_c):
        with pytest.raises(TimeoutException):
            registry.dispatch(br_c._facade, {"command": "inventory_inspect"}, browser_lock=_TrackingLock())
        assert ("F_Hauptframe", "planet-chooser:12476") in drv_crash.native_clicks
        assert br_c.ctx.db is not None
        acts = run_pg_query(
            br_c.ctx.db,
            "SELECT id, kind, details_json FROM action_history WHERE kind = 'INVENTORY_INSPECT' ORDER BY id ASC",
        )
        assert len(acts) == 2
        assert "setting-multi" in str(acts[-1]["details_json"])
        assert "TimeoutException" in str(acts[-1]["details_json"])
        notifs = br_c.ctx.db.get_notifications(limit=10)
        assert any(
            n["category"] == "inventory_inspect" and n["severity"] == "error" and "CRITICAL:" in n["message"]
            for n in notifs
        )


def test_inventory_inspect_yields_to_gates_pause_hostile_and_mismatch_zero_calls(pg_dsn: str) -> None:
    registry = build_command_registry()
    cases: list[tuple[dict[str, object], GameState | None, type[BaseException], str | None]] = [
        ({"paused": True}, None, ApiRequestError, "automation_paused"),
        ({"captcha_blocked": True}, None, AntiBotChallengeError, None),
        ({"login_blocked": True, "login_message": "Sign in required"}, None, SpaceInvasionAuthError, None),
        (
            {"paused": False},
            _sample_state(
                fleet_alerts=(
                    FleetAlert(
                        mission="ATTACK",
                        hostile=True,
                        summary="Hostile attack",
                        target_coords="02:380:12",
                        remaining_seconds=300.0,
                    ),
                )
            ),
            ApiRequestError,
            "hostile_alert_active",
        ),
    ]
    for bc, st, exc_cls, expected_code in cases:
        drv = _InventoryDriver()
        lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
        cli = GameBrowserClient(drv, page_limiter=lim, detach_on_close=True)  # type: ignore[arg-type]
        with _open_bridge(pg_dsn, client=cli, limiter=lim, bot_control=bc, last_state=st) as (br, factory):
            with pytest.raises(exc_cls) as err:
                registry.dispatch(br._facade, {"command": "inventory_inspect"}, browser_lock=_TrackingLock())
            if expected_code is not None and isinstance(err.value, ApiRequestError):
                assert err.value.error_code == expected_code
            assert factory.calls == 0
            assert drv.native_clicks == []
            assert lim.views_last_60s() == 0
            assert br.ctx.db is not None
            assert run_pg_query(br.ctx.db, "SELECT kind FROM action_history WHERE kind = 'INVENTORY_INSPECT'") == []

    lim_mm = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_mm = GameBrowserClient(_InventoryDriver(), page_limiter=lim_mm, detach_on_close=True)  # type: ignore[arg-type]
    with _open_bridge(pg_dsn, client=cli_mm, limiter=lim_mm) as (br_mm, factory_mm):
        br_mm.state_cache.record_state(_sample_state(universe_id=31), fetched_home=True)
        with pytest.raises(UniverseMismatchError):
            br_mm.state_cache.record_state(_sample_state(universe_id=99), fetched_home=True)
        with pytest.raises(UniverseMismatchError):
            br_mm.handle_command({"command": "inventory_inspect"})
        assert factory_mm.calls == 0
