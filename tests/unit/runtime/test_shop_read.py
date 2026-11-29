"""Tests for operator-only read-only ``shop_inspect`` (`shop-read`, #914)."""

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
from backend.parsing import parse_shop_inspect_summary, parse_shop_upgrades
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import MENU_ACTION_DENYLIST, ModularGameApiBridge
from backend.runtime.bridge.universe_guard import UniverseMismatchError
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, PageViewLimiter

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DISALLOWED_AUTOMATED_DIRS = (
    "backend/planner",
    "backend/session/exec_ops",
    "backend/session/executor",
    "backend/runtime/commander",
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
    """Fake browser client recording every method call."""

    def __init__(self, html: str) -> None:
        self._html = html
        self.call_log: list[tuple[str, tuple[object, ...], dict[str, object]]] = []
        self.driver = None
        self.main_window_handle = "win-main"

    def __enter__(self) -> _RecordingFakeClient:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def navigate_menu(self, action: str, *, priority: str = "normal") -> str:
        self.call_log.append(("navigate_menu", (action,), {"priority": priority}))
        return self._html


class _ShopAnchor:
    def __init__(self, driver: _ShopDriver, frame_name: str, action: str, *, visible: bool = True) -> None:
        self._driver = driver
        self._frame_name = frame_name
        self._action = action
        self._visible = visible

    def is_displayed(self) -> bool:
        return self._visible

    def click(self) -> None:
        self._driver.native_clicks.append((self._frame_name, self._action))
        self._driver.ops.append(("click", self._frame_name, self._action))
        if self._frame_name != "F_Navi":
            raise AssertionError(f"Forbidden click inside non-Navi frame {self._frame_name!r}")
        if self._action == "internalShop":
            self._driver.frames["F_Hauptframe"]["url"] = self._driver.shop_url
            self._driver.frames["F_Hauptframe"]["html"] = self._driver.shop_html


class _ShopSwitchTo:
    def __init__(self, driver: _ShopDriver) -> None:
        self._driver = driver

    def default_content(self) -> None:
        self._driver.current_frame = ""
        self._driver.ops.append(("switch_default", ""))

    def frame(self, ref: object) -> None:
        target = ref.frame_id if isinstance(ref, _ShopFrameRef) else str(ref or "")
        self._driver.current_frame = target
        self._driver.ops.append(("switch_frame", target))


@dataclass(frozen=True)
class _ShopFrameRef:
    frame_id: str

    def get_attribute(self, name: str) -> str:
        return self.frame_id if name in ("id", "name") else ""


class _ShopDriver:
    """Minimal WebDriver fixture verifying 1 F_Navi link click and 1 F_Hauptframe read."""

    def __init__(self, *, navi_links: list[tuple[str, str, bool]], shop_url: str, shop_html: str) -> None:
        self.navi_links = navi_links
        self.shop_url = shop_url
        self.shop_html = shop_html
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
        self.ops: list[tuple[object, ...]] = []
        self.page_source_reads: list[str] = []

    @property
    def page_source(self) -> str:
        frame = self.current_frame
        self.page_source_reads.append(frame)
        self.ops.append(("page_source", frame))
        if not frame:
            return '<frameset><frame id="F_Navi"/><frame id="F_Hauptframe"/></frameset>'
        return self.frames[frame]["html"]

    def _anchors_for_current_frame(self) -> list[_ShopAnchor]:
        if self.current_frame != "F_Navi":
            return []
        return [_ShopAnchor(self, "F_Navi", act, visible=vis) for act, _txt, vis in self.navi_links]

    def find_elements(self, by: str, value: str) -> list[object]:
        self.ops.append(("find_elements", self.current_frame, by, value))
        if not self.current_frame and "iframe, frame" in value:
            return [_ShopFrameRef("F_Navi"), _ShopFrameRef("F_Hauptframe")]
        if self.current_frame == "F_Navi" and "action=internalShop" in value:
            return [a for a in self._anchors_for_current_frame() if a._action == "internalShop"]
        return []

    def find_element(self, by: str, value: str) -> object:
        self.ops.append(("find_element", self.current_frame, by, value))
        if value in ("F_Navi", "F_Hauptframe"):
            return _ShopFrameRef(value)
        if self.current_frame == "F_Navi" and "action=internalShop" in value:
            matches = [a for a in self._anchors_for_current_frame() if a._action == "internalShop"]
            if matches:
                return matches[0]
        raise NoSuchElementException(f"Element not found: {value!r}")

    def execute_script(self, script: str, *args: object) -> object:
        self.ops.append(("execute_script", self.current_frame, script))
        if "location.href = arguments[0]" in script:
            raise AssertionError("shop_inspect must never inject location.href URLs")
        if "arguments[0].click()" in script:
            raise AssertionError("shop_inspect must never JS-click fallback controls")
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
        if "arguments[0].scrollIntoView" in script and args and isinstance(args[0], _ShopAnchor):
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


def test_navigate_internal_shop_stays_refused_with_denylisted_menu_action(pg_dsn: str) -> None:
    assert "shop" in MENU_ACTION_DENYLIST
    assert "urplasma" in MENU_ACTION_DENYLIST

    registry = build_command_registry()
    lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
    client = _RecordingFakeClient("<html></html>")
    with _open_bridge(pg_dsn, client=client, limiter=lim) as (br, _factory):
        for payload in (
            {"command": "navigate", "action": "internalShop"},
            {"command": "navigate", "action": "internalShop", "source": "menu"},
            {"command": "navigate", "action": "internalShop", "source": "allowlist"},
            {"command": "navigate", "action": "internalUrplasmaPack"},
        ):
            with pytest.raises(ApiRequestError) as err:
                registry.dispatch(br._facade, payload, browser_lock=_TrackingLock())
            assert err.value.error_code == "denylisted_menu_action"
        assert client.call_log == []
        assert lim.views_last_60s() == 0


def test_shop_inspect_recording_client_exact_one_click_read_and_redaction(pg_dsn: str) -> None:
    secret_sid = "SECRET_SHOP_SID_774411"
    raw_html = (
        f"<html><head><title>Urplasma Shop</title></head>"
        f"<body><div>Global Urplasma: 1.250 | Uni Urplasma: 340</div>"
        f'<a href="indexInternal.es?action=internalShop&sid={secret_sid}">Refresh</a>'
        f'<script>var sid = "{secret_sid}";</script></body></html>'
    )
    client = _RecordingFakeClient(raw_html)
    lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
    lock = _TrackingLock()
    registry = build_command_registry()

    spec = registry.get("shop_inspect")
    assert spec is not None
    assert spec.needs_browser is True
    assert spec.mutates is False

    with _open_bridge(pg_dsn, client=client, limiter=lim) as (br, factory):
        res = registry.dispatch(br._facade, {"command": "shop_inspect"}, browser_lock=lock)
        assert lock.acquire_count == 1
        assert lock.release_count == 1
        assert factory.calls == 1
        assert client.call_log == [("navigate_menu", ("internalShop",), {"priority": "interactive"})]
        assert res["ok"] is True
        assert res["command"] == "shop_inspect"
        assert res["action"] == "internalShop"
        assert res["title"] == "Urplasma Shop"
        assert res["global_urplasma"] == 1250
        assert res["uni_urplasma"] == 340
        assert int(res["html_bytes"]) == len(str(res["html"]))
        assert secret_sid not in json.dumps(res)
        assert "sid=REDACTED" in str(res["html"])


def test_shop_inspect_real_client_exact_one_navi_click_and_missing_link(pg_dsn: str) -> None:
    secret_sid = "REAL_CLI_SHOP_9988"
    shop_url = f"https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalShop&sid={secret_sid}"
    shop_html = (
        "<html><head><title>Urplasma Shop</title></head>"
        '<body><span data-global-urplasma="2500">Global: 2.500</span>'
        '<span data-uni-urplasma="95">Uni: 95</span>'
        f'<form action="indexInternal.es?action=buySlot&sid={secret_sid}">'
        '<button type="submit">Buy</button></form></body></html>'
    )
    drv = _ShopDriver(
        navi_links=[("internalShopPrefix", "Other", True), ("internalShop", "Urplasma Shop", True)],
        shop_url=shop_url,
        shop_html=shop_html,
    )
    lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli = GameBrowserClient(
        drv,  # type: ignore[arg-type]
        detach_on_close=True,
        min_nav_delay=(0.0, 0.0),
        page_limiter=lim,
    )
    registry = build_command_registry()

    with _open_bridge(pg_dsn, client=cli, limiter=lim) as (br, factory):
        res = registry.dispatch(br._facade, {"command": "shop_inspect"}, browser_lock=_TrackingLock())
        assert factory.calls == 1
        assert drv.native_clicks == [("F_Navi", "internalShop")]
        assert drv.page_source_reads == ["F_Hauptframe"]
        assert lim.views_last_60s() == 1
        assert res["title"] == "Urplasma Shop"
        assert res["global_urplasma"] == 2500
        assert res["uni_urplasma"] == 95
        assert secret_sid not in json.dumps(res)
        assert "sid=REDACTED" in str(res["html"])

    # Missing visible internalShop link in F_Navi fails cleanly without JS URL fallback.
    drv_missing = _ShopDriver(
        navi_links=[("internalBuildings", "Buildings", True)], shop_url=shop_url, shop_html=shop_html
    )
    lim_missing = PageViewLimiter(min_delay_range=(0.0, 0.0))
    cli_missing = GameBrowserClient(
        drv_missing,  # type: ignore[arg-type]
        detach_on_close=True,
        min_nav_delay=(0.0, 0.0),
        page_limiter=lim_missing,
    )
    with _open_bridge(pg_dsn, client=cli_missing, limiter=lim_missing) as (br_missing, _):
        views_before = lim_missing.views_last_60s()
        with pytest.raises(ApiRequestError) as err_missing:
            registry.dispatch(br_missing._facade, {"command": "shop_inspect"}, browser_lock=_TrackingLock())
        assert err_missing.value.error_code == "shop_menu_link_not_found"
        assert drv_missing.native_clicks == []
        assert (lim_missing.views_last_60s() - views_before) == 1 and lim_missing.total_views() == 1


def test_parse_shop_inspect_summary_formats() -> None:
    s1 = parse_shop_inspect_summary(
        "<html><body><h1>Shop Center</h1><script>var global=999999; uni=888888;</script>"
        "<p>Global Urplasma: 1.250 | Uni Urplasma: 340</p></body></html>"
    )
    assert s1.title == "Shop Center"
    assert s1.urplasma_shown is None
    assert s1.global_urplasma == 1250
    assert s1.uni_urplasma == 340

    s2 = parse_shop_inspect_summary(
        "<html><head><title>Plain Shop</title></head><body><div>No balance shown</div></body></html>"
    )
    assert s2.title == "Plain Shop"
    assert s2.urplasma_shown is None
    assert s2.global_urplasma is None
    assert s2.uni_urplasma is None

    # Black Friday task prose ("Use a total of 15.000 Global Urplasma ...") must never match as balance.
    s3 = parse_shop_inspect_summary(
        "<html><head><title>Spaceinvasion</title></head><body>"
        '<div class="se" id="se" data-balance="0">'
        '<div class="se-x se-bar"><span class="se-bar-t">Urplasma</span>'
        '<span class="se-bal"><i class="se-upi"></i>0</span></div>'
        '<div class="se-x se-task"><b>Buy a total of 15.000 Urplasma</b></div>'
        '<div class="se-x se-task"><b>Use a total of 15.000 Global Urplasma (not Universe specific)</b></div>'
        '</div><script>window.seShop={"opts":[],"balance":0};</script></body></html>'
    )
    assert s3.urplasma_shown == 0
    assert s3.global_urplasma is None
    assert s3.uni_urplasma is None


def test_parse_shop_upgrades_and_inspect_returns_id1_and_id2(pg_dsn: str) -> None:
    secret_sid = "LIVE_SHOP_SID_55123"
    live_style_html = (
        "<html><head><title>Spaceinvasion</title></head><body>"
        '<div class="se" id="se" data-balance="0">'
        '<div class="se-x se-bar"><span class="se-bar-t">Urplasma</span><span class="se-bal">0</span></div>'
        '<section class="se-sec" data-sec="angebote">'
        '<div class="se-x se-task"><b>Use a total of 15.000 Global Urplasma (not Universe specific)</b></div>'
        "</section>"
        '<section class="se-sec" data-sec="upgrades"><div class="se-tiles">'
        '<div class="se-x se-tile"><b>More planet fields</b><span>+10 building fields on all planets</span>'
        '<div class="se-tile-row"><span class="se-cnt">0 / 20</span>'
        f'<button class="se-btn se-btn--up" data-p="300" data-t="More planet fields" '
        f'data-v="+10 building fields on all planets" '
        f'data-url="indexInternal.es?action=internalShop&amp;subAction=buy&amp;key=k1&amp;sid={secret_sid}&amp;cat=upgrade&amp;id=1">300</button>'
        "</div></div>"
        '<div class="se-x se-tile"><b>Expand your empire</b><span>One additional planet to colonize</span>'
        '<div class="se-tile-row"><span class="se-cnt">0 / 3</span>'
        f'<button class="se-btn se-btn--up" data-p="1200" data-t="Expand your empire" '
        f'data-v="One additional planet to colonize" '
        f'data-url="indexInternal.es?action=internalShop&amp;subAction=buy&amp;key=k1&amp;sid={secret_sid}&amp;cat=upgrade&amp;id=2">1.200</button>'
        "</div></div>"
        '<div class="se-x se-tile"><b>Maxed upgrade</b><span>Done</span>'
        '<div class="se-tile-row"><span class="se-cnt">3 / 3</span>'
        f'<button class="se-btn se-btn--up" data-p="500" '
        f'data-url="indexInternal.es?action=internalShop&amp;subAction=buy&amp;sid={secret_sid}&amp;cat=upgrade&amp;id=9">500</button>'
        "</div></div>"
        "</div></section></div></body></html>"
    )
    parsed = parse_shop_upgrades(live_style_html)
    assert [item.upgrade_id for item in parsed] == [1, 2, 9]
    assert parsed[0].title == "More planet fields"
    assert parsed[0].price == 300
    assert (parsed[0].bought, parsed[0].max_limit) == (0, 20)
    assert parsed[1].title == "Expand your empire"
    assert parsed[1].price == 1200
    assert (parsed[1].bought, parsed[1].max_limit) == (0, 3)
    assert parsed[2].disabled is True

    client = _RecordingFakeClient(live_style_html)
    lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
    registry = build_command_registry()
    with _open_bridge(pg_dsn, client=client, limiter=lim) as (br, factory):
        res = registry.dispatch(br._facade, {"command": "shop_inspect"}, browser_lock=_TrackingLock())
        assert factory.calls == 1
        assert res["urplasma_shown"] == 0
        assert res["global_urplasma"] is None
        assert res["uni_urplasma"] is None
        upgrades = res["upgrades"]
        assert isinstance(upgrades, list) and len(upgrades) == 3
        u1, u2 = upgrades[0], upgrades[1]
        assert isinstance(u1, dict) and u1["upgrade_id"] == 1 and u1["price"] == 300
        assert (u1["bought"], u1["max_limit"]) == (0, 20)
        assert "cat=upgrade&id=1" in str(u1["control_href"])
        assert isinstance(u2, dict) and u2["upgrade_id"] == 2 and u2["price"] == 1200
        assert (u2["bought"], u2["max_limit"]) == (0, 3)
        assert "cat=upgrade&id=2" in str(u2["control_href"])
        assert secret_sid not in json.dumps(res)
        assert "sid=REDACTED" in str(u1["control_href"])


def test_shop_inspect_yields_to_gates_pause_and_hostile_with_zero_browser_calls(pg_dsn: str) -> None:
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
        client = _RecordingFakeClient("<html></html>")
        lim = PageViewLimiter(min_delay_range=(0.0, 0.0))
        with _open_bridge(pg_dsn, client=client, limiter=lim, bot_control=bc, last_state=st) as (br, factory):
            with pytest.raises(exc_cls) as err:
                registry.dispatch(br._facade, {"command": "shop_inspect"}, browser_lock=_TrackingLock())
            if expected_code is not None and isinstance(err.value, ApiRequestError):
                assert err.value.error_code == expected_code
            assert factory.calls == 0
            assert client.call_log == []
            assert lim.views_last_60s() == 0

    # Yield on universe mismatch gate with zero browser calls.
    mismatch_cli = _RecordingFakeClient("<html></html>")
    lim_mm = PageViewLimiter(min_delay_range=(0.0, 0.0))
    with _open_bridge(pg_dsn, client=mismatch_cli, limiter=lim_mm) as (br_mm, factory_mm):
        br_mm.state_cache.record_state(_sample_state(universe_id=31), fetched_home=True)
        with pytest.raises(UniverseMismatchError):
            br_mm.state_cache.record_state(_sample_state(universe_id=99), fetched_home=True)
        with pytest.raises(UniverseMismatchError):
            br_mm.handle_command({"command": "shop_inspect"})
        assert factory_mm.calls == 0
        assert mismatch_cli.call_log == []

    # Also yield when hostile alert is carried forward even if ctx.last_state was cleared.
    carried_client = _RecordingFakeClient("<html></html>")
    lim_carried = PageViewLimiter(min_delay_range=(0.0, 0.0))
    with _open_bridge(pg_dsn, client=carried_client, limiter=lim_carried) as (br_carried, factory_carried):
        br_carried.state_cache.record_state(
            _sample_state(
                fleet_alerts=(
                    FleetAlert(
                        mission="ATTACK",
                        hostile=True,
                        summary="Carried attack",
                        target_coords="02:380:12",
                        remaining_seconds=400.0,
                        row_id=9001,
                    ),
                )
            ),
            fetched_home=True,
        )
        br_carried.ctx.last_state = None
        with pytest.raises(ApiRequestError) as err_carried:
            registry.dispatch(br_carried._facade, {"command": "shop_inspect"}, browser_lock=_TrackingLock())
        assert err_carried.value.error_code == "hostile_alert_active"
        assert factory_carried.calls == 0
        assert carried_client.call_log == []


def test_shop_inspect_operator_only_no_automated_references() -> None:
    offenders: list[str] = []
    for rel_dir in _DISALLOWED_AUTOMATED_DIRS:
        for path in sorted((_REPO_ROOT / rel_dir).rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            if "shop_inspect" in text or "internalShop" in text:
                offenders.append(str(path.relative_to(_REPO_ROOT)))
    assert offenders == []
