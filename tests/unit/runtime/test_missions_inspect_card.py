"""Tests for guarded `missions_inspect(open_card=...)` on live `missions_inspect_28nov.json` markup."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import time

from bs4 import BeautifulSoup, Tag
import pytest
from selenium.common.exceptions import NoAlertPresentException, NoSuchElementException

from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, Resources
from backend.parsing import (
    extract_opened_mission_content,
    inspect_missions_card_target,
    parse_daily_missions_counter,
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


def _wrap_uni_doc(panel_html: str, *, extra_body: str = "", include_tab_btn: bool = True) -> str:
    tab_btn = '<button class="menu__item" data-targetid="uni-tab-missions" data-uid="2">Missions</button>'
    if not include_tab_btn:
        tab_btn = ""
    return (
        "<html><head><title>Overview and events</title></head><body>"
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

_MODAL_AFTER_HTML = _wrap_uni_doc(
    _LIVE_MISSIONS_PANEL_HTML,
    extra_body=(
        '<div class="bmu-q-modal" role="dialog" data-token="CARD_TOK_111">'
        "<h3>Debris Harvest</h3>"
        "<p>Collect 1 debris fields completely. Reward: 20 Bits.</p>"
        '<button type="button" class="bmu-q-confirm">Start mission</button>'
        '<a class="bmu-q-go" href="https://bmu.example/quest?sid=LIVE_SID_999&amp;key=LIVE_KEY_888&amp;token=LIVE_TOK_777">Confirm link</a>'
        "</div>"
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
            _CardElement(self._driver, self._frame, "sub", ch)
            for ch in self._tag.select(selector)
            if isinstance(ch, Tag)
        ]

    def click(self) -> None:
        self._driver.native_clicks.append((self._frame, self._kind))
        if self._kind == "internalUniverse":
            self._driver.frames["F_Hauptframe"]["html"] = self._driver.initial_html
            self._driver.frames["F_Hauptframe"]["url"] = (
                "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalUniverse"
            )
        elif self._kind == "uni-tab-missions":
            self._driver.frames["F_Hauptframe"]["html"] = self._driver.loaded_html
        elif self._kind == "card:Debris Harvest":
            if self._driver.js_alert_on_click is not None:
                self._driver.active_alert = _FakeAlert(self._driver.js_alert_on_click)
            else:
                self._driver.frames["F_Hauptframe"]["html"] = self._driver.after_card_html
        elif self._kind.startswith(("weekly:", "urplasma:", "modal-ctrl:")):
            raise AssertionError(f"Forbidden click recorded on {self._kind}")


class _MissionsCardDriver:
    def __init__(
        self,
        *,
        loaded_html: str = _LOADED_LIVE_DOC,
        after_card_html: str = _MODAL_AFTER_HTML,
        js_alert_on_click: str | None = None,
    ) -> None:
        self.initial_html = _INITIAL_UNI_HTML
        self.loaded_html = loaded_html
        self.after_card_html = after_card_html
        self.js_alert_on_click = js_alert_on_click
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
        if self.current_frame in self.frames:
            return self.frames[self.current_frame]["html"]
        return '<frameset><frame id="F_Navi"/><frame id="F_Hauptframe"/></frameset>'

    def find_element(self, _by: str, value: str) -> object:
        if value in ("F_Navi", "F_Hauptframe"):
            return _FrameRef(value)
        frame = self.current_frame or "F_Hauptframe"
        soup = BeautifulSoup(self.frames[frame]["html"], "html.parser")
        node = soup.select_one(value) if value.startswith(("a", "#", ".", "[")) else None
        if isinstance(node, Tag):
            href = str(node.get("href") or "")
            kind = "internalUniverse" if "internalUniverse" in href else f"el:{node.name}"
            return _CardElement(self, frame, kind, node)
        raise NoSuchElementException(f"Not found: {value!r}")

    def find_elements(self, _by: str, selector: str) -> list[object]:
        if not self.current_frame and "frame" in selector:
            return [_FrameRef("F_Navi"), _FrameRef("F_Hauptframe")]
        frame = self.current_frame or "F_Hauptframe"
        soup = BeautifulSoup(self.frames[frame]["html"], "html.parser")
        out: list[object] = []
        for node in soup.select(selector):
            if not isinstance(node, Tag):
                continue
            href = str(node.get("href") or "")
            tid = str(node.get("data-targetid") or "")
            if "internalUniverse" in href:
                kind = "internalUniverse"
            elif tid == "uni-tab-missions":
                kind = "uni-tab-missions"
            elif "bmu-q-strip-w" in (node.get("class") or []):
                kind = "weekly:Choose a mission!"
            elif "bmu-q-confirm" in (node.get("class") or []) or "bmu-q-go" in (node.get("class") or []):
                kind = f"modal-ctrl:{node.get_text(strip=True)}"
            elif isinstance((tn := node.select_one(".bmu-q-strip-t")), Tag):
                kind = f"card:{' '.join(tn.get_text(' ', strip=True).split())}"
            else:
                kind = f"el:{node.name}"
            out.append(_CardElement(self, frame, kind, node))
        return out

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
            res = registry.dispatch(br._facade, payload, browser_lock=_TrackingLock())
            assert fac.calls == 1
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

    # Price marker inside post-click dialog/control aborts hard after opening without clicking confirm!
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

    # Direct extraction check for weekly control appearing inside opened modal.
    weekly_modal = _wrap_uni_doc(
        _LIVE_MISSIONS_PANEL_HTML,
        extra_body='<div class="bmu-q-modal"><button>Choose a mission! Weekly pick</button></div>',
    )
    ext = extract_opened_mission_content(_LOADED_LIVE_DOC, weekly_modal, card_title="Debris Harvest")
    assert ext.has_price_or_currency is True and ext.blocked_code == "weekly_bar_forbidden"


def test_missions_inspect_open_card_debris_harvest_modal_direct_pick_alert_and_redaction(pg_dsn: str) -> None:
    registry = build_command_registry()

    # 1) Confirm modal opens: returns redacted HTML/text + controls, never clicks confirm, logs 1 action + 1 notification.
    drv_m = _MissionsCardDriver(after_card_html=_MODAL_AFTER_HTML)
    lim_m = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_m = GameBrowserClient(drv_m, page_limiter=lim_m, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_m, limiter=lim_m) as (br, fac):
        res = registry.dispatch(
            br._facade, {"command": "missions_inspect", "open_card": "Debris Harvest"}, browser_lock=_TrackingLock()
        )
        assert fac.calls == 1 and lim_m.views_last_60s() == 1
        assert drv_m.native_clicks == [
            ("F_Navi", "internalUniverse"),
            ("F_Hauptframe", "uni-tab-missions"),
            ("F_Hauptframe", "card:Debris Harvest"),
        ]
        assert res["card_clicked"] is True and res["opened_detected"] is True
        assert res["daily_counter_before"] == "0 / 4" and res["daily_counter_after"] == "0 / 4"
        assert "Start mission" in str(res["opened_text"])
        ctrls = res["confirm_controls"]
        assert isinstance(ctrls, list) and len(ctrls) == 2
        for secret in ("CARD_TOK_111", "LIVE_SID_999", "LIVE_KEY_888", "LIVE_TOK_777"):
            assert secret not in str(res)
        assert res["action_recorded"] is True and res["notification_id"] is not None
        assert br.ctx.db is not None
        acts = run_pg_query(
            br.ctx.db,
            "SELECT kind, executed, dry_run, message FROM action_history WHERE kind = 'MISSIONS_INSPECT_CARD'",
        )
        assert len(acts) == 1 and int(acts[0]["executed"]) == 1 and int(acts[0]["dry_run"]) == 0
        notifs = br.ctx.db.get_notifications(limit=10)
        assert len(notifs) == 1 and notifs[0]["category"] == "missions_inspect"
        assert "Debris Harvest" in str(notifs[0]["message"]) and "0 / 4 -> 0 / 4" in str(notifs[0]["message"])

    # 2) Direct pick without separate modal updates daily counter 0 / 4 -> 1 / 4.
    drv_d = _MissionsCardDriver(after_card_html=_DIRECT_PICK_AFTER_HTML)
    lim_d = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_d = GameBrowserClient(drv_d, page_limiter=lim_d, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_d, limiter=lim_d) as (br2, _fac2):
        res2 = registry.dispatch(
            br2._facade, {"command": "missions_inspect", "open_card": "Debris Harvest"}, browser_lock=_TrackingLock()
        )
        assert res2["card_clicked"] is True and res2["card_picked_or_changed"] is True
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
        assert drv_a.active_alert is not None
        assert drv_a.active_alert.dismissed is True and drv_a.active_alert.accepted is False
        assert "ALERT_SID_555" not in str(res3)
        assert "Alert dialog:" in str(res3["opened_text"])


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
