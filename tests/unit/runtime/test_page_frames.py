"""Unit tests for `page_frames` validation, registry locking, and frame-focus preservation."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from selenium.common.exceptions import NoSuchElementException
from selenium.webdriver.common.by import By

from backend.runtime.api import ApiRequestError
from backend.runtime.api.handlers import build_command_registry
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
