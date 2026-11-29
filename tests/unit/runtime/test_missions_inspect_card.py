"""Tests for guarded `missions_inspect(open_card=...)` on live `missions_inspect_28nov.json` markup."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import logging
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
    extract_opened_mission_content,
    inspect_dialog_close_candidates,
    inspect_missions_card_target,
    parse_daily_missions_counter,
    parse_header_planet_options,
    redact_mission_panel_content,
)
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import ModularGameApiBridge
from backend.runtime.bridge.universe_guard import UniverseMismatchError
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, PageViewLimiter
from tests.pg_harness import run_pg_query

# Exact sanitized panel markup captured from live `missions_inspect_28nov.json` (2,792 bytes).
_LIVE_MISSIONS_PANEL_HTML = (
    '<div class="menu-panel is-visible" id="uni-tab-missions" style="display: block; max-height: none;">'
    '<div align="center"><table cellpadding="5" cellspacing="0" class="ecoshadow" style="width:100%;max-width:700px;">'
    "<tbody>"
    '<tr><td align="center" class="rahmen"><span style="font-size:16px;font-weight:bolder;">'
    " Missions in the BITMEUP network </span></td></tr>"
    '<tr><td class="chat_background" style="padding:10px 12px 14px;">'
    '<div id="uni-quests"><div data-bmu="1" id="uni-q-strip" style="">'
    '<div class="bmu-q-strip bmu-q-theme-si">'
    '<div class="bmu-q-strip-w" data-weekly="1"><span class="bmu-q-strip-wi">\u2605</span>'
    "<span>Choose a mission!</span><small>250 Bits \u00b7 Week ends in "
    '<i class="bmu-q-cd" data-ziel="1796338800">5d 16:16:40</i></small></div>'
    '<div class="bmu-q-strip-hd"><span>Daily missions</span><span>0 / 4</span></div>'
    '<div class="bmu-q-strip-d">'
    '<div class="bmu-q-strip-c" style="--bq-q:#3bd16f;background-image:url(\'https://spaceinvasion.bitmeup.com/images/quests/si_fleet_points.webp?v=1788975625\')" '
    'title="Finish ships or defense worth 26.000.000 in spice value.">'
    '<span class="bmu-q-strip-bits">26 Bits</span><span class="bmu-q-strip-t">Shipyard Order</span>'
    '<span class="bmu-q-strip-b"><i style="width:1%"></i></span></div>'
    '<div class="bmu-q-strip-c" style="--bq-q:#8a8a96;background-image:url(\'https://spaceinvasion.bitmeup.com/images/quests/si_transport.webp?v=1788975625\')" '
    'title="Launch 28 escape flights.">'
    '<span class="bmu-q-strip-bits">10 Bits</span><span class="bmu-q-strip-t">Escape Flights</span>'
    '<span class="bmu-q-strip-b"><i style="width:57%"></i></span></div>'
    '<div class="bmu-q-strip-c" style="--bq-q:#8a8a96;background-image:url(\'https://spaceinvasion.bitmeup.com/images/quests/si_recycle.webp?v=1788975625\')" '
    'title="Collect 1 debris fields completely.">'
    '<span class="bmu-q-strip-bits">20 Bits</span><span class="bmu-q-strip-t">Debris Harvest</span>'
    '<span class="bmu-q-strip-b"><i style="width:0%"></i></span></div>'
    '<div class="bmu-q-strip-c" style="--bq-q:#f2c94c;background-image:url(\'https://spaceinvasion.bitmeup.com/images/quests/si_premium_spend.webp?v=1788975625\')" '
    'title="Spend 500 Urplasma from your global stock in SpaceInvasion Classic. Universe Urplasma does not count.">'
    '<span class="bmu-q-strip-bits">50 Bits</span><span class="bmu-q-strip-t">Urplasma Mission</span>'
    '<span class="bmu-q-strip-b"><i style="width:0%"></i></span></div>'
    "</div></div></div>"
    '<div class="uq__wait" id="uni-q-wait"></div>'
    '<div hidden="" id="uni-q-none">No missions are available for this account right now.</div>'
    '</div><script src="/js/tpl/bitmeup/QuestList.js?v=1621"></script>'
    "</td></tr></tbody></table></div></div>"
)

# Exact sanitized panel markup captured from live `missions_inspect_after_restart_28nov.json` (1 / 4 complete).
_LIVE_AFTER_RESTART_MISSIONS_PANEL_HTML = (
    '<div class="menu-panel is-visible" id="uni-tab-missions" style="display: block; max-height: none;">'
    '<div align="center"><table cellpadding="5" cellspacing="0" class="ecoshadow" style="width:100%;max-width:700px;">'
    "<tbody>"
    '<tr><td align="center" class="rahmen"><span style="font-size:16px;font-weight:bolder;">'
    " Missions in the BITMEUP network </span></td></tr>"
    '<tr><td class="chat_background" style="padding:10px 12px 14px;">'
    '<div id="uni-quests"><div data-bmu="1" id="uni-q-strip" style="">'
    '<div class="bmu-q-strip bmu-q-theme-si">'
    '<div class="bmu-q-strip-w" data-weekly="1"><span class="bmu-q-strip-wi">\u2605</span>'
    "<span>Choose a mission!</span><small>250 Bits \u00b7 Week ends in "
    '<i class="bmu-q-cd" data-ziel="1796338800">5d 10:05:56</i></small></div>'
    '<div class="bmu-q-strip-hd"><span>Daily missions</span><span>1 / 4</span></div>'
    '<div class="bmu-q-strip-d">'
    '<div class="bmu-q-strip-c done" style="--bq-q:#8a8a96;" title="Collect 1 debris fields completely.">'
    '<span class="bmu-q-strip-bits">\u2713 20 Bits</span><span class="bmu-q-strip-t">Debris Harvest</span>'
    '<span class="bmu-q-strip-b"><i style="width:100%"></i></span></div>'
    '<div class="bmu-q-strip-c" style="--bq-q:#3bd16f;" '
    'title="Finish ships or defense worth 26.000.000 in spice value.">'
    '<span class="bmu-q-strip-bits">26 Bits</span><span class="bmu-q-strip-t">Shipyard Order</span>'
    '<span class="bmu-q-strip-b"><i style="width:8%"></i></span></div>'
    '<div class="bmu-q-strip-c" style="--bq-q:#8a8a96;" title="Launch 28 escape flights.">'
    '<span class="bmu-q-strip-bits">10 Bits</span><span class="bmu-q-strip-t">Escape Flights</span>'
    '<span class="bmu-q-strip-b"><i style="width:61%"></i></span></div>'
    '<div class="bmu-q-strip-c" style="--bq-q:#f2c94c;" '
    'title="Spend 500 Urplasma from your global stock in SpaceInvasion Classic. Universe Urplasma does not count.">'
    '<span class="bmu-q-strip-bits">50 Bits</span><span class="bmu-q-strip-t">Urplasma Mission</span>'
    '<span class="bmu-q-strip-b"><i style="width:0%"></i></span></div>'
    "</div></div></div>"
    '<div class="uq__wait" id="uni-q-wait"></div>'
    '<div hidden="" id="uni-q-none">No missions are available for this account right now.</div>'
    '</div><script src="/js/tpl/bitmeup/QuestList.js?v=1621"></script>'
    "</td></tr></tbody></table></div></div>"
)


def _render_planet_select(active_planet_id: int, planet_ids: tuple[int, ...] = (12472, 12476)) -> str:
    opts = []
    for pid in planet_ids:
        sel = ' selected="selected"' if pid == active_planet_id else ""
        opts.append(
            f'<option value="/indexInternal.es?action=internalUniverse&amp;newPlanet={pid}"{sel}>Planet {pid}</option>'
        )
    return (
        '<form name="fselect" method="post">'
        '<select name="planet" onchange="location.href=this.value">'
        f"{''.join(opts)}</select></form>"
    )


def _swap_active_planet_html(html: str, new_pid: int, planet_ids: tuple[int, ...] = (12472, 12476)) -> str:
    replacement = _render_planet_select(new_pid, planet_ids=planet_ids)
    return re.sub(r'<form\b[^>]*\bname="fselect"[\s\S]*?</form>', replacement, html, count=1)


def _wrap_uni_doc(
    panel_html: str,
    *,
    extra_body: str = "",
    include_tab_btn: bool = True,
    active_planet_id: int = 12472,
    planet_ids: tuple[int, ...] = (12472, 12476),
) -> str:
    tab_btn = '<button class="menu__item" data-targetid="uni-tab-missions" data-uid="2">Missions</button>'
    if not include_tab_btn:
        tab_btn = ""
    header = _render_planet_select(active_planet_id, planet_ids=planet_ids) if planet_ids else ""
    return (
        "<html><head><title>Overview and events</title></head><body>"
        f"{header}"
        '<nav class="ecoshadow rows-1" id="spaceinvasion-menu">'
        '<button class="menu__item is-active" data-targetid="uni-tab-events" data-uid="1">Events</button>'
        f"{tab_btn}</nav>"
        f"{panel_html}{extra_body}</body></html>"
    )


_INITIAL_UNI_HTML = _wrap_uni_doc(
    '<div class="menu-panel" id="uni-tab-missions" style="display:block;">'
    '<div id="uni-quests"><div id="uni-q-strip"></div>'
    '<div class="uq__wait" id="uni-q-wait">Loading missions …</div></div></div>'
)
_LOADED_LIVE_DOC = _wrap_uni_doc(_LIVE_MISSIONS_PANEL_HTML)

_MODAL_BODY = (
    '<div class="bmu-q-modal" role="dialog" data-token="CARD_TOK_111">'
    "<h3>Debris Harvest</h3>"
    "<p>Collect 1 debris fields completely. Reward: 20 Bits.</p>"
    '<button type="button" class="bmu-q-confirm">Start mission</button>'
    '<a class="bmu-q-go" href="https://bmu.example/quest?sid=LIVE_SID_999&amp;key=LIVE_KEY_888&amp;token=LIVE_TOK_777">Confirm link</a>'
    "</div>"
)
_MODAL_WITH_CLOSE_BODY = (
    '<div class="bmu-q-modal" role="dialog" data-token="CARD_TOK_111">'
    '<button type="button" class="bmu-q-close" aria-label="Close">×</button>'
    "<h3>Debris Harvest</h3>"
    "<p>Collect 1 debris fields completely. Reward: 20 Bits.</p>"
    '<button type="button" class="bmu-q-confirm">Start mission</button>'
    '<a class="bmu-q-go" href="https://bmu.example/quest?sid=LIVE_SID_999&amp;key=LIVE_KEY_888&amp;token=LIVE_TOK_777">Confirm link</a>'
    "</div>"
)
_MODAL_AFTER_HTML = _wrap_uni_doc(_LIVE_MISSIONS_PANEL_HTML, extra_body=_MODAL_BODY)
_MODAL_AFTER_WITH_CLOSE_HTML = _wrap_uni_doc(_LIVE_MISSIONS_PANEL_HTML, extra_body=_MODAL_WITH_CLOSE_BODY)
_AMBIGUOUS_CLOSE_AFTER_HTML = _wrap_uni_doc(
    _LIVE_MISSIONS_PANEL_HTML,
    extra_body=_MODAL_BODY.replace(
        "</div>",
        '<button type="button" class="bmu-q-close">Close</button><button type="button" class="bmu-q-cancel">Cancel</button></div>',
    ),
)

_DIRECT_PICK_AFTER_HTML = _wrap_uni_doc(
    _LIVE_MISSIONS_PANEL_HTML.replace("<span>0 / 4</span>", "<span>1 / 4</span>").replace(
        '<span class="bmu-q-strip-t">Debris Harvest</span>',
        '<span class="bmu-q-strip-t">Debris Harvest</span><span class="bmu-q-active">Selected</span>',
    )
)


class _TrackingLock:
    def __enter__(self) -> _TrackingLock:
        return self

    def __exit__(self, *_args: object) -> None:
        pass


class _FakeAlert:
    def __init__(self, text: str) -> None:
        self.text = text
        self.accepted = False
        self.dismissed = False

    def accept(self) -> None:
        self.accepted = True

    def dismiss(self) -> None:
        self.dismissed = True


@dataclass(frozen=True)
class _FrameRef:
    frame_id: str

    def get_attribute(self, name: str) -> str:
        return self.frame_id if name in ("id", "name") else ""


class _SwitchTo:
    def __init__(self, driver: _MissionsCardDriver) -> None:
        self._driver = driver

    def default_content(self) -> None:
        self._driver.current_frame = None

    def frame(self, ref: object) -> None:
        keys = ["F_Navi", "F_Hauptframe"]
        if isinstance(ref, _FrameRef):
            self._driver.current_frame = ref.frame_id
        elif isinstance(ref, int):
            self._driver.current_frame = keys[ref]
        else:
            self._driver.current_frame = str(ref)

    @property
    def alert(self) -> _FakeAlert:
        if self._driver.active_alert is None:
            raise NoAlertPresentException("No JS alert present")
        return self._driver.active_alert


def _classify_tag_kind(node: Tag) -> str:
    href = str(node.get("href") or "")
    tid = str(node.get("data-targetid") or "")
    classes = [str(c) for c in (node.get("class") or [])]
    txt_lower = " ".join(node.get_text(" ", strip=True).split()).lower()
    if (node.name or "") == "option":
        m = re.search(r"newplanet=(\d+)", str(node.get("value") or ""), re.IGNORECASE)
        if m:
            return f"planet-option:{int(m.group(1))}"
    if "internalUniverse" in href:
        return "internalUniverse"
    if tid == "uni-tab-missions":
        return "uni-tab-missions"
    if "bmu-q-strip-w" in classes:
        return "weekly:Choose a mission!"
    if "bmu-q-cf-no" in classes:
        return "close-ctrl:bmu-q-cf-no"
    if "bmu-q-win-x" in classes:
        return "close-ctrl:bmu-q-win-x"
    if "bmu-q-confirm" in classes or "bmu-q-go" in classes or "bmu-q-btn-go" in classes or "bmu-q-trash" in classes:
        return f"modal-ctrl:{node.get_text(strip=True) or classes[0]}"
    if (node.name or "") in ("button", "a") and (
        "close" in " ".join(classes).lower()
        or "cancel" in " ".join(classes).lower()
        or txt_lower in ("×", "close", "cancel")
    ):
        return f"close-ctrl:{txt_lower or 'close'}"
    tn = node.select_one(".bmu-q-strip-t")
    if isinstance(tn, Tag):
        return f"card:{' '.join(tn.get_text(' ', strip=True).split())}"
    return f"el:{node.name}"


def _strip_modals_from_html(html: str, *, confirm_only: bool = False) -> str:
    soup = BeautifulSoup(html, "html.parser")
    css = (
        "#bmu-q-confirm"
        if confirm_only
        else (
            "#bmu-q-overlay, .bmu-q-win, #bmu-q-confirm, .bmu-q-modal, .bmu-modal, [role='dialog'], .modal, .ui-dialog"
        )
    )
    for m in soup.select(css):
        if isinstance(m, Tag):
            m.decompose()
    return str(soup)


class _CardElement:
    def __init__(self, driver: _MissionsCardDriver, frame: str, kind: str, tag: Tag) -> None:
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
        return "display:none" not in str(self._tag.get("style") or "").replace(" ", "").lower()

    def is_enabled(self) -> bool:
        return True

    def find_elements(self, _by: str, selector: str) -> list[_CardElement]:
        return [
            _CardElement(self._driver, self._frame, _classify_tag_kind(ch), ch)
            for ch in self._tag.select(selector)
            if isinstance(ch, Tag)
        ]

    def click(self) -> None:
        self._driver.native_clicks.append((self._frame, self._kind))
        if self._kind == "internalUniverse":
            self._driver.reloaded_count += 1
            self._driver.frames["F_Hauptframe"]["html"] = _swap_active_planet_html(
                self._driver.initial_html, self._driver.active_planet_id, planet_ids=self._driver.planet_ids
            )
            self._driver.frames["F_Hauptframe"]["url"] = (
                f"https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalUniverse&newPlanet={self._driver.active_planet_id}"
            )
        elif self._kind == "uni-tab-missions":
            self._driver.frames["F_Hauptframe"]["html"] = _swap_active_planet_html(
                self._driver.loaded_html, self._driver.active_planet_id, planet_ids=self._driver.planet_ids
            )
        elif self._kind == "card:Debris Harvest":
            self._driver.card_clicked = True
            if self._driver.js_alert_on_click is not None:
                self._driver.active_alert = _FakeAlert(self._driver.js_alert_on_click)
            else:
                self._driver.frames["F_Hauptframe"]["html"] = _swap_active_planet_html(
                    self._driver.after_card_html, self._driver.active_planet_id, planet_ids=self._driver.planet_ids
                )
                if self._driver.after_top_html is not None:
                    self._driver.top_html = self._driver.after_top_html
        elif self._kind.startswith("close-ctrl:"):
            if self._frame == "top":
                if not self._driver.persist_top_overlay:
                    if self._kind == "close-ctrl:bmu-q-cf-no":
                        self._driver.top_html = _strip_modals_from_html(self._driver.top_html, confirm_only=True)
                    else:
                        self._driver.top_html = _strip_modals_from_html(self._driver.top_html)
            else:
                self._driver.frames["F_Hauptframe"]["html"] = _strip_modals_from_html(
                    self._driver.frames["F_Hauptframe"]["html"]
                )
        elif self._kind.startswith("planet-option:"):
            if self._driver.block_planet_switch_error:
                raise ElementClickInterceptedException(self._driver.block_planet_switch_error)
            if self._driver.intercept_planet_while_top_overlay and any(
                m in self._driver.top_html
                for m in ("#bmu-q-overlay", "bmu-q-overlay", "bmu-q-win-body", "bmu-q-confirm")
            ):
                raise ElementClickInterceptedException(
                    'Element <iframe name="Hauptframe" id="F_Hauptframe"></iframe> is not clickable '
                    'at point (644, 392). Other element would receive the click: <div class="bmu-q-win-body">...</div>'
                )
            if self._driver.intercept_planet_until_reload and self._driver.reloaded_count < 2:
                raise ElementClickInterceptedException("Element <iframe id='F_Hauptframe'> intercepts click")
            new_pid = int(self._kind.split(":", 1)[1])
            self._driver.active_planet_id = new_pid
            self._driver.frames["F_Hauptframe"]["html"] = _swap_active_planet_html(
                self._driver.frames["F_Hauptframe"]["html"], new_pid, planet_ids=self._driver.planet_ids
            )
            self._driver.frames["F_Hauptframe"]["url"] = (
                f"https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalUniverse&newPlanet={new_pid}"
            )
        elif self._kind.startswith(("weekly:", "urplasma:", "modal-ctrl:")):
            raise AssertionError(f"Forbidden click recorded on {self._kind}")


class _MissionsCardDriver:
    def __init__(
        self,
        *,
        loaded_html: str = _LOADED_LIVE_DOC,
        after_card_html: str = _MODAL_AFTER_HTML,
        js_alert_on_click: str | None = None,
        after_top_html: str | None = None,
        planet_ids: tuple[int, ...] = (12472, 12476),
        active_planet_id: int = 12472,
        block_planet_switch_error: str | None = None,
        intercept_planet_until_reload: bool = False,
        intercept_planet_while_top_overlay: bool = False,
        persist_top_overlay: bool = False,
        post_click_exc: BaseException | None = None,
        post_click_polls_before_exc: int = 1,
    ) -> None:
        self.planet_ids = planet_ids
        self.active_planet_id = active_planet_id
        self.initial_html = _swap_active_planet_html(_INITIAL_UNI_HTML, active_planet_id, planet_ids=planet_ids)
        self.loaded_html = loaded_html
        self.after_card_html = after_card_html
        self.after_top_html = after_top_html
        self.top_html = '<frameset><frame id="F_Navi"/><frame id="F_Hauptframe"/></frameset>'
        self.js_alert_on_click = js_alert_on_click
        self.block_planet_switch_error = block_planet_switch_error
        self.intercept_planet_until_reload = intercept_planet_until_reload
        self.intercept_planet_while_top_overlay = intercept_planet_while_top_overlay
        self.persist_top_overlay = persist_top_overlay
        self.post_click_exc = post_click_exc
        self.post_click_polls_before_exc = post_click_polls_before_exc
        self.card_clicked = False
        self.reloaded_count = 0
        self.top_reloaded_count = 0
        self.active_alert: _FakeAlert | None = None
        self.native_clicks: list[tuple[str, str]] = []
        self.current_frame: str | None = None
        self.current_url = "https://spaceinvasion.bitmeup.com/indexGame.es?game=SPACEINVASION"
        self.window_handles = ["win-main"]
        self.current_window_handle = "win-main"
        self.switch_to = _SwitchTo(self)
        navi_html = (
            "<html><body><nav>"
            '<a href="indexInternal.es?action=internalUniverse">Universe overview</a>'
            "</nav></body></html>"
        )
        self.frames: dict[str, dict[str, str]] = {
            "F_Navi": {
                "html": navi_html,
                "url": "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalNavi",
            },
            "F_Hauptframe": {
                "html": self.initial_html,
                "url": "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome",
            },
        }

    @property
    def page_source(self) -> str:
        if self.card_clicked and self.post_click_exc is not None and self.current_frame == "F_Hauptframe":
            if self.post_click_polls_before_exc > 0:
                self.post_click_polls_before_exc -= 1
            else:
                exc = self.post_click_exc
                self.post_click_exc = None
                raise exc
        if self.current_frame in self.frames:
            return self.frames[self.current_frame]["html"]
        return self.top_html

    def find_element(self, _by: str, value: str) -> object:
        if value in ("F_Navi", "F_Hauptframe"):
            return _FrameRef(value)
        frame = self.current_frame or "top"
        html = self.frames[frame]["html"] if frame in self.frames else self.top_html
        soup = BeautifulSoup(html, "html.parser")
        node = soup.select_one(value) if value.startswith(("a", "#", ".", "[")) else None
        if isinstance(node, Tag):
            return _CardElement(self, frame, _classify_tag_kind(node), node)
        raise NoSuchElementException(f"Not found: {value!r}")

    def find_elements(self, _by: str, selector: str) -> list[object]:
        if not self.current_frame and "frame" in selector:
            return [_FrameRef("F_Navi"), _FrameRef("F_Hauptframe")]
        frame = self.current_frame or "top"
        html = self.frames[frame]["html"] if frame in self.frames else self.top_html
        soup = BeautifulSoup(html, "html.parser")
        return [
            _CardElement(self, frame, _classify_tag_kind(node), node)
            for node in soup.select(selector)
            if isinstance(node, Tag)
        ]

    def refresh(self) -> None:
        self.top_reloaded_count += 1
        if not self.persist_top_overlay:
            self.top_html = '<frameset><frame id="F_Navi"/><frame id="F_Hauptframe"/></frameset>'
        self.frames["F_Hauptframe"]["html"] = _swap_active_planet_html(
            self.initial_html, self.active_planet_id, planet_ids=self.planet_ids
        )
        self.frames["F_Hauptframe"]["url"] = (
            f"https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome&newPlanet={self.active_planet_id}"
        )

    def execute_script(self, script: str, *_args: object) -> object:
        if "location.href =" in script:
            raise AssertionError("missions_inspect must never inject location.href")
        if ".click()" in script:
            raise AssertionError("missions_inspect must never JS-click fallback controls")
        if "return {" in script and "document.readyState" in script and self.current_frame in self.frames:
            return {"ready": "complete", "href": self.frames[self.current_frame]["url"], "token": None}
        if "frameElement" in script:
            if not self.current_frame:
                return []
            keys = ("F_Navi", "F_Hauptframe")
            return [{"id": self.current_frame, "name": self.current_frame, "index": keys.index(self.current_frame)}]
        if "document.querySelectorAll('frame, iframe')" in script:
            return [{"id": f, "name": f, "index": i} for i, f in enumerate(("F_Navi", "F_Hauptframe"))]
        if "document.readyState" in script:
            return "complete"
        if "location.href" in script:
            return self.frames.get(self.current_frame or "F_Hauptframe", {}).get("url", self.current_url)
        return None


@dataclass
class _Factory:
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
) -> Iterator[tuple[ModularGameApiBridge, _Factory]]:
    factory = _Factory(client)
    br = ModularGameApiBridge(db_url=pg_dsn, log_dir=None, page_limiter=limiter, client_factory=factory)  # type: ignore[arg-type]
    try:
        br.ctx.bot_control.update(dict(bot_control or {"paused": False, "captcha_blocked": False}))
        br.ctx.last_state = last_state
        yield br, factory
    finally:
        br.close()


def _sample_state(*, universe_id: int = 31, fleet_alerts: tuple[FleetAlert, ...] = ()) -> GameState:
    p = PlanetState(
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
        planets=(p,),
        active_planet_id=1,
        fleet_alerts=fleet_alerts,
    )


def test_missions_inspect_default_clicks_nothing_and_preserves_read_only_shape(pg_dsn: str) -> None:
    registry = build_command_registry()
    for payload in (
        {"command": "missions_inspect"},
        {"command": "missions_inspect", "open_card": None},
        {"command": "missions_inspect", "open_card": ""},
    ):
        drv = _MissionsCardDriver()
        lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
        cli = GameBrowserClient(drv, page_limiter=lim, detach_on_close=True)
        with _open_bridge(pg_dsn, client=cli, limiter=lim) as (br, fac):
            views_before = lim.views_last_60s()
            res = registry.dispatch(br._facade, payload, browser_lock=_TrackingLock())
            assert fac.calls == 1 and (lim.views_last_60s() - views_before) == 1 and lim.total_views() == 1
            assert drv.native_clicks == [("F_Navi", "internalUniverse"), ("F_Hauptframe", "uni-tab-missions")]
            assert res["ok"] is True and res["command"] == "missions_inspect"
            assert "open_card" not in res and "card_clicked" not in res
            assert "Debris Harvest" in str(res["panel_text"])
            assert br.ctx.db is not None
            assert run_pg_query(br.ctx.db, "SELECT kind FROM action_history WHERE kind = 'MISSIONS_INSPECT_CARD'") == []
            assert br.ctx.db.get_notifications(limit=10) == []


def test_missions_inspect_open_card_refuses_other_titles_weekly_and_urplasma_zero_browser_calls(pg_dsn: str) -> None:
    registry = build_command_registry()
    bad_cases = (
        ("Choose a mission!", "weekly_bar_forbidden"),
        ("Weekly 250 Bits", "weekly_bar_forbidden"),
        ("Urplasma Mission", "urplasma_mission_forbidden"),
        ("urplasma", "urplasma_mission_forbidden"),
        ("Shipyard Order", "unsupported_mission_open_card"),
        ("Escape Flights", "unsupported_mission_open_card"),
        ("Debris harvest", "unsupported_mission_open_card"),
    )
    for bad_title, exp_code in bad_cases:
        drv = _MissionsCardDriver()
        lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
        cli = GameBrowserClient(drv, page_limiter=lim, detach_on_close=True)
        with _open_bridge(pg_dsn, client=cli, limiter=lim) as (br, fac):
            with pytest.raises(ApiRequestError) as err:
                registry.dispatch(
                    br._facade, {"command": "missions_inspect", "open_card": bad_title}, browser_lock=_TrackingLock()
                )
            assert err.value.status_code == 400
            assert err.value.error_code == exp_code
            assert fac.calls == 0 and drv.native_clicks == [] and lim.views_last_60s() == 0


def test_missions_inspect_open_card_refuses_weekly_bar_markup_and_price_markers(pg_dsn: str) -> None:
    # Sibling Urplasma Mission card on the same panel must NOT block Debris Harvest.
    pre_ok = inspect_missions_card_target(_LIVE_MISSIONS_PANEL_HTML, "Debris Harvest")
    assert pre_ok.blocked_code is None and pre_ok.card is not None
    assert pre_ok.card.bits_text == "20 Bits" and pre_ok.daily_counter.raw_text == "0 / 4"
    assert parse_daily_missions_counter(_LIVE_MISSIONS_PANEL_HTML).raw_text == "0 / 4"

    # Weekly bar spoofed with target text is refused without clicking.
    weekly_spoof = _LIVE_MISSIONS_PANEL_HTML.replace("Choose a mission!", "Debris Harvest")
    assert inspect_missions_card_target(weekly_spoof, "Debris Harvest").blocked_code == "weekly_bar_forbidden"

    registry = build_command_registry()
    # Price marker inside Debris Harvest card aborts BEFORE card click.
    priced_card_doc = _wrap_uni_doc(
        _LIVE_MISSIONS_PANEL_HTML.replace(
            'title="Collect 1 debris fields completely."',
            'title="Costs 50 Urplasma to unlock debris harvest."',
        )
    )
    drv_pre = _MissionsCardDriver(loaded_html=priced_card_doc)
    lim_pre = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_pre = GameBrowserClient(drv_pre, page_limiter=lim_pre, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_pre, limiter=lim_pre) as (br, _fac):
        with pytest.raises(ApiRequestError) as err:
            registry.dispatch(
                br._facade, {"command": "missions_inspect", "open_card": "Debris Harvest"}, browser_lock=_TrackingLock()
            )
        assert err.value.error_code == "mission_price_or_urplasma_detected"
        assert drv_pre.native_clicks == [("F_Navi", "internalUniverse"), ("F_Hauptframe", "uni-tab-missions")]

    # Price marker inside post-click dialog/control aborts hard after opening without clicking confirm,
    # while finally STILL logs 1 action + 1 error notification with raw HTML, reloads frame, and verifies planet switch!
    priced_modal_doc = _wrap_uni_doc(
        _LIVE_MISSIONS_PANEL_HTML,
        extra_body='<div class="bmu-q-modal" role="dialog"><p>Pay 10 UP</p><button class="bmu-q-confirm">Buy 2.99 €</button></div>',
    )
    drv_post = _MissionsCardDriver(after_card_html=priced_modal_doc)
    lim_post = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_post = GameBrowserClient(drv_post, page_limiter=lim_post, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_post, limiter=lim_post) as (br2, _fac2):
        with pytest.raises(ApiRequestError) as err2:
            registry.dispatch(
                br2._facade,
                {"command": "missions_inspect", "open_card": "Debris Harvest"},
                browser_lock=_TrackingLock(),
            )
        assert err2.value.error_code == "mission_price_or_urplasma_detected"
        assert ("F_Hauptframe", "modal-ctrl:Buy 2.99 €") not in drv_post.native_clicks
        assert drv_post.reloaded_count == 2 and drv_post.active_planet_id == 12472
        assert ("F_Hauptframe", "planet-option:12476") in drv_post.native_clicks
        assert ("F_Hauptframe", "planet-option:12472") in drv_post.native_clicks
        assert br2.ctx.db is not None
        acts = run_pg_query(
            br2.ctx.db,
            "SELECT kind, executed, dry_run, details_json FROM action_history WHERE kind = 'MISSIONS_INSPECT_CARD'",
        )
        assert len(acts) == 1 and int(acts[0]["executed"]) == 1 and int(acts[0]["dry_run"]) == 0
        assert "bmu-q-modal" in str(acts[0]["details_json"])
        notifs = br2.ctx.db.get_notifications(limit=10)
        assert len(notifs) == 1 and notifs[0]["severity"] == "error"

    # Direct extraction check for weekly control appearing inside opened modal.
    weekly_modal = _wrap_uni_doc(
        _LIVE_MISSIONS_PANEL_HTML,
        extra_body='<div class="bmu-q-modal"><button>Choose a mission! Weekly pick</button></div>',
    )
    ext = extract_opened_mission_content(_LOADED_LIVE_DOC, weekly_modal, card_title="Debris Harvest")
    assert ext.has_price_or_currency is True and ext.blocked_code == "weekly_bar_forbidden"


def test_missions_inspect_open_card_debris_harvest_modal_direct_pick_alert_and_redaction(pg_dsn: str) -> None:
    registry = build_command_registry()

    # 1) Modal with unambiguous close button: closes dialog cleanly, verifies 12472->12476->12472, logs 1 action + 1 notification.
    p1 = PlanetState(
        planet_id=12472,
        name="P1",
        coords="02:380:12",
        planet_type="planet",
        temperature=20,
        fields_used=10,
        fields_max=200,
        resources=Resources(1000, 500, 300, 100),
        storage=Resources(100_000, 100_000, 100_000, 100_000),
        energy=EnergyBalance(100, 50),
    )
    p2 = PlanetState(
        planet_id=12476,
        name="P2",
        coords="02:380:13",
        planet_type="planet",
        temperature=20,
        fields_used=10,
        fields_max=200,
        resources=Resources(1000, 500, 300, 100),
        storage=Resources(100_000, 100_000, 100_000, 100_000),
        energy=EnergyBalance(100, 50),
    )
    two_planet_st = GameState(
        universe_id=31,
        user_id=100,
        nickname="tester",
        timestamp=time.time(),
        planets=(p1, p2),
        active_planet_id=12472,
    )
    drv_m = _MissionsCardDriver(after_card_html=_MODAL_AFTER_WITH_CLOSE_HTML)
    lim_m = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_m = GameBrowserClient(drv_m, page_limiter=lim_m, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_m, limiter=lim_m, last_state=two_planet_st) as (br, fac):
        res = registry.dispatch(
            br._facade, {"command": "missions_inspect", "open_card": "Debris Harvest"}, browser_lock=_TrackingLock()
        )
        assert fac.calls == 1 and lim_m.views_last_60s() == 3
        assert drv_m.native_clicks == [
            ("F_Navi", "internalUniverse"),
            ("F_Hauptframe", "uni-tab-missions"),
            ("F_Hauptframe", "card:Debris Harvest"),
            ("F_Hauptframe", "close-ctrl:×"),
            ("F_Hauptframe", "planet-option:12476"),
            ("F_Hauptframe", "planet-option:12472"),
        ]
        assert res["ok"] is True and res["card_clicked"] is True and res["opened_detected"] is True
        assert res["cleanup_ok"] is True and res["cleanup_method"] == "dialog_close"
        assert res["planet_switch_verified"] is True and res["warning"] == ""
        assert drv_m.active_planet_id == 12472 and br.ctx.active_planet_confirmed is True
        assert "bmu-q-modal" in str(res["raw_redacted_html"])
        assert res["daily_counter_before"] == "0 / 4" and res["daily_counter_after"] == "0 / 4"
        assert "Start mission" in str(res["opened_text"])
        ctrls = res["confirm_controls"]
        assert isinstance(ctrls, list) and len(ctrls) == 3
        for secret in ("CARD_TOK_111", "LIVE_SID_999", "LIVE_KEY_888", "LIVE_TOK_777"):
            assert secret not in str(res)
        assert res["action_recorded"] is True and res["notification_id"] is not None
        assert br.ctx.db is not None
        acts = run_pg_query(
            br.ctx.db,
            "SELECT kind, executed, dry_run, message, details_json FROM action_history WHERE kind = 'MISSIONS_INSPECT_CARD'",
        )
        assert len(acts) == 1 and int(acts[0]["executed"]) == 1 and int(acts[0]["dry_run"]) == 0
        assert "bmu-q-modal" in str(acts[0]["details_json"])
        notifs = br.ctx.db.get_notifications(limit=10)
        assert len(notifs) == 1 and notifs[0]["category"] == "missions_inspect"
        assert "Debris Harvest" in str(notifs[0]["message"]) and "0 / 4 -> 0 / 4" in str(notifs[0]["message"])

    # 2) Direct pick without separate modal updates daily counter 0 / 4 -> 1 / 4 and reloads frame cleanly.
    drv_d = _MissionsCardDriver(after_card_html=_DIRECT_PICK_AFTER_HTML)
    lim_d = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_d = GameBrowserClient(drv_d, page_limiter=lim_d, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_d, limiter=lim_d) as (br2, _fac2):
        res2 = registry.dispatch(
            br2._facade, {"command": "missions_inspect", "open_card": "Debris Harvest"}, browser_lock=_TrackingLock()
        )
        assert res2["ok"] is True and res2["card_clicked"] is True and res2["card_picked_or_changed"] is True
        assert res2["cleanup_method"] == "frame_reload" and res2["planet_switch_verified"] is True
        assert res2["daily_counter_before"] == "0 / 4" and res2["daily_counter_after"] == "1 / 4"
        assert "1 / 4" in str(res2["panel_after_text"])
        assert br2.ctx.db is not None
        notifs2 = br2.ctx.db.get_notifications(limit=10)
        assert len(notifs2) == 1 and "0 / 4 -> 1 / 4" in str(notifs2[0]["message"])

    # 3) JS alert/confirm is strictly dismissed (never accepted) and redacted.
    drv_a = _MissionsCardDriver(js_alert_on_click="Confirm mission Debris Harvest? sid=ALERT_SID_555")
    lim_a = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_a = GameBrowserClient(drv_a, page_limiter=lim_a, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_a, limiter=lim_a) as (br3, _fac3):
        res3 = registry.dispatch(
            br3._facade, {"command": "missions_inspect", "open_card": "Debris Harvest"}, browser_lock=_TrackingLock()
        )
        assert res3["ok"] is True and res3["cleanup_method"] == "frame_reload"
        assert drv_a.active_alert is not None
        assert drv_a.active_alert.dismissed is True and drv_a.active_alert.accepted is False
        assert "ALERT_SID_555" not in str(res3)
        assert "Alert dialog:" in str(res3["opened_text"])


def test_missions_inspect_bs4_nested_hidden_no_crash_and_close_fallback(pg_dsn: str) -> None:
    nested_hidden_modal = (
        '<div class="bmu-q-modal" role="dialog" data-token="CARD_TOK_NESTED">'
        '<div style="display:none"><span hidden=""><i data-x="1">hidden nested</i></span><b>still hidden</b></div>'
        '<div hidden=""><p style="display:none">outer hidden inner none</p></div>'
        "<h3>Debris Harvest</h3><p>Visible opened content ?sid=NESTED_SID_321</p>"
        '<button type="button" class="bmu-q-confirm">Start mission</button>'
        '<button type="button" class="bmu-q-close">Close</button>'
        '<button type="button" class="bmu-q-cancel">Cancel</button>'
        "</div>"
    )
    redacted = redact_mission_panel_content(nested_hidden_modal)
    assert "hidden nested" not in redacted.text and "outer hidden" not in redacted.text
    assert "Visible opened content" in redacted.text and "NESTED_SID_321" not in redacted.html

    nested_doc = _wrap_uni_doc(_LIVE_MISSIONS_PANEL_HTML, extra_body=nested_hidden_modal)
    ext = extract_opened_mission_content(_LOADED_LIVE_DOC, nested_doc, card_title="Debris Harvest")
    assert ext.opened_detected is True and "Visible opened content" in ext.opened_text
    assert len(parse_header_planet_options(nested_doc)) == 2
    assert inspect_dialog_close_candidates(nested_doc).unambiguous is False

    # Ambiguous Close+Cancel controls fallback cleanly to normal internalUniverse menu click reload.
    registry = build_command_registry()
    drv_nested = _MissionsCardDriver(after_card_html=nested_doc)
    lim_nested = PageViewLimiter(min_delay_range=(0.0, 0.0))
    with _open_bridge(pg_dsn, client=GameBrowserClient(drv_nested, page_limiter=lim_nested), limiter=lim_nested) as (
        br_n,
        _fn,
    ):
        res_n = registry.dispatch(
            br_n._facade, {"command": "missions_inspect", "open_card": "Debris Harvest"}, browser_lock=_TrackingLock()
        )
        assert res_n["ok"] is True and res_n["cleanup_method"] == "frame_reload"
        assert res_n["planet_switch_verified"] is True and drv_nested.reloaded_count == 2
        assert "Visible opened content" in str(res_n["opened_text"]) and "NESTED_SID_321" not in str(res_n)

    # Top-window (`default_content()`) modal close works and triggers reload fallback if planet switch is initially blocked.
    drv_top = _MissionsCardDriver(
        after_card_html=_LOADED_LIVE_DOC,
        after_top_html=(
            '<frameset><frame id="F_Navi"/><frame id="F_Hauptframe"/></frameset>'
            '<div class="bmu-q-modal" role="dialog"><button type="button" class="close">Close</button></div>'
        ),
        intercept_planet_until_reload=True,
    )
    lim_top = PageViewLimiter(min_delay_range=(0.0, 0.0))
    with _open_bridge(pg_dsn, client=GameBrowserClient(drv_top, page_limiter=lim_top), limiter=lim_top) as (br_t, _ft):
        res_t = registry.dispatch(
            br_t._facade, {"command": "missions_inspect", "open_card": "Debris Harvest"}, browser_lock=_TrackingLock()
        )
        assert res_t["ok"] is True and res_t["planet_switch_verified"] is True
        assert res_t["cleanup_method"] == "dialog_close+frame_reload"
        assert ("top", "close-ctrl:close") in drv_top.native_clicks


def test_missions_inspect_finally_records_html_on_errors_and_alerts_unverified_switch(pg_dsn: str) -> None:
    registry = build_command_registry()
    wait_snap_doc = _wrap_uni_doc(
        _LIVE_MISSIONS_PANEL_HTML.replace(
            '<div class="uq__wait" id="uni-q-wait"></div>',
            '<div class="uq__wait" id="uni-q-wait">Waiting ?sid=WAIT_SID_444</div>',
        )
    )
    # 1) Post-click TimeoutException & TypeError both run finally: record 1 action + 1 error notif with raw redacted HTML.
    for idx, post_exc in enumerate(
        (TimeoutException("post-click wait timeout"), TypeError("synthetic post-click parse TypeError")), start=1
    ):
        drv = _MissionsCardDriver(after_card_html=wait_snap_doc, post_click_exc=post_exc, post_click_polls_before_exc=1)
        lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
        cli = GameBrowserClient(drv, page_limiter=lim, detach_on_close=True)
        with _open_bridge(pg_dsn, client=cli, limiter=lim) as (br, _fac):
            with pytest.raises(ApiRequestError) as err:
                registry.dispatch(
                    br._facade,
                    {"command": "missions_inspect", "open_card": "Debris Harvest"},
                    browser_lock=_TrackingLock(),
                )
            assert err.value.error_code == "mission_post_click_error"
            assert drv.reloaded_count == 2 and drv.active_planet_id == 12472
            assert br.ctx.db is not None
            acts = run_pg_query(
                br.ctx.db,
                "SELECT id, kind, executed, dry_run, details_json FROM action_history "
                "WHERE kind = 'MISSIONS_INSPECT_CARD' ORDER BY id ASC",
            )
            assert len(acts) == idx and int(acts[-1]["executed"]) == 1 and int(acts[-1]["dry_run"]) == 0
            details_txt = str(acts[-1]["details_json"])
            assert "WAIT_SID_444" not in details_txt and "uni-q-wait" in details_txt
            notifs = br.ctx.db.get_notifications(limit=10)
            assert len(notifs) == 1 and notifs[0]["severity"] == "error"
            assert "planet_switch_verified=True" in str(notifs[0]["message"])

    # 2) Blocked planet switch after click -> loud warning in BOTH response AND CRITICAL console notification.
    drv_blk = _MissionsCardDriver(
        after_card_html=_MODAL_AFTER_WITH_CLOSE_HTML,
        block_planet_switch_error="ElementClickInterceptedException: <iframe id='F_Hauptframe'> intercepts point",
    )
    lim_blk = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_blk = GameBrowserClient(drv_blk, page_limiter=lim_blk, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_blk, limiter=lim_blk, last_state=_sample_state()) as (br_b, _fb):
        res_b = registry.dispatch(
            br_b._facade, {"command": "missions_inspect", "open_card": "Debris Harvest"}, browser_lock=_TrackingLock()
        )
        assert res_b["ok"] is False and res_b["cleanup_ok"] is False and res_b["planet_switch_verified"] is False
        assert "UNVERIFIED" in str(res_b["warning"]) and "CRITICAL" in str(res_b["warning"])
        assert br_b.ctx.active_planet_confirmed is False
        assert br_b.ctx.db is not None
        notifs_b = br_b.ctx.db.get_notifications(limit=10)
        assert len(notifs_b) == 1 and notifs_b[0]["severity"] == "error"
        assert "CRITICAL" in str(notifs_b[0]["message"]) and "UNVERIFIED" in str(notifs_b[0]["message"])

    # 3) Single-planet header (<2 options) + post-click price refusal raises with loud UNVERIFIED in error response & notif.
    one_planet_price_doc = _wrap_uni_doc(
        _LIVE_MISSIONS_PANEL_HTML,
        extra_body='<div class="bmu-q-modal" role="dialog"><button class="bmu-q-confirm">Buy 99 Urplasma</button></div>',
        planet_ids=(12472,),
    )
    drv_one = _MissionsCardDriver(
        loaded_html=_wrap_uni_doc(_LIVE_MISSIONS_PANEL_HTML, planet_ids=(12472,)),
        after_card_html=one_planet_price_doc,
        planet_ids=(12472,),
    )
    lim_one = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_one = GameBrowserClient(drv_one, page_limiter=lim_one, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_one, limiter=lim_one) as (br_o, _fo):
        with pytest.raises(ApiRequestError) as err_o:
            registry.dispatch(
                br_o._facade,
                {"command": "missions_inspect", "open_card": "Debris Harvest"},
                browser_lock=_TrackingLock(),
            )
        assert err_o.value.error_code == "mission_price_or_urplasma_detected"
        assert "CRITICAL" in str(err_o.value) and "UNVERIFIED" in str(err_o.value)
        assert br_o.ctx.db is not None
        notifs_o = br_o.ctx.db.get_notifications(limit=10)
        assert len(notifs_o) == 1 and notifs_o[0]["severity"] == "error"
        assert "UNVERIFIED" in str(notifs_o[0]["message"])


def test_missions_inspect_open_card_refuses_pause_gates_and_hostile_zero_browser_calls(pg_dsn: str) -> None:
    registry = build_command_registry()
    cases: list[tuple[dict[str, object], GameState | None, type[BaseException], str | None]] = [
        ({"paused": True}, None, ApiRequestError, "automation_paused"),
        ({"captcha_blocked": True}, None, AntiBotChallengeError, None),
        ({"login_blocked": True}, None, SpaceInvasionAuthError, None),
        (
            {"paused": False},
            _sample_state(
                fleet_alerts=(
                    FleetAlert(
                        mission="ATTACK",
                        hostile=True,
                        summary="Hostile incoming",
                        target_coords="02:380:12",
                        remaining_seconds=90.0,
                    ),
                )
            ),
            ApiRequestError,
            "hostile_alert_active",
        ),
    ]
    for bc, st, exc_cls, exp_code in cases:
        drv = _MissionsCardDriver()
        lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
        cli = GameBrowserClient(drv, page_limiter=lim, detach_on_close=True)
        with _open_bridge(pg_dsn, client=cli, limiter=lim, bot_control=bc, last_state=st) as (br, fac):
            with pytest.raises(exc_cls) as err:
                registry.dispatch(
                    br._facade,
                    {"command": "missions_inspect", "open_card": "Debris Harvest"},
                    browser_lock=_TrackingLock(),
                )
            if exp_code is not None and isinstance(err.value, ApiRequestError):
                assert err.value.error_code == exp_code
            assert fac.calls == 0 and drv.native_clicks == [] and lim.views_last_60s() == 0

    drv_mm = _MissionsCardDriver()
    lim_mm = PageViewLimiter(min_delay_range=(0.0, 0.0))
    with _open_bridge(pg_dsn, client=GameBrowserClient(drv_mm, page_limiter=lim_mm), limiter=lim_mm) as (br_mm, fac_mm):
        br_mm.state_cache.record_state(_sample_state(universe_id=31), fetched_home=True)
        with pytest.raises(UniverseMismatchError):
            br_mm.state_cache.record_state(_sample_state(universe_id=99), fetched_home=True)
        with pytest.raises(UniverseMismatchError):
            br_mm.handle_command({"command": "missions_inspect", "open_card": "Debris Harvest"})
        assert fac_mm.calls == 0 and drv_mm.native_clicks == []


def test_missions_overlay_stage0_captures_and_stacked_top_close(pg_dsn: str) -> None:
    registry = build_command_registry()

    # 1) Compare Capture 1 (`missions_inspect_28nov.json` 0/4) & Capture 4 (`missions_inspect_after_restart_28nov.json` 1/4).
    pre_0 = inspect_missions_card_target(_LIVE_MISSIONS_PANEL_HTML, "Debris Harvest")
    post_1 = inspect_missions_card_target(_LIVE_AFTER_RESTART_MISSIONS_PANEL_HTML, "Debris Harvest")
    assert pre_0.daily_counter.raw_text == "0 / 4" and post_1.daily_counter.raw_text == "1 / 4"
    assert post_1.card is not None and "20 Bits" in post_1.card.bits_text
    assert inspect_missions_card_target(_LIVE_AFTER_RESTART_MISSIONS_PANEL_HTML, "Urplasma Mission").blocked_code == (
        "urplasma_mission_forbidden"
    )
    assert inspect_missions_card_target(_LIVE_AFTER_RESTART_MISSIONS_PANEL_HTML, "Choose a mission!").blocked_code == (
        "weekly_bar_forbidden"
    )

    # 2) Stacked `#bmu-q-overlay` (`.bmu-q-win`, `<span class="bmu-q-win-x">×</span>`, `.bmu-q-win-body`)
    #    + `#bmu-q-confirm` (`.bmu-q-cf-no`) in `top` (`default_content()`), while `F_Hauptframe` stays unchanged.
    stacked_top_html = (
        '<frameset><frame id="F_Navi"/><frame id="F_Hauptframe"/></frameset>'
        '<div id="bmu-q-overlay" style="display:flex;" data-token="TOP_OV_TOK_99">'
        '  <div class="bmu-q-win">'
        '    <div class="bmu-q-win-head">'
        '      <span class="bmu-q-win-title">Missions</span>'
        '      <span class="bmu-q-win-x" title="Close">\u00d7</span>'
        "    </div>"
        '    <div class="bmu-q-win-body">'
        '      <div class="bmu-q-card"><h4>Debris Harvest</h4>'
        '        <p class="bmu-q-desc">Collect debris fields near your planet.</p>'
        '        <a class="bmu-q-btn" href="https://bmu.example/quest?sid=TOP_SID_777">Go</a>'
        '        <span class="bmu-q-trash" title="Discard"></span></div>'
        "    </div>"
        "  </div>"
        "</div>"
        '<div id="bmu-q-confirm">'
        '  <div class="bmu-q-cf"><div class="bmu-q-cf-text">Confirm mission choice?</div>'
        '    <div class="bmu-q-cf-btns"><button type="button" class="bmu-q-cf-no">No</button></div>'
        "  </div>"
        "</div>"
    )
    drv_stack = _MissionsCardDriver(
        after_card_html=_LOADED_LIVE_DOC,
        after_top_html=stacked_top_html,
        intercept_planet_while_top_overlay=True,
    )
    lim_stack = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_stack = GameBrowserClient(drv_stack, page_limiter=lim_stack, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_stack, limiter=lim_stack, last_state=_sample_state()) as (br_s, _fs):
        res_s = registry.dispatch(
            br_s._facade, {"command": "missions_inspect", "open_card": "Debris Harvest"}, browser_lock=_TrackingLock()
        )
        assert res_s["ok"] is True and res_s["opened_detected"] is True
        assert res_s["cleanup_ok"] is True and res_s["overlay_gone"] is True
        assert res_s["cleanup_method"] == "dialog_close" and res_s["planet_switch_verified"] is True
        assert ("top", "close-ctrl:bmu-q-cf-no") in drv_stack.native_clicks
        assert ("top", "close-ctrl:bmu-q-win-x") in drv_stack.native_clicks
        assert drv_stack.native_clicks.index(("top", "close-ctrl:bmu-q-cf-no")) < drv_stack.native_clicks.index(
            ("top", "close-ctrl:bmu-q-win-x")
        )
        assert drv_stack.top_reloaded_count == 0 and "bmu-q-win-body" in str(res_s["top_raw_redacted_html"])
        assert "TOP_SID_777" not in str(res_s) and "TOP_OV_TOK_99" not in str(res_s)
        assert "bmu-q-win-body" in str(res_s["opened_text"]) or "Missions" in str(res_s["opened_text"])
        assert br_s.ctx.db is not None
        acts_s = run_pg_query(
            br_s.ctx.db,
            "SELECT details_json FROM action_history WHERE kind = 'MISSIONS_INSPECT_CARD'",
        )
        assert len(acts_s) == 1 and "bmu-q-win-body" in str(acts_s[0]["details_json"])
        assert "TOP_SID_777" not in str(acts_s[0]["details_json"])


def test_missions_overlay_stage0_top_reload_crash_and_persistent_failure(
    pg_dsn: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry = build_command_registry()
    overlay_with_close = (
        '<frameset><frame id="F_Navi"/><frame id="F_Hauptframe"/></frameset>'
        '<div id="bmu-q-overlay" style="display:flex;"><div class="bmu-q-win">'
        '<span class="bmu-q-win-x">\u00d7</span>'
        '<div class="bmu-q-win-body">Debris Harvest ?sid=ERR_TOP_SID_11</div></div></div>'
    )
    unclosable_top_html = (
        '<frameset><frame id="F_Navi"/><frame id="F_Hauptframe"/></frameset>'
        '<div id="bmu-q-overlay" style="display:flex;">'
        '  <div class="bmu-q-win"><div class="bmu-q-win-body">Debris Harvest overlay ?sid=NOCLOSE_SID_33</div></div>'
        "</div>"
    )

    # 3) Capture 3 simulation: overlay without `.bmu-q-win-x` intercepts `F_Hauptframe` until `top_reload` clears it.
    drv_uncl = _MissionsCardDriver(
        after_card_html=_LOADED_LIVE_DOC,
        after_top_html=unclosable_top_html,
        intercept_planet_while_top_overlay=True,
    )
    lim_uncl = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_uncl = GameBrowserClient(drv_uncl, page_limiter=lim_uncl, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_uncl, limiter=lim_uncl) as (br_u, _fu):
        res_u = registry.dispatch(
            br_u._facade, {"command": "missions_inspect", "open_card": "Debris Harvest"}, browser_lock=_TrackingLock()
        )
        assert res_u["ok"] is True and res_u["cleanup_ok"] is True and res_u["overlay_gone"] is True
        assert res_u["cleanup_method"] == "top_reload" and res_u["planet_switch_verified"] is True
        assert drv_uncl.top_reloaded_count == 1 and "NOCLOSE_SID_33" not in str(res_u)

    # 4) Capture 2 post-click TypeError with top `#bmu-q-overlay` open -> finally closes `.bmu-q-win-x`, records top HTML.
    drv_err = _MissionsCardDriver(
        after_card_html=_LOADED_LIVE_DOC,
        after_top_html=overlay_with_close,
        intercept_planet_while_top_overlay=True,
        post_click_exc=TypeError("argument of type 'NoneType' is not iterable"),
        post_click_polls_before_exc=0,
    )
    lim_err = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_err = GameBrowserClient(drv_err, page_limiter=lim_err, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_err, limiter=lim_err) as (br_e, _fe):
        with pytest.raises(ApiRequestError) as err_e:
            registry.dispatch(
                br_e._facade,
                {"command": "missions_inspect", "open_card": "Debris Harvest"},
                browser_lock=_TrackingLock(),
            )
        assert err_e.value.error_code == "mission_post_click_error"
        assert ("top", "close-ctrl:bmu-q-win-x") in drv_err.native_clicks
        assert br_e.ctx.db is not None
        acts_e = run_pg_query(
            br_e.ctx.db,
            "SELECT details_json FROM action_history WHERE kind = 'MISSIONS_INSPECT_CARD' ORDER BY id DESC LIMIT 1",
        )
        assert len(acts_e) == 1 and "bmu-q-win-body" in str(acts_e[0]["details_json"])
        assert "NoneType" in str(acts_e[0]["details_json"]) and "ERR_TOP_SID_11" not in str(acts_e[0]["details_json"])

    # 5) Persistent `#bmu-q-overlay` that refuses to vanish even after top_reload -> loud CRITICAL, ok=False, overlay_gone=False.
    drv_pers = _MissionsCardDriver(
        after_card_html=_LOADED_LIVE_DOC,
        after_top_html=unclosable_top_html,
        intercept_planet_while_top_overlay=True,
        persist_top_overlay=True,
    )
    lim_pers = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_pers = GameBrowserClient(drv_pers, page_limiter=lim_pers, detach_on_close=True)
    with caplog.at_level(logging.ERROR):
        with _open_bridge(pg_dsn, client=cli_pers, limiter=lim_pers) as (br_p, _fp):
            res_p = registry.dispatch(
                br_p._facade,
                {"command": "missions_inspect", "open_card": "Debris Harvest"},
                browser_lock=_TrackingLock(),
            )
            assert res_p["ok"] is False and res_p["cleanup_ok"] is False and res_p["overlay_gone"] is False
            assert "CRITICAL:" in str(res_p["warning"]) and "overlay_gone=False" in str(res_p["warning"])
            assert br_p.ctx.db is not None
            notifs_p = br_p.ctx.db.get_notifications(limit=10)
            assert any(
                n["severity"] == "error"
                and "CRITICAL:" in str(n["message"])
                and "overlay_gone=False" in str(n["message"])
                for n in notifs_p
            )
    assert any("overlay_gone=False" in r.message for r in caplog.records)
