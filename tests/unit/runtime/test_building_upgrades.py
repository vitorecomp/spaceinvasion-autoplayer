"""Unit tests for free Building Upgrade parsing, state sync, executor safety, API, and planner."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import tempfile
import unittest

from selenium.common.exceptions import NoAlertPresentException

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.parsing import parse_building_upgrades
from backend.planner.heuristics import (
    BUILDING_UPGRADE_ORDER,
    plan_actions,
    plan_fleet_and_attack_actions,
    select_next_building_upgrade,
)
from backend.runtime.bridge import GameApiBridge
from backend.session.executor import ActionExecutor
from tests.pg_harness import open_test_db as GameDatabase

_EXPECTED_ORDER: tuple[int, ...] = (
    3,
    4,
    3,
    4,
    3,
    4,
    3,
    4,
    3,
    4,
    2,
    2,
    2,
    2,
    2,
    5,
    5,
    5,
    5,
    5,
    1,
    1,
    1,
    1,
    1,
)

_BUILDING_NAMES: dict[int, str] = {
    1: "Pig iron mine",
    2: "Blast furnace",
    3: "Kryptonite mine",
    4: "Spice mine",
    5: "Fusion plant",
}


def _make_state() -> GameState:
    p1 = PlanetState(
        planet_id=101,
        coords="02:380:12",
        name="Homeworld",
        planet_type="normal",
        fields_used=50,
        fields_max=250,
        temperature=25,
        resources=Resources(5000, 5000, 5000, 5000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(100, 20),
        buildings={"b1": 5, "b2": 5, "b3": 5, "b4": 5, "b5": 5},
    )
    return GameState(
        31,
        7,
        "Pilot",
        1_795_000_000.0,
        (p1,),
        active_planet_id=101,
    )


def _card_html(
    bid: int,
    *,
    active: int,
    max_slots: int = 5,
    include_free: bool = True,
    paid_options: Sequence[tuple[int, str]] = ((3, "10 Urplasma"), (14, "40 Urplasma"), (30, "80 Urplasma")),
) -> str:
    bname = _BUILDING_NAMES[bid]
    links: list[str] = []
    if include_free:
        links.append(
            f'<div class="sb-upgrade-row">+3% activate for free '
            f"<a href=\"javascript:buyUpgrade('{bname}', {bid}, 0)\">activate</a></div>"
        )
    for days, label in paid_options:
        links.append(
            f'<div class="sb-upgrade-row"><a href="javascript:buyUpgrade(\'{bname}\', {bid}, {days})">{label}</a></div>'
        )
    return (
        f'<div class="sb-card">'
        f'<a href="indexInternal.es?action=internalBuildings&amp;type=building&amp;id={bid}">{bname}</a>'
        f"<div>Active Building Upgrades [{active}/{max_slots}]</div>"
        f"{''.join(links)}"
        f"</div>"
    )


def _economy_upgrade_html(
    counts: dict[int, int] | None = None,
    *,
    free_for: set[int] | None = None,
    paid_only: bool = False,
    banner: str = "",
) -> str:
    cnt_map = counts or {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
    cards = []
    for bid in (1, 2, 3, 4, 5):
        inc_free = False if paid_only else (free_for is None or bid in free_for)
        cards.append(_card_html(bid, active=cnt_map.get(bid, 0), max_slots=5, include_free=inc_free))
    banner_html = f'<div class="error">{banner}</div>' if banner else ""
    return (
        "<html><body>"
        f"{banner_html}"
        '<form name="economy"><select name="resource1"><option value="100" selected="selected">100%</option></select>'
        '<select name="resource2"><option value="100" selected="selected">100%</option></select></form>'
        '<button type="button" data-targetid="setting-upgrade">Building Upgrade</button>'
        f'<div id="setting-upgrade">{"".join(cards)}</div>'
        "</body></html>"
    )


class _StubElement:
    def __init__(self, href: str, text: str, *, on_click: object = None, displayed: bool = True) -> None:
        self._href = href
        self.text = text
        self._on_click = on_click
        self._displayed = displayed
        self.clicked = 0

    def get_attribute(self, name: str) -> str | None:
        return self._href if name == "href" else None

    def is_displayed(self) -> bool:
        return self._displayed

    def click(self) -> None:
        self.clicked += 1
        if callable(self._on_click):
            self._on_click()


class _StubAlert:
    def __init__(self, text: str, *, on_accept: object = None) -> None:
        self.text = text
        self._on_accept = on_accept
        self.accepted = 0
        self.dismissed = 0

    def accept(self) -> None:
        self.accepted += 1
        if callable(self._on_accept):
            self._on_accept()

    def dismiss(self) -> None:
        self.dismissed += 1


class _StubSwitchTo:
    def __init__(self, driver: _StubDriver) -> None:
        self._driver = driver

    def default_content(self) -> None:
        pass

    def frame(self, _frame_id: object) -> None:
        pass

    def window(self, _name: str) -> None:
        pass

    @property
    def alert(self) -> _StubAlert:
        if self._driver.active_alert is None:
            raise NoAlertPresentException("No alert")
        return self._driver.active_alert


class _StubDriver:
    def __init__(
        self,
        initial_html: str,
        anchors: list[_StubElement],
        *,
        alert_text: str = "",
        after_html: str | None = None,
    ) -> None:
        self.page_source = initial_html
        self.current_url = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalEconomy"
        self.anchors = anchors
        self.alert_text = alert_text
        self.after_html = after_html
        self.active_alert: _StubAlert | None = None
        self.last_alert: _StubAlert | None = None
        self.switch_to = _StubSwitchTo(self)
        for anchor in self.anchors:
            anchor._on_click = lambda a=anchor: self._trigger_alert(a)

    def _trigger_alert(self, _anchor: _StubElement) -> None:
        def _do_accept() -> None:
            self.active_alert = None
            if self.after_html is not None:
                self.page_source = self.after_html

        alert = _StubAlert(self.alert_text, on_accept=_do_accept)
        self.active_alert = alert
        self.last_alert = alert

    def find_elements(self, by: str, value: str) -> list[_StubElement]:
        if by == "css selector" and "buyUpgrade" in value:
            return [a for a in self.anchors if "buyUpgrade" in a._href]
        if by == "tag name" and value == "a":
            return list(self.anchors)
        return []

    def execute_script(self, script: str, *args: object) -> object:
        if "arguments[0].click()" in script and args and isinstance(args[0], _StubElement):
            args[0].click()
        return None


class _StubClient:
    def __init__(self, driver: _StubDriver) -> None:
        self.driver = driver
        self.page_limiter = None
        self.max_limiter_wait = 10.0
        self.last_home_daily_bonus_present = None
        self.nav_calls: list[str] = []

    def ensure_in_game(self, *, priority: str = "normal") -> None:
        _ = priority

    def navigate_menu(self, action: str, *, priority: str = "normal") -> str:
        _ = priority
        self.nav_calls.append(action)
        return self.driver.page_source

    def read_planets_overview(self, *, refresh: bool = False, priority: str = "normal") -> GameState:
        _ = (refresh, priority)
        return _make_state()

    def _switch_frame(self, _frame_id: str) -> None:
        pass

    def _mark_frame_navigation(self, _frame_id: str) -> str:
        return "tok-1"

    def _wait_frame_ready(self, _frame_id: str, **_kwargs: object) -> str:
        return self.driver.page_source


def _make_upgrade_action(bid: int = 3) -> PlannedAction:
    return PlannedAction(
        priority="P2",
        kind="ACTIVATE_BUILDING_UPGRADE",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=bid,
        target_name=_BUILDING_NAMES.get(bid, f"Building {bid}"),
        reason="Test building upgrade",
        executable_now=True,
    )


class BuildingUpgradesTests(unittest.TestCase):
    def test_parser_all_zero_partial_and_missing_panel(self) -> None:
        html_zero = _economy_upgrade_html({1: 0, 2: 0, 3: 0, 4: 0, 5: 0})
        parsed_zero = parse_building_upgrades(html_zero)
        self.assertIsNotNone(parsed_zero)
        assert parsed_zero is not None
        self.assertEqual(set(parsed_zero.keys()), {1, 2, 3, 4, 5})
        for bid in (1, 2, 3, 4, 5):
            self.assertEqual(parsed_zero[bid], {"active": 0, "max": 5, "has_free_link": True})

        html_two = _economy_upgrade_html({1: 0, 2: 0, 3: 2, 4: 0, 5: 0}, free_for={1, 2, 4, 5})
        parsed_two = parse_building_upgrades(html_two)
        self.assertIsNotNone(parsed_two)
        assert parsed_two is not None
        self.assertEqual(parsed_two[3], {"active": 2, "max": 5, "has_free_link": False})
        self.assertEqual(parsed_two[4], {"active": 0, "max": 5, "has_free_link": True})

        html_missing = "<html><body><form name='economy'></form><div>No panel here</div></body></html>"
        self.assertIsNone(parse_building_upgrades(html_missing))

    def test_executor_free_link_success_count_unchanged_bad_dialog_and_paid_refusal(self) -> None:
        st = _make_state()
        ex = ActionExecutor(dry_run=False, allow_free_building_upgrades=True)

        # 1. Free link clicked, confirm ends with ': 0', count rises 0 -> 1.
        before_html = _economy_upgrade_html({3: 0})
        after_html = _economy_upgrade_html({3: 1})
        free_el = _StubElement("javascript:buyUpgrade('Kryptonite mine', 3, 0)", "activate")
        paid_el = _StubElement("javascript:buyUpgrade('Kryptonite mine', 3, 3)", "10 Urplasma")
        drv_ok = _StubDriver(
            before_html,
            [paid_el, free_el],
            alert_text="Confirm?\n\nKryptonite mine\n+3%\n\nUrplasma: 0",
            after_html=after_html,
        )
        res_ok = ex.execute_action(_StubClient(drv_ok), st, _make_upgrade_action(3))
        self.assertTrue(res_ok.executed)
        self.assertTrue(res_ok.validated)
        self.assertEqual(free_el.clicked, 1)
        self.assertEqual(paid_el.clicked, 0)
        assert drv_ok.last_alert is not None
        self.assertEqual(drv_ok.last_alert.accepted, 1)
        self.assertEqual(drv_ok.last_alert.dismissed, 0)

        # 2. Count does not rise -> failure with redacted page text.
        same_html = _economy_upgrade_html({3: 0}, banner="No free slots left sid=secret_token_999")
        free_el_2 = _StubElement("javascript:buyUpgrade('Kryptonite mine', 3, 0)", "activate")
        drv_fail = _StubDriver(
            before_html,
            [free_el_2],
            alert_text="Confirm?\n\nUrplasma: 0",
            after_html=same_html,
        )
        res_fail = ex.execute_action(_StubClient(drv_fail), st, _make_upgrade_action(3))
        self.assertFalse(res_fail.executed)
        self.assertFalse(res_fail.validated)
        self.assertIn("No free slots left", res_fail.message)
        self.assertNotIn("secret_token_999", res_fail.message)
        self.assertIsNotNone(res_fail.details)
        assert res_fail.details is not None
        self.assertIn("No free slots left", str(res_fail.details.get("page_text") or ""))
        self.assertNotIn("secret_token_999", str(res_fail.details.get("page_text") or ""))

        # 3. Dialog text does NOT end with ': 0' -> dismissed and aborted.
        free_el_3 = _StubElement("javascript:buyUpgrade('Kryptonite mine', 3, 0)", "activate")
        drv_bad_dlg = _StubDriver(
            before_html,
            [free_el_3],
            alert_text="Confirm?\n\nKryptonite mine\n\nUrplasma: 10",
            after_html=after_html,
        )
        res_bad_dlg = ex.execute_action(_StubClient(drv_bad_dlg), st, _make_upgrade_action(3))
        self.assertFalse(res_bad_dlg.executed)
        assert drv_bad_dlg.last_alert is not None
        self.assertEqual(drv_bad_dlg.last_alert.dismissed, 1)
        self.assertEqual(drv_bad_dlg.last_alert.accepted, 0)

        # 4. Link with third argument 3 only -> NEVER clicked even when asked for building 3.
        paid_only_html = _economy_upgrade_html({3: 0}, paid_only=True)
        paid_only_el = _StubElement("javascript:buyUpgrade('Kryptonite mine', 3, 3)", "10 Urplasma")
        drv_paid = _StubDriver(
            paid_only_html,
            [paid_only_el],
            alert_text="Confirm?\n\nUrplasma: 10",
            after_html=after_html,
        )
        res_paid = ex.execute_action(_StubClient(drv_paid), st, _make_upgrade_action(3))
        self.assertFalse(res_paid.executed)
        self.assertEqual(paid_only_el.clicked, 0)

    def test_planner_rule_order_once_per_day_failure_stop_and_setting_off(self) -> None:
        self.assertEqual(BUILDING_UPGRADE_ORDER, _EXPECTED_ORDER)
        self.assertFalse(StrategyConfig().allow_free_building_upgrades)

        # Step through all 25 entries of the fixed order and confirm exact next selection.
        counts: dict[int, int] = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
        observed_order: list[int] = []
        for _ in range(25):
            slots_map = {bid: {"active": counts[bid], "max": 5, "has_free_link": True} for bid in (1, 2, 3, 4, 5)}
            nxt = select_next_building_upgrade(slots_map)
            assert nxt is not None
            observed_order.append(nxt)
            counts[nxt] += 1
        self.assertEqual(tuple(observed_order), _EXPECTED_ORDER)
        self.assertIsNone(
            select_next_building_upgrade(
                {bid: {"active": 5, "max": 5, "has_free_link": True} for bid in (1, 2, 3, 4, 5)}
            )
        )

        st = _make_state()
        day1_ts = 1_795_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            db = GameDatabase(Path(tmp) / "bu_plan.db")
            self.addCleanup(db.close)
            db.record_building_upgrades_observed(
                {bid: {"active": 0, "max": 5, "has_free_link": True} for bid in (1, 2, 3, 4, 5)},
                ts=day1_ts,
            )
            bu_due = db.get_building_upgrade_status(now_ts=day1_ts)

            # Default setting is False -> off in both priority and ai_planner (fleet/attack) modes.
            off_cfg = StrategyConfig()
            self.assertFalse(
                any(
                    a.kind == "ACTIVATE_BUILDING_UPGRADE"
                    for a in plan_actions(st, config=off_cfg, building_upgrades=bu_due, now_ts=day1_ts)
                )
            )
            self.assertFalse(
                any(
                    a.kind == "ACTIVATE_BUILDING_UPGRADE"
                    for a in plan_fleet_and_attack_actions(st, config=off_cfg, building_upgrades=bu_due, now_ts=day1_ts)
                )
            )

            # Enabled -> emits building 3 first in both modes.
            on_cfg = StrategyConfig(allow_free_building_upgrades=True)
            prio_acts = plan_actions(st, config=on_cfg, building_upgrades=bu_due, now_ts=day1_ts)
            ai_acts = plan_fleet_and_attack_actions(st, config=on_cfg, building_upgrades=bu_due, now_ts=day1_ts)
            prio_bu = [a for a in prio_acts if a.kind == "ACTIVATE_BUILDING_UPGRADE"]
            ai_bu = [a for a in ai_acts if a.kind == "ACTIVATE_BUILDING_UPGRADE"]
            self.assertEqual(len(prio_bu), 1)
            self.assertEqual(prio_bu[0].target_id, 3)
            self.assertEqual(len(ai_bu), 1)
            self.assertEqual(ai_bu[0].target_id, 3)

            # Two free links in a row: 1st success refreshes map -> 2nd building (4) is immediately planned & due.
            bu_after_ok = db.record_building_upgrade_attempt(
                succeeded=True,
                building_id=3,
                upgrades={
                    1: {"active": 0, "max": 5, "has_free_link": True},
                    2: {"active": 0, "max": 5, "has_free_link": True},
                    3: {"active": 1, "max": 5, "has_free_link": True},
                    4: {"active": 0, "max": 5, "has_free_link": True},
                    5: {"active": 0, "max": 5, "has_free_link": True},
                },
                ts=day1_ts + 60.0,
            )
            self.assertTrue(bu_after_ok["attempted_today"])
            self.assertEqual(bu_after_ok["activations_today"], 1)
            self.assertTrue(bu_after_ok["due"])
            self.assertEqual(bu_after_ok["next_building_id"], 4)
            second_prio = [
                a
                for a in plan_actions(st, config=on_cfg, building_upgrades=bu_after_ok, now_ts=day1_ts + 120.0)
                if a.kind == "ACTIVATE_BUILDING_UPGRADE"
            ]
            second_ai = [
                a
                for a in plan_fleet_and_attack_actions(
                    st, config=on_cfg, building_upgrades=bu_after_ok, now_ts=day1_ts + 120.0
                )
                if a.kind == "ACTIVATE_BUILDING_UPGRADE"
            ]
            self.assertEqual([a.target_id for a in second_prio], [4])
            self.assertEqual([a.target_id for a in second_ai], [4])

            # After 2nd success exhausts the pool (no free link left) -> next_building_id=None, due=False, no action.
            bu_no_link = db.record_building_upgrade_attempt(
                succeeded=True,
                building_id=4,
                upgrades={
                    bid: {"active": (1 if bid in (3, 4) else 0), "max": 5, "has_free_link": False}
                    for bid in (1, 2, 3, 4, 5)
                },
                ts=day1_ts + 180.0,
            )
            self.assertFalse(bu_no_link["due"])
            self.assertIsNone(bu_no_link["next_building_id"])
            self.assertEqual(bu_no_link["activations_today"], 2)
            self.assertFalse(
                any(
                    a.kind == "ACTIVATE_BUILDING_UPGRADE"
                    for a in plan_actions(st, config=on_cfg, building_upgrades=bu_no_link, now_ts=day1_ts + 240.0)
                )
            )
            self.assertFalse(
                any(
                    a.kind == "ACTIVATE_BUILDING_UPGRADE"
                    for a in plan_fleet_and_attack_actions(
                        st, config=on_cfg, building_upgrades=bu_no_link, now_ts=day1_ts + 240.0
                    )
                )
            )

            # New free link observed on day 1 -> resumes; hitting 5 activations on one Berlin day engages cap.
            bu_more_links = db.record_building_upgrades_observed(
                {
                    1: {"active": 0, "max": 5, "has_free_link": True},
                    2: {"active": 0, "max": 5, "has_free_link": True},
                    3: {"active": 1, "max": 5, "has_free_link": True},
                    4: {"active": 1, "max": 5, "has_free_link": True},
                    5: {"active": 0, "max": 5, "has_free_link": True},
                },
                ts=day1_ts + 300.0,
            )
            self.assertTrue(bu_more_links["due"])
            self.assertEqual(bu_more_links["next_building_id"], 3)
            for idx, bid_cap in enumerate((3, 4, 3), start=3):
                bu_cap = db.record_building_upgrade_attempt(
                    succeeded=True,
                    building_id=bid_cap,
                    upgrades={bid: {"active": 0, "max": 5, "has_free_link": True} for bid in (1, 2, 3, 4, 5)},
                    ts=day1_ts + 300.0 + idx * 10.0,
                )
                self.assertEqual(bu_cap["activations_today"], idx)
                self.assertEqual(bool(bu_cap["due"]), idx < 5)
            self.assertFalse(
                any(
                    a.kind == "ACTIVATE_BUILDING_UPGRADE"
                    for a in plan_actions(st, config=on_cfg, building_upgrades=bu_cap, now_ts=day1_ts + 400.0)
                )
            )

            # Next day (+25h) resets daily cap -> emits building 3; failure brake stops rest of day 2.
            day2_ts = day1_ts + 25 * 3600.0
            bu_day2 = db.get_building_upgrade_status(now_ts=day2_ts)
            self.assertEqual(bu_day2["activations_today"], 0)
            self.assertTrue(bu_day2["due"])
            day2_acts = [
                a
                for a in plan_actions(st, config=on_cfg, building_upgrades=bu_day2, now_ts=day2_ts)
                if a.kind == "ACTIVATE_BUILDING_UPGRADE"
            ]
            self.assertEqual([a.target_id for a in day2_acts], [3])

            bu_failed = db.record_building_upgrade_attempt(
                succeeded=False,
                building_id=4,
                reason="No slots remaining sid=secret",
                ts=day2_ts + 15.0,
            )
            self.assertFalse(bu_failed["due"])
            self.assertEqual(bu_failed["last_failure_day"], bu_day2["today_day_key"])
            self.assertIn("No slots remaining", str(bu_failed["last_failure_reason"]))
            self.assertNotIn("secret", str(bu_failed["last_failure_reason"]))
            self.assertFalse(
                any(
                    a.kind == "ACTIVATE_BUILDING_UPGRADE"
                    for a in plan_actions(st, config=on_cfg, building_upgrades=bu_failed, now_ts=day2_ts + 3600.0)
                )
            )
            self.assertFalse(
                any(
                    a.kind == "ACTIVATE_BUILDING_UPGRADE"
                    for a in plan_fleet_and_attack_actions(
                        st, config=on_cfg, building_upgrades=bu_failed, now_ts=day2_ts + 3600.0
                    )
                )
            )

            # Resumes on day 3.
            bu_day3 = db.get_building_upgrade_status(now_ts=day2_ts + 25 * 3600.0)
            self.assertTrue(bu_day3["due"])

    def test_api_dashboard_and_building_upgrade_command_dry_run_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge = GameApiBridge(
                db_path=Path(tmp) / "bu_api.db",
                config_path=Path(tmp) / "cfg.json",
            )
            self.addCleanup(bridge.close)
            bridge.state_cache.record_state(_make_state(), fetched_home=True)
            bridge.ledgers.record_building_upgrades_observed_locked(
                {bid: {"active": 0, "max": 5, "has_free_link": True} for bid in (1, 2, 3, 4, 5)}
            )
            bridge.publish_snapshot()

            dash = bridge.dashboard(refresh=False)
            self.assertIn("building_upgrades", dash)
            bu_dash = dash["building_upgrades"]
            assert isinstance(bu_dash, dict)
            self.assertEqual(bu_dash["next_building_id"], 3)

            bot_status = bridge.get_bot_control()
            self.assertIn("building_upgrades", bot_status)

            dry_res = bridge.handle_command({"command": "building_upgrade", "building_id": 3})
            self.assertTrue(dry_res["ok"])
            self.assertTrue(dry_res["dry_run"])
            self.assertFalse(dry_res["executed"])

            # Executor guard blocks live ACTIVATE_BUILDING_UPGRADE when allow_free_building_upgrades=False.
            guarded_ex = ActionExecutor(dry_run=False, allow_free_building_upgrades=False)
            guarded_res = guarded_ex.execute_action(None, _make_state(), _make_upgrade_action(3))
            self.assertFalse(guarded_res.executed)
            self.assertIn("allow_free_building_upgrades=true", guarded_res.message)

            # Client read_full_snapshot(include_economy=True) parses building_upgrades with 0 extra page loads.
            econ_html = _economy_upgrade_html({3: 2}, free_for={1, 2, 4, 5})
            from unittest.mock import patch

            from backend.session.client import GameBrowserClient

            class _ReaderDriver:
                current_url = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalEconomy"
                page_source = econ_html
                window_handles = ["w1"]

                def __init__(self) -> None:
                    self.find_calls: list[tuple[object, ...]] = []

                class _Sw:
                    def default_content(self) -> None:
                        pass

                    def frame(self, _f: object) -> None:
                        pass

                    def window(self, _w: str) -> None:
                        pass

                    @property
                    def alert(self) -> _StubAlert:
                        raise NoAlertPresentException("No alert")

                switch_to = _Sw()

                def find_element(self, *args: object) -> _StubElement:
                    self.find_calls.append(args)
                    return _StubElement("indexInternal.es?action=internalEconomy", "Economy")

                def find_elements(self, *_a: object) -> list[_StubElement]:
                    return []

                def execute_script(self, script: str, *_a: object) -> object:
                    if "readyState" in script:
                        return {"ready": "complete", "href": self.current_url, "token": "t1"}
                    if "location.href" in script:
                        return self.current_url
                    return ""

            reader_drv = _ReaderDriver()
            gbc = GameBrowserClient(reader_drv)  # type: ignore[arg-type]
            with (
                patch.object(
                    gbc,
                    "read_planets_overview",
                    side_effect=lambda refresh=False, priority="normal": _make_state(),
                ),
                patch.object(gbc, "ensure_in_game", return_value=None),
                patch.object(gbc, "read_menu_status", return_value=({"total": 0}, 100, 10)),
            ):
                gbc.read_full_snapshot(
                    include_buildings=False,
                    include_research=False,
                    include_shipyard=False,
                    include_economy=True,
                    include_home=False,
                    return_home=False,
                )
            econ_finds = [c for c in reader_drv.find_calls if "internalEconomy" in str(c)]
            self.assertEqual(len(econ_finds), 1)
            self.assertIsNotNone(gbc.last_building_upgrades)
            assert gbc.last_building_upgrades is not None
            self.assertEqual(gbc.last_building_upgrades[3]["active"], 2)
            self.assertFalse(gbc.last_building_upgrades[3]["has_free_link"])
