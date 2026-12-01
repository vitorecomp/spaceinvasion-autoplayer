"""Hermetic unit & integration tests for Christmas Event gift counters, catalog, and Gift-O-Mat automation."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from selenium.common.exceptions import NoAlertPresentException

from backend.core.christmas_event import (
    CHRISTMAS_EVENT_META_KEY,
    is_gift_o_mat_due,
    normalize_christmas_event_state,
    normalize_gift_o_mat_hours,
)
from backend.core.config import StrategyConfig
from backend.core.settings import SettingsValidationError, validate_config_patch
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
)
from backend.db.config_store import save_strategy_config
from backend.parsing.christmas_event import (
    extract_gift_o_mat_reward_text,
    is_confirmed_event_shop_html,
    parse_christmas_event_shop,
    parse_gift_o_mat_card,
    parse_header_gift_counters,
)
from backend.runtime.api import ApiRequestError
from backend.runtime.bridge import GameApiBridge
from backend.runtime.commander import BotControlSnapshot, run_post_tick_maintenance
from backend.session.client import GameBrowserClient
from backend.session.limiter import PageViewLimiter

_BASE_TS: float = 1_796_083_200.0  # 2026-12-01 00:00:00 UTC


def _header_gifts_html(gifts: tuple[int, int, int, int], *, include_shop_link: bool = True) -> str:
    g, b, y, r = gifts
    shop_link = (
        "<div onclick=\"location.href='indexInternal.es?action=internalEventShop&amp;sid=SID99';\">"
        "<table><tbody><tr>"
        f'<td><img src="/img/events/gifts/gift_1_25.png"/></td><td>{g}</td>'
        f'<td><img src="/img/events/gifts/gift_3_25.png"/></td><td>{y}</td>'
        "</tr><tr>"
        f'<td><img src="/img/events/gifts/gift_2_25.png"/></td><td>{b}</td>'
        f'<td><img src="/img/events/gifts/gift_4_25.png"/></td><td>{r}</td>'
        "</tr></tbody></table></div>"
        if include_shop_link
        else ""
    )
    return f'<div class="header-wrapper">{shop_link}<script>var info={{planetID:10}};</script></div>'


def _home_html(
    *,
    gifts: tuple[int, int, int, int] = (235, 69, 15, 0),
    login_popup: bool = False,
) -> str:
    login_modal = (
        '<div id="login-accept" style="position:fixed;z-index:999;">'
        "<div onclick=\"location.href='indexInternal.es?action=internalHome&amp;hideLoginBonus=1&amp;sid=SID99';\">x</div>"
        '<div onclick="sendDailyLogin();">collect daily bonus</div></div>'
        if login_popup
        else ""
    )
    return (
        f"<html><body>{_header_gifts_html(gifts)}"
        '<div class="page-content">'
        f"{login_modal}"
        '<div class="noshadow"><span>Christmas Calendar</span><div class="ecoshadow xmc"><div>1</div></div></div>'
        '<select name="planet"><option value="indexInternal.es?action=internalHome&amp;newPlanet=10">Hub [02:380:12]</option></select>'
        "</div></body></html>"
    )


def _eventshop_html(
    *,
    gifts: tuple[int, int, int, int] = (235, 69, 15, 0),
    robot_state: str = "idle",
    countdown: str = "01:59:12",
    selected_opt: str | None = None,
    btn_enabled: bool = False,
    banner: str = "",
) -> str:
    if robot_state == "idle":
        opts = []
        for val, lbl in (("1", "2 hours"), ("2", "8 hours"), ("3", "12 hours")):
            sel = ' selected="selected"' if selected_opt == val else ""
            opts.append(f'<option value="{val}"{sel}>{lbl}</option>')
        dis = "" if (btn_enabled or selected_opt is not None) else ' disabled="disabled"'
        robot_inner = (
            '<form name="hrobot" method="post" action="indexInternal.es?action=internalEventShop&amp;sid=SID99">'
            '<input type="hidden" name="hbuyKey" value="abc123"/>'
            '<select name="htime" onchange="javascript:enableSubmit(this)">'
            '<option value="">Please select</option>'
            f"{''.join(opts)}"
            "</select>"
            f'<input type="submit" id="hsendBtn" name="hsendBtn" value="Start"{dis}/>'
            "</form>"
        )
    elif robot_state == "running":
        robot_inner = (
            '<form name="hrobot" method="post" action="indexInternal.es?action=internalEventShop&amp;sid=SID99">'
            f'<div class="timer">Remaining time: <span>{countdown}</span></div>'
            "</form>"
        )
    elif robot_state == "ready":
        robot_inner = (
            '<form name="hrobot" method="post" action="indexInternal.es?action=internalEventShop&amp;sid=SID99">'
            '<input type="hidden" name="hcollect" value="1"/>'
            '<input type="submit" id="hcollectBtn" value="Collect gifts"/>'
            "</form>"
        )
    else:
        robot_inner = "<div>Unavailable</div>"

    banner_html = f'<div class="success">{banner}</div>' if banner else ""
    return (
        f"<html><body>{_header_gifts_html(gifts)}"
        '<div class="page-content">'
        f"{banner_html}"
        '<div class="treasure">treasure hunt (this week): <span>0 / 1.400</span></div>'
        f'<div id="robot"><h3>Gift-O-Mat</h3>{robot_inner}</div>'
        '<div id="santa"><div>get Santa-Gifts now</div>'
        '<a href="javascript:gotoShop();">Go to shop (Urplasma)</a></div>'
        '<form name="globalCollect" action="indexInternal.es?action=internalEventShop&amp;cmd=globalCollect&amp;sid=SID99">'
        "<div><span>cross-universe flight catalyst (max. 350)</span> | already collected: 0</div>"
        '<select name="gift1"><option value="0">0</option><option value="10">10</option></select>'
        '<select name="gift2"><option value="0">0</option><option value="5">5</option></select>'
        '<select name="gift3"><option value="0">0</option></select>'
        '<select name="gift4"><option value="0">0</option></select>'
        '<input type="submit" value="Donate gifts"/>'
        "</form>"
        '<div class="offers">'
        "<div class=\"offer\" onclick=\"buy_pack(1, 'Multi production (1d)', 25, 0, 'pack_amount_0');\">"
        '<img src="/img/events/gifts/gift_1_25.png"/> 25 <input id="pack_amount_0" value="1"/>'
        "</div>"
        "<div class=\"offer\" onclick=\"buy_pack(4, 'Premium assistant', 12, 3, 'pack_amount_3');\">"
        '<img src="/img/events/gifts/gift_4_25.png"/> 12 <input id="pack_amount_3" value="1"/>'
        "</div>"
        "</div>"
        "</div></body></html>"
    )


def _sample_state() -> GameState:
    cap = Resources(pig_iron=1_000_000, metal=1_000_000, kryptonite=1_000_000, spice=1_000_000)
    return GameState(
        universe_id=31,
        user_id=9,
        nickname="Commander",
        active_planet_id=10,
        planets=(
            PlanetState(
                planet_id=10,
                name="Hub",
                coords="02:380:12",
                planet_type="normal",
                temperature=10,
                fields_used=50,
                fields_max=300,
                resources=Resources(pig_iron=100_000, metal=100_000, kryptonite=100_000, spice=50_000),
                storage=cap,
                energy=EnergyBalance(produced=1000, used=500),
                buildings={"1": 10},
            ),
        ),
        active_queues=(),
        fleet_alerts=(),
        timestamp=_BASE_TS,
    )


class _FakeEl:
    def __init__(
        self,
        *,
        tag: str = "input",
        attrs: dict[str, str] | None = None,
        dyn_disabled: object | None = None,
        text: str = "",
        displayed: bool = True,
        on_click: object | None = None,
    ) -> None:
        self.tag_name = tag
        self._attrs = dict(attrs or {})
        self._dyn_disabled = dyn_disabled
        self.text = text
        self._displayed = displayed
        self._on_click = on_click

    def get_attribute(self, name: str) -> str | None:
        if name == "disabled" and callable(self._dyn_disabled):
            return "disabled" if self._dyn_disabled() else None
        return self._attrs.get(name)

    def get_dom_attribute(self, name: str) -> str | None:
        return self.get_attribute(name)

    def is_displayed(self) -> bool:
        return self._displayed

    def is_enabled(self) -> bool:
        return self.get_attribute("disabled") is None

    def is_selected(self) -> bool:
        return "selected" in self._attrs

    def click(self) -> None:
        if callable(self._on_click):
            self._on_click()

    def clear(self) -> None:
        return None

    def send_keys(self, *_vals: object) -> None:
        return None

    def find_elements(self, by: str, value: str) -> list[_FakeEl]:
        if callable(self._on_click):
            res = self._on_click(by, value)
            return res if isinstance(res, list) else []
        return []


class _FakeEventShopDriver:
    def __init__(self, dom: dict[str, object]) -> None:
        self.dom = dom
        self.switch_to = SimpleNamespace(
            default_content=lambda: None,
            frame=lambda _f: None,
            alert=SimpleNamespace(accept=self._no_alert),
        )

    @property
    def current_url(self) -> str:
        page = str(self.dom.get("page", "home"))
        if page == "eventshop":
            return "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalEventShop"
        if page == "buildings":
            return "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalBuildings"
        return "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome"

    def execute_script(self, script: str, *_args: object) -> object:
        if "location.href" in script:
            return self.current_url
        return None

    def _no_alert(self) -> None:
        raise NoAlertPresentException("no alert")

    @property
    def page_source(self) -> str:
        page = str(self.dom.get("page", "home"))
        if page == "eventshop":
            return _eventshop_html(
                gifts=self.dom["gifts"],  # type: ignore[arg-type]
                robot_state=str(self.dom.get("robot_state", "idle")),
                countdown=str(self.dom.get("countdown", "01:59:12")),
                selected_opt=self.dom.get("selected_opt"),  # type: ignore[arg-type]
                btn_enabled=bool(self.dom.get("btn_enabled", False)),
                banner=str(self.dom.get("banner", "")),
            )
        if page == "buildings":
            return f"<html><body>{_header_gifts_html(self.dom['gifts'])}<div>Buildings</div></body></html>"  # type: ignore[arg-type]
        return _home_html(
            gifts=self.dom["gifts"],  # type: ignore[arg-type]
            login_popup=bool(self.dom.get("login_popup", False)),
        )

    def _robot_elements(self, css: str) -> list[_FakeEl]:
        if str(self.dom.get("page", "home")) != "eventshop":
            return []
        st = str(self.dom.get("robot_state", "idle"))
        if 'select[name="htime"] option[value="' in css:
            if st != "idle":
                return []
            for val in ("1", "2", "3"):
                if f'option[value="{val}"]' in css:

                    def _sel_opt(v: str = val) -> None:
                        self.dom["selected_opt"] = v
                        self.dom["btn_enabled"] = True

                    attrs: dict[str, str] = {"value": val}
                    if self.dom.get("selected_opt") == val:
                        attrs["selected"] = "selected"
                    return [_FakeEl(tag="option", attrs=attrs, text=val, on_click=_sel_opt)]
            return []

        if 'select[name="htime"]' in css:
            if st != "idle":
                return []

            def _select_opts(_by: str, val_q: str) -> list[_FakeEl]:
                out: list[_FakeEl] = []
                for val in ("1", "2", "3"):
                    if f'"{val}"' in val_q or val_q == "option":

                        def _sel_opt(v: str = val) -> None:
                            self.dom["selected_opt"] = v
                            self.dom["btn_enabled"] = True

                        attrs: dict[str, str] = {"value": val}
                        if self.dom.get("selected_opt") == val:
                            attrs["selected"] = "selected"
                        out.append(_FakeEl(tag="option", attrs=attrs, text=val, on_click=_sel_opt))
                return out

            return [_FakeEl(tag="select", attrs={"name": "htime"}, on_click=_select_opts)]

        if "hsendBtn" in css:
            if st != "idle":
                return []

            def _start() -> None:
                clicks = self.dom["clicks"]
                assert isinstance(clicks, list)
                clicks.append(("start", self.dom.get("selected_opt")))
                if not self.dom.get("reject_idle_mutation") and self.dom.get("btn_enabled"):
                    self.dom["robot_state"] = "running"

            return [
                _FakeEl(
                    tag="input",
                    attrs={"id": "hsendBtn", "name": "hsendBtn", "type": "submit", "value": "Start"},
                    dyn_disabled=lambda: not bool(self.dom.get("btn_enabled")),
                    on_click=_start,
                )
            ]

        if "#robot" in css:
            if st != "ready":
                return []

            def _collect() -> None:
                clicks = self.dom["clicks"]
                assert isinstance(clicks, list)
                clicks.append(("collect", None))
                if self.dom.get("reject_collect_mutation"):
                    return
                g, b, y, r = self.dom["gifts"]  # type: ignore[misc]
                self.dom["gifts"] = (int(g) + 15, int(b), int(y), int(r))
                self.dom["robot_state"] = "idle"
                self.dom["selected_opt"] = None
                self.dom["btn_enabled"] = False
                self.dom["banner"] = "Gift-O-Mat: +15 Green gifts"

            if self.dom.get("collect_href_with_disabled_submit"):
                return [
                    _FakeEl(
                        tag="input",
                        attrs={"type": "submit", "value": "Collect", "disabled": "disabled"},
                    ),
                    _FakeEl(
                        tag="a",
                        attrs={"href": "indexInternal.es?action=internalEventShop&collect=1"},
                        text="Collect haul",
                        on_click=_collect,
                    ),
                ]
            return [
                _FakeEl(
                    tag="input", attrs={"id": "hcollectBtn", "type": "submit", "value": "Collect"}, on_click=_collect
                )
            ]
        return []

    def find_elements(self, by: str, value: str) -> list[_FakeEl]:
        if value == "robot" and self.dom.get("page") == "eventshop":
            return [_FakeEl(tag="div", attrs={"id": "robot"})]
        if value == "login-accept" and self.dom.get("page") == "home" and bool(self.dom.get("login_popup")):
            return [_FakeEl(tag="div", attrs={"id": "login-accept"})]
        if "internalEventShop" in value:

            def _open_shop() -> None:
                self.dom["page"] = "eventshop"

            return [
                _FakeEl(
                    tag="div",
                    attrs={"onclick": "location.href='indexInternal.es?action=internalEventShop&sid=SID99'"},
                    on_click=_open_shop,
                )
            ]
        if by != "css selector":
            return []
        if "#robot" in value:
            return self._robot_elements(value)
        return []


class _FakeChristmasClient:
    def __init__(self, dom: dict[str, object]) -> None:
        self.dom = dom
        self.driver = _FakeEventShopDriver(dom)
        self.nav_calls: list[str] = []
        self.last_tutorial_escape_capture = None
        self.last_snapshot_observed_active_planet = True
        self.last_snapshot_observed_home = True
        self.last_header_gifts: dict[str, int] | None = None

    def ensure_in_game(self, **_kw: object) -> None:
        return None

    def navigate_menu(self, action: str, **_kw: object) -> str:
        self.nav_calls.append(action)
        if action == "internalEventShop":
            self.dom["page"] = "eventshop"
        elif action == "internalHome":
            self.dom["page"] = "home"
        elif action == "internalBuildings":
            self.dom["page"] = "buildings"
        return self.driver.page_source

    def read_full_snapshot(self, **_kw: object) -> GameState:
        self.last_header_gifts = parse_header_gift_counters(_home_html(gifts=self.dom["gifts"]))  # type: ignore[arg-type]
        return _sample_state()

    def read_planets_overview(self, **_kw: object) -> GameState:
        return self.read_full_snapshot()

    def _switch_frame(self, _frame: str) -> None:
        return None

    def _mark_frame_navigation(self, _frame: str) -> str:
        return "tok1"

    def _wait_frame_ready(self, _frame: str, **_kw: object) -> str:
        return self.driver.page_source

    def __enter__(self) -> _FakeChristmasClient:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def test_christmas_parsing_header_gifts_robot_states_catalog_and_traps() -> None:
    """Parse 4-color header gifts, hrobot states, weekly treasure hunt, globalCollect, and buy_pack catalog."""
    home_zero = _home_html(gifts=(0, 0, 0, 0))
    assert parse_header_gift_counters(home_zero) == {"green": 0, "blue": 0, "yellow": 0, "red": 0}
    assert is_confirmed_event_shop_html(home_zero) is False

    es_idle = _eventshop_html(gifts=(235, 69, 15, 0), robot_state="idle")
    assert is_confirmed_event_shop_html(es_idle) is True
    parsed = parse_christmas_event_shop(es_idle)
    assert parsed.page_present is True
    assert parsed.gifts == {"green": 235, "blue": 69, "yellow": 15, "red": 0}
    assert parsed.gift_o_mat.state == "idle"
    assert parsed.gift_o_mat.available_options == ("1", "2", "3")
    assert parsed.gift_o_mat.has_collect_button is False
    assert parsed.treasure_hunt_count == 0
    assert parsed.treasure_hunt_max == 1400
    assert parsed.global_collect is not None
    assert parsed.global_collect.target_name == "cross-universe flight catalyst"
    assert parsed.global_collect.max_amount == 350
    assert parsed.global_collect.already_collected == 0
    assert parsed.global_collect.selectable_counts["green"] == (0, 10)
    assert parsed.global_collect.selectable_counts["blue"] == (0, 5)
    assert [(o.tier, o.tier_color, o.name, o.cost) for o in parsed.offers] == [
        (1, "green", "Multi production (1d)", 25),
        (4, "red", "Premium assistant", 12),
    ]

    es_run = _eventshop_html(robot_state="running", countdown="01:59:12")
    gom_run = parse_gift_o_mat_card(es_run)
    assert gom_run.state == "running"
    assert gom_run.remaining_seconds == pytest.approx(7152.0)

    es_ready = _eventshop_html(robot_state="ready")
    gom_ready = parse_gift_o_mat_card(es_ready)
    assert gom_ready.state == "ready"
    assert gom_ready.has_collect_button is True

    # Running #robot card containing descriptive <div> words ("collect"/"reward") OR disabled submit remains "running"!
    running_tricky_html = (
        '<div id="robot">'
        "<div>You can collect your reward when the finish timer ends</div>"
        '<input type="submit" disabled="disabled" value="Collect"/>'
        "<span>Remaining time: 01:45:12</span>"
        "</div>"
    )
    gom_tricky = parse_gift_o_mat_card(running_tricky_html)
    assert gom_tricky.state == "running"
    assert gom_tricky.has_collect_button is False
    assert gom_tricky.remaining_seconds == pytest.approx(6312.0)

    ready_link_html = (
        '<div id="robot"><a href="indexInternal.es?action=internalEventShop&amp;collect=1">Collect haul</a></div>'
    )
    gom_link = parse_gift_o_mat_card(ready_link_html)
    assert gom_link.state == "ready"
    assert gom_link.has_collect_button is True


def test_christmas_settings_validation_and_due_helpers() -> None:
    """Settings schema accepts 2/8/12 hours, rejects invalid durations, and normalizes state cleanly."""
    ok = validate_config_patch({"christmas_gift_o_mat_auto": True, "christmas_gift_o_mat_hours": 8})
    assert ok["christmas_gift_o_mat_auto"] is True
    assert ok["christmas_gift_o_mat_hours"] == 8

    with pytest.raises(SettingsValidationError, match="christmas_gift_o_mat_hours"):
        validate_config_patch({"christmas_gift_o_mat_hours": 4})

    assert normalize_gift_o_mat_hours(12) == 12
    assert normalize_gift_o_mat_hours(99) == 2

    st_idle = normalize_christmas_event_state(
        {"gift_o_mat": {"state": "idle", "ready_ts": 0.0}, "shop_last_seen_ts": _BASE_TS},
        now_ts=_BASE_TS + 10.0,
    )
    assert is_gift_o_mat_due(st_idle, enabled=True, event_active_hint=True, now_ts=_BASE_TS + 10.0) is True
    assert is_gift_o_mat_due(st_idle, enabled=False, event_active_hint=True, now_ts=_BASE_TS + 10.0) is False

    st_running = normalize_christmas_event_state(
        {"gift_o_mat": {"state": "running", "ready_ts": _BASE_TS + 7200.0}, "shop_last_seen_ts": _BASE_TS},
        now_ts=_BASE_TS + 10.0,
    )
    assert is_gift_o_mat_due(st_running, enabled=True, event_active_hint=True, now_ts=_BASE_TS + 100.0) is False
    assert is_gift_o_mat_due(st_running, enabled=True, event_active_hint=True, now_ts=_BASE_TS + 7205.0) is True


def test_christmas_header_gifts_observed_during_state_snapshot_with_zero_extra_views(tmp_path: Path) -> None:
    """`GET /state` snapshot & `StateSnapshotReader` populate 4-color gift balances with zero extra views."""
    home_h = _home_html(gifts=(12, 34, 56, 78))
    dom_r: dict[str, object] = {"page": "home", "gifts": (12, 34, 56, 78), "clicks": []}
    client_reader = GameBrowserClient(
        _FakeEventShopDriver(dom_r),  # type: ignore[arg-type]
        page_limiter=PageViewLimiter(max_views_per_minute=30, min_delay_range=(0.0, 0.0)),
    )
    client_reader._reader._parse_home_fields(home_h, home_h, "https://uni31/indexInternal.es?action=internalHome", ())
    assert client_reader.last_header_gifts == {"green": 12, "blue": 34, "yellow": 56, "red": 78}

    dom: dict[str, object] = {"page": "home", "gifts": (235, 69, 15, 0), "clicks": []}
    cli = _FakeChristmasClient(dom)
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=3), cfg_path)
    br = GameApiBridge(
        debug_port=9222,
        db_path=str(tmp_path / "snap.db"),
        log_dir=tmp_path / "logs",
        config_path=cfg_path,
        client_factory=lambda _port: cli,
    )
    try:
        with patch.object(br.ctx, "is_browser_port_open", return_value=True):
            raw_snap = br.state_cache.read_snapshot(cli)  # type: ignore[arg-type]
            br.state_cache.record_state(raw_snap, fetched_home=True)
        assert "internalHome" not in cli.nav_calls and "internalEventShop" not in cli.nav_calls
        bc = br.get_bot_control()
        ch = bc["christmas_event"]
        assert isinstance(ch, dict)
        assert ch["gifts"] == {"green": 235, "blue": 69, "yellow": 15, "red": 0}
        assert ch["gifts_summary"] == "G:235 B:69 Y:15 R:0"
        assert br.ctx.db is not None
        assert isinstance(br.ctx.db.load_meta_json(CHRISTMAS_EVENT_META_KEY), dict)
    finally:
        br.close()


def test_christmas_gift_o_mat_lifecycle_dry_start_rate_limit_collect_bell_and_guards(tmp_path: Path) -> None:
    """Verify `#login-accept` yield, dry-run default, live start -> ready_ts skip -> collect -> bell -> fail-closed."""
    dom: dict[str, object] = {
        "page": "home",
        "gifts": (235, 69, 15, 0),
        "login_popup": True,
        "robot_state": "idle",
        "countdown": "07:59:55",
        "selected_opt": None,
        "btn_enabled": False,
        "banner": "",
        "clicks": [],
    }
    attach_count = 0

    def _factory(_port: int) -> _FakeChristmasClient:
        nonlocal attach_count
        attach_count += 1
        return _FakeChristmasClient(dom)

    cfg_path = tmp_path / "config.json"
    save_strategy_config(
        StrategyConfig(planner_mode="priority", max_planets=3, christmas_gift_o_mat_hours=8),
        cfg_path,
    )
    br = GameApiBridge(
        debug_port=9222,
        db_path=str(tmp_path / "gom.db"),
        log_dir=tmp_path / "logs",
        config_path=cfg_path,
        client_factory=_factory,
    )
    try:
        br.state_cache.record_state(_sample_state(), fetched_home=True)
        with patch.object(br.ctx, "is_browser_port_open", return_value=True):
            # 1) `#login-accept` yields cleanly without error cooldown or clicking hideLoginBonus=1.
            br.handle_command({"command": "home_check"})
            dl = br.handle_command({"command": "run_gift_o_mat", "dry_run": False})
            assert dl["deferred"] is True and dl["reason"] == "daily_login_bonus_pending"
            assert float(dl["status"]["last_error_ts"]) == 0.0
            assert dom["clicks"] == []

            # 2) Clear login modal -> dry_run=True inspects `internalEventShop` with 0 clicks when refresh=True.
            dom["login_popup"] = False
            br.handle_command({"command": "home_check"})
            dry = br.handle_command({"command": "run_gift_o_mat", "refresh": True})
            assert dry["ok"] is True and dry["dry_run"] is True and dry["executed"] is False
            assert dry["would_run"] is True
            assert dom["clicks"] == []
            assert dry["status"]["offers_count"] == 2
            assert dry["status"]["treasure_hunt"] == {"weekly_count": 0, "weekly_max": 1400}

            # Subsequent dry_run=True without refresh needs zero browser attach!
            att_before_dry = attach_count
            dry_cached = br.handle_command({"command": "run_gift_o_mat"})
            assert dry_cached["dry_run"] is True and dry_cached["would_run"] is True
            assert attach_count == att_before_dry

            # 3) Live start selects `8 hours` ("2"), clicks `#robot #hsendBtn`, persists running ready_ts (`due=False`).
            live_start = br.handle_command({"command": "run_gift_o_mat", "dry_run": False})
            assert live_start["ok"] is True and live_start["executed"] is True
            assert live_start["started"] is True and live_start["hours"] == 8
            assert dom["clicks"] == [("start", "2")]
            ch_after_start = live_start["status"]
            assert ch_after_start["gift_o_mat"]["state"] == "running"
            assert ch_after_start["due"] is False

            # Rate-limited: running cooldown does NOT touch browser during `auto=True`!
            att_before_cd = attach_count
            cd = br.handle_command({"command": "run_gift_o_mat", "dry_run": False, "auto": True})
            assert cd["deferred"] is True and cd["reason"] == "gift_o_mat_running"
            assert cd["executed"] is False
            assert attach_count == att_before_cd

            # 4) Cycle finishes (`ready`) -> clicks ONLY `#robot` collect, records reward, emits bell notification!
            dom["robot_state"] = "ready"
            dom["clicks"] = []
            live_collect = br.handle_command({"command": "run_gift_o_mat", "dry_run": False})
            assert live_collect["ok"] is True and live_collect["executed"] is True
            assert live_collect["collected"] is True
            assert "+15 Green" in str(live_collect["reward_text"])
            assert live_collect["notification_emitted"] is True
            assert dom["clicks"] == [("collect", None)]
            assert live_collect["status"]["gift_o_mat"]["runs_completed"] == 1
            assert br.ctx.db is not None
            notifs = br.ctx.db.get_notifications(limit=20)
            gom_notifs = [n for n in notifs if n.get("category") == "christmas_event"]
            assert len(gom_notifs) == 1
            assert gom_notifs[0]["requires_action"] is False

            # 5) Fail-closed when Start click fails to transition `idle -> running` (never keeps retrying blindly).
            dom["reject_idle_mutation"] = True
            fail = br.handle_command({"command": "run_gift_o_mat", "dry_run": False})
            assert fail["ok"] is False and fail["executed"] is False
            assert float(fail["status"]["last_error_ts"]) > 0.0
            auto_cd = br.handle_command({"command": "run_gift_o_mat", "dry_run": False, "auto": True})
            assert auto_cd["deferred"] is True and auto_cd["reason"] == "error_cooldown"
    finally:
        br.close()


def test_christmas_commander_hook_yields_and_fires_when_due() -> None:
    """Commander calls `run_gift_o_mat` ONLY when live, unpaused, un-gated, off probation, due, and priority-clear."""
    sent_cmds: list[dict[str, object]] = []

    class _CmdApi:
        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            sent_cmds.append(dict(payload))
            return {"ok": True, "executed": True, "outcome": "started", "hours": 2, "reward_text": "ok"}

    lgr = __import__("logging").getLogger("test_christmas_commander")
    st_ok = _sample_state()
    snap_due = BotControlSnapshot(
        paused=False,
        christmas_event={"enabled": True, "configured_hours": 2, "due": True},
        advent_calendar={"enabled": True, "due": False, "daily_login_bonus_present": False},
    )

    # Hostile alert / paused / probation / P1 / disabled / daily bonus -> never fires!
    for snap_case, kw in (
        (replace(snap_due, paused=True), {}),
        (snap_due, {"probation_active": True}),
        (replace(snap_due, hostile_alert_active=True), {}),
        (replace(snap_due, advent_calendar={"enabled": True, "daily_login_bonus_present": True}), {}),
        (replace(snap_due, christmas_event={"enabled": False, "due": True}), {}),
        (
            snap_due,
            {
                "next_action": PlannedAction(
                    priority="P1",
                    kind="BUILD",
                    planet_id=10,
                    planet_coords="02:380:12",
                    target_name="Metal mine",
                    reason="p1",
                    executable_now=True,
                )
            },
        ),
    ):
        run_post_tick_maintenance(
            _CmdApi(),  # type: ignore[arg-type]
            snapshot=snap_case,
            state=st_ok,
            actual_action=None,
            actual_result=None,
            next_action=kw.get("next_action"),  # type: ignore[arg-type]
            outcomes=[],
            sleep_s=30.0,
            eff_min_interval_s=5.0,
            run_loop=True,
            effective_live=True,
            probation_active=bool(kw.get("probation_active", False)),
            logger=lgr,
        )
    assert sent_cmds == []

    # Clear + due -> fires once!
    run_post_tick_maintenance(
        _CmdApi(),  # type: ignore[arg-type]
        snapshot=snap_due,
        state=st_ok,
        actual_action=None,
        actual_result=None,
        next_action=None,
        outcomes=[],
        sleep_s=30.0,
        eff_min_interval_s=5.0,
        run_loop=True,
        effective_live=True,
        probation_active=False,
        logger=lgr,
    )
    assert sent_cmds == [{"command": "run_gift_o_mat", "dry_run": False, "auto": True}]


def test_christmas_hostile_fleet_yields(tmp_path: Path) -> None:
    """Active hostile incoming fleet blocks `run_gift_o_mat` via `check_advent_preconditions`."""
    st_hostile = replace(
        _sample_state(),
        fleet_alerts=(
            FleetAlert(
                mission="ATTACK",
                hostile=True,
                summary="Hostile incoming attack",
                origin_coords="02:111:01",
                target_coords="02:380:12",
            ),
        ),
    )
    dom: dict[str, object] = {"page": "eventshop", "gifts": (10, 0, 0, 0), "robot_state": "idle", "clicks": []}
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=3), cfg_path)
    br = GameApiBridge(
        debug_port=9222,
        db_path=str(tmp_path / "hostile.db"),
        log_dir=tmp_path / "logs",
        config_path=cfg_path,
        client_factory=lambda _port: _FakeChristmasClient(dom),
    )
    try:
        br.state_cache.record_state(st_hostile, fetched_home=True)
        with patch.object(br.ctx, "is_browser_port_open", return_value=True):
            res = br.handle_command({"command": "run_gift_o_mat", "dry_run": False})
            assert res["deferred"] is True and res["reason"] == "hostile_alert"
            assert dom["clicks"] == []
    finally:
        br.close()


def test_christmas_collect_silent_failure_disabled_submit_a_href_invalid_hours_and_partial_treasure_hunt(
    tmp_path: Path,
) -> None:
    """Verify silent collect failure fail-closes, disabled submit skips to a[href], bad hours->ApiRequestError, and partial nav preserves treasure_hunt."""
    dom: dict[str, object] = {
        "page": "eventshop",
        "gifts": (50, 10, 5, 0),
        "robot_state": "ready",
        "reject_collect_mutation": True,
        "collect_href_with_disabled_submit": True,
        "clicks": [],
    }
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=3), cfg_path)
    br = GameApiBridge(
        debug_port=9222,
        db_path=str(tmp_path / "silent_fail.db"),
        log_dir=tmp_path / "logs",
        config_path=cfg_path,
        client_factory=lambda _port: _FakeChristmasClient(dom),
    )
    try:
        br.state_cache.record_state(_sample_state(), fetched_home=True)
        with patch.object(br.ctx, "is_browser_port_open", return_value=True):
            # 1) Invalid hours raises ApiRequestError (HTTP 400).
            with pytest.raises(ApiRequestError) as exc_info:
                br.handle_command({"command": "run_gift_o_mat", "hours": 4})
            assert exc_info.value.field == "hours"

            # 2) Initial refresh populates weekly treasure_hunt = 0 / 1400.
            dry = br.handle_command({"command": "run_gift_o_mat", "refresh": True})
            assert dry["status"]["treasure_hunt"] == {"weekly_count": 0, "weekly_max": 1400}

            # Partial EventShop navigation lacking treasure hunt preserves previous weekly_max=1400!
            partial_html = '<html><body><div id="robot"><div>Running 00:10:00</div></div></body></html>'
            with patch.object(
                _FakeChristmasClient,
                "navigate_menu",
                return_value=partial_html,
            ):
                nav = br.handle_command({"command": "navigate", "action": "internalEventShop"})
                assert nav["ok"] is True
            assert br.get_bot_control()["christmas_event"]["treasure_hunt"] == {
                "weekly_count": 0,
                "weekly_max": 1400,
            }

            # 3) Silent collect failure (skipped disabled submit -> clicked a[href], but #robot remained ready & gifts unchanged) fails closed!
            fail = br.handle_command({"command": "run_gift_o_mat", "dry_run": False})
            assert fail["ok"] is False and fail["executed"] is False
            assert "without increasing gift balances" in str(fail["error"])
            assert float(fail["status"]["last_error_ts"]) > 0.0
            assert fail["status"]["gift_o_mat"]["runs_completed"] == 0
            assert dom["clicks"] == [("collect", None)]
            assert br.ctx.db is not None
            notifs = br.ctx.db.get_notifications(limit=10)
            assert not [n for n in notifs if n.get("category") == "christmas_event"]
    finally:
        br.close()


def test_christmas_live_running_robot_cd_self_heal_and_timer_diff_noise(tmp_path: Path) -> None:
    """Parse live running `#robot` JS/DOM countdown without wall-clock inflation, self-heal DB ready_ts, and skip timer diffs."""
    live_running_html = (
        '<html><body><div class="nachricht ecoshadow" id="robot">'
        '<div style="position:absolute;width:120px;left:0px;"><center>'
        '<h3><font color="#FF0000">Working<br/>Come back on: '
        "<script>document.write((new Date(1796103468000)).toLocaleString())</script>"
        "12/1/2026, 5:37:48 AM</font></h3>"
        '<div id="robot-cd">01:57:29</div>'
        '<script>handleSpaceInvasionCounter("robot-cd",7049);</script>'
        "</center></div></div></body></html>"
    )
    gom_js = parse_gift_o_mat_card(live_running_html)
    assert gom_js.state == "running" and gom_js.remaining_seconds == pytest.approx(7049.0)

    # Without JS call, `#robot-cd` element gives exact countdown and still ignores `5:37:48 AM`.
    no_js_html = live_running_html.replace('<script>handleSpaceInvasionCounter("robot-cd",7049);</script>', "")
    gom_cd = parse_gift_o_mat_card(no_js_html)
    assert gom_cd.state == "running" and gom_cd.remaining_seconds == pytest.approx(7049.0)

    # Fallback without `#robot-cd` strips `Come back on: 12/1/2026, 5:37:48 AM` wall-clock timestamp.
    fallback_html = '<div id="robot"><h3>Come back on: 12/1/2026, 5:37:48 AM</h3><div>Remaining: 00:45:10</div></div>'
    gom_fb = parse_gift_o_mat_card(fallback_html)
    assert gom_fb.state == "running" and gom_fb.remaining_seconds == pytest.approx(2710.0)

    # Inflated `ready_ts` persisted from wall-clock bug self-heals on core normalize & DB load with 0 extra views.
    healed = normalize_christmas_event_state(
        {
            "gift_o_mat": {
                "state": "running",
                "selected_hours": 2,
                "last_started_ts": _BASE_TS,
                "ready_ts": _BASE_TS + 20_268.0,
            }
        },
        now_ts=_BASE_TS + 120.0,
    )
    assert healed["gift_o_mat"]["ready_ts"] == pytest.approx(_BASE_TS + 7210.0)

    cfg_path = tmp_path / "heal.json"
    save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=3), cfg_path)
    attach_calls = 0

    def _no_attach(_port: int) -> _FakeChristmasClient:
        nonlocal attach_calls
        attach_calls += 1
        raise AssertionError("Self-heal must not open Chrome")

    br1 = GameApiBridge(
        debug_port=9222,
        db_path=str(tmp_path / "heal.db"),
        log_dir=tmp_path / "heal_logs",
        config_path=cfg_path,
        client_factory=_no_attach,
    )
    try:
        assert br1.ctx.db is not None
        br1.ctx.db.save_meta_json(
            CHRISTMAS_EVENT_META_KEY,
            {
                "gift_o_mat": {
                    "state": "running",
                    "selected_hours": 2,
                    "last_started_ts": _BASE_TS,
                    "ready_ts": _BASE_TS + 20_268.0,
                }
            },
            ts=_BASE_TS,
        )
    finally:
        br1.close()

    br2 = GameApiBridge(
        debug_port=9222,
        db_path=str(tmp_path / "heal.db"),
        log_dir=tmp_path / "heal_logs",
        config_path=cfg_path,
        client_factory=_no_attach,
    )
    try:
        bc = br2.get_bot_control()
        assert bc["christmas_event"]["gift_o_mat"]["ready_ts"] == pytest.approx(_BASE_TS + 7210.0)
        assert br2.ctx.db is not None
        persisted = br2.ctx.db.load_meta_json(CHRISTMAS_EVENT_META_KEY)
        assert isinstance(persisted, dict)
        assert persisted["gift_o_mat"]["ready_ts"] == pytest.approx(_BASE_TS + 7210.0)
        assert attach_calls == 0
    finally:
        br2.close()

    # Ticking timers / numbers / wall-clock lines do not leak into Gift-O-Mat diff extraction.
    rew_empty = extract_gift_o_mat_reward_text(
        "<html><body><div>00:06:10</div><div>1400</div></body></html>",
        "<html><body><div>00:06:09</div><div>1d 02:03:04</div><div>12/1/2026, 5:37:48 AM</div><div>1401</div></body></html>",
    )
    assert rew_empty == ""
