"""Tests for guarded operator ``inventory_activate`` command and Nov 28 live DOM parser fixes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import logging
import re
import time

from bs4 import BeautifulSoup, Tag
import pytest
from selenium.common.exceptions import NoAlertPresentException, NoSuchElementException
from selenium.webdriver.common.by import By

from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, Resources
from backend.parsing import parse_bonus_inventory_panel
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import ModularGameApiBridge
from backend.runtime.bridge.universe_guard import UniverseMismatchError
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, PageViewLimiter
from tests.pg_harness import run_pg_query

_LIVE_28NOV_SETTING_MULTI_HTML = """
<div class="menu-panel is-visible" id="setting-multi" style="display: block; max-height: none;">
<center>
<div class="ecoshadow chat_background">
  <div class="forceShadow ecoshadow"> multi production stock <span> Capacity 1/10 </span></div>
  <div class="noshadow" style="width:700px;"><table><tbody><tr>
    <td style="width: 300px" valign="top"><table cellpadding="3" cellspacing="0" style="width:100%;"><tbody>
      <tr><td colspan="4"><table style="width: 100%;"><tbody><tr><td> Normal Multi Production </td><td align="right"></td></tr></tbody></table></td></tr>
      <tr><td align="center" class="rahmen" style="font-weight:bolder;">Amount</td><td align="center" class="rahmen" style="font-weight:bolder;">factor</td><td align="center" class="rahmen" style="font-weight:bolder;">Duration</td><td class="rahmen"></td></tr>
      <tr class="nachricht hover-gray"><td align="center" class="rahmen" style="width: 50px;"> 1 </td><td align="center" style="width: 50px"> x5 </td><td align="center"> 1 D 00:00:00 </td><td align="center"><input class="form" onclick="location.href='indexInternal.es?sid=LIVE_SID_99&amp;action=internalEconomy&amp;enableProd=195721';" type="button" value="activate"/></td></tr>
    </tbody></table></td>
    <td style="width: 20px;"></td>
    <td style="width: 300px" valign="top"><table cellpadding="3" cellspacing="0" style="width:100%;"><tbody>
      <tr><td colspan="4"><table style="width: 100%;"><tbody><tr><td> Event Multi Production </td><td align="right"></td></tr></tbody></table></td></tr>
      <tr><td align="center" class="rahmen" style="font-weight:bolder;">amount</td><td align="center" class="rahmen" style="font-weight:bolder;">factor</td><td align="center" class="rahmen" style="font-weight:bolder;">Duration</td><td class="rahmen"></td></tr>
      <tr><td align="center" class="nachricht" colspan="4"> no multi productions available </td></tr>
    </tbody></table></td>
  </tr></tbody></table></div>
</div>
<div class="ecoshadow chat_background">
  <div class="forceShadow ecoshadow"> alien bonus stock <span> Capacity 2/10 </span></div>
  <div class="noshadow" style="width:700px;"><table><tbody><tr>
    <td style="width: 300px" valign="top"><table cellpadding="3" cellspacing="0" style="width:100%;"><tbody>
      <tr><td colspan="4"><table style="width: 100%;"><tbody><tr><td> Alien Spice Gain </td><td align="right"></td></tr></tbody></table></td></tr>
      <tr><td align="center" class="rahmen" style="font-weight:bolder;">Amount</td><td align="center" class="rahmen" style="font-weight:bolder;">Bonus</td><td class="rahmen"></td></tr>
      <tr><td align="center" class="nachricht" colspan="3"> no alien bonus items in inventory </td></tr>
    </tbody></table></td>
    <td style="width: 20px;"></td>
    <td style="width: 300px" valign="top"><table cellpadding="3" cellspacing="0" style="width:100%;"><tbody>
      <tr><td colspan="4"><table style="width: 100%;"><tbody><tr><td> Alien Spice Cap </td><td align="right"></td></tr></tbody></table></td></tr>
      <tr><td align="center" class="rahmen" style="font-weight:bolder;">amount</td><td align="center" class="rahmen" style="font-weight:bolder;">Bonus</td><td class="rahmen"></td></tr>
      <tr class="nachricht hover-gray"><td align="center" class="rahmen" style="width: 50px;"> 1 </td><td align="center" style="width: 50px"> +10% </td><td align="center"><input class="form" onclick="location.href='indexInternal.es?sid=LIVE_SID_99&amp;action=internalEconomy&amp;enableAlienBonus=2898';" type="button" value="activate"/></td></tr>
      <tr class="nachricht hover-gray"><td align="center" class="rahmen" style="width: 50px;"> 1 </td><td align="center" style="width: 50px"> +30% </td><td align="center"><input class="form" onclick="location.href='indexInternal.es?sid=LIVE_SID_99&amp;action=internalEconomy&amp;enableAlienBonus=2897';" type="button" value="activate"/></td></tr>
    </tbody></table></td>
  </tr></tbody></table></div>
</div>
</center>
</div>
"""

# Verbatim Bonus Inventory fixture from live ?v=1665 capture (inventory_inspect_29nov_v1665.json).
_LIVE_29NOV_V1665_SETTING_MULTI_HTML = (
    '<script>SI_TPL.ecoOverview={globalTime:32,sid:"REDACTED",prodLeft:null,eventLeft:null};</script>'
    '<div class="menu-panel is-visible" id="setting-multi" style="display: block; max-height: none;"><center>'
    '<div class="ecoshadow chat_background" style="position: relative;padding-top: 30px; margin-top: 30px;'
    'padding-bottom: 20px;">'
    '<div class="forceShadow ecoshadow" style="position:absolute;top:-25px;left:30px;padding:5px 20px;'
    'background:rgba(0,0,0,0.7);font-size:24px;font-weight:800;"> multi production stock '
    '<span style="font-size: 12px; color: #DDD;"> Capacity 1/10 </span></div>'
    '<div class="noshadow" style="width:700px;"><table><tbody><tr>'
    '<td style="width: 300px" valign="top"><table cellpadding="3" cellspacing="0" style="width:100%;"><tbody>'
    '<tr><td colspan="4"><table style="width: 100%;"><tbody>'
    '<tr><td> Normal Multi Production </td><td align="right"></td></tr></tbody></table></td></tr>'
    '<tr><td align="center" class="rahmen" style="font-weight:bolder;">Amount</td>'
    '<td align="center" class="rahmen" style="font-weight:bolder;">factor</td>'
    '<td align="center" class="rahmen" style="font-weight:bolder;">Duration</td><td class="rahmen"></td></tr>'
    '<tr class="nachricht hover-gray"><td align="center" class="rahmen" style="width: 50px;"> 1 </td>'
    '<td align="center" style="width: 50px"> x5 </td><td align="center"> 1 D 00:00:00 </td>'
    '<td align="center"><input class="form" '
    "onclick=\"location.href='indexInternal.es?sid=<redacted>&amp;action=internalEconomy&amp;enableProd=195721';\" "
    'type="button" value="activate"/></td></tr></tbody></table></td>'
    '<td style="width: 20px;"></td>'
    '<td style="width: 300px" valign="top"><table cellpadding="3" cellspacing="0" style="width:100%;"><tbody>'
    '<tr><td colspan="4"><table style="width: 100%;"><tbody>'
    '<tr><td> Event Multi Production </td><td align="right"></td></tr></tbody></table></td></tr>'
    '<tr><td align="center" class="rahmen" style="font-weight:bolder;">amount</td>'
    '<td align="center" class="rahmen" style="font-weight:bolder;">factor</td>'
    '<td align="center" class="rahmen" style="font-weight:bolder;">Duration</td><td class="rahmen"></td></tr>'
    '<tr><td align="center" class="nachricht" colspan="4"> no multi productions available </td></tr>'
    "</tbody></table></td></tr></tbody></table></div></div>"
    '<div class="ecoshadow chat_background" style="position: relative;padding-top: 30px; margin-top: 30px;'
    'padding-bottom: 20px;">'
    '<div class="forceShadow ecoshadow" style="position:absolute;top:-25px;left:30px;padding:5px 20px;'
    'background:rgba(0,0,0,0.7);font-size:24px;font-weight:800;"> alien bonus stock '
    '<span style="font-size: 12px; color: #DDD;"> Capacity 2/10 </span></div>'
    '<div class="noshadow" style="width:700px;"><table><tbody><tr>'
    '<td style="width: 300px" valign="top"><table cellpadding="3" cellspacing="0" style="width:100%;"><tbody>'
    '<tr><td colspan="4"><table style="width: 100%;"><tbody>'
    '<tr><td> Alien Spice Gain </td><td align="right"></td></tr></tbody></table></td></tr>'
    '<tr><td align="center" class="rahmen" style="font-weight:bolder;">Amount</td>'
    '<td align="center" class="rahmen" style="font-weight:bolder;">Bonus</td><td class="rahmen"></td></tr>'
    '<tr><td align="center" class="nachricht" colspan="3"> no alien bonus items in inventory </td></tr>'
    "</tbody></table></td>"
    '<td style="width: 20px;"></td>'
    '<td style="width: 300px" valign="top"><table cellpadding="3" cellspacing="0" style="width:100%;"><tbody>'
    '<tr><td colspan="4"><table style="width: 100%;"><tbody>'
    '<tr><td> Alien Spice Cap </td><td align="right"></td></tr></tbody></table></td></tr>'
    '<tr><td align="center" class="rahmen" style="font-weight:bolder;">amount</td>'
    '<td align="center" class="rahmen" style="font-weight:bolder;">Bonus</td><td class="rahmen"></td></tr>'
    '<tr class="nachricht hover-gray"><td align="center" class="rahmen" style="width: 50px;"> 1 </td>'
    '<td align="center" style="width: 50px"> +10% </td><td align="center"><input class="form" '
    "onclick=\"location.href='indexInternal.es?sid=<redacted>&amp;action=internalEconomy&amp;enableAlienBonus=2898';\" "
    'type="button" value="activate"/></td></tr>'
    '<tr class="nachricht hover-gray"><td align="center" class="rahmen" style="width: 50px;"> 1 </td>'
    '<td align="center" style="width: 50px"> +30% </td><td align="center"><input class="form" '
    "onclick=\"location.href='indexInternal.es?sid=<redacted>&amp;action=internalEconomy&amp;enableAlienBonus=2897';\" "
    'type="button" value="activate"/></td></tr></tbody></table></td></tr></tbody></table></div></div>'
    "<br/></center></div>"
)


def _render_chooser(active_pid: int, planet_ids: tuple[int, ...] = (12476, 12453)) -> str:
    if not planet_ids:
        return ""
    trs: list[str] = []
    opts: list[str] = []
    for idx, pid in enumerate(planet_ids):
        coords = f"02:38{idx}:05"
        url = f"indexInternal.es?action=internalEconomy&amp;sid=DRIVER_SID&amp;newPlanet={pid}"
        trs.append(f'<tr style="cursor:pointer;"><td onclick="location.href=\'{url}\';">[{coords}] P{pid}</td></tr>')
        sel = ' selected="selected"' if pid == active_pid else ""
        opts.append(f'<option value="{url}"{sel}>[{coords}] P{pid}</option>')
    return (
        '<table><tbody><tr><td><div id="planet-chooser">'
        f"<table><tbody>{''.join(trs)}</tbody></table></div></td></tr></tbody></table>"
        '<div style="display:none;"><form name="fselect">'
        f'<select name="planet">{"".join(opts)}</select></form></div>'
    )


def _build_live_economy_html(
    *,
    active_pid: int,
    planet_ids: tuple[int, ...],
    tab_open: bool,
    has_normal_multi: bool,
    has_spice_10: bool,
    has_spice_30: bool,
    prod_left: int | None,
    include_max_row: bool = False,
    include_unsafe_shop_row: bool = False,
) -> str:
    cap_multi = 1 if has_normal_multi else 0
    cap_alien = (1 if has_spice_10 else 0) + (1 if has_spice_30 else 0) + (1 if include_max_row else 0)
    normal_body = (
        '<tr class="nachricht hover-gray"><td>1</td><td>x5</td><td>1 D 00:00:00</td>'
        '<td><input class="form" onclick="location.href=\'indexInternal.es?sid=DRIVER_SID&amp;action=internalEconomy&amp;enableProd=195721\';" type="button" value="activate"/></td></tr>'
        if has_normal_multi
        else '<tr><td colspan="4">no multi productions available</td></tr>'
    )
    cap_rows: list[str] = []
    if has_spice_10:
        cap_rows.append(
            '<tr class="nachricht hover-gray"><td>1</td><td>+10%</td>'
            '<td><input class="form" onclick="location.href=\'indexInternal.es?sid=DRIVER_SID&amp;action=internalEconomy&amp;enableAlienBonus=2898\';" type="button" value="activate"/></td></tr>'
        )
    if has_spice_30:
        cap_rows.append(
            '<tr class="nachricht hover-gray"><td>1</td><td>+30%</td>'
            '<td><input class="form" onclick="location.href=\'indexInternal.es?sid=DRIVER_SID&amp;action=internalEconomy&amp;enableAlienBonus=2897\';" type="button" value="activate"/></td></tr>'
        )
    if include_max_row:
        cap_rows.append(
            '<tr class="nachricht"><td>1</td><td>+50%</td><td><button disabled="disabled">max</button></td></tr>'
        )
    if include_unsafe_shop_row:
        cap_rows.append(
            '<tr class="nachricht"><td>1</td><td>+99%</td>'
            '<td><a href="indexInternal.es?action=internalShop&amp;urplasma=50&amp;sid=DRIVER_SID">activate</a></td></tr>'
        )
    cap_body = "".join(cap_rows) if cap_rows else '<tr><td colspan="3">no alien bonus items in inventory</td></tr>'
    btn_cls = "menu__item is-active" if tab_open else "menu__item"
    panel_style = "display: block;" if tab_open else "display: block; max-height: 0px;"
    pl_js = "null" if prod_left is None else str(prod_left)
    return (
        f"<html><body>{_render_chooser(active_pid, planet_ids)}"
        f'<script>window.SI_TPL=window.SI_TPL||{{}};SI_TPL.ecoOverview={{globalTime:60,sid:"DRIVER_SID",prodLeft:{pl_js},eventLeft:null}};</script>'
        '<nav id="spaceinvasion-menu" class="ecoshadow">'
        f'<button class="{btn_cls}" data-targetid="setting-multi" data-uid="4">Bonus Inventory</button></nav>'
        f'<div id="setting-multi" class="menu-panel" style="{panel_style}"><center>'
        f"<div><div>multi production stock <span>Capacity {cap_multi}/10</span></div>"
        "<div><table><tbody><tr><td><table><tbody>"
        '<tr><td colspan="4"><table><tbody><tr><td>Normal Multi Production</td></tr></tbody></table></td></tr>'
        f"<tr><td>Amount</td><td>factor</td><td>Duration</td><td></td></tr>{normal_body}"
        "</tbody></table></td></tr></tbody></table></div></div>"
        f"<div><div>alien bonus stock <span>Capacity {cap_alien}/10</span></div>"
        "<div><table><tbody><tr><td><table><tbody>"
        '<tr><td colspan="4"><table><tbody><tr><td>Alien Spice Cap</td></tr></tbody></table></td></tr>'
        f"<tr><td>amount</td><td>Bonus</td><td></td></tr>{cap_body}"
        "</tbody></table></td></tr></tbody></table></div></div>"
        "</center></div></body></html>"
    )


class _TrackingLock:
    def __init__(self) -> None:
        self.acquire_count = 0

    def __enter__(self) -> _TrackingLock:
        self.acquire_count += 1
        return self

    def __exit__(self, *_args: object) -> None:
        return None


@dataclass(frozen=True)
class _FrameRef:
    frame_id: str

    def get_attribute(self, name: str) -> str:
        return self.frame_id if name in ("id", "name") else ""


class _FakeAlert:
    def __init__(self, driver: _ActivateDriver, text: str) -> None:
        self._driver = driver
        self.text = text

    def accept(self) -> None:
        self._driver.alert_actions.append(("accept", self.text))
        self._driver.pending_alert_text = None

    def dismiss(self) -> None:
        self._driver.alert_actions.append(("dismiss", self.text))
        self._driver.pending_alert_text = None


class _ActivateElement:
    def __init__(self, driver: _ActivateDriver, frame: str, tag: Tag) -> None:
        self._driver = driver
        self._frame = frame
        self._tag = tag
        self.text = " ".join(tag.get_text(" ", strip=True).split())

    def get_attribute(self, name: str) -> str | None:
        if name == "outerHTML":
            return str(self._tag)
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

    def send_keys(self, _v: str) -> None:
        return None

    def find_element(self, by: str, value: str) -> _ActivateElement:
        hits = self.find_elements(by, value)
        if not hits:
            raise NoSuchElementException(f"Missing {by}={value}")
        return hits[0]

    def find_elements(self, by: str, value: str) -> list[_ActivateElement]:
        tags = self._tag.select(value) if by == By.CSS_SELECTOR else self._tag.find_all(value)
        return [_ActivateElement(self._driver, self._frame, t) for t in tags if isinstance(t, Tag)]

    def click(self) -> None:
        if self._frame == "F_Navi":
            href = str(self._tag.get("href") or "")
            m_act = re.search(r"action=([^&]+)", href)
            act = m_act.group(1) if m_act else self.text
            self._driver.native_clicks.append(("F_Navi", act))
            if act == "internalEconomy":
                self._driver.open_economy()
                return
            raise AssertionError(f"Unexpected Navi click: {act}")
        if self._frame == "F_Hauptframe":
            if self._tag.name == "button" and str(self._tag.get("data-targetid") or "") == "setting-multi":
                self._driver.native_clicks.append(("F_Hauptframe", "setting-multi"))
                self._driver.tab_open = True
                self._driver.refresh_main_html()
                return
            onclick = str(self._tag.get("onclick") or "")
            href = str(self._tag.get("href") or "")
            raw_t = onclick or href
            m_prod = re.search(r"enableProd=(\d+)", raw_t)
            if m_prod:
                self._driver.native_clicks.append(("F_Hauptframe", f"enableProd={m_prod.group(1)}"))
                if self._driver.unsafe_confirm_on_click:
                    self._driver.pending_alert_text = self._driver.unsafe_confirm_on_click
                    return
                self._driver.has_normal_multi = False
                self._driver.prod_left = 86400
                self._driver.tab_open = False
                self._driver.refresh_main_html()
                return
            m_ab = re.search(r"enableAlienBonus=(\d+)", raw_t)
            if m_ab:
                pid_item = m_ab.group(1)
                self._driver.native_clicks.append(("F_Hauptframe", f"enableAlienBonus={pid_item}"))
                if pid_item == "2898":
                    self._driver.has_spice_10 = False
                elif pid_item == "2897":
                    self._driver.has_spice_30 = False
                self._driver.tab_open = False
                self._driver.refresh_main_html()
                return
            td_el = self._tag.find("td") if self._tag.name == "tr" else None
            p_raw = str(
                self._tag.get("onclick") or self._tag.get("value") or (td_el.get("onclick") if td_el else "") or ""
            )
            m_np = re.search(r"newPlanet=(\d+)", p_raw)
            if m_np:
                pid = int(m_np.group(1))
                self._driver.native_clicks.append(("F_Hauptframe", f"planet-chooser:{pid}"))
                self._driver.active_planet_id = pid
                self._driver.refresh_main_html()
                return
        raise AssertionError(f"Unexpected click in {self._frame}: {self._tag.name} {self.text!r}")


class _SwitchTo:
    def __init__(self, driver: _ActivateDriver) -> None:
        self._driver = driver

    @property
    def alert(self) -> _FakeAlert:
        if self._driver.pending_alert_text is None:
            raise NoAlertPresentException("No alert open")
        return _FakeAlert(self._driver, self._driver.pending_alert_text)

    def default_content(self) -> None:
        self._driver.current_frame = ""

    def frame(self, ref: object) -> None:
        self._driver.current_frame = ref.frame_id if isinstance(ref, _FrameRef) else str(ref or "")


class _ActivateDriver:
    def __init__(
        self,
        *,
        include_navi_economy: bool = True,
        planet_ids: tuple[int, ...] = (12476, 12453),
        include_max_row: bool = False,
        include_unsafe_shop_row: bool = False,
        unsafe_confirm_on_click: str | None = None,
    ) -> None:
        self.include_navi_economy = include_navi_economy
        self.planet_ids = planet_ids
        self.active_planet_id = planet_ids[0] if planet_ids else 12476
        self.tab_open = False
        self.has_normal_multi = True
        self.has_spice_10 = True
        self.has_spice_30 = True
        self.prod_left: int | None = None
        self.include_max_row = include_max_row
        self.include_unsafe_shop_row = include_unsafe_shop_row
        self.unsafe_confirm_on_click = unsafe_confirm_on_click
        self.pending_alert_text: str | None = None
        self.alert_actions: list[tuple[str, str]] = []
        self.native_clicks: list[tuple[str, str]] = []
        self.current_window_handle = "win-main"
        self.window_handles = ["win-main"]
        self.current_frame = ""
        self.switch_to = _SwitchTo(self)
        navi_link = (
            '<a href="indexInternal.es?action=internalEconomy&amp;sid=DRIVER_SID">Industry</a>'
            if include_navi_economy
            else ""
        )
        self.frames: dict[str, dict[str, str]] = {
            "F_Navi": {
                "url": "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalNavi",
                "html": f'<html><body><a href="indexInternal.es?action=internalHome&amp;sid=DRIVER_SID">Home</a>{navi_link}</body></html>',
            },
            "F_Hauptframe": {
                "url": "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome&sid=DRIVER_SID",
                "html": f"<html><body>{_render_chooser(self.active_planet_id, self.planet_ids)}</body></html>",
            },
        }

    def open_economy(self) -> None:
        self.tab_open = False
        self.frames["F_Hauptframe"]["url"] = (
            "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalEconomy&sid=DRIVER_SID"
        )
        self.refresh_main_html()

    def refresh_main_html(self) -> None:
        self.frames["F_Hauptframe"]["html"] = _build_live_economy_html(
            active_pid=self.active_planet_id,
            planet_ids=self.planet_ids,
            tab_open=self.tab_open,
            has_normal_multi=self.has_normal_multi,
            has_spice_10=self.has_spice_10,
            has_spice_30=self.has_spice_30,
            prod_left=self.prod_left,
            include_max_row=self.include_max_row,
            include_unsafe_shop_row=self.include_unsafe_shop_row,
        )

    @property
    def current_url(self) -> str:
        if not self.current_frame:
            return "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalMain"
        return self.frames[self.current_frame]["url"]

    @property
    def page_source(self) -> str:
        if not self.current_frame:
            return '<html><frameset><frame id="F_Navi"/><frame id="F_Hauptframe"/></frameset></html>'
        return self.frames[self.current_frame]["html"]

    def execute_script(self, script: str, *_args: object) -> object:
        if "location.href = arguments[0]" in script:
            raise AssertionError("inventory_activate must never inject location.href")
        if "arguments[0].click()" in script:
            raise AssertionError("inventory_activate must never JS-click controls")
        if "return {" in script and "document.readyState" in script and self.current_frame in self.frames:
            return {"ready": "complete", "href": self.frames[self.current_frame]["url"], "token": None}
        if "frameElement" in script:
            keys = list(self.frames.keys())
            return (
                [{"id": self.current_frame, "name": self.current_frame, "index": keys.index(self.current_frame)}]
                if self.current_frame
                else []
            )
        if "document.readyState" in script:
            return "complete"
        if "location.href" in script and self.current_frame in self.frames:
            return self.frames[self.current_frame]["url"]
        return None

    def find_elements(self, by: str, value: str) -> list[_ActivateElement]:
        if not self.current_frame:
            if by in (By.ID, By.NAME) and value in self.frames:
                return [_FrameRef(value)]  # type: ignore[list-item]
            if by == By.CSS_SELECTOR:
                return [_FrameRef(fn) for fn in self.frames if fn in value]  # type: ignore[misc]
            return []
        soup = BeautifulSoup(self.frames[self.current_frame]["html"], "html.parser")
        tags = soup.select(value) if by == By.CSS_SELECTOR else soup.find_all(value) if by == By.TAG_NAME else []
        return [_ActivateElement(self, self.current_frame, t) for t in tags if isinstance(t, Tag)]

    def find_element(self, by: str, value: str) -> _ActivateElement:
        hits = self.find_elements(by, value)
        if not hits:
            raise NoSuchElementException(f"Missing {by}={value}")
        return hits[0]

    def quit(self) -> None:
        return None


@dataclass
class _CountingFactory:
    client: object
    calls: int = 0

    def __call__(self, _p: str = "interactive") -> object:
        self.calls += 1
        return self.client


@contextmanager
def _open_bridge(
    pg_dsn: str,
    *,
    client: object,
    limiter: PageViewLimiter,
    bot_control: dict[str, object] | None = None,
    last_state: GameState | None = None,
) -> Iterator[tuple[ModularGameApiBridge, _CountingFactory]]:
    factory = _CountingFactory(client)
    br = ModularGameApiBridge(db_url=pg_dsn, log_dir=None, page_limiter=limiter, client_factory=factory)  # type: ignore[arg-type]
    try:
        br.ctx.bot_control.update(dict(bot_control or {"paused": False, "captcha_blocked": False}))
        br.ctx.last_state = last_state
        yield br, factory
    finally:
        br.close()


def _sample_state(*, universe_id: int = 31, fleet_alerts: tuple[FleetAlert, ...] = ()) -> GameState:
    planet = PlanetState(
        planet_id=12476,
        name="#PP Planet",
        coords="02:380:12",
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
        active_planet_id=12476,
        fleet_alerts=fleet_alerts,
    )


def test_parse_live_28nov_capture_filters_headers_and_extracts_x5_and_params() -> None:
    parsed = parse_bonus_inventory_panel(_LIVE_28NOV_SETTING_MULTI_HTML)
    assert parsed.has_panel is True
    assert parsed.multi_production_stock.capacity_used == 1
    assert parsed.multi_production_stock.capacity_max == 10
    assert parsed.alien_bonus_stock.capacity_used == 2
    assert parsed.alien_bonus_stock.capacity_max == 10
    assert len(parsed.multi_production_stock.rows) == 1
    assert len(parsed.alien_bonus_stock.rows) == 2
    assert len(parsed.rows) == 3

    mp = parsed.multi_production_stock.rows[0]
    assert mp.subsection == "Normal Multi Production"
    assert mp.quantity == 1 and mp.factor == 5.0 and mp.hours == 24.0
    assert mp.timer_text == "1 D 00:00:00"
    assert mp.control_text == "activate" and mp.action_param == "enableProd=195721"
    assert "LIVE_SID_99" not in mp.control_target

    a0, a1 = parsed.alien_bonus_stock.rows
    assert a0.subsection == "Alien Spice Cap" and a0.quantity == 1 and a0.percent == 10
    assert a0.action_param == "enableAlienBonus=2898"
    assert a1.subsection == "Alien Spice Cap" and a1.quantity == 1 and a1.percent == 30
    assert a1.action_param == "enableAlienBonus=2897"


def test_parse_live_29nov_v1665_capture_fixture_matches_expected_rows() -> None:
    parsed = parse_bonus_inventory_panel(_LIVE_29NOV_V1665_SETTING_MULTI_HTML)
    assert parsed.has_panel is True
    assert parsed.eco_overview.found is True
    assert parsed.eco_overview.global_time == 32
    assert parsed.eco_overview.prod_left is None
    assert parsed.eco_overview.event_left is None
    assert parsed.multi_production_stock.capacity_used == 1
    assert parsed.multi_production_stock.capacity_max == 10
    assert parsed.alien_bonus_stock.capacity_used == 2
    assert parsed.alien_bonus_stock.capacity_max == 10
    assert len(parsed.rows) == 3

    mp, a0, a1 = parsed.rows
    assert mp.kind == "multi_production" and mp.subsection == "Normal Multi Production"
    assert mp.quantity == 1 and mp.factor == 5.0 and mp.hours == 24.0
    assert mp.timer_text == "1 D 00:00:00" and mp.action_param == "enableProd=195721"
    assert not mp.at_max and mp.control_text == "activate"
    assert a0.kind == "alien_bonus" and a0.subsection == "Alien Spice Cap"
    assert a0.quantity == 1 and a0.percent == 10 and a0.action_param == "enableAlienBonus=2898"
    assert a1.kind == "alien_bonus" and a1.subsection == "Alien Spice Cap"
    assert a1.quantity == 1 and a1.percent == 30 and a1.action_param == "enableAlienBonus=2897"


def test_inventory_activate_dry_run_default_and_refusals(pg_dsn: str) -> None:
    registry = build_command_registry()
    spec = registry.get("inventory_activate")
    assert spec is not None and spec.needs_browser is True and spec.mutates is True

    drv = _ActivateDriver(include_max_row=True, include_unsafe_shop_row=True)
    lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli = GameBrowserClient(drv, page_limiter=lim, detach_on_close=True)  # type: ignore[arg-type]

    with _open_bridge(pg_dsn, client=cli, limiter=lim, last_state=_sample_state()) as (br, _factory):
        res = registry.dispatch(
            br._facade,
            {"command": "inventory_activate", "item": "Alien Spice Cap +10%"},
            browser_lock=_TrackingLock(),
        )
        assert res["ok"] is True and res["dry_run"] is True and res["executed"] is False and res["would_click"] is True
        assert res["action_param"] == "enableAlienBonus=2898" and res["count_before"] == 1
        assert drv.native_clicks == [("F_Navi", "internalEconomy"), ("F_Hauptframe", "setting-multi")]
        assert res["action_recorded"] is False

        # Ambiguous match refuses without clicking activate.
        drv.native_clicks.clear()
        with pytest.raises(ApiRequestError) as err_amb:
            registry.dispatch(
                br._facade, {"command": "inventory_activate", "item": "Alien Spice Cap"}, browser_lock=_TrackingLock()
            )
        assert err_amb.value.error_code == "inventory_item_ambiguous" and err_amb.value.status_code == 409
        assert drv.native_clicks == [("F_Navi", "internalEconomy"), ("F_Hauptframe", "setting-multi")]

        # Max/disabled row and unsafe Urplasma/shop row both refuse cleanly.
        with pytest.raises(ApiRequestError) as err_max:
            registry.dispatch(
                br._facade, {"command": "inventory_activate", "item": "+50%"}, browser_lock=_TrackingLock()
            )
        assert err_max.value.error_code == "inventory_item_not_activatable"

        with pytest.raises(ApiRequestError) as err_shop:
            registry.dispatch(
                br._facade, {"command": "inventory_activate", "item": "+99%"}, browser_lock=_TrackingLock()
            )
        assert err_shop.value.error_code == "inventory_unsafe_control"

        with pytest.raises(ApiRequestError) as err_miss:
            registry.dispatch(
                br._facade, {"command": "inventory_activate", "item": "Nonexistent Boost"}, browser_lock=_TrackingLock()
            )
        assert err_miss.value.error_code == "inventory_item_not_found"
        assert br.ctx.db is not None
        assert run_pg_query(br.ctx.db, "SELECT kind FROM action_history WHERE kind = 'INVENTORY_ACTIVATE'") == []


def test_inventory_activate_live_clicks_single_item_and_logs_telemetry(pg_dsn: str) -> None:
    registry = build_command_registry()
    drv = _ActivateDriver()
    lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli = GameBrowserClient(drv, page_limiter=lim, detach_on_close=True)  # type: ignore[arg-type]

    with _open_bridge(pg_dsn, client=cli, limiter=lim, last_state=_sample_state()) as (br, _factory):
        res1 = registry.dispatch(
            br._facade,
            {"command": "inventory_activate", "item": "Normal Multi Production x5", "dry_run": False},
            browser_lock=_TrackingLock(),
        )
        assert drv.native_clicks == [
            ("F_Navi", "internalEconomy"),
            ("F_Hauptframe", "setting-multi"),
            ("F_Hauptframe", "enableProd=195721"),
            ("F_Hauptframe", "setting-multi"),
            ("F_Navi", "internalEconomy"),
            ("F_Hauptframe", "planet-chooser:12453"),
            ("F_Hauptframe", "planet-chooser:12476"),
        ]
        assert res1["ok"] is True and res1["executed"] is True and res1["dry_run"] is False
        assert res1["consumed_or_decremented"] is True and res1["timer_started"] is True
        assert res1["activated_or_changed"] is True
        assert res1["count_before"] == 1 and res1["count_after"] == 0
        assert res1["eco_overview_before"]["prod_left"] is None  # type: ignore[index]
        assert res1["eco_overview_after"]["prod_left"] == 86400  # type: ignore[index]
        assert res1["cleanup_ok"] is True and res1["planet_switch_verified"] is True
        assert res1["critical_alert"] is False and res1["warning"] == ""
        assert "DRIVER_SID" not in str(res1["raw_redacted_html"])
        assert drv.has_normal_multi is False and drv.has_spice_10 is True and drv.has_spice_30 is True

        drv.native_clicks.clear()
        res2 = registry.dispatch(
            br._facade,
            {"command": "inventory_activate", "item": "enableAlienBonus=2898", "dry_run": False},
            browser_lock=_TrackingLock(),
        )
        assert res2["ok"] is True and res2["consumed_or_decremented"] is True and res2["count_after"] == 0
        assert drv.has_spice_10 is False and drv.has_spice_30 is True
        assert br.ctx.db is not None
        acts = run_pg_query(
            br.ctx.db,
            "SELECT kind, source, command, executed, dry_run FROM action_history WHERE kind = 'INVENTORY_ACTIVATE'",
        )
        assert len(acts) == 2 and all(a["source"] == "operator" and int(a["executed"]) == 1 for a in acts)
        notifs = br.ctx.db.get_notifications(limit=10)
        assert any(n["category"] == "inventory_activate" and n["severity"] == "info" for n in notifs)


def test_inventory_activate_unsafe_confirm_unverified_switch_and_gates(
    pg_dsn: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry = build_command_registry()

    # 1) Unexpected Urplasma JS confirm post-click -> dismiss, finally cleanup, DB row, CRITICAL error.
    drv_cfg = _ActivateDriver(unsafe_confirm_on_click="Buy extra slot for 50 Urplasma?")
    lim_cfg = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_cfg = GameBrowserClient(drv_cfg, page_limiter=lim_cfg, detach_on_close=True)  # type: ignore[arg-type]
    with _open_bridge(pg_dsn, client=cli_cfg, limiter=lim_cfg, last_state=_sample_state()) as (br_cfg, _f_cfg):
        with pytest.raises(ApiRequestError) as err_cfg:
            registry.dispatch(
                br_cfg._facade,
                {"command": "inventory_activate", "item": "enableProd=195721", "dry_run": False},
                browser_lock=_TrackingLock(),
            )
        assert err_cfg.value.error_code == "inventory_unsafe_confirm"
        assert drv_cfg.alert_actions == [("dismiss", "Buy extra slot for 50 Urplasma?")]
        assert ("F_Hauptframe", "planet-chooser:12453") in drv_cfg.native_clicks
        assert br_cfg.ctx.db is not None
        acts = run_pg_query(br_cfg.ctx.db, "SELECT kind FROM action_history WHERE kind = 'INVENTORY_ACTIVATE'")
        assert len(acts) == 1
        notifs = br_cfg.ctx.db.get_notifications(limit=10)
        assert any(
            n["category"] == "inventory_activate" and n["severity"] == "error" and "CRITICAL:" in n["message"]
            for n in notifs
        )

    # 2) Unverified planet switch on live activation -> ok=False + critical_alert=True + CRITICAL log.
    drv_unv = _ActivateDriver(planet_ids=(12476,))
    lim_unv = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_unv = GameBrowserClient(drv_unv, page_limiter=lim_unv, detach_on_close=True)  # type: ignore[arg-type]
    with caplog.at_level(logging.CRITICAL):
        with _open_bridge(pg_dsn, client=cli_unv, limiter=lim_unv, last_state=_sample_state()) as (br_unv, _f_u):
            res_u = registry.dispatch(
                br_unv._facade,
                {"command": "inventory_activate", "item": "enableAlienBonus=2897", "dry_run": False},
                browser_lock=_TrackingLock(),
            )
            assert res_u["ok"] is False and res_u["critical_alert"] is True
            assert "CRITICAL:" in str(res_u["warning"]) and "CRITICAL:" in str(res_u["message"])
    assert any("CRITICAL:" in r.message for r in caplog.records)

    # 3) Gates (pause / captcha / login / hostile / mismatch) make 0 browser calls and 0 new DB rows.
    for bc, st, exc_cls in (
        ({"paused": True}, None, ApiRequestError),
        ({"captcha_blocked": True}, None, AntiBotChallengeError),
        ({"login_blocked": True}, None, SpaceInvasionAuthError),
        (
            {"paused": False},
            _sample_state(
                fleet_alerts=(
                    FleetAlert(
                        mission="ATTACK",
                        hostile=True,
                        summary="Hostile",
                        target_coords="02:380:12",
                        remaining_seconds=120.0,
                    ),
                )
            ),
            ApiRequestError,
        ),
    ):
        drv_g = _ActivateDriver()
        lim_g = PageViewLimiter(min_delay_range=(0.0, 0.0))
        cli_g = GameBrowserClient(drv_g, page_limiter=lim_g, detach_on_close=True)  # type: ignore[arg-type]
        with _open_bridge(pg_dsn, client=cli_g, limiter=lim_g, bot_control=bc, last_state=st) as (br_g, f_g):
            with pytest.raises(exc_cls):
                registry.dispatch(
                    br_g._facade,
                    {"command": "inventory_activate", "item": "enableProd=195721", "dry_run": False},
                    browser_lock=_TrackingLock(),
                )
            assert f_g.calls == 0 and drv_g.native_clicks == []

    lim_mm = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_mm = GameBrowserClient(_ActivateDriver(), page_limiter=lim_mm, detach_on_close=True)  # type: ignore[arg-type]
    with _open_bridge(pg_dsn, client=cli_mm, limiter=lim_mm) as (br_mm, f_mm):
        br_mm.state_cache.record_state(_sample_state(universe_id=31), fetched_home=True)
        with pytest.raises(UniverseMismatchError):
            br_mm.state_cache.record_state(_sample_state(universe_id=99), fetched_home=True)
        with pytest.raises(UniverseMismatchError):
            br_mm.handle_command({"command": "inventory_activate", "item": "enableProd=195721"})
        assert f_mm.calls == 0
