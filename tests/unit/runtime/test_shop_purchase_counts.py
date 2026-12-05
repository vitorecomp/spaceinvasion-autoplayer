"""Hermetic unit & API integration tests for Gold Market & Christmas Shop purchase counts on `/dashboard`."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from selenium.common.exceptions import NoAlertPresentException

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.db.config_store import save_strategy_config
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.bridge import ModularGameApiBridge

_BASE_TS: float = 1_796_250_000.0


def _sample_state() -> GameState:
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
        active_planet_id=10,
        planets=(planet,),
        active_queues=(),
        speedup_factor=1.0,
        timestamp=_BASE_TS,
    )


def _gold_shop_html(*, gold: int, chests: int) -> str:
    return (
        "<html><body>"
        '<div class="header-wrapper">'
        '<a href="indexInternal.es?action=internalEventShop&amp;autoevent=1&amp;sid=SEC1"> Gold </a>'
        '<div id="pump"><a href="indexInternal.es?action=internalEventShop&amp;autoevent=1&amp;sid=SEC1">'
        f"<b>{gold}</b></a></div></div>"
        '<div class="page-content">'
        '<div class="nachricht ecoshadow">'
        f'<img src="/img/events/gold/chest.jpeg" /> <span>x{chests}</span></div>'
        '<div class="nachricht ecoshadow"><div>hunted this week: 40 / 700</div></div>'
        '<div class="nachricht ecoshadow" data-offer-idx="1">'
        "<h3>Int. Transmitter Free Game</h3>"
        '<b>5</b><img src="/img/events/gold/gold_new.png" />'
        '<div id="gold-amount-1">'
        '<input id="gold-amount-1-input" value="1" />'
        '<input type="button" value="continue" '
        "onclick=\"buy_pack('Int. Transmitter Free Game',5, 1, 'gold-amount-1-input');\" />"
        "</div></div>"
        '<div class="nachricht ecoshadow" data-offer-idx="2">'
        "<h3>4 hours reseach time reduction</h3>"
        '<b>5</b><img src="/img/events/gold/gold_new.png" />'
        '<div id="gold-amount-2">'
        '<span>Amount</span><input id="gold-amount-2-input" value="1" />'
        '<input type="button" value="continue" '
        "onclick=\"buy_pack('4 hours reseach time reduction',5, 2, 'gold-amount-2-input');\" />"
        "</div></div>"
        '<div class="nachricht ecoshadow" data-offer-idx="9">'
        "<h3>Planet move</h3>"
        '<b>100</b><img src="/img/events/gold/gold_new.png" />'
        '<div id="gold-amount-9">'
        '<input id="gold-amount-9-input" value="1" />'
        '<input type="button" value="continue" '
        "onclick=\"buy_pack('Planet move',100, 9, 'gold-amount-9-input');\" />"
        "</div></div>"
        '<div id="gs-overlay">'
        '<div id="gs-ov-item"></div>'
        '<div id="gs-ov-price"></div>'
        '<button type="button" class="gsov__go" onclick="gsConfirmGo();">Exchange</button>'
        '<button type="button" class="gsov__cancel" onclick="gsCloseConfirm();">Cancel</button>'
        "</div></div></body></html>"
    )


def _christmas_shop_html(*, gifts: tuple[int, int, int, int]) -> str:
    g, b, y, r = gifts
    return (
        "<html><body>"
        '<div class="header-wrapper"><div onclick="location.href=\'indexInternal.es?action=internalEventShop&amp;sid=SEC1\';">'
        f'<table><tbody><tr><td><img src="/img/events/gifts/gift_1_25.png"/></td><td>{g}</td>'
        f'<td><img src="/img/events/gifts/gift_3_25.png"/></td><td>{y}</td></tr>'
        f'<tr><td><img src="/img/events/gifts/gift_2_25.png"/></td><td>{b}</td>'
        f'<td><img src="/img/events/gifts/gift_4_25.png"/></td><td>{r}</td></tr></tbody></table></div></div>'
        '<div class="page-content">'
        '<div id="robot"><h3>Working</h3><div id="robot-cd">01:30:00</div></div>'
        '<div id="gift-cat-1">'
        '<table width="100%" class="noshadow nachricht"><tbody><tr><td> 4h Research Reduction </td>'
        '<td align="right"><div id="gold-amount1-4">'
        '<input type="text" value="1" id="gold-amount1-4-input" />'
        '<input type="button" value="continue" onclick="buy_pack(1, \'4h Research Reduction\',300, 4, \'gold-amount1-4-input\');" />'
        "</div><a href=\"javascript:buy_pack(1, '4h Research Reduction',300, 4);\"><b>300</b></a></td>"
        "</tr></tbody></table></div>"
        "</div></body></html>"
    )


class _FakeShopEl:
    def __init__(self, dom: dict[str, object], kind: str, attrs: dict[str, str], text: str = "") -> None:
        self._dom = dom
        self._kind = kind
        self._attrs = attrs
        self._text = text

    @property
    def text(self) -> str:
        if self._kind == "ov_item":
            return str(self._dom.get("modal_item") or "")
        if self._kind == "ov_price":
            return str(self._dom.get("modal_price") or "")
        return self._text

    def is_displayed(self) -> bool:
        if self._kind in {"inp_2", "cont_2"}:
            return bool(self._dom.get("pop_2_visible", False))
        if self._kind in {"overlay", "ov_go", "ov_cancel"}:
            return bool(self._dom.get("overlay_visible", False))
        if self._kind in {"x_inp", "x_cont"}:
            return bool(self._dom.get("x_pop_visible", False))
        return True

    def get_attribute(self, name: str) -> str:
        if self._kind == "inp_2" and name == "value":
            return str(self._dom.get("inp_2_val", "1"))
        if self._kind == "x_inp" and name == "value":
            return str(self._dom.get("x_inp_val", "1"))
        return self._attrs.get(name, "")

    def clear(self) -> None:
        if self._kind == "inp_2":
            self._dom["inp_2_val"] = ""
        elif self._kind == "x_inp":
            self._dom["x_inp_val"] = ""

    def send_keys(self, val: str) -> None:
        if self._kind == "inp_2":
            self._dom["inp_2_val"] = str(val)
        elif self._kind == "x_inp":
            self._dom["x_inp_val"] = str(val)

    def click(self) -> None:
        if self._kind == "header_gold":
            self._dom["page"] = "gold_shop"
        elif self._kind == "header_xmas":
            self._dom["page"] = "christmas_shop"
        elif self._kind == "trigger_2":
            self._dom["pop_2_visible"] = True
        elif self._kind == "cont_2":
            amt = int(str(self._dom.get("inp_2_val") or "1"))
            self._dom["overlay_visible"] = True
            self._dom["modal_item"] = "4 hours reseach time reduction"
            self._dom["modal_price"] = str(5 * amt)
        elif self._kind == "ov_go":
            amt = int(str(self._dom.get("inp_2_val") or "1"))
            cur_gold = int(self._dom.get("gold") or 0)  # type: ignore[call-overload]
            self._dom["gold"] = max(0, cur_gold - 5 * amt)
            self._dom["overlay_visible"] = False
            self._dom["pop_2_visible"] = False
        elif self._kind == "x_tab":
            self._dom["x_tier"] = 1
        elif self._kind == "x_trig":
            self._dom["x_pop_visible"] = True
        elif self._kind == "x_cont":
            self._dom["xmas_alert"] = "Are you sure you want to purchase the following Item?"
            self._dom["xmas_pending_amt"] = int(str(self._dom.get("x_inp_val") or "1"))
            self._dom["x_pop_visible"] = False


class _FakeAlert:
    def __init__(self, dom: dict[str, object]) -> None:
        self._dom = dom

    @property
    def text(self) -> str:
        msg = self._dom.get("xmas_alert")
        if not msg:
            raise NoAlertPresentException("no alert")
        return str(msg)

    def accept(self) -> None:
        if not self._dom.pop("xmas_alert", None):
            raise NoAlertPresentException("no alert")
        amt = int(self._dom.pop("xmas_pending_amt", 1))  # type: ignore[arg-type]
        gifts = list(self._dom["gifts"])  # type: ignore[arg-type]
        gifts[0] = max(0, int(gifts[0]) - 300 * amt)
        self._dom["gifts"] = tuple(gifts)


class _FakeSwitchTo:
    def __init__(self, dom: dict[str, object]) -> None:
        self._dom = dom

    def default_content(self) -> None:
        return None

    def frame(self, _f: object) -> None:
        return None

    @property
    def alert(self) -> _FakeAlert:
        if not self._dom.get("xmas_alert"):
            raise NoAlertPresentException("no alert")
        return _FakeAlert(self._dom)


class _FakeShopDriver:
    def __init__(self, dom: dict[str, object]) -> None:
        self._dom = dom
        self.switch_to = _FakeSwitchTo(dom)

    @property
    def current_url(self) -> str:
        page = str(self._dom.get("page") or "home")
        if page == "gold_shop":
            return "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalEventShop&autoevent=1"
        if page == "christmas_shop":
            return "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalEventShop"
        return "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome"

    def execute_script(self, script: str, *_args: object) -> object:
        if "location.href" in script:
            return self.current_url
        return None

    @property
    def page_source(self) -> str:
        page = str(self._dom.get("page") or "home")
        if page == "gold_shop":
            return _gold_shop_html(
                gold=int(self._dom.get("gold") or 0),  # type: ignore[call-overload]
                chests=int(self._dom.get("chests") or 0),  # type: ignore[call-overload]
            )
        if page == "christmas_shop":
            raw_gifts = tuple(self._dom.get("gifts") or (0, 0, 0, 0))  # type: ignore[arg-type]
            return _christmas_shop_html(
                gifts=(int(raw_gifts[0]), int(raw_gifts[1]), int(raw_gifts[2]), int(raw_gifts[3]))
            )
        return (
            "<html><body>"
            '<div class="header-wrapper"><div id="pump">'
            '<a href="indexInternal.es?action=internalEventShop&amp;autoevent=1&amp;sid=SEC1">'
            f"<b>{self._dom.get('gold', 0)}</b></a></div></div></body></html>"
        )

    def find_elements(self, _by: object, selector: str) -> list[_FakeShopEl]:
        if "internalEventShop" in selector:
            return [
                _FakeShopEl(
                    self._dom,
                    "header_xmas",
                    {"onclick": "location.href='indexInternal.es?action=internalEventShop&sid=SEC1';"},
                    "Gift-O-Mat",
                ),
                _FakeShopEl(
                    self._dom,
                    "header_gold",
                    {"href": "indexInternal.es?action=internalEventShop&autoevent=1&sid=SEC1"},
                    "Gold",
                ),
            ]
        if selector == "#gold-amount-2-input":
            return [_FakeShopEl(self._dom, "inp_2", {"id": "gold-amount-2-input"})]
        if self._dom.get("page") == "gold_shop" and "continue" in selector:
            return [
                _FakeShopEl(
                    self._dom,
                    "cont_2",
                    {
                        "value": "continue",
                        "onclick": "buy_pack('4 hours reseach time reduction',5, 2, 'gold-amount-2-input');",
                    },
                )
            ]
        if self._dom.get("page") == "gold_shop" and ("buy_pack(" in selector or "gold-amount-2" in selector):
            return [
                _FakeShopEl(
                    self._dom,
                    "trigger_2",
                    {
                        "data-offer-idx": "2",
                        "href": "javascript:buy_pack('4 hours reseach time reduction',5, 2);",
                    },
                    "5",
                )
            ]
        if selector == "#gs-overlay":
            return [_FakeShopEl(self._dom, "overlay", {"id": "gs-overlay"})]
        if selector == "#gs-ov-item":
            return [_FakeShopEl(self._dom, "ov_item", {"id": "gs-ov-item"})]
        if selector == "#gs-ov-price":
            return [_FakeShopEl(self._dom, "ov_price", {"id": "gs-ov-price"})]
        if selector == "button.gsov__go":
            return [_FakeShopEl(self._dom, "ov_go", {"class": "gsov__go"}, "Exchange")]
        if selector == "button.gsov__cancel":
            return [_FakeShopEl(self._dom, "ov_cancel", {"class": "gsov__cancel"}, "Cancel")]
        if "chooseGiftCategory(1)" in selector:
            return [_FakeShopEl(self._dom, "x_tab", {"onclick": "chooseGiftCategory(1);"})]
        if selector in ("gift-cat-1", "#gift-cat-1"):
            return [_FakeShopEl(self._dom, "x_cat", {"id": "gift-cat-1"})]
        if 'a[href*="buy_pack("]' in selector:
            return [
                _FakeShopEl(
                    self._dom,
                    "x_trig",
                    {"href": "javascript:buy_pack(1, '4h Research Reduction',300, 4);"},
                )
            ]
        if selector == "#gold-amount1-4-input":
            return [_FakeShopEl(self._dom, "x_inp", {"id": "gold-amount1-4-input"})]
        if 'input[value="continue"]' in selector:
            return [
                _FakeShopEl(
                    self._dom,
                    "x_cont",
                    {
                        "value": "continue",
                        "onclick": "buy_pack(1, '4h Research Reduction',300, 4, 'gold-amount1-4-input');",
                    },
                )
            ]
        return []


class _FakeShopClient:
    def __init__(self, dom: dict[str, object]) -> None:
        self._dom = dom
        self.driver = _FakeShopDriver(dom)
        self.last_header_gifts: dict[str, int] | None = None
        self.last_tutorial_escape_capture = None
        self.last_snapshot_observed_active_planet = True
        self.last_snapshot_observed_home = True

    def ensure_in_game(self, **_kw: object) -> None:
        return None

    def navigate_menu(self, action: str, **_kw: object) -> str:
        self._dom["page"] = "gold_shop" if action == "internalGoldShop" else "home"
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

    def _wait_frame_ready(self, _frame: str, **_kw: object) -> str:
        return self.driver.page_source

    def __enter__(self) -> _FakeShopClient:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def close(self) -> None:
        return None


def _build_test_bridge(tmp_path: Path, pg_dsn: str, dom: dict[str, object]) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=3), cfg_path)
    return ModularGameApiBridge(
        debug_port=9222,
        db_url=pg_dsn,
        log_dir=tmp_path / "logs",
        config_path=cfg_path,
        client_factory=lambda _port: _FakeShopClient(dom),
    )


def _offer_by_name(payload: Mapping[str, object], name: str) -> dict[str, object]:
    offers = payload.get("offers")
    assert isinstance(offers, list)
    for row in offers:
        if isinstance(row, dict) and str(row.get("name") or "") == name:
            return row
    raise AssertionError(f"Offer {name!r} not found in {offers!r}")


@pytest.mark.usefixtures("pg_dsn")
def test_shop_purchase_counts_aggregation_collision_safety_and_cache(tmp_path: Path, pg_dsn: str) -> None:
    """Aggregate PG purchase counts cleanly, block forbidden idx=9 collisions, cache /dashboard, keep /bot_status DB-free."""
    dom: dict[str, object] = {"page": "home", "gold": 500, "chests": 3, "gifts": (1200, 800, 10, 0)}
    bridge = _build_test_bridge(tmp_path, pg_dsn, dom)
    try:
        bridge.state_cache.record_state(_sample_state(), fetched_home=True)
        assert bridge.ctx.db is not None

        # Empty offers stays exact match (golden compatibility) with zero DB read needed.
        empty_dash = bridge.dashboard(refresh=False)
        assert empty_dash["gold_shop"]["offers"] == []  # type: ignore[index]
        assert empty_dash["christmas_event"]["offers"] == []  # type: ignore[index]

        bridge.ctx.db.save_meta_json(
            "gold_shop_state",
            {
                "gold_balance": 500,
                "shop_last_seen_ts": _BASE_TS - 30.0,
                "offers": [
                    {"idx": 1, "name": "Int. Transmitter Free Game", "cost": 5, "tier": 1, "forbidden": False},
                    {"idx": 2, "name": "4 Hours Research Time Reduction", "cost": 5, "tier": 1, "forbidden": False},
                    {"idx": 9, "name": "Planet Move Voucher", "cost": 200, "tier": 2, "forbidden": True},
                    {"idx": 9, "name": "+10% Alien Loot", "cost": 15, "tier": 1, "forbidden": False},
                    {"idx": 11, "name": "Alloy Boost", "cost": 20, "tier": 1, "forbidden": False},
                ],
            },
        )
        bridge.ctx.db.save_meta_json(
            "christmas_event_state",
            {
                "shop_last_seen_ts": _BASE_TS - 30.0,
                "offers": [
                    {"tier": 1, "tier_color": "green", "idx": 4, "name": "4h Research Reduction", "cost": 300},
                    {"tier": 2, "tier_color": "blue", "idx": 4, "name": "Fleet Booster", "cost": 200},
                    {"tier": 4, "tier_color": "red", "idx": 2, "name": "Spice Pack", "cost": 2},
                ],
            },
        )

        # Record 41 orders for idx=1 totaling 326 units and 1,630 Gold (matching live production scale)
        for seq in range(41):
            amt = 6 if seq == 0 else 8
            bridge.ctx.db.record_runtime_event(
                "gold_market_bought",
                source="test",
                message="tx free game",
                details={
                    "idx": 1,
                    "offer_name": "Int. Transmitter Free Game",
                    "amount": amt,
                    "total_cost": amt * 5,
                },
                ts=_BASE_TS + seq,
            )
        # Nameless legacy event at idx=2 + renumbered name-fallback event (old idx=99 -> idx=2)
        bridge.ctx.db.record_runtime_event(
            "gold_market_bought",
            source="test",
            message="legacy idx=2",
            details={"idx": 2, "amount": 2, "total_cost": 10},
            ts=_BASE_TS + 50,
        )
        bridge.ctx.db.record_runtime_event(
            "gold_market_bought",
            source="test",
            message="renamed idx=99",
            details={"idx": 99, "offer_name": "  4 hours  research time reduction ", "amount": 4, "total_cost": 20},
            ts=_BASE_TS + 51,
        )
        # Collision trap at idx=9: both named "+10% Alien Loot" and nameless idx=9 must NEVER leak onto forbidden Planet Move!
        bridge.ctx.db.record_runtime_event(
            "gold_market_bought",
            source="test",
            message="alien loot",
            details={"idx": 9, "offer_name": "+10% Alien Loot", "amount": 2, "total_cost": 30},
            ts=_BASE_TS + 52,
        )
        bridge.ctx.db.record_runtime_event(
            "gold_market_bought",
            source="test",
            message="nameless idx=9",
            details={"idx": 9, "amount": 1, "total_cost": 15},
            ts=_BASE_TS + 53,
        )
        # Christmas strict (tier, idx) collision check across tier=1 idx=4 vs tier=2 idx=4
        bridge.ctx.db.record_runtime_event(
            "christmas_shop_bought",
            source="test",
            message="xmas t1",
            details={"tier": 1, "idx": 4, "color": "green", "amount": 3, "total_cost": 900},
            ts=_BASE_TS + 54,
        )
        bridge.ctx.db.record_runtime_event(
            "christmas_shop_bought",
            source="test",
            message="xmas t2",
            details={"tier": 2, "idx": 4, "color": "blue", "amount": 1, "total_cost": 200},
            ts=_BASE_TS + 55,
        )

        get_calls = 0
        shop_calls = 0
        orig_get_runtime_events = bridge.ctx.db.get_runtime_events

        def _counting_get_runtime_events(*args: object, **kwargs: object) -> list[dict[str, object]]:
            nonlocal get_calls, shop_calls
            get_calls += 1
            kinds_arg = kwargs.get("kinds")
            if isinstance(kinds_arg, (list, tuple, set)) and any(
                k in ("gold_market_bought", "christmas_shop_bought") for k in kinds_arg
            ):
                shop_calls += 1
            return orig_get_runtime_events(*args, **kwargs)  # type: ignore[arg-type]

        bridge.views.refresh_bot_control_status_snapshot()
        with patch.object(bridge.ctx.db, "get_runtime_events", side_effect=_counting_get_runtime_events):
            # `/bot_status` must remain 100% zero-DB-reads and un-enriched.
            bot_ctrl = bridge.get_bot_control()
            assert get_calls == 0
            assert shop_calls == 0
            bot_gold = _offer_by_name(bot_ctrl["gold_shop"], "Int. Transmitter Free Game")  # type: ignore[arg-type]
            assert "bought_count" not in bot_gold

            # Refreshing bot_status builder must ALSO make 0 shop purchase DB queries.
            bridge.views.refresh_bot_control_status_snapshot()
            assert shop_calls == 0

            # First full rebuild queries PG once; second rebuild reuses 60s cache with zero extra DB reads.
            bridge.publish_snapshot()
            dash1 = bridge.dashboard(refresh=False)
            assert shop_calls == 1
            bridge.publish_snapshot()
            dash2 = bridge.dashboard(refresh=False)
            assert shop_calls == 1

            gs = dash1["gold_shop"]
            assert isinstance(gs, dict)
            tx = _offer_by_name(gs, "Int. Transmitter Free Game")
            assert (tx["bought_count"], tx["bought_orders"], tx["bought_gold"]) == (326, 41, 1630)
            rc = _offer_by_name(gs, "4 Hours Research Time Reduction")
            assert (rc["bought_count"], rc["bought_orders"], rc["bought_gold"]) == (6, 2, 30)
            pm = _offer_by_name(gs, "Planet Move Voucher")
            assert (pm["bought_count"], pm["bought_orders"], pm["bought_gold"]) == (0, 0, 0)
            al = _offer_by_name(gs, "+10% Alien Loot")
            assert (al["bought_count"], al["bought_orders"], al["bought_gold"]) == (3, 2, 45)
            unbought = _offer_by_name(gs, "Alloy Boost")
            assert (unbought["bought_count"], unbought["bought_orders"], unbought["bought_gold"]) == (0, 0, 0)

            xm = dash1["christmas_event"]
            assert isinstance(xm, dict)
            t1 = _offer_by_name(xm, "4h Research Reduction")
            assert (t1["bought_count"], t1["bought_orders"], t1["bought_cost"]) == (3, 1, 900)
            t2 = _offer_by_name(xm, "Fleet Booster")
            assert (t2["bought_count"], t2["bought_orders"], t2["bought_cost"]) == (1, 1, 200)
            t4 = _offer_by_name(xm, "Spice Pack")
            assert (t4["bought_count"], t4["bought_orders"], t4["bought_cost"]) == (0, 0, 0)
            assert dash2["gold_shop"] == dash1["gold_shop"]

        # Stub / failing `get_runtime_events` (scoped to shop kinds) and `ctx.db = None` degrade cleanly with zero crashes.
        def _stub_shop_attr_error(*args: object, **kwargs: object) -> list[dict[str, object]]:
            kinds_arg = kwargs.get("kinds")
            if isinstance(kinds_arg, (list, tuple, set)) and any(
                k in ("gold_market_bought", "christmas_shop_bought") for k in kinds_arg
            ):
                raise AttributeError("stub db missing shop events")
            return orig_get_runtime_events(*args, **kwargs)  # type: ignore[arg-type]

        with patch.object(bridge.ctx.db, "get_runtime_events", side_effect=_stub_shop_attr_error):
            bridge.ctx.db.save_meta_json("gold_shop_state", {"offers": [{"idx": 1, "name": "Alloy Boost", "cost": 5}]})
            bridge.publish_snapshot()
            stub_dash = bridge.dashboard(refresh=False)
            assert isinstance(stub_dash["gold_shop"], dict)
            assert _offer_by_name(stub_dash["gold_shop"], "Alloy Boost")["bought_count"] == 0
        bridge.ctx.db = None
        bridge.publish_snapshot()
        none_dash = bridge.dashboard(refresh=False)
        assert isinstance(none_dash["gold_shop"], dict)
    finally:
        bridge.close()


@pytest.mark.usefixtures("pg_dsn")
def test_shop_purchase_counts_invalidate_and_publish_live_snapshots(tmp_path: Path, pg_dsn: str) -> None:
    """`navigate(internalGoldShop)` and live `buy_gold_market_offer` / `buy_christmas_offer` keep `/dashboard?refresh=0` updated."""
    dom: dict[str, object] = {"page": "home", "gold": 500, "chests": 3, "gifts": (1200, 800, 10, 0)}
    bridge = _build_test_bridge(tmp_path, pg_dsn, dom)
    try:
        bridge.state_cache.record_state(_sample_state(), fetched_home=True)
        assert bridge.ctx.db is not None
        bridge.ctx.db.save_meta_json(
            "christmas_event_state",
            {
                "shop_last_seen_ts": _BASE_TS - 30.0,
                "gifts_seen_ts": _BASE_TS - 30.0,
                "gifts": {"green": 1200, "blue": 800, "yellow": 10, "red": 0},
                "offers": [
                    {"tier": 1, "tier_color": "green", "idx": 4, "name": "4h Research Reduction", "cost": 300},
                ],
            },
        )
        bridge.ctx.db.record_runtime_event(
            "gold_market_bought",
            source="test",
            message="prior rc",
            details={"idx": 2, "offer_name": "4 hours reseach time reduction", "amount": 4, "total_cost": 20},
            ts=_BASE_TS - 10.0,
        )
        bridge.ctx.db.record_runtime_event(
            "christmas_shop_bought",
            source="test",
            message="prior xmas",
            details={"tier": 1, "idx": 4, "color": "green", "amount": 1, "total_cost": 300},
            ts=_BASE_TS - 10.0,
        )
        bridge.publish_snapshot()

        with patch.object(bridge.ctx, "is_browser_port_open", return_value=True):
            # 1) `navigate(internalGoldShop)` fast-publishes enriched `gold_shop` onto active dashboard snapshot.
            nav_res = bridge.handle_command({"command": "navigate", "action": "internalGoldShop"})
            assert nav_res["ok"] is True
            snap_after_nav = bridge.ctx.snapshot_publisher.current()
            assert snap_after_nav is not None
            rc_after_nav = _offer_by_name(snap_after_nav.full_payload["gold_shop"], "4 hours reseach time reduction")  # type: ignore[arg-type]
            assert (rc_after_nav["bought_count"], rc_after_nav["bought_orders"], rc_after_nav["bought_gold"]) == (
                4,
                1,
                20,
            )

            # 2) Live `buy_gold_market_offer` invalidates cache and increments counts on active snapshot.
            buy_gold_res = bridge.handle_command(
                {"command": "buy_gold_market_offer", "idx": 2, "amount": 3, "dry_run": False}
            )
            assert buy_gold_res["ok"] is True
            assert buy_gold_res["executed"] is True
            snap_after_gold = bridge.ctx.snapshot_publisher.current()
            assert snap_after_gold is not None
            rc_after_buy = _offer_by_name(snap_after_gold.full_payload["gold_shop"], "4 hours reseach time reduction")  # type: ignore[arg-type]
            assert (rc_after_buy["bought_count"], rc_after_buy["bought_orders"], rc_after_buy["bought_gold"]) == (
                7,
                2,
                35,
            )

            # 3) Live `buy_christmas_offer` invalidates cache and increments `(tier=1, idx=4)` counts immediately.
            buy_xmas_res = bridge.handle_command(
                {
                    "command": "buy_christmas_offer",
                    "tier": 1,
                    "idx": 4,
                    "amount": 2,
                    "dry_run": False,
                    "allow_counter_trap": True,
                }
            )
            assert buy_xmas_res["ok"] is True, buy_xmas_res
            assert buy_xmas_res["executed"] is True
            snap_after_xmas = bridge.ctx.snapshot_publisher.current()
            assert snap_after_xmas is not None
            xm_after_buy = _offer_by_name(snap_after_xmas.full_payload["christmas_event"], "4h Research Reduction")  # type: ignore[arg-type]
            assert (xm_after_buy["bought_count"], xm_after_buy["bought_orders"], xm_after_buy["bought_cost"]) == (
                3,
                2,
                900,
            )
    finally:
        bridge.close()
