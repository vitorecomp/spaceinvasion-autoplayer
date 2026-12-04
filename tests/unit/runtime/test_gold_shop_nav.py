"""Hermetic unit & integration tests for `internalGoldShop` header nav, denylist, and `/bot_status` gold_shop state."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from selenium.common.exceptions import NoAlertPresentException

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.db.config_store import save_strategy_config
from backend.runtime.api import ApiRequestError
from backend.runtime.bridge import GameApiBridge

_BASE_TS: float = 1_796_100_000.0


def _sample_state(*, active_pid: int = 10) -> GameState:
    cap = Resources(pig_iron=1_000_000, metal=1_000_000, kryptonite=1_000_000, spice=1_000_000)
    planet = PlanetState(
        planet_id=10,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=10,
        fields_used=50,
        fields_max=300,
        resources=Resources(pig_iron=100_000, metal=100_000, kryptonite=100_000, spice=100_000),
        storage=cap,
        energy=EnergyBalance(produced=500, used=100),
        buildings={"b8": 14, "b10": 6},
    )
    return GameState(
        universe_id=31,
        user_id=100,
        nickname="tester",
        active_planet_id=active_pid,
        planets=(planet,),
        timestamp=_BASE_TS,
    )


def _header_bar(*, gold_balance: int, has_gold: bool, has_christmas: bool) -> str:
    gold_html = (
        '<a href="indexInternal.es?action=internalEventShop&amp;autoevent=1&amp;sid=SEC1"> Gold </a>'
        '<div id="pump"><a href="indexInternal.es?action=internalEventShop&amp;autoevent=1&amp;sid=SEC1">'
        f"<b>{gold_balance}</b></a></div>"
        if has_gold
        else ""
    )
    xmas_html = (
        "<div onclick=\"location.href='indexInternal.es?action=internalEventShop&amp;sid=SEC1';\">Gift-O-Mat</div>"
        if has_christmas
        else ""
    )
    return f'<div class="header-wrapper">{gold_html}{xmas_html}</div>'


class _FakeEl:
    def __init__(self, dom: dict[str, object], *, kind: str, attrs: dict[str, str], text: str = "") -> None:
        self._dom = dom
        self._kind = kind
        self._attrs = attrs
        self.text = text

    def is_displayed(self) -> bool:
        return True

    def get_attribute(self, name: str) -> str:
        return self._attrs.get(name, "")

    def click(self) -> None:
        clicks = self._dom.setdefault("clicks", [])
        if isinstance(clicks, list):
            clicks.append(self._kind)
        if self._kind == "gold_shop":
            self._dom["page"] = "gold_shop"
        elif self._kind == "christmas_shop":
            self._dom["page"] = "christmas_shop"


class _FakeGoldDriver:
    def __init__(self, dom: dict[str, object]) -> None:
        self._dom = dom
        self.switch_to = SimpleNamespace(
            default_content=lambda: None,
            frame=lambda _f: None,
            alert=SimpleNamespace(accept=self._no_alert),
        )

    def _no_alert(self) -> None:
        raise NoAlertPresentException("no alert")

    @property
    def current_url(self) -> str:
        page = str(self._dom.get("page", "home"))
        if page == "gold_shop":
            return "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalEventShop&autoevent=1"
        if page == "christmas_shop":
            return "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalEventShop"
        if page == "buildings":
            return "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalBuildings"
        return "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome"

    def execute_script(self, script: str, *_args: object) -> object:
        if "location.href" in script:
            return self.current_url
        return None

    @property
    def page_source(self) -> str:
        bal = int(self._dom.get("gold_balance", 0))  # type: ignore[call-overload]
        header = _header_bar(
            gold_balance=bal,
            has_gold=bool(self._dom.get("has_gold_header", True)),
            has_christmas=bool(self._dom.get("has_xmas_header", True)),
        )
        page = str(self._dom.get("page", "home"))
        if page == "gold_shop":
            return (
                f"<html><body>{header}"
                '<div class="page-content"><div class="nachricht ecoshadow">'
                "<h2>Gold Event Shop</h2>"
                '<img src="img/events/gold/gold_new.png" />'
                "<div>Treasure hunt: 12 / 1.400</div>"
                "<button onclick=\"buy_pack(1, 'Metal Pack', 150, 2, 'gp_2')\">150 Gold</button>"
                "<button onclick=\"buy_pack(2, 'Urplasma Pack', 500, 3, 'up_3')\">500 Urplasma</button>"
                "</div></div></body></html>"
            )
        if page == "christmas_shop":
            return (
                f"<html><body>{header}"
                '<div class="page-content"><div id="robot">Christmas Gift-O-Mat Shop</div></div>'
                "</body></html>"
            )
        return f'<html><body>{header}<div class="page-content"><div>Home Overview</div></div></body></html>'

    def find_elements(self, _by: object, selector: str) -> list[_FakeEl]:
        if "internalEventShop" not in selector:
            return []
        order = tuple(self._dom.get("header_order", ("xmas_first",)))  # type: ignore[arg-type]
        xmas_el = (
            _FakeEl(
                self._dom,
                kind="christmas_shop",
                attrs={"onclick": "location.href='indexInternal.es?action=internalEventShop&sid=SEC1';"},
                text="Gift-O-Mat",
            )
            if self._dom.get("has_xmas_header", True)
            else None
        )
        gold_el = (
            _FakeEl(
                self._dom,
                kind="gold_shop",
                attrs={"href": "indexInternal.es?action=internalEventShop&autoevent=1&sid=SEC1"},
                text="Gold",
            )
            if self._dom.get("has_gold_header", True)
            else None
        )
        if order == ("gold_first",):
            return [el for el in (gold_el, xmas_el) if el is not None]
        return [el for el in (xmas_el, gold_el) if el is not None]


class _FakeGoldClient:
    def __init__(self, dom: dict[str, object]) -> None:
        self._dom = dom
        self.driver = _FakeGoldDriver(dom)
        self.nav_calls: list[str] = []
        self.wait_expected_actions: list[str] = []
        self.last_tutorial_escape_capture = None
        self.last_snapshot_observed_active_planet = True
        self.last_snapshot_observed_home = True

    def ensure_in_game(self, **_kw: object) -> None:
        return None

    def navigate_menu(self, action: str, **_kw: object) -> str:
        self.nav_calls.append(action)
        if action == "internalHome":
            self._dom["page"] = "home"
        elif action == "internalBuildings":
            self._dom["page"] = "buildings"
        return self.driver.page_source

    def read_planets_overview(self, **_kw: object) -> GameState:
        return _sample_state()

    def read_page_frames(self, *, frame: str | None = None, include_html: bool = False) -> object:
        del frame
        html = self.driver.page_source
        return SimpleNamespace(
            frames=[SimpleNamespace(name="Hauptframe", url=self.driver.current_url, html_bytes=len(html))],
            selected_frame="Hauptframe",
            selected_html_bytes=len(html),
            selected_html=(html if include_html else None),
        )

    def _switch_frame(self, _frame: str) -> None:
        return None

    def _mark_frame_navigation(self, _frame: str) -> str:
        return "tok1"

    def _wait_frame_ready(self, _frame: str, *, expected_action: str = "", **_kw: object) -> str:
        self.wait_expected_actions.append(expected_action)
        return self.driver.page_source

    def __enter__(self) -> _FakeGoldClient:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def close(self) -> None:
        return None


def test_gold_header_hydration_safe_nav_separation_denylist_and_persistence(tmp_path: Path) -> None:
    """Verify `#pump` updates on home_check, distinct Gold vs Christmas nav matching, denylist, and DB persistence."""
    dom: dict[str, object] = {
        "page": "home",
        "gold_balance": 450,
        "has_gold_header": True,
        "has_xmas_header": True,
        "header_order": ("xmas_first",),
        "clicks": [],
    }
    cli = _FakeGoldClient(dom)
    cfg_path = tmp_path / "config.json"
    db_path = str(tmp_path / "gold.db")
    save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=3), cfg_path)

    br = GameApiBridge(
        debug_port=9222,
        db_path=db_path,
        log_dir=tmp_path / "logs",
        config_path=cfg_path,
        client_factory=lambda _port: cli,
    )
    try:
        br.state_cache.record_state(_sample_state(), fetched_home=True)
        with patch.object(br.ctx, "is_browser_port_open", return_value=True):
            # 1) `home_check` updates `gold_shop.gold_balance` from `#pump` with zero extra shop page views.
            hc = br.handle_command({"command": "home_check"})
            assert hc["ok"] is True
            assert cli.nav_calls == ["internalHome"]
            gs_home = br.get_bot_control()["gold_shop"]
            assert isinstance(gs_home, dict)
            assert gs_home["gold_balance"] == 450
            assert float(gs_home["gold_seen_ts"]) > 0.0
            assert float(gs_home["shop_last_seen_ts"]) == 0.0
            assert gs_home["offers"] == []

            # 2) `internalGoldShop` ignores the first Christmas link (no `autoevent=1`) and clicks Gold (`autoevent=1`).
            dom["gold_balance"] = 600
            nav_gold = br.handle_command({"command": "navigate", "action": "internalGoldShop", "include_html": True})
            assert nav_gold["ok"] is True
            assert nav_gold["action"] == "internalGoldShop"
            assert nav_gold["allowed_by"] == "allowlist"
            assert dom["clicks"] == ["gold_shop"]
            assert cli.wait_expected_actions[-1] == "internalEventShop"

            gs_inspected = br.get_bot_control()["gold_shop"]
            assert gs_inspected["gold_balance"] == 600
            assert float(gs_inspected["shop_last_seen_ts"]) > 0.0
            assert gs_inspected["treasure_hunt"] == {"count": 12, "max": 1400}
            assert len(gs_inspected["offers"]) == 2
            assert gs_inspected["offers"][0]["name"] == "Metal Pack"
            assert gs_inspected["offers"][0]["forbidden"] is False
            assert gs_inspected["offers"][1]["name"] == "Urplasma Pack"
            assert gs_inspected["offers"][1]["forbidden"] is True
            assert "Gold Event Shop" in str(gs_inspected["text_excerpt"])

            # 3) `internalEventShop` skips `autoevent=1` Gold link even when Gold comes FIRST in DOM order.
            dom["clicks"] = []
            dom["page"] = "home"
            dom["header_order"] = ("gold_first",)
            nav_xmas = br.handle_command({"command": "navigate", "action": "internalEventShop", "include_html": True})
            assert nav_xmas["ok"] is True
            assert nav_xmas["action"] == "internalEventShop"
            assert dom["clicks"] == ["christmas_shop"]
            assert "Gift-O-Mat" in str(nav_xmas.get("html") or "")

            # 4) Missing `autoevent=1` link raises ApiRequestError cleanly (never clicks Christmas fallback).
            dom["clicks"] = []
            dom["has_gold_header"] = False
            try:
                br.handle_command({"command": "navigate", "action": "internalGoldShop"})
                raise AssertionError("Expected missing Gold Shop header link to raise ApiRequestError")
            except ApiRequestError as exc:
                assert "not found" in str(exc).lower()
            assert dom["clicks"] == []

            # 5) Real-money/Urplasma shop actions remain denylisted!
            for blocked_action in ("internalShopBuy", "gotoShop", "internalUrplasmaShop"):
                try:
                    br.handle_command({"command": "navigate", "action": blocked_action})
                    raise AssertionError(f"Expected {blocked_action} to be denylisted")
                except ApiRequestError as exc:
                    assert "denylist" in str(exc).lower() or "shop" in str(exc).lower()

            assert br.ctx.db is not None
            persisted = br.ctx.db.load_meta_json("gold_shop_state")
            assert persisted is not None and persisted["gold_balance"] == 600
    finally:
        br.close()

    # 6) New bridge reloads `gold_shop` status cleanly from DB `meta["gold_shop_state"]`.
    br_reloaded = GameApiBridge(
        debug_port=9222,
        db_path=db_path,
        log_dir=tmp_path / "logs",
        config_path=cfg_path,
        client_factory=lambda _port: _FakeGoldClient(dom),
    )
    try:
        reloaded_gs = br_reloaded.get_bot_control()["gold_shop"]
        assert reloaded_gs["gold_balance"] == 600
        assert reloaded_gs["treasure_hunt"] == {"count": 12, "max": 1400}
        assert len(reloaded_gs["offers"]) == 2
    finally:
        br_reloaded.close()
