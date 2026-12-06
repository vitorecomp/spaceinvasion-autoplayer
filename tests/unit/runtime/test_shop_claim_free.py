"""Tests for guarded operator `shop_claim_free` command (`shop-claim-free`, #1034/#1035)."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import re
import time

from bs4 import BeautifulSoup, Tag
import pytest
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    NoAlertPresentException,
    NoSuchElementException,
    TimeoutException,
)

from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, Resources
from backend.parsing import (
    ShopBalanceSnapshot,
    inspect_shop_free_offer,
    verify_shop_free_confirm_dialog,
)
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import ModularGameApiBridge
from backend.runtime.bridge.universe_guard import UniverseMismatchError
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, PageViewLimiter
from tests.pg_harness import run_pg_query


def _render_shop_planet_select(active_planet_id: int, planet_ids: tuple[int, ...] = (12472, 12476)) -> str:
    if not planet_ids:
        return ""
    opts = []
    for pid in planet_ids:
        sel = ' selected="selected"' if pid == active_planet_id else ""
        opts.append(
            f'<option value="indexInternal.es?action=internalShop&amp;sid=REDACTED&amp;newPlanet={pid}"{sel}>P{pid}</option>'
        )
    return (
        '<form name="fselect" method="post">'
        '<select name="planet" onchange="location.href=this.options[this.selectedIndex].value;">'
        f"{''.join(opts)}</select></form>"
    )


def _render_live_retro_shop_resbar(active_planet_id: int, planet_ids: tuple[int, ...] = (12472, 12476)) -> str:
    if not planet_ids:
        return '<div id="resBar"></div>'
    rows = []
    for idx, pid in enumerate(planet_ids):
        cls = ' class="bg-sel-grad-green"' if pid == active_planet_id else ""
        coords = f"02:38{idx}:06"
        url = f"indexInternal.es?action=internalShop&amp;sid=REDACTED&amp;newPlanet={pid}"
        rows.append(
            f"<tr{cls}>"
            f'<td onclick="location.href=\'{url}\';"><img src="/img/p.png"/></td>'
            f"<td onclick=\"location.href='{url}';\"> [{coords}] Planet {pid} </td>"
            "</tr>"
        )
    active_idx = planet_ids.index(active_planet_id) if active_planet_id in planet_ids else 0
    return (
        '<div id="resBar">'
        "<table onmouseover=\"document.getElementById('planet-chooser').style.display='block';\" "
        "onmouseout=\"document.getElementById('planet-chooser').style.display='none';\">"
        "<tbody>"
        f'<tr><td><div class="ecoshadow chat_background"> 02:38{active_idx}:06 Planet {active_planet_id} </div></td></tr>'
        '<tr><td><div style="position:relative;"><div id="planet-chooser" style="display:none;">'
        f"<table><tbody>{''.join(rows)}</tbody></table>"
        "</div></div></td></tr>"
        "</tbody></table>"
        f'<div style="display:none;">{_render_shop_planet_select(active_planet_id, planet_ids=planet_ids)}</div>'
        "</div>"
    )


def _swap_shop_planet_html(html: str, new_pid: int, planet_ids: tuple[int, ...] = (12472, 12476)) -> str:
    if 'id="resBar"' in html:
        retro_bar = _render_live_retro_shop_resbar(new_pid, planet_ids=planet_ids)
        return re.sub(
            r'<div id="resBar">[\s\S]*?<form\b[^>]*\bname="fselect"[\s\S]*?</form></div></div>',
            retro_bar,
            html,
            count=1,
        )
    rep = _render_shop_planet_select(new_pid, planet_ids=planet_ids)
    return re.sub(r'<form\b[^>]*\bname="fselect"[\s\S]*?</form>', rep, html, count=1)


_SHOP_HEADER_FSELECT = _render_shop_planet_select(12472, (12472, 12476))

_LIVE_CAPTURE_OFFERS_HTML = f"""
<html><head><title>Spaceinvasion</title></head><body>
{_SHOP_HEADER_FSELECT}
<div class="se" data-balance="0" data-day="0" id="se">
  <div class="se-x se-bar">
    <span class="se-bar-t" id="se-bar-t">Urplasma</span>
    <span class="se-bal"><i class="se-upi"></i>0</span>
    <span data-global-urplasma="1250">Global Urplasma: 1250</span>
    <span data-uni-urplasma="340">Uni Urplasma: 340</span>
  </div>
  <div id="se-menu">
    <button type="button" class="se-x se-mi" data-sec="angebote" data-kick="Black Friday" data-title="Offers" data-sub="Ends in 9d 14 h">Offers</button>
    <button type="button" class="se-x se-mi se-on" data-sec="urplasma">Urplasma -10 %</button>
  </div>
  <section class="se-sec" data-sec="angebote">
    <div class="se-h">Black Friday <span class="se-cd">ends in <b data-end="1796598000000">9d 14:28:10</b></span></div>
    <div class="se-bf">
      <div class="se-bf-row">
        <div class="se-x se-task se-task--free se-zz">
          <b>Gift for everyone</b>
          <span class="se-gift-l">25x Int. Transmitter Free-Game<br/>5x Multi-Production (24 hours)<br/>1x +10% Alien Spice cap (to storage)</span>
          <div class="se-task-foot">
            <a class="se-btn se-btn--ok se-btn--wide" href="indexInternal.es?action=internalShop&amp;blackfriday=free&amp;sid=REDACTED">Claim</a>
          </div>
        </div>
        <div class="se-x se-task se-zz">
          <b>Buy a total of 15.000 Urplasma</b><span>Reward: 10x santa gifts</span>
        </div>
      </div>
    </div>
    <div id="expshop" class="ui-box expshop">
      <div class="ui-head-single"><span>Expansion Packs</span><span class="expshop__count">Offer ends in: <b id="expshop-left">12d 14h 28m</b></span></div>
      <div class="expshop__board">
        <div class="expz expz--1 expz--outpost" onclick="expShopBuy(1, 0, '', 'HTML_PREVIEW', 'indexInternal.es?action=internalShop&amp;subAction=buyExpansionPack&amp;key=KEY_EXP&amp;id=1&amp;sid=REDACTED', true);">
          <div class="expz__c expz__c--head"><div class="expz__tier">Expansion Tier I</div><div class="expz__name">Outpost<span class="expz__free">FREE</span></div></div>
          <div class="expz__c expz__c--items expz__items">
            <div class="entry"><span>2.000.000 Synth energy</span></div>
            <div class="entry"><span>1x +30% Alien Spice cap (to storage)</span></div>
          </div>
          <div class="expz__c expz__c--foot expz__foot"><span class="exp-btn">Claim</span></div>
        </div>
        <div class="expz expz--2 expz--colony" onclick="shop.openLink('bundle_11');">
          <div class="expz__tier">Expansion Tier II</div><div class="expz__name">Colony</div>
          <div class="expz__foot"><span class="expz__price">24.99€</span><span class="exp-btn">Buy</span></div>
        </div>
      </div>
    </div>
  </section>
  <section class="se-sec se-on" data-sec="urplasma"><div>VIP 0</div></section>
</div>
</body></html>
"""

_AFTER_BF_CLAIMED_HTML = f"""
<html><head><title>Spaceinvasion</title></head><body>
{_SHOP_HEADER_FSELECT}
<div class="se" data-balance="0" id="se">
  <div class="se-x se-bar">
    <span class="se-bal">0</span>
    <span data-global-urplasma="1250">Global Urplasma: 1250</span>
    <span data-uni-urplasma="340">Uni Urplasma: 340</span>
  </div>
  <div class="se-thanks">Black Friday gift claimed: 25x Int. Transmitter Free-Game, 5x Multi-Production (24 hours), 1x +10% Alien Spice cap</div>
  <section class="se-sec se-on" data-sec="angebote">
    <div class="se-bf"><div class="se-x se-task"><b>Gift for everyone</b><div class="se-task-foot"><span>Claimed</span></div></div></div>
  </section>
</div>
</body></html>
"""

_AFTER_EXP_CLAIMED_HTML = f"""
<html><head><title>Spaceinvasion</title></head><body>
{_SHOP_HEADER_FSELECT}
<div class="se" data-balance="0" id="se">
  <div class="se-x se-bar">
    <span class="se-bal">0</span>
    <span data-global-urplasma="1250">Global Urplasma: 1250</span>
    <span data-uni-urplasma="340">Uni Urplasma: 340</span>
  </div>
  <div class="se-thanks">Expansion Tier I claimed: 2.000.000 Synth energy, 1x +30% Alien Spice cap</div>
  <section class="se-sec se-on" data-sec="angebote">
    <div id="expshop"><div class="expshop__board"><div class="expz expz--1 expz--owned"><div class="expz__tier">Expansion Tier I</div><div class="expz__foot"><span>Claimed</span></div></div></div></div>
  </section>
</div>
</body></html>
"""


class _TrackingLock:
    def __init__(self) -> None:
        self.acquire_count = 0
        self.release_count = 0

    def __enter__(self) -> _TrackingLock:
        self.acquire_count += 1
        return self

    def __exit__(self, *_args: object) -> None:
        self.release_count += 1


@dataclass(frozen=True)
class _ShopFrameRef:
    frame_id: str

    def get_attribute(self, name: str) -> str:
        return self.frame_id if name in ("id", "name") else ""


def _strip_shop_modals(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for m in soup.select(".se-modal, #se-modal, [role='dialog'], .modal"):
        if isinstance(m, Tag):
            m.decompose()
    return str(soup)


class _ShopTagElement:
    def __init__(self, driver: _ShopClaimDriver, frame: str, kind: str, tag: Tag) -> None:
        self._driver = driver
        self._frame = frame
        self._kind = kind
        self._tag = tag
        self.text = " ".join(tag.get_text(" ", strip=True).split())

    def get_attribute(self, name: str) -> str | None:
        val = self._tag.get(name)
        if val is None:
            return None
        if isinstance(val, list):
            return " ".join(str(x) for x in val)
        return str(val)

    def is_displayed(self) -> bool:
        cur: Tag | None = self._tag
        while isinstance(cur, Tag):
            if cur.has_attr("hidden"):
                return False
            if "display:none" in str(cur.get("style") or "").replace(" ", "").lower():
                return False
            cur = cur.parent if isinstance(cur.parent, Tag) else None
        return True

    def find_elements(self, _by: str, selector: str) -> list[_ShopTagElement]:
        out: list[_ShopTagElement] = []
        for ch in self._tag.select(selector):
            if not isinstance(ch, Tag):
                continue
            kind = "sub"
            if (ch.name or "") == "option":
                m = re.search(r"newplanet=(\d+)", str(ch.get("value") or ""), re.IGNORECASE)
                if m:
                    kind = f"planet-option:{int(m.group(1))}"
            elif (ch.name or "") in ("button", "a") and (
                ch.has_attr("data-close")
                or ch.has_attr("data-dismiss")
                or "close" in " ".join(str(x) for x in (ch.get("class") or [])).lower()
                or " ".join(ch.get_text(" ", strip=True).split()).lower() in ("close", "abort", "×")
            ):
                kind = f"close-ctrl:{' '.join(ch.get_text(' ', strip=True).split()).lower() or 'close'}"
            out.append(_ShopTagElement(self._driver, self._frame, kind, ch))
        return out

    def click(self) -> None:
        self._driver.native_clicks.append((self._frame, self._kind))
        if self._kind.startswith("close-ctrl:"):
            if self._frame == "top":
                self._driver.top_html = '<frameset><frame id="F_Navi"/><frame id="F_Hauptframe"/></frameset>'
            else:
                self._driver.frames["F_Hauptframe"]["html"] = _strip_shop_modals(
                    self._driver.frames["F_Hauptframe"]["html"]
                )
        elif self._kind.startswith(("planet-option:", "chooser-planet:")):
            if self._driver.block_planet_switch_error:
                raise ElementClickInterceptedException(self._driver.block_planet_switch_error)
            if self._driver.intercept_planet_until_reload and self._driver.shop_reloads < 2:
                raise ElementClickInterceptedException("Element <iframe id='F_Hauptframe'> intercepts click")
            new_pid = int(self._kind.split(":", 1)[1])
            self._driver.active_planet_id = new_pid
            self._driver.nav_token = None
            self._driver.frames["F_Hauptframe"]["html"] = _swap_shop_planet_html(
                self._driver.frames["F_Hauptframe"]["html"], new_pid, planet_ids=self._driver.planet_ids
            )
            self._driver.frames["F_Hauptframe"]["url"] = (
                f"https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalShop&newPlanet={new_pid}"
            )


class _ShopModalChild:
    def __init__(
        self, driver: _ShopClaimDriver, kind: str, *, text: str = "", attrs: dict[str, str] | None = None
    ) -> None:
        self._driver = driver
        self._kind = kind
        self._text = text
        self._attrs = dict(attrs or {})

    @property
    def text(self) -> str:
        return self._text

    def get_attribute(self, name: str) -> str | None:
        return self._attrs.get(name)

    def is_displayed(self) -> bool:
        return True

    def click(self) -> None:
        self._driver.native_clicks.append(("F_Hauptframe", self._kind))
        if self._kind == "modal-ok":
            self._driver.modal_open = False
            self._driver.nav_token = None
            self._driver.frames["F_Hauptframe"]["html"] = _swap_shop_planet_html(
                self._driver.after_claim_html, self._driver.active_planet_id, planet_ids=self._driver.planet_ids
            )
        elif self._kind == "modal-abort":
            self._driver.modal_open = False

    def find_elements(self, _by: str, value: str) -> list[object]:
        if self._kind == "modal":
            if "#se-m-p" in value:
                return [_ShopModalChild(self._driver, "modal-price", text=self._driver.modal_price)]
            if "#se-m-after" in value:
                return [_ShopModalChild(self._driver, "modal-after", text=self._driver.modal_after)]
            if "#se-m-ok" in value or ".se-btn--ok" in value:
                return [_ShopModalChild(self._driver, "modal-ok", text=self._driver.modal_ok_text)]
            if 'data-close="1"' in value or "button" in value:
                return [_ShopModalChild(self._driver, "modal-abort", text="Abort", attrs={"data-close": "1"})]
        return []


class _ShopElement:
    def __init__(
        self, driver: _ShopClaimDriver, frame_name: str, action: str, *, text: str, attrs: dict[str, str] | None = None
    ) -> None:
        self._driver = driver
        self._frame_name = frame_name
        self._action = action
        self._text = text
        self._attrs = dict(attrs or {})

    @property
    def text(self) -> str:
        return self._text

    def get_attribute(self, name: str) -> str | None:
        return self._attrs.get(name)

    def is_displayed(self) -> bool:
        return True

    def click(self) -> None:
        self._driver.native_clicks.append((self._frame_name, self._action))
        if self._frame_name == "F_Navi" and self._action == "internalShop":
            self._driver.shop_reloads += 1
            self._driver.modal_open = False
            self._driver.nav_token = None
            self._driver.frames["F_Hauptframe"]["url"] = (
                f"{self._driver.shop_url}&newPlanet={self._driver.active_planet_id}"
            )
            self._driver.frames["F_Hauptframe"]["html"] = _swap_shop_planet_html(
                self._driver.initial_shop_html, self._driver.active_planet_id, planet_ids=self._driver.planet_ids
            )
            return
        if self._frame_name == "F_Hauptframe" and self._action == "offers-tab":
            offers_doc = self._driver.initial_shop_html.replace(
                '<section class="se-sec" data-sec="angebote">', '<section class="se-sec se-on" data-sec="angebote">'
            ).replace(
                '<section class="se-sec se-on" data-sec="urplasma">', '<section class="se-sec" data-sec="urplasma">'
            )
            self._driver.frames["F_Hauptframe"]["html"] = _swap_shop_planet_html(
                offers_doc, self._driver.active_planet_id, planet_ids=self._driver.planet_ids
            )
            return
        if self._frame_name == "F_Hauptframe" and self._action == "claim-bf":
            self._driver.claim_clicked = True
            if self._driver.post_click_exc is None:
                self._driver.nav_token = None
            self._driver.frames["F_Hauptframe"]["html"] = _swap_shop_planet_html(
                self._driver.after_claim_html, self._driver.active_planet_id, planet_ids=self._driver.planet_ids
            )
            if self._driver.after_top_html is not None:
                self._driver.top_html = self._driver.after_top_html
            return
        if self._frame_name == "F_Hauptframe" and self._action == "claim-exp":
            self._driver.claim_clicked = True
            if self._driver.open_modal_on_exp_click:
                self._driver.modal_open = True
            else:
                if self._driver.post_click_exc is None:
                    self._driver.nav_token = None
                self._driver.frames["F_Hauptframe"]["html"] = _swap_shop_planet_html(
                    self._driver.after_claim_html, self._driver.active_planet_id, planet_ids=self._driver.planet_ids
                )
            if self._driver.after_top_html is not None:
                self._driver.top_html = self._driver.after_top_html
            return
        raise AssertionError(f"Unexpected click {self._frame_name}:{self._action}")


class _ShopSwitchTo:
    def __init__(self, driver: _ShopClaimDriver) -> None:
        self._driver = driver

    @property
    def alert(self) -> object:
        raise NoAlertPresentException("No JS alert present")

    def default_content(self) -> None:
        self._driver.current_frame = ""

    def frame(self, ref: object) -> None:
        self._driver.current_frame = ref.frame_id if isinstance(ref, _ShopFrameRef) else str(ref or "")


class _ShopClaimDriver:
    def __init__(
        self,
        *,
        initial_shop_html: str,
        after_claim_html: str,
        open_modal_on_exp_click: bool = False,
        modal_price: str = "Free",
        modal_after: str = "0",
        modal_ok_text: str = "Claim",
        planet_ids: tuple[int, ...] = (12472, 12476),
        active_planet_id: int = 12472,
        after_top_html: str | None = None,
        block_planet_switch_error: str | None = None,
        intercept_planet_until_reload: bool = False,
        block_chooser_hover: bool = False,
        post_click_exc: BaseException | None = None,
        post_click_polls_before_exc: int = 1,
    ) -> None:
        self.planet_ids = planet_ids
        self.active_planet_id = active_planet_id
        self.initial_shop_html = _swap_shop_planet_html(initial_shop_html, active_planet_id, planet_ids=planet_ids)
        self.after_claim_html = after_claim_html
        self.open_modal_on_exp_click = open_modal_on_exp_click
        self.modal_price = modal_price
        self.modal_after = modal_after
        self.modal_ok_text = modal_ok_text
        self.modal_open = False
        self.after_top_html = after_top_html
        self.top_html = '<frameset><frame id="F_Navi"/><frame id="F_Hauptframe"/></frameset>'
        self.block_planet_switch_error = block_planet_switch_error
        self.intercept_planet_until_reload = intercept_planet_until_reload
        self.block_chooser_hover = block_chooser_hover
        self.native_hovers: list[str] = []
        self.post_click_exc = post_click_exc
        self.post_click_polls_before_exc = post_click_polls_before_exc
        self.claim_clicked = False
        self.shop_reloads = 0
        self.nav_token: str | None = None
        self.shop_url = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalShop"
        self.frames: dict[str, dict[str, str]] = {
            "F_Navi": {"url": "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalMenu", "html": ""},
            "F_Hauptframe": {
                "url": "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome",
                "html": "<div>Home</div>",
            },
        }
        self.current_frame = ""
        self.current_url = "https://spaceinvasion.bitmeup.com/indexGame.es?game=SPACEINVASION"
        self.window_handles = ["win-main"]
        self.current_window_handle = "win-main"
        self.switch_to = _ShopSwitchTo(self)
        self.native_clicks: list[tuple[str, str]] = []

    @property
    def page_source(self) -> str:
        if self.claim_clicked and self.post_click_exc is not None and self.current_frame == "F_Hauptframe":
            if self.post_click_polls_before_exc > 0:
                self.post_click_polls_before_exc -= 1
            else:
                exc = self.post_click_exc
                self.post_click_exc = None
                raise exc
        if not self.current_frame:
            return self.top_html
        return self.frames[self.current_frame]["html"]

    def find_elements(self, by: str, value: str) -> list[object]:
        if not self.current_frame and "iframe, frame" in value:
            return [_ShopFrameRef("F_Navi"), _ShopFrameRef("F_Hauptframe")]
        if self.current_frame == "F_Navi" and "action=internalShop" in value:
            return [
                _ShopElement(
                    self,
                    "F_Navi",
                    "internalShop",
                    text="Shop",
                    attrs={"href": "indexInternal.es?action=internalShop&sid=S1"},
                )
            ]
        frame_key = self.current_frame or "top"
        html = self.frames[frame_key]["html"] if frame_key in self.frames else self.top_html
        if self.current_frame == "F_Hauptframe":
            if 'data-sec="angebote"' in value:
                return [_ShopElement(self, "F_Hauptframe", "offers-tab", text="Offers", attrs={"data-sec": "angebote"})]
            if "blackfriday=free" in value:
                return [
                    _ShopElement(
                        self,
                        "F_Hauptframe",
                        "claim-bf",
                        text="Claim",
                        attrs={"href": "indexInternal.es?action=internalShop&blackfriday=free&sid=S1"},
                    )
                ]
            if "expShopBuy" in value:
                return [
                    _ShopElement(
                        self,
                        "F_Hauptframe",
                        "claim-exp",
                        text="Claim",
                        attrs={"onclick": "expShopBuy(1, 0, '', 'x', 'y', true);"},
                    )
                ]
            if ("#se-modal" in value or 'role="dialog"' in value) and self.modal_open:
                return [
                    _ShopModalChild(
                        self, "modal", text=f"Expansion Tier I Price {self.modal_price} Afterwards {self.modal_after}"
                    )
                ]
        soup = BeautifulSoup(html, "html.parser")
        out: list[object] = []
        for node in soup.select(value):
            if isinstance(node, Tag):
                oc = str(node.get("onclick") or "")
                m_chooser = (
                    re.search(r"newplanet=(\d+)", oc, re.IGNORECASE)
                    if node.find_parent(id="planet-chooser") is not None
                    else None
                )
                if m_chooser is not None:
                    kind = f"chooser-planet:{int(m_chooser.group(1))}"
                elif (
                    node.has_attr("data-close")
                    or node.has_attr("data-dismiss")
                    or "close" in " ".join(str(x) for x in (node.get("class") or [])).lower()
                    or " ".join(node.get_text(" ", strip=True).split()).lower() in ("close", "abort", "×")
                ):
                    kind = "close-ctrl:close"
                else:
                    kind = f"el:{node.name}"
                out.append(_ShopTagElement(self, frame_key, kind, node))
        return out

    def execute(self, driver_command: str, params: dict[str, object] | None = None) -> None:
        if driver_command == "moveToElement" and isinstance(params, dict):
            el = params.get("element")
            if isinstance(el, _ShopTagElement):
                cls_s = " ".join(str(x) for x in (el._tag.get("class") or []))
                self.native_hovers.append(cls_s or el._kind)
                if not self.block_chooser_hover and self.current_frame == "F_Hauptframe":
                    soup = BeautifulSoup(self.frames["F_Hauptframe"]["html"], "html.parser")
                    pc = soup.find(id="planet-chooser")
                    if isinstance(pc, Tag):
                        pc["style"] = "display:block;"
                        self.frames["F_Hauptframe"]["html"] = str(soup)

    def find_element(self, by: str, value: str) -> object:
        if value in ("F_Navi", "F_Hauptframe"):
            return _ShopFrameRef(value)
        hits = self.find_elements(by, value)
        if hits:
            return hits[0]
        raise NoSuchElementException(f"Not found: {value!r}")

    def execute_script(self, script: str, *args: object) -> object:
        if "location.href = arguments[0]" in script:
            raise AssertionError("shop_claim_free must never build or inject location.href URLs")
        if "arguments[0].click()" in script:
            raise AssertionError("shop_claim_free must never JS-click controls")
        if "window.__siNavToken" in script and "=" in script and args:
            self.nav_token = str(args[0])
            return None
        if "window.__siNavToken" in script and "return {" not in script:
            return self.nav_token
        if "return {" in script and "document.readyState" in script and self.current_frame in self.frames:
            return {"ready": "complete", "href": self.frames[self.current_frame]["url"], "token": self.nav_token}
        if "frameElement" in script:
            if not self.current_frame:
                return []
            keys = list(self.frames.keys())
            return [{"id": self.current_frame, "name": self.current_frame, "index": keys.index(self.current_frame)}]
        if "return document.readyState;" in script:
            return "complete"
        if "location.href" in script:
            return self.frames[self.current_frame]["url"] if self.current_frame in self.frames else self.current_url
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
    br = ModularGameApiBridge(db_url=pg_dsn, log_dir=None, page_limiter=limiter, client_factory=factory)  # type: ignore[arg-type]
    try:
        br.ctx.bot_control.update(dict(bot_control or {"paused": False, "captcha_blocked": False}))
        br.ctx.last_state = last_state
        yield br, factory
    finally:
        br.close()


def _sample_state(*, universe_id: int = 31, fleet_alerts: tuple[FleetAlert, ...] = ()) -> GameState:
    planet = PlanetState(
        planet_id=1,
        name="Home",
        coords="02:380:12",
        planet_type="planet",
        temperature=20,
        fields_used=10,
        fields_max=200,
        resources=Resources(1000, 500, 300, 100),
        storage=Resources(100_000, 100_000, 100_000, 100_000),
        energy=EnergyBalance(100, 50),
    )
    return GameState(
        universe_id=universe_id,
        user_id=100,
        nickname="tester",
        timestamp=time.time(),
        planets=(planet,),
        active_planet_id=1,
        fleet_alerts=fleet_alerts,
    )


def test_shop_free_parser_both_cards_and_refusals() -> None:
    bf = inspect_shop_free_offer(_LIVE_CAPTURE_OFFERS_HTML, "black_friday_gift")
    assert bf.blocked_reason is None and bf.card_title == "Gift for everyone"
    assert "25x Int. Transmitter Free-Game" in bf.contents
    assert "9d 14:28:10" in bf.end_time
    assert bf.control is not None and bf.control.kind == "blackfriday_anchor"

    exp1 = inspect_shop_free_offer(_LIVE_CAPTURE_OFFERS_HTML, "expansion_tier_1")
    assert exp1.blocked_reason is None and "Expansion Tier I" in exp1.card_title
    assert "2.000.000 Synth energy" in exp1.contents
    assert "12d 14h 28m" in exp1.end_time
    assert exp1.control is not None and exp1.control.kind == "exp_card_click"

    # Paid / unsupported item ids refused cleanly.
    bad_item = inspect_shop_free_offer(_LIVE_CAPTURE_OFFERS_HTML, "expansion_tier_2")
    assert bad_item.blocked_code == "unsupported_shop_free_item"

    # Refuses card showing price / currency / Urplasma / Bits or balance change.
    priced_bf = _LIVE_CAPTURE_OFFERS_HTML.replace("5x Multi-Production (24 hours)", "100 Urplasma")
    assert inspect_shop_free_offer(priced_bf, "black_friday_gift").blocked_code == "shop_free_price_detected"

    bits_bf = _LIVE_CAPTURE_OFFERS_HTML.replace("5x Multi-Production (24 hours)", "50 Bits")
    assert inspect_shop_free_offer(bits_bf, "black_friday_gift").blocked_code == "shop_free_price_detected"

    priced_exp = _LIVE_CAPTURE_OFFERS_HTML.replace("expShopBuy(1, 0, ''", "expShopBuy(1, 500, ''")
    assert inspect_shop_free_offer(priced_exp, "expansion_tier_1").blocked_code == "shop_free_price_detected"

    bits_exp = _LIVE_CAPTURE_OFFERS_HTML.replace("expShopBuy(1, 0, ''", "expShopBuy(1, 0, 'bits'")
    assert inspect_shop_free_offer(bits_exp, "expansion_tier_1").blocked_code == "shop_free_price_detected"

    bad_b64 = base64.b64encode(b"<div>Costs 20 Bits</div>").decode("ascii")
    b64_exp = _LIVE_CAPTURE_OFFERS_HTML.replace("'HTML_PREVIEW'", f"'{bad_b64}'")
    assert inspect_shop_free_offer(b64_exp, "expansion_tier_1").blocked_code == "shop_free_price_detected"

    bal_drop_card = _LIVE_CAPTURE_OFFERS_HTML.replace(
        '<div class="se-x se-task se-task--free se-zz">',
        '<div class="se-x se-task se-task--free se-zz" data-after-urplasma="90">',
    )
    assert inspect_shop_free_offer(bal_drop_card, "black_friday_gift").blocked_code == "shop_free_price_detected"

    # Refuses when two controls match inside one card.
    two_ctrls = _LIVE_CAPTURE_OFFERS_HTML.replace(
        "Claim</a>",
        'Claim</a><a class="se-btn se-btn--ok" href="indexInternal.es?action=internalShop&amp;blackfriday=free&amp;sid=REDACTED">Claim</a>',
    )
    assert inspect_shop_free_offer(two_ctrls, "black_friday_gift").blocked_code == "shop_free_ambiguous_control"

    two_exp_btns = _LIVE_CAPTURE_OFFERS_HTML.replace(
        '<span class="exp-btn">Claim</span>',
        '<button class="exp-btn">Claim</button><button class="exp-btn">Claim 2</button>',
    )
    assert inspect_shop_free_offer(two_exp_btns, "expansion_tier_1").blocked_code == "shop_free_ambiguous_control"

    # Confirm checks refuse non-free / currency costs and Bits or Urplasma balance changes.
    snap = ShopBalanceSnapshot(urplasma_shown=0, global_urplasma=1250, uni_urplasma=340, bits_shown=100)
    assert (
        verify_shop_free_confirm_dialog(price_text="Free", after_text="100 Bits", balances_before=snap).is_free_zero
        is True
    )
    assert verify_shop_free_confirm_dialog(price_text="0").is_free_zero is True
    assert verify_shop_free_confirm_dialog(price_text="300 Urplasma").is_free_zero is False
    assert verify_shop_free_confirm_dialog(price_text="50 Bits").is_free_zero is False
    assert verify_shop_free_confirm_dialog(price_text="4.50 €").is_free_zero is False
    assert (
        verify_shop_free_confirm_dialog(price_text="Free", after_text="80 Bits", balances_before=snap).is_free_zero
        is False
    )
    assert (
        verify_shop_free_confirm_dialog(price_text="Free", after_text="999", balances_before=snap).is_free_zero is False
    )


def test_shop_claim_free_dry_run_default_clicks_offers_only_and_never_claims(pg_dsn: str) -> None:
    registry = build_command_registry()
    spec = registry.get("shop_claim_free")
    assert spec is not None and spec.needs_browser is True and spec.mutates is True

    for item_key in ("black_friday_gift", "expansion_tier_1"):
        driver = _ShopClaimDriver(initial_shop_html=_LIVE_CAPTURE_OFFERS_HTML, after_claim_html=_AFTER_BF_CLAIMED_HTML)
        lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
        client = GameBrowserClient(driver, page_limiter=lim, detach_on_close=True)
        with _open_bridge(pg_dsn, client=client, limiter=lim) as (br, factory):
            views_before = lim.views_last_60s()
            # Omit dry_run on black_friday_gift to verify dry_run defaults to True.
            payload = (
                {"command": "shop_claim_free", "item": item_key}
                if item_key == "black_friday_gift"
                else {"command": "shop_claim_free", "item": item_key, "dry_run": True}
            )
            res = registry.dispatch(br._facade, payload, browser_lock=_TrackingLock())
            assert factory.calls == 1
            assert driver.native_clicks == [("F_Navi", "internalShop"), ("F_Hauptframe", "offers-tab")]
            assert (lim.views_last_60s() - views_before) == 1 and lim.total_views() == 1
            assert res["ok"] is True and res["dry_run"] is True and res["executed"] is False
            assert res["would_click"] is True
            assert res["control_text"] == "Claim"
            assert res["balances_before"] == {
                "urplasma_shown": 0,
                "global_urplasma": 1250,
                "uni_urplasma": 340,
                "bits_shown": None,
            }
            assert res["action_recorded"] is False
            assert br.ctx.db is not None
            rows = run_pg_query(br.ctx.db, "SELECT kind FROM action_history WHERE kind = 'SHOP_CLAIM_FREE'")
            assert rows == []


def test_shop_claim_free_live_claims_both_items_and_logs_telemetry(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pin wall clock to Wednesday 2026-12-02 12:00 UTC (before the 24h flush window for
    # TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC="2026-12-06T22:59Z") so weekday hold behavior
    # is deterministic regardless of run date, then explicitly check Sunday deadline_flush.
    weekday_ts = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    sunday_flush_ts = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(time, "time", lambda: weekday_ts)
    registry = build_command_registry()

    # 1) Live black_friday_gift claim (anchor click -> 25 Transmitter games + frame reload + planet switch 12472->12476->12472).
    drv_bf = _ShopClaimDriver(initial_shop_html=_LIVE_CAPTURE_OFFERS_HTML, after_claim_html=_AFTER_BF_CLAIMED_HTML)
    lim_bf = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_bf = GameBrowserClient(drv_bf, page_limiter=lim_bf, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_bf, limiter=lim_bf) as (br, _factory):
        res = registry.dispatch(
            br._facade,
            {"command": "shop_claim_free", "item": "black_friday_gift", "dry_run": False},
            browser_lock=_TrackingLock(),
        )
        assert drv_bf.native_clicks == [
            ("F_Navi", "internalShop"),
            ("F_Hauptframe", "offers-tab"),
            ("F_Hauptframe", "claim-bf"),
            ("F_Navi", "internalShop"),
            ("F_Hauptframe", "planet-option:12476"),
            ("F_Hauptframe", "planet-option:12472"),
        ]
        assert res["ok"] is True and res["executed"] is True and res["dry_run"] is False
        assert res["cleanup_ok"] is True and res["cleanup_method"] == "frame_reload"
        assert res["planet_switch_verified"] is True and res["warning"] == ""
        assert drv_bf.active_planet_id == 12472
        assert "se-thanks" in str(res["raw_redacted_html"])
        assert res["claimed_or_gone"] is True and res["balance_unchanged"] is True and res["critical_alert"] is False
        assert res["received"]["transmitter_games"] == 25  # type: ignore[index]
        assert res["action_recorded"] is True and res["notification_id"] is not None
        assert br.ctx.db is not None
        acts = run_pg_query(
            br.ctx.db,
            "SELECT kind, executed, dry_run, details_json FROM action_history WHERE kind = 'SHOP_CLAIM_FREE'",
        )
        assert len(acts) == 1 and int(acts[0]["executed"]) == 1 and int(acts[0]["dry_run"]) == 0
        assert "se-thanks" in str(acts[0]["details_json"])
        notifs = br.ctx.db.get_notifications(limit=10)
        assert any(n["category"] == "shop_claim_free" and n["severity"] == "info" for n in notifs)
        tm_after = br.ledgers.get_transmitter_status_locked(now_ts=weekday_ts)
        assert tm_after["free_spins_remaining"] == 25
        assert tm_after["transmitter_hold_reserve_spins"] == 25
        assert tm_after["held_spins"] == 25
        assert tm_after["spendable_spins"] == 0
        assert tm_after["hold_active"] is True
        assert tm_after["hold_release_reason"] == ""

        tm_flush = br.ledgers.get_transmitter_status_locked(now_ts=sunday_flush_ts)
        assert tm_flush["free_spins_remaining"] == 25
        assert tm_flush["transmitter_hold_reserve_spins"] == 25
        assert tm_flush["held_spins"] == 0
        assert tm_flush["spendable_spins"] == 25
        assert tm_flush["hold_active"] is False
        assert tm_flush["hold_release_reason"] == "deadline_flush"

    # 1b) If today already spun on a (x3) multiplier day, shop_claim_free wakes due=True the same day.
    drv_bf_3x = _ShopClaimDriver(
        initial_shop_html=_LIVE_CAPTURE_OFFERS_HTML,
        after_claim_html=_AFTER_BF_CLAIMED_HTML,
    )
    lim_bf_3x = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_bf_3x = GameBrowserClient(drv_bf_3x, page_limiter=lim_bf_3x, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_bf_3x, limiter=lim_bf_3x) as (br3x, _factory3x):
        for i in range(3):
            br3x.ledgers.note_transmitter_activation_locked(
                activated=True,
                free_spins=2 - i,
                reward="906360 Spice (x3)",
                daily_bonus_checked=True,
                daily_bonus_collected=True,
                ts=weekday_ts,
            )
        assert br3x.ledgers.get_transmitter_status_locked(now_ts=weekday_ts)["due"] is False
        res_3x = registry.dispatch(
            br3x._facade,
            {"command": "shop_claim_free", "item": "black_friday_gift", "dry_run": False},
            browser_lock=_TrackingLock(),
        )
        assert res_3x["ok"] is True and res_3x["received"]["transmitter_games"] == 25  # type: ignore[index]
        tm_3x = br3x.ledgers.get_transmitter_status_locked(now_ts=weekday_ts)
        assert tm_3x["free_spins_remaining"] == 25
        assert tm_3x["spendable_spins"] == 25
        assert tm_3x["held_spins"] == 0
        assert tm_3x["hold_release_reason"] == "multiplier_day"
        assert tm_3x["due"] is True

    # 2) Live expansion_tier_1 claim (expShopBuy(1, 0, '') -> #se-modal confirming Free -> claim + cleanup).
    drv_exp = _ShopClaimDriver(
        initial_shop_html=_LIVE_CAPTURE_OFFERS_HTML,
        after_claim_html=_AFTER_EXP_CLAIMED_HTML,
        open_modal_on_exp_click=True,
        modal_price="Free",
        modal_after="0",
    )
    lim_exp = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_exp = GameBrowserClient(drv_exp, page_limiter=lim_exp, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_exp, limiter=lim_exp) as (br2, _factory2):
        res2 = registry.dispatch(
            br2._facade,
            {"command": "shop_claim_free", "item": "expansion_tier_1", "dry_run": False},
            browser_lock=_TrackingLock(),
        )
        assert drv_exp.native_clicks == [
            ("F_Navi", "internalShop"),
            ("F_Hauptframe", "offers-tab"),
            ("F_Hauptframe", "claim-exp"),
            ("F_Hauptframe", "modal-ok"),
            ("F_Navi", "internalShop"),
            ("F_Hauptframe", "planet-option:12476"),
            ("F_Hauptframe", "planet-option:12472"),
        ]
        assert res2["ok"] is True and res2["executed"] is True and res2["confirm_handled"] == "accepted_modal"
        assert res2["cleanup_ok"] is True and res2["planet_switch_verified"] is True
        assert res2["claimed_or_gone"] is True and res2["balance_unchanged"] is True
        assert res2["received"]["transmitter_games"] == 0  # type: ignore[index]


def test_shop_claim_free_aborts_unsafe_confirm_and_raises_critical_on_balance_drop(pg_dsn: str) -> None:
    registry = build_command_registry()

    # Unsafe confirm dialog showing Bits balance change or non-zero Urplasma -> closes modal, never confirms,
    # AND finally still logs action + error notification with raw HTML, reloads internalShop, and verifies planet switch!
    bits_shop_html = _LIVE_CAPTURE_OFFERS_HTML.replace(
        '<span data-uni-urplasma="340">Uni Urplasma: 340</span>',
        '<span data-uni-urplasma="340">Uni Urplasma: 340</span><span data-bits="100">Bits: 100</span>',
    )
    drv_bad = _ShopClaimDriver(
        initial_shop_html=bits_shop_html,
        after_claim_html=_AFTER_EXP_CLAIMED_HTML,
        open_modal_on_exp_click=True,
        modal_price="Free",
        modal_after="80 Bits",
    )
    lim_bad = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_bad = GameBrowserClient(drv_bad, page_limiter=lim_bad, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_bad, limiter=lim_bad) as (br, _factory):
        with pytest.raises(ApiRequestError) as err:
            registry.dispatch(
                br._facade,
                {"command": "shop_claim_free", "item": "expansion_tier_1", "dry_run": False},
                browser_lock=_TrackingLock(),
            )
        assert err.value.error_code == "shop_free_unsafe_confirm"
        assert ("F_Hauptframe", "modal-abort") in drv_bad.native_clicks
        assert ("F_Hauptframe", "modal-ok") not in drv_bad.native_clicks
        assert drv_bad.shop_reloads == 2 and drv_bad.active_planet_id == 12472
        assert ("F_Hauptframe", "planet-option:12476") in drv_bad.native_clicks
        assert br.ctx.db is not None
        acts_bad = run_pg_query(
            br.ctx.db, "SELECT kind, executed, details_json FROM action_history WHERE kind = 'SHOP_CLAIM_FREE'"
        )
        assert len(acts_bad) == 1 and int(acts_bad[0]["executed"]) == 1
        assert "expshop" in str(acts_bad[0]["details_json"])
        notifs_bad = br.ctx.db.get_notifications(limit=10)
        assert any(n["category"] == "shop_claim_free" and n["severity"] == "error" for n in notifs_bad)

    # Balance (Urplasma or Bits) changed after live click -> CRITICAL console notification & ok=False.
    drained_html = (
        _AFTER_BF_CLAIMED_HTML.replace('data-uni-urplasma="340"', 'data-uni-urplasma="40"')
        .replace("Uni Urplasma: 340", "Uni Urplasma: 40")
        .replace(
            '<span data-uni-urplasma="40">Uni Urplasma: 40</span>',
            '<span data-uni-urplasma="40">Uni Urplasma: 40</span><span data-bits="60">Bits: 60</span>',
        )
    )
    drv_bal = _ShopClaimDriver(initial_shop_html=bits_shop_html, after_claim_html=drained_html)
    lim_bal = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_bal = GameBrowserClient(drv_bal, page_limiter=lim_bal, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_bal, limiter=lim_bal) as (br2, _factory2):
        res_bal = registry.dispatch(
            br2._facade,
            {"command": "shop_claim_free", "item": "black_friday_gift", "dry_run": False},
            browser_lock=_TrackingLock(),
        )
        assert res_bal["ok"] is False and res_bal["balance_unchanged"] is False and res_bal["critical_alert"] is True
        assert res_bal["balances_before"]["bits_shown"] == 100 and res_bal["balances_after"]["bits_shown"] == 60  # type: ignore[index]
        assert br2.ctx.db is not None
        notifs = br2.ctx.db.get_notifications(limit=10)
        assert any(
            n["category"] == "shop_claim_free" and n["severity"] == "error" and "CRITICAL" in str(n["title"])
            for n in notifs
        )


def test_shop_claim_free_finally_dialog_close_errors_and_unverified_switch(pg_dsn: str) -> None:
    registry = build_command_registry()

    # 1) Unambiguous post-claim "Thanks" dialog closes via single safe close control (no extra reload needed)
    #    + redacts ?sid=SHOP_THANKS_SID inside saved raw_redacted_html + verifies planet switch!
    thanks_modal_html = _AFTER_BF_CLAIMED_HTML.replace(
        "</body>",
        '<div class="se-modal" role="dialog"><p>Claimed ?sid=SHOP_THANKS_SID</p>'
        '<button type="button" class="se-btn" data-close="1">Close</button></div></body>',
    )
    drv_m = _ShopClaimDriver(initial_shop_html=_LIVE_CAPTURE_OFFERS_HTML, after_claim_html=thanks_modal_html)
    lim_m = PageViewLimiter(min_delay_range=(0.0, 0.0))
    with _open_bridge(pg_dsn, client=GameBrowserClient(drv_m, page_limiter=lim_m), limiter=lim_m) as (br_m, _fm):
        res_m = registry.dispatch(
            br_m._facade,
            {"command": "shop_claim_free", "item": "black_friday_gift", "dry_run": False},
            browser_lock=_TrackingLock(),
        )
        assert res_m["ok"] is True and res_m["cleanup_method"] == "dialog_close"
        assert res_m["planet_switch_verified"] is True and drv_m.shop_reloads == 1
        assert ("F_Hauptframe", "close-ctrl:close") in drv_m.native_clicks
        assert "SHOP_THANKS_SID" not in str(res_m) and "se-thanks" in str(res_m["raw_redacted_html"])

    # 2) Post-click TimeoutException & TypeError both run finally: record 1 action + 1 error notif with raw redacted HTML!
    loading_shop_doc = (
        _LIVE_CAPTURE_OFFERS_HTML.replace(
            "5x Multi-Production (24 hours)", "Waiting ?sid=SHOP_WAIT_777 5x Multi-Production (24 hours)"
        )
        .replace('<section class="se-sec" data-sec="angebote">', '<section class="se-sec se-on" data-sec="angebote">')
        .replace('<section class="se-sec se-on" data-sec="urplasma">', '<section class="se-sec" data-sec="urplasma">')
    )
    for idx, post_exc in enumerate(
        (TimeoutException("shop post-click timeout"), TypeError("shop synthetic parse TypeError")), start=1
    ):
        drv_e = _ShopClaimDriver(
            initial_shop_html=loading_shop_doc,
            after_claim_html=loading_shop_doc,
            post_click_exc=post_exc,
            post_click_polls_before_exc=1,
        )
        lim_e = PageViewLimiter(min_delay_range=(0.0, 0.0))
        with _open_bridge(pg_dsn, client=GameBrowserClient(drv_e, page_limiter=lim_e), limiter=lim_e) as (br_e, _fe):
            with pytest.raises(ApiRequestError) as err_e:
                registry.dispatch(
                    br_e._facade,
                    {"command": "shop_claim_free", "item": "black_friday_gift", "dry_run": False},
                    browser_lock=_TrackingLock(),
                )
            assert err_e.value.error_code == "shop_claim_post_click_error"
            assert drv_e.shop_reloads == 2 and drv_e.active_planet_id == 12472
            assert br_e.ctx.db is not None
            acts_e = run_pg_query(
                br_e.ctx.db,
                "SELECT id, executed, details_json FROM action_history WHERE kind = 'SHOP_CLAIM_FREE' ORDER BY id ASC",
            )
            assert len(acts_e) == 1 + idx and int(acts_e[-1]["executed"]) == 1
            assert "SHOP_WAIT_777" not in str(acts_e[-1]["details_json"])
            assert "expshop" in str(acts_e[-1]["details_json"])
            notifs_e = br_e.ctx.db.get_notifications(limit=10)
            err_tag = type(post_exc).__name__
            assert any(
                n["severity"] == "error"
                and "CRITICAL" in str(n["message"])
                and err_tag in str(n["message"])
                and "expshop" in str(n)
                and "SHOP_WAIT_777" not in str(n)
                for n in notifs_e
            )

    # 3) Blocked planet switch -> ok=False, critical_alert=True, loud UNVERIFIED in response & CRITICAL console notif!
    drv_blk = _ShopClaimDriver(
        initial_shop_html=_LIVE_CAPTURE_OFFERS_HTML,
        after_claim_html=_AFTER_BF_CLAIMED_HTML,
        block_planet_switch_error="ElementClickInterceptedException: <iframe id='F_Hauptframe'> intercepts point",
    )
    lim_blk = PageViewLimiter(min_delay_range=(0.0, 0.0))
    with _open_bridge(
        pg_dsn, client=GameBrowserClient(drv_blk, page_limiter=lim_blk), limiter=lim_blk, last_state=_sample_state()
    ) as (br_b, _fb):
        res_b = registry.dispatch(
            br_b._facade,
            {"command": "shop_claim_free", "item": "black_friday_gift", "dry_run": False},
            browser_lock=_TrackingLock(),
        )
        assert res_b["ok"] is False and res_b["cleanup_ok"] is False and res_b["planet_switch_verified"] is False
        assert res_b["critical_alert"] is True
        assert "CRITICAL" in str(res_b["warning"]) and "UNVERIFIED" in str(res_b["warning"])
        assert br_b.ctx.active_planet_confirmed is False
        assert br_b.ctx.db is not None
        notifs_b = br_b.ctx.db.get_notifications(limit=10)
        assert any(
            n["severity"] == "error" and "CRITICAL" in str(n["message"]) and "UNVERIFIED" in str(n["message"])
            for n in notifs_b
        )


def test_shop_claim_free_refuses_bad_item_gates_pause_and_hostile_zero_browser_calls(pg_dsn: str) -> None:
    registry = build_command_registry()
    cases: list[tuple[dict[str, object], dict[str, object], GameState | None, type[BaseException], str | None]] = [
        (
            {"command": "shop_claim_free", "item": "expansion_tier_2"},
            {"paused": False},
            None,
            ApiRequestError,
            "unsupported_shop_free_item",
        ),
        (
            {"command": "shop_claim_free", "item": "black_friday_gift"},
            {"paused": True},
            None,
            ApiRequestError,
            "automation_paused",
        ),
        (
            {"command": "shop_claim_free", "item": "black_friday_gift"},
            {"captcha_blocked": True},
            None,
            AntiBotChallengeError,
            None,
        ),
        (
            {"command": "shop_claim_free", "item": "black_friday_gift"},
            {"login_blocked": True},
            None,
            SpaceInvasionAuthError,
            None,
        ),
        (
            {"command": "shop_claim_free", "item": "black_friday_gift"},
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
            "hostile_alert_active",
        ),
    ]
    for payload, bc, st, exc_cls, exp_code in cases:
        drv = _ShopClaimDriver(initial_shop_html=_LIVE_CAPTURE_OFFERS_HTML, after_claim_html=_AFTER_BF_CLAIMED_HTML)
        lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
        cli = GameBrowserClient(drv, page_limiter=lim, detach_on_close=True)
        with _open_bridge(pg_dsn, client=cli, limiter=lim, bot_control=bc, last_state=st) as (br, factory):
            with pytest.raises(exc_cls) as err:
                registry.dispatch(br._facade, payload, browser_lock=_TrackingLock())
            if exp_code is not None and isinstance(err.value, ApiRequestError):
                assert err.value.error_code == exp_code
            assert factory.calls == 0 and drv.native_clicks == [] and lim.views_last_60s() == 0

    drv_mm = _ShopClaimDriver(initial_shop_html=_LIVE_CAPTURE_OFFERS_HTML, after_claim_html=_AFTER_BF_CLAIMED_HTML)
    lim_mm = PageViewLimiter(min_delay_range=(0.0, 0.0))
    with _open_bridge(pg_dsn, client=GameBrowserClient(drv_mm, page_limiter=lim_mm), limiter=lim_mm) as (br_mm, fac_mm):
        br_mm.state_cache.record_state(_sample_state(universe_id=31), fetched_home=True)
        with pytest.raises(UniverseMismatchError):
            br_mm.state_cache.record_state(_sample_state(universe_id=99), fetched_home=True)
        with pytest.raises(UniverseMismatchError):
            br_mm.handle_command({"command": "shop_claim_free", "item": "black_friday_gift"})
        assert fac_mm.calls == 0 and drv_mm.native_clicks == []


def test_shop_claim_free_live_retro_hidden_fselect_uses_planet_chooser_and_fails_loudly_when_blocked(
    pg_dsn: str,
) -> None:
    from backend.parsing.missions import parse_header_planet_options

    registry = build_command_registry()
    retro_initial = _LIVE_CAPTURE_OFFERS_HTML.replace(_SHOP_HEADER_FSELECT, _render_live_retro_shop_resbar(12472))
    retro_after = _AFTER_BF_CLAIMED_HTML.replace(_SHOP_HEADER_FSELECT, _render_live_retro_shop_resbar(12472))

    # 1) Live RETRO DOM (<div style="display:none;"><form name="fselect"> + #planet-chooser):
    #    hovers .chat_background and clicks #planet-chooser td[onclick] cleanly without false UNVERIFIED alerts.
    drv_ok = _ShopClaimDriver(initial_shop_html=retro_initial, after_claim_html=retro_after)
    lim_ok = PageViewLimiter(min_delay_range=(0.0, 0.0))
    with _open_bridge(pg_dsn, client=GameBrowserClient(drv_ok, page_limiter=lim_ok), limiter=lim_ok) as (br_ok, _fo):
        res_ok = registry.dispatch(
            br_ok._facade,
            {"command": "shop_claim_free", "item": "black_friday_gift", "dry_run": False},
            browser_lock=_TrackingLock(),
        )
        assert res_ok["ok"] is True and res_ok["cleanup_ok"] is True and res_ok["planet_switch_verified"] is True
        assert res_ok["cleanup_method"] == "frame_reload" and res_ok["critical_alert"] is False
        assert res_ok["warning"] == ""
        assert any("chat_background" in h for h in drv_ok.native_hovers)
        assert ("F_Hauptframe", "chooser-planet:12476") in drv_ok.native_clicks
        assert ("F_Hauptframe", "chooser-planet:12472") in drv_ok.native_clicks
        assert drv_ok.active_planet_id == 12472

    # 2) Same live RETRO DOM when #planet-chooser hover is blocked & <form name="fselect"> is display:none ->
    #    refuses hidden <select> fake-click and fails loudly (ok=False, critical_alert=True, CRITICAL UNVERIFIED).
    drv_hid = _ShopClaimDriver(
        initial_shop_html=retro_initial,
        after_claim_html=retro_after,
        block_chooser_hover=True,
    )
    lim_hid = PageViewLimiter(min_delay_range=(0.0, 0.0))
    with _open_bridge(
        pg_dsn, client=GameBrowserClient(drv_hid, page_limiter=lim_hid), limiter=lim_hid, last_state=_sample_state()
    ) as (br_h, _fh):
        res_h = registry.dispatch(
            br_h._facade,
            {"command": "shop_claim_free", "item": "black_friday_gift", "dry_run": False},
            browser_lock=_TrackingLock(),
        )
        assert res_h["ok"] is False and res_h["cleanup_ok"] is False and res_h["planet_switch_verified"] is False
        assert res_h["critical_alert"] is True
        assert "CRITICAL" in str(res_h["warning"]) and "UNVERIFIED" in str(res_h["warning"])
        assert br_h.ctx.active_planet_confirmed is False

    # 3) Chooser cell click intercepted -> loud CRITICAL + UNVERIFIED as before.
    drv_int = _ShopClaimDriver(
        initial_shop_html=retro_initial,
        after_claim_html=retro_after,
        block_planet_switch_error="ElementClickInterceptedException: overlay intercepts #planet-chooser cell",
    )
    lim_int = PageViewLimiter(min_delay_range=(0.0, 0.0))
    with _open_bridge(pg_dsn, client=GameBrowserClient(drv_int, page_limiter=lim_int), limiter=lim_int) as (br_i, _fi):
        res_i = registry.dispatch(
            br_i._facade,
            {"command": "shop_claim_free", "item": "black_friday_gift", "dry_run": False},
            browser_lock=_TrackingLock(),
        )
        assert res_i["ok"] is False and res_i["planet_switch_verified"] is False and res_i["critical_alert"] is True

    # 4) Parser fallback skips form[name="fleet"] target selects and parses #planet-chooser when fselect is absent.
    chooser_only_html = (
        '<form name="fleet"><select name="planet"><option value="999">Fleet Target</option></select></form>'
        + re.sub(
            r'<div style="display:none;"><form\b[^>]*\bname="fselect"[\s\S]*?</form></div>',
            "",
            _render_live_retro_shop_resbar(12476),
        )
    )
    parsed_opts = parse_header_planet_options(chooser_only_html)
    assert [(o.planet_id, o.selected) for o in parsed_opts] == [(12472, False), (12476, True)]
