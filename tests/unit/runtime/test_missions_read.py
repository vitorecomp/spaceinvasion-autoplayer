"""Tests for operator-only read-only ``missions_inspect`` (`missions-read`, #1010)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import time

import pytest
from selenium.common.exceptions import NoSuchElementException

from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, Resources
from backend.parsing import (
    parse_missions_panel_state,
    parse_pioneer_path,
    parse_universe_events,
    redact_mission_panel_content,
)
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import ModularGameApiBridge
from backend.runtime.bridge.universe_guard import UniverseMismatchError
import backend.session.client as client_pkg
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, PageViewLimiter

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DISALLOWED_AUTOMATED_DIRS = (
    "backend/planner",
    "backend/session/exec_ops",
    "backend/session/executor",
    "backend/runtime/commander",
)

_SAMPLE_PIO_VIEW: dict[str, object] = {
    "active": True,
    "pending": True,
    "available": False,
    "linked": True,
    "tiers": [
        {
            "id": 1,
            "key": "erste-schritte",
            "name": "First Steps",
            "completed": False,
            "locked": False,
            "running": False,
            "paid": None,
            "claimable": False,
            "tasks": [
                {"key": "chapter", "label": "Complete chapter 1", "goal": 1, "value": 0, "done": False},
                {"key": "mebuli", "label": "Catch 6 Mebuli", "goal": 6, "value": 0, "done": False},
                {"key": "playDays", "label": "Play on 3 different days", "goal": 3, "value": 0, "done": False},
            ],
            "rewards": [
                {"type": "up", "label": "250 Urplasma", "short": "250"},
                {"type": "idt", "label": "10x  Int. Transmitter Free-Game", "short": "10x"},
                {"type": "assi", "label": "all Assistents with Super Power (3 days)", "short": "3d"},
            ],
        },
        {
            "id": 2,
            "key": "aufsteiger",
            "name": "Climber",
            "completed": False,
            "locked": True,
            "running": False,
            "paid": None,
            "claimable": False,
            "tasks": [
                {"key": "chapter", "label": "Complete chapter 3", "goal": 3, "value": 0, "done": False},
                {"key": "playDays", "label": "Play on 7 different days", "goal": 7, "value": 0, "done": False},
            ],
            "rewards": [
                {"type": "up", "label": "500 Urplasma", "short": "500"},
                {"type": "idt", "label": "25x  Int. Transmitter Free-Game", "short": "25x"},
            ],
        },
        {
            "id": 3,
            "key": "veteran",
            "name": "Veteran",
            "completed": False,
            "locked": True,
            "running": False,
            "paid": None,
            "claimable": False,
            "tasks": [
                {"key": "chapter", "label": "Complete chapter 5", "goal": 5, "value": 0, "done": False},
            ],
            "rewards": [
                {"type": "up", "label": "500 Urplasma", "short": "500"},
                {"type": "synth", "label": "20.000.000 Synth energy", "short": "20 M"},
            ],
        },
        {
            "id": 4,
            "key": "legende",
            "name": "Legend",
            "completed": False,
            "locked": True,
            "running": False,
            "paid": None,
            "claimable": False,
            "tasks": [
                {"key": "chapter", "label": "Complete chapter 8", "goal": 8, "value": 0, "done": False},
            ],
            "rewards": [
                {"type": "up", "label": "1.000 Urplasma", "short": "1.000"},
                {"type": "cores", "label": "1x Purple Core", "short": "1x"},
            ],
        },
    ],
    "startsAt": 1789077600,
    "endsAt": 1798757999,
    "now": 1795828951,
    "universe": "RETRO",
}


def _build_initial_universe_html(*, include_missions_tab_btn: bool = True, pio_ajax_sid: str = "PIO_SID_001") -> str:
    btn_missions = (
        '<button class="menu__item" data-targetid="uni-tab-missions" data-uid="2">Missions</button>'
        if include_missions_tab_btn
        else '<button class="menu__item" data-targetid="uni-tab-missions" data-uid="2" style="display:none;">Missions</button>'
    )
    return (
        "<html><head><title>Overview and events</title></head><body>"
        '<nav class="ecoshadow rows-1" id="spaceinvasion-menu">'
        '<button class="menu__item is-active" data-targetid="uni-tab-events" data-uid="1">Events</button>'
        f"{btn_missions}"
        '<button class="menu__item" data-targetid="uni-tab-overview" data-uid="3">Universe overview</button>'
        "</nav>"
        '<div class="menu-panel is-visible" id="uni-tab-events" style="display: block;">'
        '<div class="pio" id="pionier-box">'
        '<div class="pio__title">Pioneer Path</div>'
        '<span class="pio__cd" id="pio-cd">Ends in <b>33 d 21:37:28</b></span>'
        '<div class="pio__sub" id="pio-sub">Mebula Legends launch event</div>'
        '<a class="pio__play" href="https://mebulalegends.bitmeup.com" id="pio-play" target="_blank">Play Mebula Legends</a>'
        '<div class="pio__tiers">'
        '<div class="pio__tier" data-tier="1"><span class="pio__num">1</span><span class="pio__tname">First Steps</span><span class="pio__tstate">Open</span></div>'
        '<div class="pio__tier" data-tier="2"><span class="pio__num">2</span><span class="pio__tname">Climber</span><span class="pio__tstate">Locked</span></div>'
        '<div class="pio__tier" data-tier="3"><span class="pio__num">3</span><span class="pio__tname">Veteran</span><span class="pio__tstate">Locked</span></div>'
        '<div class="pio__tier" data-tier="4"><span class="pio__num">4</span><span class="pio__tname">Legend</span><span class="pio__tstate">Locked</span></div>'
        "</div>"
        f"<script>window.__pio={{view:{json.dumps(_SAMPLE_PIO_VIEW)},txt:{{}},ajax:'indexInternal.es?action=internalPionier&sid={pio_ajax_sid}'}};</script>"
        "</div></div>"
        '<div class="menu-panel" id="uni-tab-missions" style="display: block; max-height: 0px;">'
        '<table><tbody><tr><td class="rahmen"><span>Missions in the BITMEUP network</span></td></tr>'
        '<tr><td class="chat_background"><div id="uni-quests">'
        '<div data-bmu="1" id="uni-q-strip" style="display:none;"></div>'
        '<div class="uq__wait" id="uni-q-wait">Loading missions …</div>'
        '<div hidden="" id="uni-q-none">No missions are available for this account right now.</div>'
        '</div><script src="/js/tpl/bitmeup/QuestList.js?v=1621"></script></td></tr></tbody></table>'
        "</div></body></html>"
    )


def _build_loaded_missions_html(*, with_tokens: bool = True) -> str:
    sid_val = "SECRET_MISSION_SID_9911"
    key_val = "SECRET_BMU_KEY_8822"
    tok_val = "SECRET_BMU_TOKEN_7733"
    auth_val = "SECRET_AUTH_SIG_6644"
    hex_val = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    b64_val = "U2VjcmV0TWlzc2lvbkJhc2U2NFRva2VuVmFsdWU="
    jwt_val = "eyJhbGciOiJIUzI1NiJ9.eyJ1aWQiOjQyfQ.dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    tok_attrs = (
        f' data-token="{tok_val}" data-auth="{auth_val}" data-key="{key_val}" '
        f'data-hex="{hex_val}" data-b64="{b64_val}" data-jwt="{jwt_val}"'
        if with_tokens
        else ""
    )
    query = f"?sid={sid_val}&amp;key={key_val}&amp;token={tok_val}&amp;auth={auth_val}" if with_tokens else ""
    js_blob = (
        f'<script>window.__bmuQ={{sid:"{sid_val}",token:"{tok_val}",auth:"{auth_val}",key:"{key_val}"}};</script>'
        if with_tokens
        else ""
    )
    return (
        "<html><head><title>Overview and events</title></head><body>"
        '<nav class="ecoshadow rows-1" id="spaceinvasion-menu">'
        '<button class="menu__item" data-targetid="uni-tab-events" data-uid="1">Events</button>'
        '<button class="menu__item is-active" data-targetid="uni-tab-missions" data-uid="2">Missions</button>'
        '<button class="menu__item" data-targetid="uni-tab-overview" data-uid="3">Universe overview</button>'
        "</nav>"
        '<div class="menu-panel is-visible" id="uni-tab-missions" style="display: block;">'
        '<table><tbody><tr><td class="rahmen"><span>Missions in the BITMEUP network</span></td></tr>'
        f'<tr><td class="chat_background"><div id="uni-quests"{tok_attrs}>'
        '<div class="bmu-me-missions">'
        '<div class="bmu-q-bar">Choose a mission! · 250 Bits · Week ends in 5d 21:51:42</div>'
        '<div class="bmu-q-head">DAILY MISSIONS 0 / 4</div>'
        f'<div class="bmu-q-card"><a href="https://bmu.example/choose{query}">Escape Flights 10 Bits</a></div>'
        '<div class="bmu-q-card"><button type="button" class="bmu-q-choose">Choose Debris Harvest 20 Bits</button></div>'
        "</div>"
        '<div class="uq__wait" id="uni-q-wait"></div>'
        '<div hidden="" id="uni-q-none">No missions are available for this account right now.</div>'
        f"</div>{js_blob}</td></tr></tbody></table></div></body></html>"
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


class _RecordingFakeClient:
    """Fake browser client recording every method call for read-only missions inspection."""

    def __init__(self, initial_html: str, loaded_html: str) -> None:
        self._initial_html = initial_html
        self._loaded_html = loaded_html
        self.call_log: list[tuple[str, tuple[object, ...], dict[str, object]]] = []
        self.driver = None
        self.main_window_handle = "win-main"

    def __enter__(self) -> _RecordingFakeClient:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def navigate_menu(self, action: str, *, priority: str = "normal") -> str:
        self.call_log.append(("navigate_menu", (action,), {"priority": priority}))
        return self._initial_html

    def open_universe_missions_tab(self, *, timeout_seconds: float = 15.0) -> str:
        self.call_log.append(("open_universe_missions_tab", (), {"timeout_seconds": timeout_seconds}))
        return self._loaded_html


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
class _MissionsFrameRef:
    frame_id: str

    def get_attribute(self, name: str) -> str:
        return self.frame_id if name in ("id", "name") else ""


class _MissionsElement:
    def __init__(
        self, driver: _MissionsDriver, frame_name: str, action: str, *, text: str = "", visible: bool = True
    ) -> None:
        self._driver = driver
        self._frame_name = frame_name
        self._action = action
        self._text = text
        self._visible = visible

    @property
    def text(self) -> str:
        return self._text

    def get_attribute(self, name: str) -> str | None:
        if name == "href":
            return f"indexInternal.es?action={self._action}&sid=DRIVER_SID"
        return None

    def is_displayed(self) -> bool:
        return self._visible

    def click(self) -> None:
        self._driver.native_clicks.append((self._frame_name, self._action))
        self._driver.ops.append(("click", self._frame_name, self._action))
        if self._frame_name == "F_Navi" and self._action == "internalUniverse":
            self._driver.frames["F_Hauptframe"]["url"] = self._driver.universe_url
            self._driver.frames["F_Hauptframe"]["html"] = self._driver.initial_html
            return
        if self._frame_name == "F_Hauptframe" and self._action == "uni-tab-missions":
            self._driver.tab_clicked = True
            return
        raise AssertionError(f"Forbidden click on {self._frame_name}:{self._action}")


class _MissionsSwitchTo:
    def __init__(self, driver: _MissionsDriver) -> None:
        self._driver = driver

    def default_content(self) -> None:
        self._driver.current_frame = ""
        self._driver.ops.append(("switch_default", ""))

    def frame(self, ref: object) -> None:
        target = ref.frame_id if isinstance(ref, _MissionsFrameRef) else str(ref or "")
        self._driver.current_frame = target
        self._driver.ops.append(("switch_frame", target))


class _MissionsDriver:
    """Minimal WebDriver fixture verifying 1 F_Navi click + 1 Missions tab click + polling."""

    def __init__(
        self,
        *,
        initial_html: str,
        loaded_html: str,
        load_after_polls: int = 1,
        missions_tab_visible: bool = True,
        missions_tab_present: bool = True,
    ) -> None:
        self.initial_html = initial_html
        self.loaded_html = loaded_html
        self.load_after_polls = load_after_polls
        self.missions_tab_visible = missions_tab_visible
        self.missions_tab_present = missions_tab_present
        self.tab_clicked = False
        self.hauptframe_reads_after_tab_click = 0
        self.universe_url = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalUniverse"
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
        self.switch_to = _MissionsSwitchTo(self)
        self.native_clicks: list[tuple[str, str]] = []
        self.ops: list[tuple[object, ...]] = []

    @property
    def page_source(self) -> str:
        frame = self.current_frame
        self.ops.append(("page_source", frame))
        if not frame:
            return '<frameset><frame id="F_Navi"/><frame id="F_Hauptframe"/></frameset>'
        if frame == "F_Hauptframe" and self.tab_clicked:
            self.hauptframe_reads_after_tab_click += 1
            if self.hauptframe_reads_after_tab_click >= self.load_after_polls:
                self.frames["F_Hauptframe"]["html"] = self.loaded_html
        return self.frames[frame]["html"]

    def find_elements(self, by: str, value: str) -> list[object]:
        self.ops.append(("find_elements", self.current_frame, by, value))
        if not self.current_frame and "iframe, frame" in value:
            return [_MissionsFrameRef("F_Navi"), _MissionsFrameRef("F_Hauptframe")]
        if self.current_frame == "F_Navi" and "action=internalUniverse" in value:
            return [
                _MissionsElement(self, "F_Navi", "internalUniverse", text="RETRO: Overview and events", visible=True)
            ]
        if self.current_frame == "F_Hauptframe" and "uni-tab-missions" in value:
            if not self.missions_tab_present:
                return []
            return [
                _MissionsElement(
                    self, "F_Hauptframe", "uni-tab-missions", text="Missions", visible=self.missions_tab_visible
                )
            ]
        return []

    def find_element(self, by: str, value: str) -> object:
        self.ops.append(("find_element", self.current_frame, by, value))
        if value in ("F_Navi", "F_Hauptframe"):
            return _MissionsFrameRef(value)
        if self.current_frame == "F_Navi" and "action=internalUniverse" in value:
            return _MissionsElement(self, "F_Navi", "internalUniverse", text="RETRO: Overview and events", visible=True)
        raise NoSuchElementException(f"Element not found: {value!r}")

    def execute_script(self, script: str, *args: object) -> object:
        self.ops.append(("execute_script", self.current_frame, script))
        if "location.href = arguments[0]" in script:
            raise AssertionError("missions_inspect must never inject location.href URLs")
        if "arguments[0].click()" in script:
            raise AssertionError("missions_inspect must never JS-click fallback controls")
        if "return {" in script and "document.readyState" in script and self.current_frame in self.frames:
            return {"ready": "complete", "href": self.frames[self.current_frame]["url"], "token": None}
        if "frameElement" in script:
            if not self.current_frame:
                return []
            keys = list(self.frames.keys())
            return [{"id": self.current_frame, "name": self.current_frame, "index": keys.index(self.current_frame)}]
        if "return document.readyState;" in script:
            return "complete"
        if "location.href" in script:
            return self.frames[self.current_frame]["url"] if self.current_frame in self.frames else self.current_url
        if "arguments[0].scrollIntoView" in script and args:
            return None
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
        planet_id=1,
        name="Home",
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
        active_planet_id=1,
        fleet_alerts=fleet_alerts,
    )


def test_missions_inspect_recording_client_calls_redaction_and_console_events(pg_dsn: str) -> None:
    initial_html = _build_initial_universe_html()
    loaded_html = _build_loaded_missions_html(with_tokens=True)
    client = _RecordingFakeClient(initial_html, loaded_html)
    lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
    lock = _TrackingLock()
    registry = build_command_registry()

    spec = registry.get("missions_inspect")
    assert spec is not None
    assert spec.needs_browser is True
    assert spec.mutates is False

    with _open_bridge(pg_dsn, client=client, limiter=lim) as (br, factory):
        res = registry.dispatch(br._facade, {"command": "missions_inspect"}, browser_lock=lock)
        assert lock.acquire_count == 1
        assert lock.release_count == 1
        assert factory.calls == 1
        assert client.call_log == [
            ("navigate_menu", ("internalUniverse",), {"priority": "interactive"}),
            ("open_universe_missions_tab", (), {"timeout_seconds": 15.0}),
        ]
        assert res["ok"] is True
        assert res["command"] == "missions_inspect"
        assert res["action"] == "internalUniverse"
        assert res["tab"] == "Missions"
        assert res["title"] == "Missions in the BITMEUP network"
        assert res["timed_out"] is False
        assert int(res["html_bytes"]) == len(str(res["panel_html"]))
        assert "DAILY MISSIONS 0 / 4" in str(res["panel_text"])
        assert "Debris Harvest 20 Bits" in str(res["panel_text"])

        serialized = json.dumps(res)
        for leak in (
            "PIO_SID_001",
            "SECRET_MISSION_SID_9911",
            "SECRET_BMU_KEY_8822",
            "SECRET_BMU_TOKEN_7733",
            "SECRET_AUTH_SIG_6644",
            "a1b2c3d4e5f60718293a4b5c6d7e8f90",
            "U2VjcmV0TWlzc2lvbkJhc2U2NFRva2VuVmFsdWU=",
            "dBjftJeZ4CVP-mB92K27uhbUJU1p1r",
        ):
            assert leak not in serialized, f"Secret token leaked in missions_inspect payload: {leak}"

        cats = set(res["redacted_tokens"])  # type: ignore[arg-type]
        assert {"sid", "key", "token", "auth", "jwt", "long_hex", "long_base64"}.issubset(cats)
        assert int(res["redacted_count"]) >= 7

        pio = res["pioneer_path"]
        assert isinstance(pio, dict) and pio["present"] is True
        assert pio["title"] == "Pioneer Path"
        assert pio["subtitle"] == "Mebula Legends launch event"
        assert pio["ends_in"] == "33 d 21:37:28"
        tiers = pio["tiers"]
        assert isinstance(tiers, list) and len(tiers) == 4
        assert tiers[0]["state"] == "Open" and "250 Urplasma" in tiers[0]["rewards"]
        assert tiers[1]["state"] == "Locked" and "500 Urplasma" in tiers[1]["rewards"]
        assert tiers[2]["state"] == "Locked" and "500 Urplasma" in tiers[2]["rewards"]
        assert tiers[3]["state"] == "Locked" and "1.000 Urplasma" in tiers[3]["rewards"]

        br.dashboard()
        br.wait_for_snapshot_rebuild()
        dash = br.dashboard()
        uni_st = dash["universe_status"]
        assert isinstance(uni_st, dict)
        ev_cal = uni_st["event_calendar"]
        assert isinstance(ev_cal, dict)
        special = ev_cal.get("special_events") or []
        assert isinstance(special, list)
        assert any("Pioneer Path" in str(item.get("name") or "") for item in special if isinstance(item, dict))
        assert ev_cal.get("unknown_rows", []) == []


def test_missions_inspect_real_client_exact_one_menu_and_tab_click(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_clk = _FakeClockController(200.0)
    monkeypatch.setattr(client_pkg, "time", fake_clk)

    initial_html = _build_initial_universe_html()
    loaded_html = _build_loaded_missions_html(with_tokens=True)
    driver = _MissionsDriver(initial_html=initial_html, loaded_html=loaded_html, load_after_polls=3)
    lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
    client = GameBrowserClient(driver, page_limiter=lim, detach_on_close=True)
    registry = build_command_registry()

    with _open_bridge(pg_dsn, client=client, limiter=lim) as (br, factory):
        res = registry.dispatch(br._facade, {"command": "missions_inspect"}, browser_lock=_TrackingLock())
        assert factory.calls == 1
        assert driver.native_clicks == [("F_Navi", "internalUniverse"), ("F_Hauptframe", "uni-tab-missions")]
        assert lim.views_last_60s() == 1
        assert fake_clk.sleeps == [0.2, 0.2]
        assert "No missions are available for this account right now." not in str(res["panel_text"])
        assert "Escape Flights 10 Bits" in str(res["panel_text"])


def test_missions_inspect_timeout_15s_no_retry_storm_and_missing_tab(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_clk = _FakeClockController(500.0)
    monkeypatch.setattr(client_pkg, "time", fake_clk)

    still_loading_html = _build_initial_universe_html()
    driver = _MissionsDriver(initial_html=still_loading_html, loaded_html=still_loading_html, load_after_polls=9999)
    lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
    client = GameBrowserClient(driver, page_limiter=lim, detach_on_close=True)
    registry = build_command_registry()

    with _open_bridge(pg_dsn, client=client, limiter=lim) as (br, factory):
        with pytest.raises(ApiRequestError) as err:
            registry.dispatch(br._facade, {"command": "missions_inspect"}, browser_lock=_TrackingLock())
        assert err.value.status_code == 504
        assert err.value.error_code == "missions_load_timeout"
        assert "15.0s" in str(err.value)
        assert "#uni-quests" in str(err.value)
        assert factory.calls == 1
        assert driver.native_clicks == [("F_Navi", "internalUniverse"), ("F_Hauptframe", "uni-tab-missions")]
        assert lim.views_last_60s() == 1
        assert pytest.approx(fake_clk.now - 500.0, abs=0.25) == 15.0

    # Hidden or absent Missions tab fails cleanly with zero fallback clicks.
    driver_hidden = _MissionsDriver(
        initial_html=_build_initial_universe_html(include_missions_tab_btn=False),
        loaded_html=still_loading_html,
        missions_tab_visible=False,
    )
    lim_hidden = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_hidden = GameBrowserClient(driver_hidden, page_limiter=lim_hidden, detach_on_close=True)
    with _open_bridge(pg_dsn, client=cli_hidden, limiter=lim_hidden) as (br_h, _factory_h):
        with pytest.raises(ApiRequestError) as err_h:
            registry.dispatch(br_h._facade, {"command": "missions_inspect"}, browser_lock=_TrackingLock())
        assert err_h.value.error_code == "missions_tab_not_found"
        assert driver_hidden.native_clicks == [("F_Navi", "internalUniverse")]


def test_missions_inspect_yields_to_gates_pause_and_hostile_with_zero_browser_calls(pg_dsn: str) -> None:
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
        client = _RecordingFakeClient("<html></html>", "<html></html>")
        lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
        with _open_bridge(pg_dsn, client=client, limiter=lim, bot_control=bc, last_state=st) as (br, factory):
            with pytest.raises(exc_cls) as err:
                registry.dispatch(br._facade, {"command": "missions_inspect"}, browser_lock=_TrackingLock())
            if expected_code is not None and isinstance(err.value, ApiRequestError):
                assert err.value.error_code == expected_code
            assert factory.calls == 0
            assert client.call_log == []
            assert lim.views_last_60s() == 0

    mismatch_cli = _RecordingFakeClient("<html></html>", "<html></html>")
    lim_mm = PageViewLimiter(min_delay_range=(0.0, 0.0))
    with _open_bridge(pg_dsn, client=mismatch_cli, limiter=lim_mm) as (br_mm, factory_mm):
        br_mm.state_cache.record_state(_sample_state(universe_id=31), fetched_home=True)
        with pytest.raises(UniverseMismatchError):
            br_mm.state_cache.record_state(_sample_state(universe_id=99), fetched_home=True)
        with pytest.raises(UniverseMismatchError):
            br_mm.handle_command({"command": "missions_inspect"})
        assert factory_mm.calls == 0
        assert mismatch_cli.call_log == []

    carried_cli = _RecordingFakeClient("<html></html>", "<html></html>")
    lim_carried = PageViewLimiter(min_delay_range=(0.0, 0.0))
    with _open_bridge(pg_dsn, client=carried_cli, limiter=lim_carried) as (br_c, factory_c):
        br_c.state_cache.record_state(
            _sample_state(
                fleet_alerts=(
                    FleetAlert(
                        mission="ATTACK",
                        hostile=True,
                        summary="Carried attack",
                        target_coords="02:380:12",
                        remaining_seconds=400.0,
                        row_id=9102,
                    ),
                )
            ),
            fetched_home=True,
        )
        br_c.ctx.last_state = None
        with pytest.raises(ApiRequestError) as err_c:
            registry.dispatch(br_c._facade, {"command": "missions_inspect"}, browser_lock=_TrackingLock())
        assert err_c.value.error_code == "hostile_alert_active"
        assert factory_c.calls == 0
        assert carried_cli.call_log == []


def test_parse_pioneer_path_dom_fallback_panel_state_and_redactor() -> None:
    dom_only_html = """
    <div id="pionier-box">
      <div class="pio__title">Pioneer Path</div>
      <div id="pio-sub">Mebula Legends launch event</div>
      <span id="pio-cd">Ends in <b>12 d 04:05:06</b></span>
      <div class="pio__tier" data-tier="1">
        <span class="pio__num">1</span>
        <span class="pio__tname">First Steps</span>
        <span class="pio__tstate">Open</span>
        <li class="pio__task"><span class="pio__tlabel">Catch 6 Mebuli</span></li>
        <div class="pio__rewards"><div class="pio__rw"><span>250 Urplasma</span></div></div>
      </div>
    </div>
    """
    parsed = parse_pioneer_path(dom_only_html)
    assert parsed is not None
    assert parsed.present is True
    assert parsed.ends_in == "12 d 04:05:06"
    assert len(parsed.tiers) == 1
    assert parsed.tiers[0].state == "Open"
    assert parsed.tiers[0].locked is False
    assert parsed.tiers[0].tasks[0].label == "Catch 6 Mebuli"
    assert parsed.tiers[0].rewards == ("250 Urplasma",)

    ev = parse_universe_events(dom_only_html)
    assert ev["unknown_rows"] == []
    special = ev.get("special_events")
    assert isinstance(special, list) and len(special) == 1
    assert "Pioneer Path" in str(special[0]["name"])
    assert parse_pioneer_path("") is None

    st_wait = parse_missions_panel_state('<div id="uni-quests"><div id="uni-q-wait">Loading missions …</div></div>')
    assert st_wait.is_loading is True
    st_none = parse_missions_panel_state(
        '<div id="uni-quests"><div id="uni-q-wait" style="display:none;">Loading missions …</div>'
        '<div id="uni-q-none">No missions are available for this account right now.</div></div>'
    )
    assert st_none.is_loading is False
    assert "No missions are available" in st_none.panel_text

    red = redact_mission_panel_content(
        '<div id="uni-quests" data-custom="abcdef0123456789abcdef0123456789">'
        '<script>var x={token:"TOK_ABC",auth:"AUTH_XYZ"};</script></div>'
    )
    assert (
        "TOK_ABC" not in red.html and "AUTH_XYZ" not in red.html and "abcdef0123456789abcdef0123456789" not in red.html
    )
    assert {"auth", "long_hex", "token"}.issubset(set(red.redacted_tokens))


def test_missions_inspect_operator_only_no_automated_references() -> None:
    forbidden = ("missions_inspect", "uni-tab-missions", "internalPionier", "_universe_missions", "_exec_missions")
    offenders: list[str] = []
    for rel_dir in _DISALLOWED_AUTOMATED_DIRS:
        root = _REPO_ROOT / rel_dir
        for path in sorted(root.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            if any(tok in text for tok in forbidden):
                offenders.append(str(path.relative_to(_REPO_ROOT)))
    assert offenders == [], f"Automated path references missions_inspect/missions tab: {offenders}"
