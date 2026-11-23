"""Unit tests for `page_frames` validation, registry locking, and frame-focus preservation."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
from selenium.common.exceptions import NoSuchElementException
from selenium.webdriver.common.by import By

from backend.parsing import extract_menu_action_links
from backend.runtime.api import ApiRequestError
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.bridge import ALLOWED_MENU_ACTIONS, MENU_ACTION_DENYLIST
from backend.session.client import GameBrowserClient, PageViewLimiter
from tests.e2e.harness import FakeDriver, FakeSpaceInvasionServer


def _make_selenium_like_driver(*, initial_frame: str | None) -> tuple[object, dict[str, object]]:
    state: dict[str, object] = {
        "active_frame": initial_frame,
        "frames": {
            "F_Navi": {
                "id": "F_Navi",
                "name": "F_Navi",
                "url": "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalMenu&sid=tok_sel_1",
                "html": "<html><body><a href='indexInternal.es?action=internalBuildings&sid=tok_sel_1'>B</a></body></html>",
            },
            "F_Hauptframe": {
                "id": "F_Hauptframe",
                "name": "main",
                "url": "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome&sid=tok_sel_1",
                "html": "<html><body><div>Home</div></body></html>",
            },
        },
        "default_content_calls": 0,
    }

    class _FakeElement:
        def __init__(self, fid: str, name: str, url: str) -> None:
            self.fid = fid
            self._attrs = {"id": fid, "name": name, "src": url}

        def get_attribute(self, key: str) -> str | None:
            return self._attrs.get(key)

        def is_displayed(self) -> bool:
            return True

    class _SwitchTo:
        def default_content(self) -> None:
            state["default_content_calls"] = int(state["default_content_calls"]) + 1  # type: ignore[arg-type]
            state["active_frame"] = None

        def frame(self, ref: object) -> None:
            if isinstance(ref, _FakeElement):
                state["active_frame"] = ref.fid
                return
            if isinstance(ref, str) and ref in state["frames"]:  # type: ignore[operator]
                state["active_frame"] = ref
                return
            raise NoSuchElementException(f"Unknown frame {ref!r}")

    class _Driver:
        __module__ = "selenium.webdriver.chrome.webdriver"
        window_handles = ("tab-1",)
        current_url = "https://spaceinvasion.bitmeup.com/indexGame.es?sid=tok_sel_1"

        def __init__(self) -> None:
            self.switch_to = _SwitchTo()

        @property
        def page_source(self) -> str:
            cur = state["active_frame"]
            if isinstance(cur, str):
                return str(state["frames"][cur]["html"])  # type: ignore[index]
            return "<html><body><iframe id='F_Navi'></iframe><iframe id='F_Hauptframe'></iframe></body></html>"

        def find_elements(self, by: str, value: str) -> list[_FakeElement]:
            if state["active_frame"] is None and by == By.CSS_SELECTOR and "iframe" in value:
                frames_map: dict[str, dict[str, str]] = state["frames"]  # type: ignore[assignment]
                return [_FakeElement(fid, info["name"], info["url"]) for fid, info in frames_map.items()]
            return []

        def find_element(self, by: str, value: str) -> _FakeElement:
            if state["active_frame"] is None:
                frames_map: dict[str, dict[str, str]] = state["frames"]  # type: ignore[assignment]
                for fid, info in frames_map.items():
                    if (by == By.ID and fid == value) or (by == By.NAME and info["name"] == value):
                        return _FakeElement(fid, info["name"], info["url"])
            raise NoSuchElementException(f"Not found: {by}={value}")

        def execute_script(self, script: str, *_args: object) -> object:
            cur = state["active_frame"]
            if "frameElement" in script:
                if not isinstance(cur, str):
                    return []
                frames_map: dict[str, dict[str, str]] = state["frames"]  # type: ignore[assignment]
                info = frames_map[cur]
                idx = list(frames_map.keys()).index(cur)
                return [{"id": info["id"], "name": info["name"], "index": idx}]
            if "return location.href" in script:
                if isinstance(cur, str):
                    return state["frames"][cur]["url"]  # type: ignore[index]
                return self.current_url
            return None

    return _Driver(), state


def test_page_frames_registry_and_validation_before_lock() -> None:
    registry = build_command_registry()
    spec = registry.get("page_frames")
    assert spec is not None
    assert spec.needs_browser is True
    assert spec.mutates is False

    lock_entries = 0

    class _RecordingLock:
        def __enter__(self) -> None:
            nonlocal lock_entries
            lock_entries += 1

        def __exit__(self, *_args: object) -> None:
            return None

    dummy_bridge = SimpleNamespace(
        ctx=SimpleNamespace(raise_if_rate_limited=lambda: None, last_state=None),
    )

    bad_payloads: list[dict[str, object]] = [
        {"command": "page_frames", "frame": 123},
        {"command": "page_frames", "frame": True},
        {"command": "page_frames", "frame": ["F_Navi"]},
        {"command": "page_frames", "frame": ""},
        {"command": "page_frames", "frame": "   "},
        {"command": "page_frames", "frame": "f" * 129},
        {"command": "page_frames", "include_html": "true"},
        {"command": "page_frames", "include_html": 1},
        {"command": "page_frames", "include_html": None},
    ]
    for bad in bad_payloads:
        with pytest.raises(ApiRequestError) as err:
            registry.dispatch(dummy_bridge, bad, browser_lock=_RecordingLock())
        assert err.value.status_code == 400
        assert lock_entries == 0

    # Cross-field check: include_html=True without frame must fail validation cleanly.
    srv = FakeSpaceInvasionServer(sid="tok_cross_1")
    drv = FakeDriver(srv)
    called_factory = False

    def _fail_if_called(_port: int) -> GameBrowserClient:
        nonlocal called_factory
        called_factory = True
        return GameBrowserClient(
            drv, min_nav_delay=(0.0, 0.0), page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0))
        )

    cross_bridge = SimpleNamespace(
        ctx=SimpleNamespace(
            raise_if_rate_limited=lambda: None,
            last_state=None,
            client_factory=_fail_if_called,
            debug_port=9222,
            log_dir=None,
        ),
    )
    with pytest.raises(ApiRequestError) as err_cross:
        registry.dispatch(
            cross_bridge,
            {"command": "page_frames", "include_html": True},
            browser_lock=_RecordingLock(),
        )
    assert err_cross.value.status_code == 400
    assert err_cross.value.field == "frame"
    assert lock_entries == 1
    assert called_factory is False


def test_page_frames_acquires_browser_lock_and_preserves_selenium_focus() -> None:
    registry = build_command_registry()
    driver, state = _make_selenium_like_driver(initial_frame="F_Hauptframe")
    limiter = PageViewLimiter(min_delay_range=(0.0, 0.0))

    # Use GameBrowserClient directly inside a FakeBridge matching BrowserBridgeFacade surface.
    lock_entries = 0

    class _RecordingLock:
        def __enter__(self) -> None:
            nonlocal lock_entries
            lock_entries += 1

        def __exit__(self, *_args: object) -> None:
            return None

    fake_bridge = SimpleNamespace(
        ctx=SimpleNamespace(
            raise_if_rate_limited=lambda: None,
            last_state=None,
            active_planet_confirmed=False,
            last_home_fetched=False,
            last_home_at=None,
            bot_control={"captcha_blocked": False},
            client_factory=lambda _p: GameBrowserClient(
                driver,  # type: ignore[arg-type]
                detach_on_close=True,
                min_nav_delay=(0.0, 0.0),
                page_limiter=limiter,
            ),
            debug_port=9222,
            last_url="",
            last_live_command_mono=0.0,
            log_dir=None,
        ),
        is_galaxy_scan_blocking_locked=lambda: False,
    )

    resp = registry.dispatch(
        fake_bridge,
        {"command": "page_frames", "frame": "  F_Navi  ", "include_html": True},
        browser_lock=_RecordingLock(),
    )
    assert lock_entries == 1
    assert resp["ok"] is True
    assert resp["command"] == "page_frames"
    assert resp["frame"] == "F_Navi"
    assert "sid=REDACTED" in str(resp["html"])
    assert "tok_sel_1" not in json.dumps(resp)
    # Frame focus restored to F_Hauptframe and NOT wiped by client.close().
    assert state["active_frame"] == "F_Hauptframe"
    assert limiter.views_last_60s() == 0

    # Match by `id` alias when `name` differs ("main" vs "F_Hauptframe").
    resp_alias = registry.dispatch(
        fake_bridge,
        {"command": "page_frames", "frame": "F_Hauptframe", "include_html": True},
        browser_lock=_RecordingLock(),
    )
    assert resp_alias["frame"] == "main"
    assert "Home" in str(resp_alias["html"])
    assert state["active_frame"] == "F_Hauptframe"


def test_extract_menu_action_links_and_allowlist_denylist_contracts() -> None:
    expected_allowlist = {
        "internalHome",
        "internalBuildings",
        "internalEconomy",
        "internalResearch",
        "internalWeaponFactory",
        "internalDefense",
        "internalFleet",
        "internalGalaxy",
        "internalMessages",
        "internalTransmitter",
        "internalAlien",
        "internalAlienScan",
        "internalAlienShop",
        "internalAlienBossRanking",
        "internalSpacePass",
        "internalSpacia",
        "internalAchievements",
        "internalSynth",
        "internalSpecs",
        "internalUniverse",
        "internalStatistics",
        "internalToplist",
        "internalSettings",
    }
    assert ALLOWED_MENU_ACTIONS == frozenset(expected_allowlist)
    assert MENU_ACTION_DENYLIST == ("shop", "urplasma", "premium", "vip", "buy", "pay", "delete", "logout", "reset")

    html = (
        "<html><body>"
        '<a href="indexInternal.es?action=internalMerchant&amp;sid=tok1">Merchant</a>'
        '<a href="/indexInternal.es?sid=tok1&amp;action=internalBeta&amp;tab=2">Beta</a>'
        '<a href="https://uni1.spaceinvasion.bitmeup.com/indexInternal.es?action=internalGamma"><span>Buy</span> <b>Urplasma</b></a>'
        '<a href="indexGame.es?action=internalGameOnly&amp;sid=tok1">IgnoreGame</a>'
        '<a href="https://shop.example.com/offer?action=internalOffsite">IgnoreOffsite</a>'
        '<a href="#" onclick="p_galaxy()">Galaxy</a>'
        '<a href="javascript:void(0)">JS</a>'
        "</body></html>"
    )
    parsed = extract_menu_action_links(html)
    assert [(item.action, item.text) for item in parsed] == [
        ("internalMerchant", "Merchant"),
        ("internalBeta", "Beta"),
        ("internalGamma", "Buy Urplasma"),
    ]


def _make_menu_nav_driver(
    menu_links: list[tuple[str, str]], *, sid: str = "tok_nav_unit_1"
) -> tuple[object, dict[str, object]]:
    anchors = "".join(f'<a href="indexInternal.es?action={act}&amp;sid={sid}">{label}</a>' for act, label in menu_links)
    state: dict[str, object] = {
        "active_frame": None,
        "frames": {
            "F_Navi": {
                "id": "F_Navi",
                "name": "Navi",
                "url": f"https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalMenu&sid={sid}",
                "html": f"<html><body>{anchors}</body></html>",
            },
            "F_planets": {
                "id": "F_planets",
                "name": "planets",
                "url": f"https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalPlanetsOverview&sid={sid}",
                "html": '<html><body><script id="json-container" type="application/json">{}</script></body></html>',
            },
            "F_Hauptframe": {
                "id": "F_Hauptframe",
                "name": "main",
                "url": f"https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome&sid={sid}",
                "html": "<html><body><div>Home</div></body></html>",
            },
        },
    }

    class _FakeAnchor:
        def __init__(self, href: str, text: str) -> None:
            self._href = href
            self._text = text

        def get_attribute(self, key: str) -> str | None:
            return self._href if key == "href" else None

        def click(self) -> None:
            frames_map: dict[str, dict[str, str]] = state["frames"]  # type: ignore[assignment]
            q_match = re.search(r"action=([A-Za-z0-9_-]+)", self._href)
            act_name = q_match.group(1) if q_match else ""
            frames_map["F_Hauptframe"]["url"] = f"https://spaceinvasion.bitmeup.com/{self._href}"
            frames_map["F_Hauptframe"]["html"] = (
                f"<html><body><div>Screen: {act_name} ({self._text})</div>"
                f"<a href='indexInternal.es?action={act_name}&amp;sid={sid}'>ref</a></body></html>"
            )

    class _FakeFrameEl:
        def __init__(self, fid: str, name: str, url: str) -> None:
            self.fid = fid
            self._attrs = {"id": fid, "name": name, "src": url}

        def get_attribute(self, key: str) -> str | None:
            return self._attrs.get(key)

        def is_displayed(self) -> bool:
            return True

    class _SwitchTo:
        def default_content(self) -> None:
            state["active_frame"] = None

        def frame(self, ref: object) -> None:
            if isinstance(ref, _FakeFrameEl):
                state["active_frame"] = ref.fid
                return
            if isinstance(ref, str) and ref in state["frames"]:  # type: ignore[operator]
                state["active_frame"] = ref
                return
            raise NoSuchElementException(f"Unknown frame {ref!r}")

    class _Driver:
        __module__ = "selenium.webdriver.chrome.webdriver"
        window_handles = ("tab-1",)
        current_url = f"https://spaceinvasion.bitmeup.com/indexGame.es?sid={sid}"

        def __init__(self) -> None:
            self.switch_to = _SwitchTo()

        @property
        def page_source(self) -> str:
            cur = state["active_frame"]
            if isinstance(cur, str):
                return str(state["frames"][cur]["html"])  # type: ignore[index]
            return (
                "<html><body><iframe id='F_Navi' name='Navi'></iframe>"
                "<iframe id='F_planets'></iframe><iframe id='F_Hauptframe'></iframe></body></html>"
            )

        def _matching_anchors(self, selector: str) -> list[_FakeAnchor]:
            m_act = re.search(r'action=([^"\]]+)', selector)
            needle = f"action={m_act.group(1)}" if m_act else selector
            return [
                _FakeAnchor(f"indexInternal.es?action={act}&sid={sid}", lbl)
                for act, lbl in menu_links
                if needle in f"indexInternal.es?action={act}&sid={sid}"
            ]

        def find_elements(self, by: str, value: str) -> list[object]:
            frames_map: dict[str, dict[str, str]] = state["frames"]  # type: ignore[assignment]
            if state["active_frame"] is None and by == By.CSS_SELECTOR and "iframe" in value:
                return [_FakeFrameEl(fid, info["name"], info["url"]) for fid, info in frames_map.items()]
            if state["active_frame"] == "F_planets" and by == By.ID and value == "json-container":
                return _FakeFrameEl("json-container", "json-container", "")
            if state["active_frame"] == "F_Navi" and by == By.CSS_SELECTOR and "action=" in value:
                return list(self._matching_anchors(value))
            return []

        def find_element(self, by: str, value: str) -> object:
            frames_map: dict[str, dict[str, str]] = state["frames"]  # type: ignore[assignment]
            if state["active_frame"] is None:
                for fid, info in frames_map.items():
                    if (by == By.ID and fid == value) or (by == By.NAME and info["name"] == value):
                        return _FakeFrameEl(fid, info["name"], info["url"])
            if state["active_frame"] == "F_planets" and by == By.ID and value == "json-container":
                return _FakeFrameEl("json-container", "json-container", "")
            if state["active_frame"] == "F_Navi" and by == By.CSS_SELECTOR and "action=" in value:
                hits = self._matching_anchors(value)
                if hits:
                    return hits[0]
            raise NoSuchElementException(f"Not found: {by}={value} in {state['active_frame']}")

        def execute_script(self, script: str, *args: object) -> object:
            cur = state["active_frame"]
            if args and isinstance(args[0], _FakeAnchor) and ".click(" in script:
                args[0].click()
                return None
            if "return {" in script and "document.readyState" in script and isinstance(cur, str):
                frames_map: dict[str, dict[str, str]] = state["frames"]  # type: ignore[assignment]
                return {"ready": "complete", "href": frames_map[cur]["url"], "token": None}
            if "frameElement" in script:
                if not isinstance(cur, str):
                    return []
                frames_map = state["frames"]  # type: ignore[assignment]
                info = frames_map[cur]
                return [{"id": info["id"], "name": info["name"], "index": list(frames_map.keys()).index(cur)}]
            if "return location.href" in script:
                if isinstance(cur, str):
                    return state["frames"][cur]["url"]  # type: ignore[index]
                return self.current_url
            if "location.href =" in script and args and isinstance(cur, str):
                target = str(args[0])
                q_act = urlparse(target).query
                m_act = re.search(r"action=([A-Za-z0-9_-]+)", q_act)
                act_name = m_act.group(1) if m_act else ""
                frames_map = state["frames"]  # type: ignore[assignment]
                frames_map[cur]["url"] = target
                frames_map[cur]["html"] = f"<html><body><div>Screen: {act_name}</div></body></html>"
                return None
            return None

    return _Driver(), state


def test_navigate_dynamic_navi_menu_and_denylist_unit() -> None:
    secret_sid = "tok_nav_unit_8877"
    menu_links: list[tuple[str, str]] = [
        ("internalBuildings", "Buildings"),
        ("internalMerchantShop", "Merchant Shop"),
        ("internalMerchant", "Merchant"),
        ("internalPromoMulti", "Details"),
        ("internalPromoMulti", "Free VIP"),
    ]
    for idx, term in enumerate(MENU_ACTION_DENYLIST):
        mixed = term.upper() if idx % 2 == 0 else term.capitalize()
        menu_links.append((f"internal{mixed}Act", "Benign Label"))
        menu_links.append((f"internalTextCheck{idx}", f"Offer {mixed} Deal"))

    driver, _state = _make_menu_nav_driver(menu_links, sid=secret_sid)
    limiter = PageViewLimiter(min_delay_range=(0.0, 0.0))
    registry = build_command_registry()

    class _NoLock:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_args: object) -> None:
            return None

    fake_bridge = SimpleNamespace(
        ctx=SimpleNamespace(
            raise_if_rate_limited=lambda: None,
            last_state=None,
            active_planet_confirmed=False,
            last_home_fetched=False,
            last_home_at=None,
            bot_control={"captcha_blocked": False},
            client_factory=lambda _p: GameBrowserClient(
                driver,  # type: ignore[arg-type]
                detach_on_close=True,
                min_nav_delay=(0.0, 0.0),
                page_limiter=limiter,
            ),
            debug_port=9222,
            last_url="",
            last_live_command_mono=0.0,
            log_dir=None,
        ),
        is_galaxy_scan_blocking_locked=lambda: False,
        state_cache=SimpleNamespace(record_state=lambda *_a, **_kw: None),
        lifecycle=SimpleNamespace(persist_runtime_state=lambda: None),
    )

    # 1. Dynamic menu action present in `Navi` is accepted with allowed_by="menu", no prefix collision.
    res_menu = registry.dispatch(
        fake_bridge,
        {"command": "navigate", "action": "internalMerchant", "include_html": True},
        browser_lock=_NoLock(),
    )
    assert res_menu["ok"] is True
    assert res_menu["allowed_by"] == "menu"
    assert "Screen: internalMerchant (Merchant)" in str(res_menu["html"])
    assert secret_sid not in json.dumps(res_menu)
    views_after_menu = limiter.views_last_60s()
    assert views_after_menu == 1

    # 2. Existing allowlist action returns allowed_by="allowlist".
    res_allow = registry.dispatch(
        fake_bridge,
        {"command": "navigate", "action": "internalBuildings"},
        browser_lock=_NoLock(),
    )
    assert res_allow["ok"] is True
    assert res_allow["allowed_by"] == "allowlist"
    views_after_allow = limiter.views_last_60s()
    assert views_after_allow == 2

    # 3. Absent action, multi-link denylist, and all 9 denylisted action/text pairs fail with 0 page views.
    refused_actions = [
        "internalAbsent",
        "internalMerchantShop",
        "internalPromoMulti",
        *[
            f"internal{term.upper() if idx % 2 == 0 else term.capitalize()}Act"
            for idx, term in enumerate(MENU_ACTION_DENYLIST)
        ],
        *[f"internalTextCheck{idx}" for idx in range(len(MENU_ACTION_DENYLIST))],
    ]
    for bad_action in refused_actions:
        with pytest.raises(ApiRequestError) as err:
            registry.dispatch(
                fake_bridge,
                {"command": "navigate", "action": bad_action},
                browser_lock=_NoLock(),
            )
        assert err.value.status_code == 400
    assert limiter.views_last_60s() == views_after_allow
