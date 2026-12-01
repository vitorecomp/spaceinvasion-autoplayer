"""Hermetic unit & integration tests for Advent Calendar parsing, automated opening, and `internalEventShop` header navigation."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from selenium.common.exceptions import NoAlertPresentException

from backend.core.advent import (
    ADVENT_META_KEY,
    next_pending_advent_door,
    select_advent_target_planet_id,
)
from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
)
from backend.db.config_store import save_strategy_config
from backend.parsing.advent import (
    extract_advent_reward_text,
    is_confirmed_advent_home_html,
    parse_advent_calendar,
)
from backend.runtime.bridge import GameApiBridge
from backend.session.client import GameBrowserClient
from backend.session.limiter import PageViewLimiter
from backend.runtime.commander import (
    BotControlSnapshot,
    CommanderOptions,
    run_commander_loop,
    run_post_tick_maintenance,
)

_BASE_TS: float = 1_796_083_200.0  # 2026-12-01 00:00:00 UTC (Berlin: 2026-12-01)


def _advent_home_html(
    *,
    openable: tuple[int, ...] = (1,),
    login_popup: bool = False,
    event_shop_header: bool = True,
    reward_banner: str = "",
    active_pid: int = 10,
) -> str:
    doors_html: list[str] = []
    openable_set = set(openable)
    for d in range(1, 25):
        if d in openable_set:
            doors_html.append(
                f"<div onclick=\"location.href='/indexInternal.es?action=internalHome&amp;xmasCalender={d}&amp;sid=SECRET99';\" "
                f'style="cursor:pointer;"><table><tbody><tr><td><span>{d}</span></td></tr></tbody></table></div>'
            )
        else:
            doors_html.append(f"<div><table><tbody><tr><td><span>{d}</span></td></tr></tbody></table></div>")
    header_shop = (
        "<div onclick=\"location.href='indexInternal.es?action=internalEventShop&amp;sid=SECRET99';\">"
        '<img src="/img/events/gifts/gift_1_25.png"/> 0 </div>'
        if event_shop_header
        else ""
    )
    login_modal = (
        '<div id="login-accept" style="position:fixed;z-index:999;">'
        "<div onclick=\"location.href='indexInternal.es?action=internalHome&amp;hideLoginBonus=1&amp;showTutorial=1&amp;sid=SECRET99';\">x</div>"
        '<select id="tpid"><option value="10">Hub</option><option value="20">Colony</option></select>'
        '<div onclick="sendDailyLogin();">collect daily bonus</div>'
        "</div>"
        if login_popup
        else ""
    )
    banner_html = f'<div class="success">{reward_banner}</div>' if reward_banner else ""
    return (
        "<html><body>"
        f'<div class="header-wrapper">{header_shop}'
        f"<script>var info={{planetID:{active_pid}}};</script></div>"
        '<div class="page-content">'
        '<div id="bnews-body">The Christmas event with Advent calendar, Spice, Synth, IDT free spins!</div>'
        f"{banner_html}{login_modal}"
        '<div class="noshadow"><span>Christmas Calendar</span>'
        '<div class="ecoshadow xmc"><div class="xmc-rahmen"></div>'
        f"{''.join(doors_html)}</div></div>"
        '<select name="planet">'
        '<option value="indexInternal.es?action=internalHome&amp;newPlanet=10">Hub [02:380:12]</option>'
        '<option value="indexInternal.es?action=internalHome&amp;newPlanet=20">Colony [02:379:05]</option>'
        "</select>"
        "</div></body></html>"
    )


def _sample_empire_state(*, hub_full: bool = False, active_pid: int = 20) -> GameState:
    hub_res = (
        Resources(pig_iron=1_000_000, metal=500_000, kryptonite=500_000, spice=500_000)
        if hub_full
        else Resources(pig_iron=100_000, metal=100_000, kryptonite=100_000, spice=100_000)
    )
    cap = Resources(pig_iron=1_000_000, metal=1_000_000, kryptonite=1_000_000, spice=1_000_000)
    p_hub = PlanetState(
        planet_id=10,
        name="#PP Planet",
        coords="02:380:12",
        planet_type="normal",
        temperature=10,
        fields_used=50,
        fields_max=300,
        resources=hub_res,
        storage=cap,
        energy=EnergyBalance(produced=500, used=100),
        buildings={"b8": 14, "b10": 6},
    )
    p_col = PlanetState(
        planet_id=20,
        name="#TT Planet",
        coords="02:379:05",
        planet_type="normal",
        temperature=15,
        fields_used=20,
        fields_max=300,
        resources=Resources(pig_iron=50_000, metal=50_000, kryptonite=50_000, spice=50_000),
        storage=cap,
        energy=EnergyBalance(produced=200, used=50),
        buildings={"b8": 10},
    )
    p_raid = PlanetState(
        planet_id=30,
        name="Raid",
        coords="02:381:01",
        planet_type="raid",
        temperature=0,
        fields_used=1,
        fields_max=50,
        resources=Resources(),
        storage=cap,
        energy=EnergyBalance(),
        buildings={},
    )
    return GameState(
        universe_id=31,
        user_id=100,
        nickname="tester",
        active_planet_id=active_pid,
        planets=(p_hub, p_col, p_raid),
        timestamp=_BASE_TS,
    )


def test_parse_advent_calendar_and_warehouse_headroom_selection() -> None:
    """Parser detects clickable `xmasCalender` doors while rejecting shop/hidden links and ignoring `#bnews-body`."""
    html = _advent_home_html(openable=(1,), login_popup=True, event_shop_header=True)
    # Inject a forbidden Urplasma door trap + hidden future door 24 to ensure both are rejected.
    trapped = html.replace(
        '<div class="xmc-rahmen"></div>',
        '<div class="xmc-rahmen"></div>'
        "<div onclick=\"location.href='indexInternal.es?xmasCalender=9&buy=urplasma';\">Buy 9 Urplasma</div>"
        '<div style="display:none" onclick="xmasCalender=12">12</div>',
    )
    cal = parse_advent_calendar(trapped)
    assert cal.calendar_present is True
    assert cal.openable_doors == (1,)
    assert cal.visible_doors == tuple(range(1, 25))
    assert cal.locked_or_opened_doors == tuple(range(2, 25))
    assert cal.daily_login_bonus_present is True
    assert cal.header_event_shop_present is True
    assert is_confirmed_advent_home_html(trapped) is True
    assert is_confirmed_advent_home_html("<html><div class='bitmeup-login'>login</div></html>") is False

    # Reward extraction strips `#bnews-body`/`#login-accept`/`.xmc` and keeps only real confirmation text.
    after = _advent_home_html(openable=(), login_popup=False, reward_banner="Behind door 1: 500,000 Spice + sid=SECRET")
    rew = extract_advent_reward_text(html, after, door=1)
    assert "Behind door 1: 500,000 Spice" in rew
    assert "SECRET" not in rew
    assert "IDT free spins" not in rew

    # Ticking fleet arrival timers, pure counts, and wall-clock date/time lines never leak into fallback reward text.
    before_tick = html.replace(
        '<select name="planet">',
        "<div>00:06:10</div><div>00:09:19</div><div>1d 02:03:05</div><div>12/1/2026, 3:02:18 AM</div>"
        '<select name="planet">',
    )
    after_tick = _advent_home_html(openable=(), login_popup=False).replace(
        '<select name="planet">',
        "<div>00:06:09</div><div>00:09:18</div><div>1400</div><div>1d 02:03:04</div><div>12/1/2026, 3:02:19 AM</div>"
        '<select name="planet">',
    )
    assert extract_advent_reward_text(before_tick, after_tick, door=1) == "Advent Calendar door 1 opened"

    # Warehouse headroom preference: prefers Hub when Hub has headroom even if colony 20 is active; falls back when Hub full.
    st_hub_ok = _sample_empire_state(hub_full=False, active_pid=20)
    assert select_advent_target_planet_id(st_hub_ok) == 10
    st_hub_full = _sample_empire_state(hub_full=True, active_pid=20)
    assert select_advent_target_planet_id(st_hub_full) == 20
    assert next_pending_advent_door({"openable_doors": [1, 2], "opened_doors": [1]}) == 2
    assert next_pending_advent_door({"openable_doors": [1, 2], "opened_doors": [1]}, door=1) is None


class _FakeEl:
    def __init__(self, dom: dict[str, object], *, kind: str, attrs: dict[str, str], text: str = "") -> None:
        self._dom = dom
        self._kind = kind
        self._attrs = attrs
        self.text = text

    def get_attribute(self, name: str) -> str:
        return str(self._attrs.get(name, ""))

    def is_displayed(self) -> bool:
        if self._kind == "login_accept":
            return self._dom["page"] == "home" and bool(self._dom["login_popup"])
        return True

    def click(self) -> None:
        self._dom["clicks"].append(self._kind)  # type: ignore[union-attr]
        if self._kind == "event_shop":
            self._dom["page"] = "event_shop"
        elif self._kind == "advent_door_1":
            if not bool(self._dom.get("fail_keep_openable")):
                self._dom["openable"] = ()
                self._dom["reward_banner"] = "Advent Door 1: +250,000 Spice and 5x Green gifts!"


class _FakeDriver:
    def __init__(self, dom: dict[str, object]) -> None:
        self._dom = dom
        self.switch_to = SimpleNamespace(
            default_content=lambda: None,
            frame=lambda _f: None,
            alert=property(lambda _s: (_ for _ in ()).throw(NoAlertPresentException())),
        )

    @property
    def current_url(self) -> str:
        if self._dom["page"] == "event_shop":
            return "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalEventShop"
        if self._dom["page"] == "buildings":
            return "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalBuildings"
        return "https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome"

    @property
    def page_source(self) -> str:
        if self._dom["page"] == "bad_html":
            return "<html><body><div>Unknown maintenance page</div></body></html>"
        if self._dom["page"] == "event_shop":
            return "<html><body><div class='event-shop'>Christmas Gift-O-Mat Shop</div></body></html>"
        if self._dom["page"] == "buildings":
            return "<html><body><div class='header-wrapper'>Buildings + Gift Bar</div></body></html>"
        return _advent_home_html(
            openable=tuple(self._dom["openable"]),  # type: ignore[arg-type]
            login_popup=bool(self._dom["login_popup"]),
            event_shop_header=bool(self._dom["event_shop_header"]),
            reward_banner=str(self._dom.get("reward_banner") or ""),
            active_pid=int(self._dom["active_pid"]),  # type: ignore[arg-type]
        )

    def execute_script(self, script: str, *_args: object) -> object:
        if "location.href" in script:
            return self.current_url
        return None

    def find_elements(self, _by: object, selector: str) -> list[_FakeEl]:
        out: list[_FakeEl] = []
        if selector == "login-accept" and self._dom["page"] == "home" and self._dom["login_popup"]:
            out.append(_FakeEl(self._dom, kind="login_accept", attrs={"id": "login-accept"}))
        if "hideLoginBonus" in selector and self._dom["page"] == "home" and self._dom["login_popup"]:
            out.append(
                _FakeEl(
                    self._dom,
                    kind="hide_login_bonus",
                    attrs={"onclick": "location.href='indexInternal.es?action=internalHome&hideLoginBonus=1&sid=S'"},
                    text="x",
                )
            )
        if "internalEventShop" in selector and self._dom["event_shop_header"]:
            out.append(
                _FakeEl(
                    self._dom,
                    kind="event_shop",
                    attrs={"onclick": "location.href='indexInternal.es?action=internalEventShop&sid=S'"},
                )
            )
        if "=1" in selector and 1 in tuple(self._dom["openable"]):  # type: ignore[operator]
            out.append(
                _FakeEl(
                    self._dom,
                    kind="advent_door_1",
                    attrs={"onclick": "location.href='/indexInternal.es?action=internalHome&xmasCalender=1&sid=S'"},
                    text="1",
                )
            )
        return out


class _FakeAdventClient:
    def __init__(self, dom: dict[str, object]) -> None:
        self.dom = dom
        self.driver = _FakeDriver(dom)
        self.nav_calls: list[str] = []
        self.last_tutorial_escape_capture = None
        self.last_snapshot_observed_active_planet = True
        self.last_snapshot_observed_home = True

    def ensure_in_game(self, **_kw: object) -> None:
        return None

    def navigate_menu(self, action: str, **_kw: object) -> str:
        self.nav_calls.append(action)
        if action == "internalHome":
            self.dom["page"] = "home"
        elif action == "internalBuildings":
            self.dom["page"] = "buildings"
        return self.driver.page_source

    def read_planets_overview(self, **_kw: object) -> GameState:
        return _sample_empire_state(active_pid=int(self.dom["active_pid"]))  # type: ignore[arg-type]

    def read_page_frames(self, *, frame: str | None = None, include_html: bool = False) -> object:
        del frame
        html = "<html><body><a href='indexInternal.es?action=internalHome'>Overview</a></body></html>"
        return SimpleNamespace(
            frames=[SimpleNamespace(name="Navi", url="https://uni31/navi", html_bytes=len(html))],
            selected_frame="Navi",
            selected_html_bytes=len(html),
            selected_html=(html if include_html else None),
        )

    def _switch_frame(self, _frame: str) -> None:
        return None

    def _mark_frame_navigation(self, _frame: str) -> str:
        return "tok1"

    def _wait_frame_ready(self, _frame: str, **_kw: object) -> str:
        return self.driver.page_source

    def __enter__(self) -> _FakeAdventClient:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def close(self) -> None:
        return None


def test_advent_home_check_open_command_notification_guards_and_eventshop_nav(tmp_path: Path) -> None:
    """Verify 0-extra-view detection, dry_run default, live click+bell+never-retry, fail-closed, and EventShop nav."""
    dom: dict[str, object] = {
        "page": "home",
        "openable": (1,),
        "login_popup": True,
        "event_shop_header": True,
        "reward_banner": "",
        "active_pid": 20,
        "clicks": [],
    }
    cli = _FakeAdventClient(dom)
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=3), cfg_path)
    br = GameApiBridge(
        debug_port=9222,
        db_path=str(tmp_path / "test.db"),
        log_dir=tmp_path / "logs",
        config_path=cfg_path,
        client_factory=lambda _port: cli,
    )
    try:
        br.state_cache.record_state(_sample_empire_state(hub_full=False, active_pid=20), fetched_home=True)
        with patch.object(br.ctx, "is_browser_port_open", return_value=True):
            # 1) `home_check` detects Advent Door 1 with ZERO extra page views & yields cleanly when `#login-accept` blocks.
            hc = br.handle_command({"command": "home_check"})
            assert hc["ok"] is True
            assert cli.nav_calls == ["internalHome"]
            st_bot = br.get_bot_control()
            adv = st_bot["advent_calendar"]
            assert isinstance(adv, dict)
            assert adv["calendar_present"] is True
            assert adv["openable_doors"] == [1]
            assert adv["pending_door"] == 1
            assert adv["daily_login_bonus_present"] is True
            assert adv["due"] is False

            # Daily login bonus blocking must defer cleanly (NO `hideLoginBonus=1` click, NO error cooldown!).
            dl_res = br.handle_command({"command": "open_advent_door", "dry_run": False})
            assert dl_res["deferred"] is True and dl_res["reason"] == "daily_login_bonus_pending"
            assert float(dl_res["status"]["last_error_ts"]) == 0.0
            assert dom["clicks"] == []

            # Header-bar navigation for `internalEventShop` navigates away from `internalHome` (`internalBuildings`) when blocked.
            nav_blocked_home = br.handle_command(
                {"command": "navigate", "action": "internalEventShop", "include_html": True}
            )
            assert (
                nav_blocked_home["ok"] is True
                and nav_blocked_home["action"] == "internalEventShop"
                and nav_blocked_home["allowed_by"] == "allowlist"
            )
            assert "Gift-O-Mat" in str(nav_blocked_home.get("html") or "")
            assert "internalBuildings" in cli.nav_calls
            assert "hide_login_bonus" not in dom["clicks"]  # type: ignore[operator]

            # Once daily login bonus is collected (`login_popup=False`), `home_check` marks Door 1 `due=True`.
            dom["clicks"] = []
            dom["login_popup"] = False
            dom["page"] = "home"
            br.handle_command({"command": "home_check"})
            adv_clear = br.get_bot_control()["advent_calendar"]
            assert isinstance(adv_clear, dict) and adv_clear["due"] is True

            # 2) Hostile attack alert defers both dry-run and live opening safely.
            br.ctx.bot_control["hostile_alert_active"] = True
            h_res = br.handle_command({"command": "open_advent_door", "dry_run": False})
            assert h_res["deferred"] is True and h_res["reason"] == "hostile_alert"
            assert dom["clicks"] == []
            br.ctx.bot_control["hostile_alert_active"] = False

            # 3) Default `dry_run` is True (`open_advent_door`), selects Hub (10), zero door clicks.
            dry = br.handle_command({"command": "open_advent_door"})
            assert dry["ok"] is True and dry["dry_run"] is True and dry["would_open"] is True
            assert dry["door"] == 1 and dry["target_planet_id"] == 10
            assert dom["clicks"] == []

            # 4) Live open clicks Door 1 (never clicking `hideLoginBonus=1`), persists meta, emits bell!
            with patch.object(
                br.ctx.live_executor._selector,
                "navigate_and_select_planet",
                return_value=_advent_home_html(openable=(1,), login_popup=False, active_pid=10),
            ):
                live = br.handle_command({"command": "open_advent_door", "dry_run": False})
            assert live["ok"] is True and live["opened"] is True and live["door"] == 1
            assert "250,000 Spice" in str(live["reward_text"])
            assert live["notification_emitted"] is True
            assert dom["clicks"] == ["advent_door_1"]
            assert br.ctx.db is not None
            saved_meta = br.ctx.db.load_meta_json(ADVENT_META_KEY)
            assert saved_meta is not None and saved_meta["opened_doors"] == [1]
            notifs = br.ctx.db.get_notifications(limit=10)
            assert any(
                n.get("category") == "advent_calendar"
                and n.get("requires_action") is False
                and "Door 1" in str(n.get("title"))
                for n in notifs
            )

            # 5) Re-trying an already-opened door refuses with zero DOM clicks.
            dom["clicks"] = []
            again = br.handle_command({"command": "open_advent_door", "dry_run": False, "door": 1})
            assert again["ok"] is True and again["opened"] is False and again["already_opened"] is True
            assert dom["clicks"] == []

            # 6) Other `*shop*` actions remain blocked and missing header link errors cleanly.
            try:
                br.handle_command({"command": "navigate", "action": "internalShopBuy"})
                raise AssertionError("Expected denylisted shop action to raise ApiRequestError")
            except Exception as exc:
                assert "denylist" in str(exc).lower() or "shop" in str(exc).lower()

            dom["event_shop_header"] = False
            dom["page"] = "home"
            try:
                br.handle_command({"command": "navigate", "action": "internalEventShop"})
                raise AssertionError("Expected missing header link to raise ApiRequestError")
            except Exception as exc:
                assert "not found" in str(exc).lower()
    finally:
        br.close()


def test_advent_fail_closed_and_commander_auto_trigger(tmp_path: Path) -> None:
    """Fail closed when click does not consume door, and verify Commander auto-trigger & safety deferrals."""
    dom: dict[str, object] = {
        "page": "home",
        "openable": (1,),
        "login_popup": False,
        "event_shop_header": True,
        "reward_banner": "",
        "active_pid": 10,
        "fail_keep_openable": True,
        "clicks": [],
    }
    cli = _FakeAdventClient(dom)
    cfg_path = tmp_path / "cfg_fc.json"
    save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=1, gate_probation_minutes=10), cfg_path)
    br = GameApiBridge(
        debug_port=9222,
        db_path=str(tmp_path / "fc.db"),
        log_dir=tmp_path / "fc_logs",
        config_path=cfg_path,
        client_factory=lambda _port: cli,
    )
    try:
        br.state_cache.record_state(_sample_empire_state(hub_full=False, active_pid=10), fetched_home=True)
        with patch.object(br.ctx, "is_browser_port_open", return_value=True):
            # Probation suppresses auto-open, and fail-closed error cooldown suppresses auto retries.
            with patch(
                "backend.runtime.bridge._advent_ops.get_ctx_gate_probation_status",
                return_value=SimpleNamespace(active=True, reason="boot_probation"),
            ):
                prob_res = br.handle_command({"command": "open_advent_door", "dry_run": False, "auto": True})
                assert prob_res["deferred"] is True and prob_res["reason"] == "probation:boot_probation"
            with patch(
                "backend.runtime.bridge._advent_ops.get_ctx_gate_probation_status",
                return_value=SimpleNamespace(active=False, reason=""),
            ):
                fail_res = br.handle_command({"command": "open_advent_door", "dry_run": False})
                assert fail_res["ok"] is False and fail_res["opened"] is False
                saved_meta = br.ctx.db.load_meta_json(ADVENT_META_KEY) if br.ctx.db is not None else None
                assert saved_meta is not None and saved_meta["opened_doors"] == []
                # Error cooldown suppresses auto retries immediately after failure.
                cd_res = br.handle_command({"command": "open_advent_door", "dry_run": False, "auto": True})
                assert cd_res["deferred"] is True and cd_res["reason"] == "error_cooldown"
    finally:
        br.close()

    # Commander triggers `open_advent_door` ONLY when due, unpaused, off probation, and priority-clear.
    import logging

    sent_cmds: list[dict[str, object]] = []

    class _CmdApi:
        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            sent_cmds.append(dict(payload))
            return {"ok": True, "opened": True, "door": 1, "target_coords": "02:380:12", "reward_text": "+1% Alien"}

    snap_due = BotControlSnapshot(
        advent_calendar={"enabled": True, "due": True, "pending_door": 1},
    )
    st_ok = _sample_empire_state()
    lgr = logging.getLogger("test.advent.cmd")

    # Yields during probation, pause, hostile alert, or higher-priority P0/P1 work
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
        probation_active=True,
        logger=lgr,
    )
    run_post_tick_maintenance(
        _CmdApi(),  # type: ignore[arg-type]
        snapshot=replace(snap_due, hostile_alert_active=True),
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
    run_post_tick_maintenance(
        _CmdApi(),  # type: ignore[arg-type]
        snapshot=snap_due,
        state=st_ok,
        actual_action=None,
        actual_result=None,
        next_action=PlannedAction(
            priority="P1",
            kind="BUILD",
            planet_id=10,
            planet_coords="02:380:12",
            target_name="Metal mine",
            reason="p1",
            executable_now=True,
        ),
        outcomes=[],
        sleep_s=30.0,
        eff_min_interval_s=5.0,
        run_loop=True,
        effective_live=True,
        probation_active=False,
        logger=lgr,
    )
    assert sent_cmds == []

    # Fires when clear!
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
    assert sent_cmds == [{"command": "open_advent_door", "dry_run": False, "auto": True}]

    # Also ensure Commander loop wiring passes `advent_calendar` from `/bot_status` cleanly
    class _LoopApi:
        def __init__(self) -> None:
            self.cmds: list[dict[str, object]] = []
            self.due = True

        def get_bot_control(self) -> dict[str, object]:
            return {
                "paused": False,
                "advent_calendar": {"enabled": True, "due": self.due, "pending_door": 1 if self.due else None},
            }

        def get_state(self, **_kw: object) -> GameState:
            return replace(
                st_ok,
                active_queues=(
                    QueueJob(category="research", name="Metallurgy", remaining_seconds=600.0),
                    QueueJob(
                        category="building", name="Metal Mine", origin_coords="02:380:12", remaining_seconds=600.0
                    ),
                    QueueJob(
                        category="building", name="Metal Mine", origin_coords="02:379:05", remaining_seconds=600.0
                    ),
                ),
            )

        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            self.cmds.append(dict(payload))
            if payload.get("command") == "open_advent_door":
                self.due = False
                return {"ok": True, "opened": True, "door": 1, "target_coords": "02:380:12", "reward_text": "Spice"}
            if payload.get("command") == "plan":
                return {"ok": True, "actions": []}
            return {"ok": True, "executed": True}

        def close(self) -> None:
            return None

    lapi = _LoopApi()
    opts = CommanderOptions(
        api_url="http://127.0.0.1:8787",
        live=True,
        once=True,
        loop=False,
        interval=0.0,
        max_ticks=1,
        max_actions=1,
        log_dir=None,
    )
    run_commander_loop(
        opts,
        api=lapi,
        config_loader=lambda _p: StrategyConfig(planner_mode="priority", max_planets=1),
        logger=lgr,
    )
    assert {"command": "open_advent_door", "dry_run": False, "auto": True} in lapi.cmds

    # Commander yields when daily_login_bonus_present=True so ACTIVATE_TRANSMITTER collects it first.
    sent_cmds.clear()
    run_post_tick_maintenance(
        _CmdApi(),  # type: ignore[arg-type]
        snapshot=BotControlSnapshot(
            advent_calendar={
                "enabled": True,
                "due": True,
                "daily_login_bonus_present": True,
                "pending_door": 1,
            }
        ),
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
    assert sent_cmds == []


def test_state_snapshot_detects_advent_zero_views_and_lazy_dry_run(tmp_path: Path) -> None:
    """Verify `GET /state` populates Advent metadata with 0 extra views and cached `dry_run=True` skips Chrome attach."""
    dom: dict[str, object] = {
        "page": "home",
        "openable": (1,),
        "login_popup": False,
        "event_shop_header": True,
        "reward_banner": "",
        "active_pid": 10,
        "clicks": [],
    }
    home_html = _advent_home_html(openable=(1,), login_popup=False, event_shop_header=True, active_pid=10)
    real_cli = GameBrowserClient(
        _FakeDriver(dom),  # type: ignore[arg-type]
        page_limiter=PageViewLimiter(max_views_per_minute=30, min_delay_range=(0.0, 0.0)),
    )
    real_cli._reader._parse_home_fields(home_html, home_html, "https://uni31/indexInternal.es?action=internalHome", ())
    assert real_cli.last_home_advent_status is not None
    assert real_cli.last_home_advent_status.openable_doors == (1,)  # type: ignore[attr-defined]
    real_cli._reader._parse_home_fields("", "", "https://uni31/indexInternal.es?action=internalBuildings", ())
    assert real_cli.last_home_advent_status is None

    factory_calls = 0

    class _SnapClient(_FakeAdventClient):
        def read_full_snapshot(self, **_kw: object) -> GameState:
            self.last_home_advent_status = parse_advent_calendar(self.driver.page_source)
            self.last_home_daily_bonus_present = False
            self.last_building_upgrades = None
            return _sample_empire_state(hub_full=False, active_pid=10)

    snap_cli = _SnapClient(dom)

    def _make_cli(_port: int) -> _SnapClient:
        nonlocal factory_calls
        factory_calls += 1
        return snap_cli

    cfg_path = tmp_path / "cfg_snap.json"
    save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=2), cfg_path)
    br = GameApiBridge(
        debug_port=9222,
        db_path=str(tmp_path / "snap.db"),
        log_dir=tmp_path / "snap_logs",
        config_path=cfg_path,
        client_factory=_make_cli,
    )
    try:
        with patch.object(br.ctx, "is_browser_port_open", return_value=True):
            raw_snap = br.state_cache.read_snapshot(snap_cli)  # type: ignore[arg-type]
            br.state_cache.record_state(raw_snap, fetched_home=True)
            assert "internalHome" not in snap_cli.nav_calls
            adv = br.get_bot_control()["advent_calendar"]
            assert isinstance(adv, dict)
            assert adv["calendar_present"] is True
            assert adv["openable_doors"] == [1]
            assert adv["pending_door"] == 1
            assert adv["due"] is True
            dry = br.handle_command({"command": "open_advent_door"})
            assert dry["ok"] is True and dry["would_open"] is True and dry["door"] == 1
            assert factory_calls == 0

            # Observed planet mismatch must NOT confirm target_pid=10 when fallback `internalHome` returns planet 20.
            dom["active_pid"] = 20
            with (
                patch("backend.runtime.bridge._advent.record_observed_planet") as rec_obs,
                patch.object(
                    br.ctx.live_executor._selector,
                    "navigate_and_select_planet",
                    return_value=_advent_home_html(openable=(1,), login_popup=False, active_pid=20),
                ),
            ):
                br.handle_command({"command": "open_advent_door", "dry_run": False, "planet_id": 10})
            assert rec_obs.call_count == 0
    finally:
        br.close()
