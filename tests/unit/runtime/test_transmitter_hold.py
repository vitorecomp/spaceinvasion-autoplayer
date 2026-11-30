"""Unit tests for Interdimensional Transmitter gift-spin hold, multiplier days, and deadline flush."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

from backend.core.action_priority import action_value_tier, ai_tick_rank_key
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.transmitter_hold import (
    MAX_TRANSMITTER_SPINS_MULTIPLIER_DAY,
    MAX_TRANSMITTER_SPINS_PER_DAY,
    MAX_TRANSMITTER_SPINS_PER_HOUR,
    compute_transmitter_hold_decision,
    detect_untracked_gift_jump,
    parse_transmitter_multiplier,
    server_day_key,
    transmitter_action_priority,
)
from backend.parsing.account_pages import parse_daily_login_bonus, parse_transmitter_page
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge import GameApiBridge

_TS_1X_DAY = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc).timestamp()
_TS_FLUSH_DAY = datetime(2026, 12, 5, 23, 0, tzinfo=timezone.utc).timestamp()
_TS_PRE_FLUSH_DAY = datetime(2026, 12, 5, 21, 59, tzinfo=timezone.utc).timestamp()


def _make_planet(pid: int, coords: str, *, ptype: str = "normal") -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Home {pid}",
        coords=coords,
        planet_type=ptype,
        fields_used=20,
        fields_max=320,
        temperature=40,
        resources=Resources(1000, 1000, 1000, 1000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(100, 50),
        buildings={"b1": 10, "b2": 8},
        ships={"s4": 10},
    )


def _home_html(*, present: bool = True, day: int = 10, mult_text: str = "") -> str:
    if not present:
        return "<html><body><div>Command Central</div></body></html>"
    extra = f"<div>{mult_text}</div>" if mult_text else ""
    return f"""
    <html><body>
      <div id="dailyBonusModal">
        <div>{day}th consecutive login</div>
        <div>1 free transmitter activation</div>
        {extra}
        <select id="tpid" name="tpid"><option value="101" selected="selected">Home</option></select>
        <button type="button" onclick="sendDailyLogin();">Collect bonus</button>
      </div>
    </body></html>
    """


def _tm_html(
    *,
    charges: int,
    idt_src: int = 1,
    gift_spins: int | None = None,
    gift_src_id: int = 2,
    banner: str = "",
    reward_row: str = "",
    paid_button: bool = False,
) -> str:
    gift_tab = (
        f'<a class="idt-srcpick__opt{" is-on" if idt_src == gift_src_id else ""}" '
        f'href="indexInternal.es?action=internalTransmitter&amp;idtSrc={gift_src_id}">Gift spins {gift_spins}</a>'
        if gift_spins is not None
        else ""
    )
    js_free = gift_spins if (gift_spins is not None and idt_src == gift_src_id) else charges
    btn_html = (
        '<button id="tm.submit" type="button"><span class="buy__label">URPLASMA</span>'
        '<span class="buy__inner">activate for 20 <div class="urplasma-icon-30"></div></span></button>'
        if paid_button
        else '<button id="tm.submit" type="button"><span class="buy__label">FREE</span>'
        '<span class="buy__inner">activate immediately</span></button>'
    )
    hist_row = reward_row or "<tr><td>---</td><td>---</td><td>---</td><td>---</td></tr>"
    return f"""
    <html><body>
      <script>_freeSpins={js_free};_games=0;window.SI_TPL={{transmitterSpin:{{autoAddSpin:false}}}};</script>
      <div>{banner}</div>
      <form action="/indexInternal.es" id="tm.form" method="POST">
        <table><tr><td>charges: {js_free}</td></tr></table>
        <input name="action" type="hidden" value="internalTransmitter"/>
        <input id="tm.play" name="play" type="hidden" value="1"/>
        <input name="idtSrc" type="hidden" value="{idt_src}"/>
        <a class="idt-srcpick__opt{" is-on" if idt_src == 1 else ""}" href="indexInternal.es?action=internalTransmitter&amp;idtSrc=1">charges {charges}</a>
        {gift_tab}
        <a class="idt-srcpick__opt" href="indexInternal.es?action=internalTransmitter&amp;idtSrc=3">Urplasma 0</a>
        {btn_html}
      </form>
      <table>
        <tr><td>date</td><td>winning</td><td>energy reserves</td><td>free activation</td></tr>
        {hist_row}
      </table>
    </body></html>
    """


class _FakeElement:
    def __init__(
        self,
        driver: _FakeDriver,
        *,
        onclick: str = "",
        href: str = "",
        text: str = "",
        is_submit: bool = False,
        displayed: bool = True,
    ) -> None:
        self._driver = driver
        self._onclick = onclick
        self._href = href
        self.text = text
        self._is_submit = is_submit
        self._displayed = displayed

    def is_displayed(self) -> bool:
        return self._displayed

    def is_enabled(self) -> bool:
        return True

    def get_attribute(self, name: str) -> str:
        if name == "onclick":
            return self._onclick
        if name == "href":
            return self._href
        return ""

    def click(self) -> None:
        if self._is_submit:
            self._driver.on_submit()
        elif self._href and "idtSrc=" in self._href:
            self._driver.on_src_click(self._href)
        elif "sendDailyLogin" in self._onclick:
            self._driver.on_daily_collect()


class _FakeDriver:
    def __init__(self, sim: _TransmitterSim) -> None:
        self.sim = sim
        self.page_source = ""
        self.current_url = "https://w1.spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome"
        self.tm_clicks = 0
        self.src_tab_clicks: list[int] = []
        self.dom_guard_js_calls: list[str] = []

    def on_daily_collect(self) -> None:
        self.sim.collect_daily()
        self.page_source = _home_html(present=False)

    def on_src_click(self, href: str) -> None:
        m_src = re.search(r"idtSrc=(\d+)", href)
        if m_src:
            src_id = int(m_src.group(1))
            self.src_tab_clicks.append(src_id)
            self.sim.current_src = src_id
        self.page_source = self.sim.render_tm()

    def on_submit(self) -> None:
        self.tm_clicks += 1
        self.sim.spin_once()
        self.page_source = self.sim.render_tm()

    def find_elements(self, _by: object, value: str) -> list[_FakeElement]:
        if "sendDailyLogin" in value and self.sim.daily_present:
            return [_FakeElement(self, onclick="sendDailyLogin();")]
        if "idt-srcpick__opt" in value or "idtSrc=" in value:
            anchors: list[_FakeElement] = []
            for m in re.finditer(
                r'<a\s+class="idt-srcpick__opt[^"]*"\s+href="([^"]+)">([^<]*)</a>',
                self.page_source,
            ):
                href = m.group(1).replace("&amp;", "&")
                anchors.append(_FakeElement(self, href=href, text=m.group(2)))
            return anchors
        return []

    def find_element(self, _by: object, value: str) -> _FakeElement:
        if value == "tm.submit":
            return _FakeElement(self, is_submit=True)
        raise LookupError(value)

    def execute_script(self, script: str, *_args: object) -> object:
        if "location.href" in script:
            raise AssertionError(f"Transmitter path must never use location.href: {script}")
        if "getElementById('tpid')" in script:
            return True
        if "document.getElementById('tm.form')" in script:
            self.dom_guard_js_calls.append(script)
            if self.sim.current_src == 3:
                return {"ok": False, "reason": "idtSrc=3"}
            if f"String(src.value) !== '{self.sim.current_src}'" not in script:
                return {"ok": False, "reason": f"idtSrc={self.sim.current_src}"}
            return {"ok": True}
        return True


class _FakeClient:
    def __init__(self, sim: _TransmitterSim) -> None:
        self.sim = sim
        self.driver = _FakeDriver(sim)
        self.last_home_daily_bonus_info: dict[str, object] | None = None

    def __enter__(self) -> _FakeClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def ensure_in_game(self) -> None:
        return None

    def navigate_menu(self, action_name: str, **_kw: object) -> str:
        if action_name == "internalHome":
            html = self.sim.render_home()
            self.driver.page_source = html
            self.last_home_daily_bonus_info = parse_daily_login_bonus(html)
            return html
        if action_name == "internalTransmitter":
            html = self.sim.render_tm()
            self.driver.page_source = html
            return html
        return ""

    def read_planets_overview(self) -> GameState:
        return self.sim.make_state()

    def read_full_snapshot(self, **_kw: object) -> GameState:
        return self.sim.make_state()


class _TransmitterSim:
    def __init__(
        self,
        *,
        charges: int,
        gift_spins: int | None = None,
        gift_src_id: int = 2,
        initial_src: int = 1,
        daily_present: bool = False,
        daily_grant: int = 3,
        streak_day: int = 10,
        home_mult_text: str = "",
        tm_banner: str = "",
        reward_row: str = "",
        reward_mult: int = 1,
        now_ts: float = _TS_1X_DAY,
    ) -> None:
        self.charges = charges
        self.gift_spins = gift_spins
        self.gift_src_id = gift_src_id
        self.current_src = initial_src
        self.daily_present = daily_present
        self.daily_grant = daily_grant
        self.streak_day = streak_day
        self.home_mult_text = home_mult_text
        self.tm_banner = tm_banner
        self.reward_row = reward_row
        self.reward_mult = reward_mult
        self.now_ts = now_ts
        self.spins_executed = 0

    def render_home(self) -> str:
        return _home_html(present=self.daily_present, day=self.streak_day, mult_text=self.home_mult_text)

    def collect_daily(self) -> None:
        if self.daily_present:
            self.daily_present = False
            self.charges += self.daily_grant

    def spin_once(self) -> None:
        self.spins_executed += 1
        if self.gift_spins is not None and self.current_src == self.gift_src_id:
            assert self.gift_spins > 0
            self.gift_spins -= 1
        else:
            assert self.charges > 0
            self.charges -= 1
        day_str = server_day_key(self.now_ts)
        mult_suffix = f" (x{self.reward_mult})" if self.reward_mult >= 2 else ""
        hh = (self.spins_executed // 60) % 24
        mm = self.spins_executed % 60
        self.reward_row = f"<tr><td>{day_str} {hh:02d}:{mm:02d}:00</td><td>906360 Spice{mult_suffix}</td></tr>"

    def render_tm(self) -> str:
        paid = (
            self.current_src == 3
            or (self.current_src == 1 and self.charges <= 0)
            or (self.gift_spins is not None and self.current_src == self.gift_src_id and self.gift_spins <= 0)
        )
        return _tm_html(
            charges=self.charges,
            idt_src=self.current_src,
            gift_spins=self.gift_spins,
            gift_src_id=self.gift_src_id,
            banner=self.tm_banner,
            reward_row=self.reward_row,
            paid_button=paid,
        )

    def make_state(self) -> GameState:
        return GameState(31, 7, "cmdr", self.now_ts, (_make_planet(101, "02:380:12"),), active_planet_id=101)


def _open_bridge(tmp: Path, client: _FakeClient) -> GameApiBridge:
    cfg_path = tmp / "cfg.json"
    cfg_path.write_text(json.dumps({"planner_mode": "priority", "allow_transmitter": True}), encoding="utf-8")
    bridge = GameApiBridge(
        config_path=cfg_path,
        db_path=tmp / "tm.db",
        log_dir=None,
        client_factory=lambda _p: client,
        ensure_session_fn=lambda: None,
    )
    bridge.ctx.last_state = client.sim.make_state()
    bridge.ctx.last_state_ts = client.sim.now_ts
    return bridge


class TestTransmitterHold(unittest.TestCase):
    def test_parse_multiplier_gift_pool_and_history_isolation(self) -> None:
        self.assertEqual(parse_transmitter_multiplier("Event: 3-fold yield today!"), 3)
        self.assertEqual(parse_transmitter_multiplier("Dreifacher Ertrag"), 3)
        self.assertEqual(parse_transmitter_multiplier("3-facher Ertrag"), 3)
        self.assertEqual(parse_transmitter_multiplier("250.000 Metal (x3)"), 3)
        self.assertIsNone(parse_transmitter_multiplier("1x normal day"))

        home_3x = parse_daily_login_bonus(_home_html(present=True, day=12, mult_text="Special bonus: 3-fold yield"))
        self.assertTrue(home_3x["present"])
        self.assertEqual(home_3x["consecutive_day"], 12)
        self.assertEqual(home_3x["yield_multiplier"], 3)

        # `(x3)` inside the winning history table on a 1x day must NOT trigger multiplier mode.
        tm_1x_with_old_x3_history = parse_transmitter_page(
            _tm_html(
                charges=3,
                banner="Valid until: 2026-12-06 22:59 UTC",
                reward_row="<tr><td>2026-11-27 10:00:00</td><td>250.000 Metal (x3)</td><td>0</td><td>1</td></tr>",
            )
        )
        self.assertEqual(tm_1x_with_old_x3_history["yield_multiplier"], 1)
        expected_exp = datetime(2026, 12, 6, 22, 59, tzinfo=timezone.utc).timestamp()
        self.assertAlmostEqual(float(tm_1x_with_old_x3_history["expiry_ts"] or 0.0), expected_exp, places=1)

        # Separate non-Urplasma gift tab idtSrc=2 sums into free_spins without enabling paid tabs.
        tm_pool = parse_transmitter_page(_tm_html(charges=3, idt_src=1, gift_spins=25, gift_src_id=2))
        self.assertEqual(tm_pool["charges"], 3)
        self.assertEqual(tm_pool["gift_spins"], 25)
        self.assertEqual(tm_pool["gift_src_id"], 2)
        self.assertIn("idtSrc=2", str(tm_pool["gift_src_href"]))
        self.assertEqual(tm_pool["free_spins"], 28)

        tm_on_tab2 = parse_transmitter_page(_tm_html(charges=3, idt_src=2, gift_spins=25, gift_src_id=2))
        self.assertTrue(tm_on_tab2["can_activate_free"])
        self.assertTrue(tm_on_tab2["needs_src_switch_to_free"])

        tm_on_tab2_no_daily = parse_transmitter_page(_tm_html(charges=0, idt_src=2, gift_spins=25, gift_src_id=2))
        self.assertTrue(tm_on_tab2_no_daily["can_activate_free"])
        self.assertFalse(tm_on_tab2_no_daily["needs_src_switch_to_free"])

        tm_paid_price = parse_transmitter_page(
            "<script>_freeSpins=5;</script>"
            '<form id="tm.form"><input name="idtSrc" value="1"/><input id="tm.play" name="play" value="1"/>'
            '<button id="tm.submit"><span class="buy__label">PLAY</span>activate for 20</button></form>'
        )
        self.assertTrue(tm_paid_price["has_urplasma_cost"])
        self.assertFalse(tm_paid_price["can_activate_free"])

        tm_paid = parse_transmitter_page(
            "<script>_freeSpins=0;_games=1;</script>"
            '<form id="tm.form"><input name="idtSrc" value="3"/>'
            '<button id="tm.submit"><div class="urplasma-icon-30"></div></button></form>'
        )
        self.assertEqual(tm_paid["gift_spins"], 0)
        self.assertEqual(tm_paid["free_spins"], 0)

    def test_reserve_25_with_3_daily_spins_executes_3_and_stops(self) -> None:
        sim = _TransmitterSim(charges=25, daily_present=True, daily_grant=3, streak_day=10, now_ts=_TS_1X_DAY)
        client = _FakeClient(sim)
        with tempfile.TemporaryDirectory() as td, mock.patch("time.time", side_effect=lambda: sim.now_ts):
            bridge = _open_bridge(Path(td), client)
            try:
                res_add = bridge.ledgers.add_transmitter_hold_reserve_spins_locked(
                    25, ts=sim.now_ts, source="shop_claim_free"
                )
                self.assertEqual(res_add["transmitter_hold_reserve_spins"], 25)

                st = sim.make_state()
                planned = plan_actions(
                    st,
                    config=StrategyConfig(planner_mode="priority", allow_transmitter=True),
                    transmitter_status=bridge.ledgers.get_transmitter_status_locked(now_ts=sim.now_ts),
                    now_ts=sim.now_ts,
                )
                tm_acts = [a for a in planned if a.kind == "ACTIVATE_TRANSMITTER"]
                self.assertEqual(len(tm_acts), 1)
                self.assertIn("holding 25 gift", tm_acts[0].reason)

                for idx in range(3):
                    sim.now_ts = _TS_1X_DAY + idx
                    resp = bridge.handle_command({"command": "activate_transmitter", "dry_run": False})
                    self.assertTrue(resp["executed"], resp)

                self.assertEqual(sim.spins_executed, 3)
                self.assertEqual(sim.charges, 25)

                status = bridge.ledgers.get_transmitter_status_locked(now_ts=sim.now_ts)
                self.assertEqual(status["free_spins_remaining"], 25)
                self.assertEqual(status["transmitter_hold_reserve_spins"], 25)
                self.assertEqual(status["held_spins"], 25)
                self.assertEqual(status["spendable_spins"], 0)
                self.assertTrue(status["hold_active"])
                self.assertFalse(status["due"])
                self.assertEqual(status["login_streak_day"], 10)

                bot_status = bridge.get_bot_control()
                self.assertEqual(bot_status["transmitter_status"]["held_spins"], 25)

                self.assertFalse(
                    any(
                        a.kind == "ACTIVATE_TRANSMITTER"
                        for a in plan_actions(
                            st,
                            config=StrategyConfig(planner_mode="priority", allow_transmitter=True),
                            transmitter_status=status,
                            now_ts=sim.now_ts,
                        )
                    )
                )

                # A 4th attempt is validated=True, executed=False without clicking #tm.submit.
                sim.now_ts = _TS_1X_DAY + 10.0
                fourth = bridge.handle_command({"command": "activate_transmitter", "dry_run": False})
                self.assertFalse(fourth["executed"])
                self.assertTrue(fourth["validated"])
                self.assertEqual(client.driver.tm_clicks, 3)
            finally:
                bridge.close()

    def test_midday_gift_after_daily_spins_stays_held_and_wakes_on_3x_or_page_charges(self) -> None:
        sim = _TransmitterSim(charges=0, now_ts=_TS_1X_DAY)
        client = _FakeClient(sim)
        with tempfile.TemporaryDirectory() as td, mock.patch("time.time", side_effect=lambda: sim.now_ts):
            bridge = _open_bridge(Path(td), client)
            try:
                for i in range(3):
                    bridge.ledgers.note_transmitter_activation_locked(
                        activated=True,
                        free_spins=2 - i,
                        reward="50.000 Metal",
                        ts=_TS_1X_DAY + i,
                    )
                bridge.ledgers.add_transmitter_hold_reserve_spins_locked(
                    25, ts=_TS_1X_DAY + 60.0, source="shop_claim_free"
                )
                status = bridge.ledgers.get_transmitter_status_locked(now_ts=_TS_1X_DAY + 60.0)
                self.assertEqual(status["transmitter_hold_reserve_spins"], 25)
                self.assertEqual(status["free_spins_remaining"], 25)
                self.assertEqual(status["held_spins"], 25)
                self.assertEqual(status["spendable_spins"], 0)
                self.assertFalse(status["due"])
            finally:
                bridge.close()

        # On a weekend (x3) day where daily spins already ran, adding 25 gift games wakes due=True same day.
        sim3 = _TransmitterSim(charges=0, now_ts=_TS_1X_DAY)
        client3 = _FakeClient(sim3)
        with tempfile.TemporaryDirectory() as td3, mock.patch("time.time", side_effect=lambda: sim3.now_ts):
            bridge3 = _open_bridge(Path(td3), client3)
            try:
                for i in range(3):
                    bridge3.ledgers.note_transmitter_activation_locked(
                        activated=True,
                        free_spins=2 - i,
                        reward="906360 Spice (x3)",
                        ts=_TS_1X_DAY + i,
                    )
                done_before = bridge3.ledgers.get_transmitter_status_locked(now_ts=_TS_1X_DAY + 30.0)
                self.assertFalse(done_before["due"])
                woken = bridge3.ledgers.add_transmitter_hold_reserve_spins_locked(
                    25, ts=_TS_1X_DAY + 60.0, source="shop_claim_free"
                )
                self.assertEqual(woken["free_spins_remaining"], 25)
                self.assertEqual(woken["spendable_spins"], 25)
                self.assertEqual(woken["held_spins"], 0)
                self.assertEqual(woken["daily_spin_cap"], MAX_TRANSMITTER_SPINS_MULTIPLIER_DAY)
                self.assertTrue(woken["due"])

                # Navigating to internalTransmitter with 2 page charges on a 1x day after spins wakes due=True.
                sim3.charges = 2
                nav_res = bridge3.handle_command({"command": "navigate", "action": "internalTransmitter"})
                self.assertTrue(nav_res["ok"])
            finally:
                bridge3.close()

    def test_3x_multiplier_day_caps_at_40_per_day_and_15_per_hour_in_idt_src_1(self) -> None:
        sim = _TransmitterSim(
            charges=45,
            daily_present=False,
            streak_day=12,
            reward_row=f"<tr><td>{server_day_key(_TS_1X_DAY)} 00:01:00</td><td>906360 Spice (x3)</td></tr>",
            reward_mult=3,
            now_ts=_TS_1X_DAY,
        )
        client = _FakeClient(sim)
        with tempfile.TemporaryDirectory() as td, mock.patch("time.time", side_effect=lambda: sim.now_ts):
            bridge = _open_bridge(Path(td), client)
            try:
                bridge.ledgers.add_transmitter_hold_reserve_spins_locked(25, ts=sim.now_ts, source="shop_claim_free")
                # First spin of day observes existing today's (x3) reward -> immediate release; cap=40, pace<=15/h.
                for idx in range(MAX_TRANSMITTER_SPINS_PER_HOUR):
                    sim.now_ts = _TS_1X_DAY + idx
                    resp = bridge.handle_command({"command": "activate_transmitter", "dry_run": False})
                    self.assertTrue(resp["executed"], f"spin {idx} failed: {resp}")

                # At 15 spins inside the same hour, hourly limit pauses due=False and aborts/skips 16th click.
                st_hr = bridge.ledgers.get_transmitter_status_locked(now_ts=_TS_1X_DAY + 20.0)
                self.assertEqual(st_hr["activations_last_hour"], MAX_TRANSMITTER_SPINS_PER_HOUR)
                self.assertTrue(st_hr["hourly_rate_limited"])
                self.assertFalse(st_hr["due"])
                self.assertEqual(st_hr["daily_spin_cap"], 40)
                sim.now_ts = _TS_1X_DAY + 25.0
                skipped_16 = bridge.handle_command({"command": "activate_transmitter", "dry_run": False})
                self.assertFalse(skipped_16["executed"])
                self.assertTrue(skipped_16["validated"])
                self.assertEqual(client.driver.tm_clicks, 15)
                self.assertEqual(client.driver.src_tab_clicks, [])

                # Advance +1h -> next 15 spins; advance +2h -> spins 31..40, then stops at daily cap 40.
                for idx in range(15):
                    sim.now_ts = _TS_1X_DAY + 3601.0 + idx
                    r = bridge.handle_command({"command": "activate_transmitter", "dry_run": False})
                    self.assertTrue(r["executed"], f"hour2 spin {idx} failed: {r}")
                for idx in range(10):
                    sim.now_ts = _TS_1X_DAY + 7202.0 + idx
                    r = bridge.handle_command({"command": "activate_transmitter", "dry_run": False})
                    self.assertTrue(r["executed"], f"hour3 spin {idx} failed: {r}")

                self.assertEqual(sim.spins_executed, 40)
                self.assertEqual(sim.charges, 5)
                status_end = bridge.ledgers.get_transmitter_status_locked(now_ts=_TS_1X_DAY + 7220.0)
                self.assertEqual(status_end["activations_today"], 40)
                self.assertEqual(status_end["daily_spin_cap"], 40)
                self.assertFalse(status_end["due"])
                sim.now_ts = _TS_1X_DAY + 10805.0
                capped_41 = bridge.handle_command({"command": "activate_transmitter", "dry_run": False})
                self.assertFalse(capped_41["executed"])
                self.assertEqual(sim.spins_executed, 40)
            finally:
                bridge.close()

    def test_14d_best_multiplier_and_loss_of_last_reward_mult_resume_hold(self) -> None:
        # With (x3) seen 5 days ago, a (x2) day stays held (< max_14d == 3).
        dec_x2_vs_x3 = compute_transmitter_hold_decision(
            raw_reserve_spins=25,
            free_spins_available=25,
            yield_multiplier=2,
            best_14d_multiplier=3,
            now_ts=_TS_1X_DAY,
        )
        self.assertTrue(dec_x2_vs_x3["hold_active"])
        self.assertEqual(dec_x2_vs_x3["held_spins"], 25)
        self.assertEqual(dec_x2_vs_x3["daily_spin_cap"], 10)

        # When best in 14d is (x2), (x2) releases and lifts cap to 40.
        dec_x2_ok = compute_transmitter_hold_decision(
            raw_reserve_spins=25,
            free_spins_available=25,
            yield_multiplier=2,
            best_14d_multiplier=2,
            now_ts=_TS_1X_DAY,
        )
        self.assertFalse(dec_x2_ok["hold_active"])
        self.assertEqual(dec_x2_ok["spendable_spins"], 25)
        self.assertEqual(dec_x2_ok["daily_spin_cap"], 40)

        # If a spin today stops showing (x3) on last_reward, hold immediately re-engages.
        sim = _TransmitterSim(
            charges=28,
            reward_row=f"<tr><td>{server_day_key(_TS_1X_DAY)} 00:01:00</td><td>906360 Spice (x3)</td></tr>",
            reward_mult=3,
            now_ts=_TS_1X_DAY,
        )
        client = _FakeClient(sim)
        with tempfile.TemporaryDirectory() as td, mock.patch("time.time", side_effect=lambda: sim.now_ts):
            bridge = _open_bridge(Path(td), client)
            try:
                bridge.ledgers.add_transmitter_hold_reserve_spins_locked(25, ts=sim.now_ts, source="shop_claim_free")
                r1 = bridge.handle_command({"command": "activate_transmitter", "dry_run": False})
                self.assertTrue(r1["executed"])
                st1 = bridge.ledgers.get_transmitter_status_locked(now_ts=sim.now_ts)
                self.assertEqual(st1["yield_multiplier"], 3)
                self.assertEqual(st1["held_spins"], 0)

                # Multiplier event ends mid-day -> next spin wins non-multiplied Metal -> reserve re-locks!
                sim.reward_mult = 1
                sim.now_ts += 5.0
                r2 = bridge.handle_command({"command": "activate_transmitter", "dry_run": False})
                self.assertTrue(r2["executed"])
                st2 = bridge.ledgers.get_transmitter_status_locked(now_ts=sim.now_ts)
                self.assertEqual(st2["yield_multiplier"], 1)
                self.assertEqual(st2["held_spins"], 25)
                self.assertEqual(st2["daily_spin_cap"], 10)
            finally:
                bridge.close()

    def test_24h_deadline_flush_and_page_expiry_release_reserve(self) -> None:
        dec_pre = compute_transmitter_hold_decision(
            raw_reserve_spins=25,
            free_spins_available=28,
            yield_multiplier=1,
            now_ts=_TS_PRE_FLUSH_DAY,
        )
        self.assertTrue(dec_pre["hold_active"])
        self.assertEqual(dec_pre["held_spins"], 25)
        self.assertEqual(dec_pre["daily_spin_cap"], 10)

        dec = compute_transmitter_hold_decision(
            raw_reserve_spins=25,
            free_spins_available=28,
            yield_multiplier=1,
            now_ts=_TS_FLUSH_DAY,
        )
        self.assertEqual(dec["hold_release_reason"], "deadline_flush")
        self.assertFalse(dec["hold_active"])
        self.assertEqual(dec["held_spins"], 0)
        self.assertEqual(dec["spendable_spins"], 28)
        self.assertEqual(dec["daily_spin_cap"], MAX_TRANSMITTER_SPINS_MULTIPLIER_DAY)

        early_exp = _TS_1X_DAY + 23 * 3600.0
        dec_page = compute_transmitter_hold_decision(
            raw_reserve_spins=20,
            free_spins_available=20,
            yield_multiplier=1,
            page_expiry_ts=early_exp,
            now_ts=_TS_1X_DAY,
        )
        self.assertEqual(dec_page["hold_release_reason"], "deadline_flush")
        self.assertEqual(dec_page["spendable_spins"], 20)
        self.assertEqual(dec_page["daily_spin_cap"], MAX_TRANSMITTER_SPINS_MULTIPLIER_DAY)

        st = GameState(31, 7, "cmdr", _TS_FLUSH_DAY, (_make_planet(101, "02:380:12"),), active_planet_id=101)
        tm_status = {
            "due": True,
            "activations_today": 10,
            "activations_today_day": server_day_key(_TS_FLUSH_DAY),
            "daily_spin_cap": MAX_TRANSMITTER_SPINS_MULTIPLIER_DAY,
            "free_spins_remaining": 15,
            "spendable_spins": 15,
            "held_spins": 0,
            "hold_release_reason": "deadline_flush",
            "yield_multiplier": 1,
        }
        acts = plan_actions(
            st,
            config=StrategyConfig(planner_mode="priority", allow_transmitter=True),
            transmitter_status=tm_status,
            now_ts=_TS_FLUSH_DAY,
        )
        tm_acts = [a for a in acts if a.kind == "ACTIVATE_TRANSMITTER"]
        self.assertEqual(len(tm_acts), 1)
        self.assertIn("deadline flush", tm_acts[0].reason)
        self.assertEqual(MAX_TRANSMITTER_SPINS_PER_DAY, 10)

    def test_untracked_gift_jump_gt_3_protects_reserve_before_click(self) -> None:
        self.assertEqual(detect_untracked_gift_jump(0, 10, daily_bonus_collected=False), 10)
        self.assertEqual(detect_untracked_gift_jump(0, 3, daily_bonus_collected=False), 0)
        self.assertEqual(detect_untracked_gift_jump(0, 10, daily_bonus_collected=True), 0)

        sim = _TransmitterSim(charges=10, daily_present=False, now_ts=_TS_1X_DAY)
        client = _FakeClient(sim)
        with tempfile.TemporaryDirectory() as td, mock.patch("time.time", side_effect=lambda: sim.now_ts):
            bridge = _open_bridge(Path(td), client)
            try:
                bridge.ledgers.note_transmitter_activation_locked(
                    activated=False,
                    free_spins=0,
                    ts=_TS_1X_DAY - 60.0,
                )
                resp = bridge.handle_command({"command": "activate_transmitter", "dry_run": False})
                self.assertFalse(resp["executed"])
                self.assertTrue(resp["validated"])
                self.assertEqual(client.driver.tm_clicks, 0)
                status = bridge.ledgers.get_transmitter_status_locked(now_ts=sim.now_ts)
                self.assertEqual(status["transmitter_hold_reserve_spins"], 10)
                self.assertEqual(status["spendable_spins"], 0)
                self.assertEqual(status["held_spins"], 10)
            finally:
                bridge.close()

    def test_separate_gift_pool_tab_clicks_visible_anchor_no_location_href(self) -> None:
        sim_3x = _TransmitterSim(
            charges=1,
            gift_spins=4,
            gift_src_id=2,
            initial_src=1,
            daily_present=False,
            reward_row=f"<tr><td>{server_day_key(_TS_1X_DAY)} 00:01:00</td><td>906360 Spice (x3)</td></tr>",
            reward_mult=3,
            now_ts=_TS_1X_DAY,
        )
        client_3x = _FakeClient(sim_3x)
        with tempfile.TemporaryDirectory() as td3, mock.patch("time.time", side_effect=lambda: sim_3x.now_ts):
            bridge3 = _open_bridge(Path(td3), client_3x)
            try:
                # Spin 1 uses idtSrc=1 daily charge directly without touching gift tab idtSrc=2.
                r1 = bridge3.handle_command({"command": "activate_transmitter", "dry_run": False})
                self.assertTrue(r1["executed"], r1)
                self.assertEqual(sim_3x.charges, 0)
                self.assertEqual(sim_3x.gift_spins, 4)
                self.assertEqual(client_3x.driver.src_tab_clicks, [])

                # Spins 2..5 click visible a.idt-srcpick__opt[href*="idtSrc=2"] and play all 4 gift spins.
                for idx in range(4):
                    sim_3x.now_ts += 2.0
                    ri = bridge3.handle_command({"command": "activate_transmitter", "dry_run": False})
                    self.assertTrue(ri["executed"], f"gift spin {idx} failed: {ri}")

                self.assertEqual(sim_3x.gift_spins, 0)
                self.assertEqual(sim_3x.spins_executed, 5)
                self.assertIn(2, client_3x.driver.src_tab_clicks)
                self.assertNotIn(3, client_3x.driver.src_tab_clicks)
            finally:
                bridge3.close()

    def test_urplasma_source_cannot_be_selected_by_any_path(self) -> None:
        sim_paid = _TransmitterSim(charges=0, initial_src=3, daily_present=False, now_ts=_TS_1X_DAY)
        client_paid = _FakeClient(sim_paid)
        with tempfile.TemporaryDirectory() as td, mock.patch("time.time", side_effect=lambda: sim_paid.now_ts):
            bridge = _open_bridge(Path(td), client_paid)
            try:
                resp = bridge.handle_command({"command": "activate_transmitter", "dry_run": False})
                self.assertFalse(resp["executed"])
                self.assertEqual(client_paid.driver.tm_clicks, 0)
            finally:
                bridge.close()

        # Even if a page claims free spins while idtSrc=3 is set on the form, parser + executor refuse idtSrc=3.
        forged_html = (
            "<script>_freeSpins=5;</script>"
            '<form id="tm.form"><input name="idtSrc" value="3"/><input id="tm.play" name="play" value="1"/>'
            '<button id="tm.submit"><span class="buy__label">FREE</span></button></form>'
        )
        forged_paid = parse_transmitter_page(forged_html)
        self.assertFalse(forged_paid["can_activate_free"])

        sim_forged = _TransmitterSim(charges=0, initial_src=3, daily_present=False, now_ts=_TS_1X_DAY)
        client_forged = _FakeClient(sim_forged)
        orig_nav = client_forged.navigate_menu

        def _forged_nav(action_name: str, **kw: object) -> str:
            if action_name == "internalTransmitter":
                client_forged.driver.page_source = forged_html
                return forged_html
            return orig_nav(action_name, **kw)

        client_forged.navigate_menu = _forged_nav  # type: ignore[method-assign]
        with tempfile.TemporaryDirectory() as td2, mock.patch("time.time", side_effect=lambda: sim_forged.now_ts):
            bridge2 = _open_bridge(Path(td2), client_forged)
            try:
                resp2 = bridge2.handle_command({"command": "activate_transmitter", "dry_run": False})
                self.assertFalse(resp2["executed"])
                self.assertFalse(resp2["validated"])
                self.assertEqual(client_forged.driver.tm_clicks, 0)
            finally:
                bridge2.close()

    def test_passive_home_scan_persists_streak_and_multiplier(self) -> None:
        sim = _TransmitterSim(charges=0, now_ts=_TS_1X_DAY)
        client = _FakeClient(sim)
        with tempfile.TemporaryDirectory() as td:
            bridge = _open_bridge(Path(td), client)
            try:
                day_key = server_day_key(_TS_1X_DAY)
                st = bridge.ledgers.note_daily_login_bonus_seen_locked(
                    True,
                    ts=_TS_1X_DAY,
                    daily_info={"consecutive_day": 14, "yield_multiplier": 3},
                )
                self.assertEqual(st["login_streak_day"], 14)
                self.assertEqual(st["yield_multiplier"], 3)
                self.assertEqual(st["yield_multiplier_day"], day_key)
                self.assertEqual(
                    st["streak_multiplier_history"][-1], {"day": day_key, "streak_day": 14, "multiplier": 3}
                )
            finally:
                bridge.close()

    def test_live_post_claim_capture_and_restart_without_received_event(self) -> None:
        # Mirrors real live post-claim HTML shape (incl. #speedup.info x20, x3 event bonus badge, FREE x5/10/20,
        # idtSrc=1 charges<b>25</b>, and idtSrc=3 Urplasma 0).
        live_day_ts = datetime(2026, 11, 28, 15, 51, tzinfo=timezone.utc).timestamp()
        day_k = server_day_key(live_day_ts)
        live_html = f"""
        <html><body>
          <div class="header-wrapper si-header-width">
            <div class="si-header-bar bar-blue"> [2026-11-28 09:35:00] Goods everywhere! </div>
            <div id="speedup.info"><table>
              <tr><td>active factor:</td><td>x20.0</td></tr>
              <tr><td>current factor:</td><td>x20 (0.01%)</td></tr>
              <tr><td>&lt;0.2%:</td><td>20x</td></tr>
              <tr><td>&lt;0.5%:</td><td>10x</td></tr>
            </table></div>
          </div>
          <form action="/indexInternal.es" method="POST" id="tm.form">
            <div><span style="font-size: 8px;">x</span>3 event bonus </div>
            <table><tr><td>charges: 25</td></tr></table>
            <input type="hidden" name="action" value="internalTransmitter"/>
            <input type="hidden" name="play" value="1" id="tm.play"/>
            <input type="hidden" name="idtSrc" value="1"/>
            <div class="idt-srcpick">
              <div class="idt-srcpick__menu" id="idt-srcpick-menu" role="menu" hidden="">
                <a role="menuitem" class="idt-srcpick__opt is-on"
                   href="indexInternal.es?action=internalTransmitter&amp;idtSrc=1">charges<b>25</b></a>
                <a role="menuitem" class="idt-srcpick__opt"
                   href="indexInternal.es?action=internalTransmitter&amp;idtSrc=3" title="20 per activation">Urplasma<b>0</b></a>
              </div>
            </div>
            <button type="button" id="tm.submit"><span class="buy__label">FREE</span><span class="buy__inner"> activate imediately </span></button>
            <button type="button" id="tm.submit.1"><span class="buy__label">FREE</span><span class="buy__inner">x5</span></button>
            <button type="button" id="tm.submit.2"><span class="buy__label">FREE</span><span class="buy__inner">x10</span></button>
            <button type="button" id="tm.submit.3"><span class="buy__label">FREE</span><span class="buy__inner">x20</span></button>
          </form>
          <table>
            <tr><td>date</td><td>winning</td><td>energy reserves</td><td>free activation</td></tr>
            <tr><td>{day_k} 14:23:45</td><td>you obtain: 906360 Spice (x3)</td><td>-</td><td>x</td></tr>
          </table>
          <script>_freeSpins=25;_games=0;_isIncrease=false;</script>
        </body></html>
        """
        parsed_3x = parse_transmitter_page(live_html)
        self.assertEqual(parsed_3x["free_spins"], 25)
        self.assertEqual(parsed_3x["charges"], 25)
        self.assertEqual(parsed_3x["idt_src"], 1)
        self.assertTrue(parsed_3x["can_activate_free"])
        self.assertEqual(parsed_3x["yield_multiplier"], 3)

        # Stripping the x3 event bonus badge on a 1x weekday must yield 1 (never 20 from speedup or 5 from x5 button!).
        live_1x = live_html.replace("3 event bonus", "normal day").replace(">x<", "><")
        self.assertEqual(parse_transmitter_page(live_1x)["yield_multiplier"], 1)

        # Simulate process restart with pre-claim DB state (due=False, free_spins_remaining=0, activations_today=3)
        # and SHOP_CLAIM_FREE recorded prior to restart (without relying on received.transmitter_games).
        with tempfile.TemporaryDirectory() as td, mock.patch("time.time", side_effect=lambda: live_day_ts):
            sim = _TransmitterSim(
                charges=25,
                daily_present=False,
                reward_row=f"<tr><td>{day_k} 14:23:45</td><td>you obtain: 906360 Spice (x3)</td></tr>",
                reward_mult=3,
                now_ts=live_day_ts,
            )
            client = _FakeClient(sim)
            bridge1 = _open_bridge(Path(td), client)
            try:
                assert bridge1.ctx.db is not None
                bridge1.ctx.db.save_meta_json(
                    "transmitter_state",
                    {
                        "last_activated_day": day_k,
                        "last_checked_day": day_k,
                        "daily_bonus_checked_day": day_k,
                        "daily_bonus_collected_day": day_k,
                        "daily_bonus_available": False,
                        "last_activated_ts": live_day_ts - 5000.0,
                        "last_checked_ts": live_day_ts - 5000.0,
                        "free_spins_remaining": 0,
                        "last_reward": "you obtain: 906360 Spice (x3)",
                        "total_activations": 20,
                        "activations_today": 3,
                        "activations_today_day": day_k,
                    },
                    ts=live_day_ts - 5000.0,
                )
                bridge1.ctx.db.record_action(
                    ts=live_day_ts - 200.0,
                    source="api",
                    command="shop_claim_free",
                    action={"kind": "SHOP_CLAIM_FREE", "priority": "P2"},
                    executed=True,
                    dry_run=False,
                    message="Claimed Black Friday gift",
                )
            finally:
                bridge1.close()

            # Restarted bridge must wake due=True, read live charges=25 from page, see 3x, and spin 1 without idtSrc=3.
            bridge2 = _open_bridge(Path(td), client)
            try:
                boot_status = bridge2.ledgers.get_transmitter_status_locked(now_ts=live_day_ts)
                self.assertTrue(boot_status["due"])
                acts = plan_actions(
                    sim.make_state(),
                    config=StrategyConfig(planner_mode="priority", allow_transmitter=True),
                    transmitter_status=boot_status,
                    now_ts=live_day_ts,
                )
                self.assertTrue(any(a.kind == "ACTIVATE_TRANSMITTER" and a.priority == "P1" for a in acts))
                resp = bridge2.handle_command({"command": "activate_transmitter", "dry_run": False})
                self.assertTrue(resp["executed"], resp)
                after_st = bridge2.ledgers.get_transmitter_status_locked(now_ts=live_day_ts + 5.0)
                self.assertEqual(after_st["free_spins_remaining"], 24)
                self.assertEqual(after_st["activations_today"], 4)
                self.assertEqual(after_st["yield_multiplier"], 3)
                self.assertEqual(after_st["daily_spin_cap"], 40)
                self.assertTrue(after_st["due"])
                self.assertEqual(transmitter_action_priority(after_st), "P1")
                self.assertNotIn(3, client.driver.src_tab_clicks)
            finally:
                bridge2.close()

    def test_multiplier_and_boot_recheck_outrank_raids_and_rubble(self) -> None:
        state = GameState(31, 7, "cmdr", _TS_1X_DAY, (_make_planet(1, "02:380:12"),), active_planet_id=1)
        cfg = StrategyConfig(planner_mode="priority", allow_transmitter=True)
        day_k = "2026-11-28"

        # Normal fresh 1x daily spin stays P2 (preserves API goldens & tutorial cold-start order).
        fresh_st = {
            "due": True,
            "hold_active": False,
            "free_spins_remaining": None,
            "spendable_spins": None,
            "yield_multiplier": 1,
            "transmitter_hold_reserve_spins": 0,
            "hold_release_reason": "",
            "last_activated_day": "",
            "today_day_key": day_k,
            "activations_today": 0,
        }
        self.assertEqual(transmitter_action_priority(fresh_st), "P2")
        fresh_acts = plan_actions(state, config=cfg, transmitter_status=fresh_st, now_ts=_TS_1X_DAY)
        tm_fresh = next(a for a in fresh_acts if a.kind == "ACTIVATE_TRANSMITTER")
        self.assertEqual(tm_fresh.priority, "P2")

        # Held 1x gift spins stay P2 (not promoted while held).
        held_st = {
            **fresh_st,
            "hold_active": True,
            "free_spins_remaining": 25,
            "spendable_spins": 0,
            "transmitter_hold_reserve_spins": 25,
        }
        self.assertEqual(transmitter_action_priority(held_st), "P2")

        # Post-claim/boot recheck (free=0, last_activated_day=today) + 3x multiplier + deadline flush promote to P1.
        recheck_st = {
            **fresh_st,
            "free_spins_remaining": 0,
            "spendable_spins": 0,
            "last_activated_day": day_k,
            "activations_today": 3,
        }
        mult_st = {
            **recheck_st,
            "free_spins_remaining": 25,
            "spendable_spins": 25,
            "yield_multiplier": 3,
            "transmitter_hold_reserve_spins": 25,
        }
        flush_st = {
            **recheck_st,
            "free_spins_remaining": 25,
            "spendable_spins": 25,
            "yield_multiplier": 1,
            "transmitter_hold_reserve_spins": 25,
            "hold_release_reason": "deadline_flush",
        }
        for st in (recheck_st, mult_st, flush_st):
            self.assertEqual(transmitter_action_priority(st), "P1")

        mult_acts = plan_actions(state, config=cfg, transmitter_status=mult_st, now_ts=_TS_1X_DAY)
        tm_p1 = next(a for a in mult_acts if a.kind == "ACTIVATE_TRANSMITTER")
        self.assertEqual(tm_p1.priority, "P1")
        self.assertEqual(action_value_tier(tm_p1), 1)

        p0_esc = PlannedAction("P0", "ESCAPE_FLIGHT", 1, "02:380:12", "Escape", "Hostile incoming", executable_now=True)
        p1_build = PlannedAction("P1", "BUILD", 1, "02:380:12", "Pig iron mine", "Upgrade", executable_now=True)
        p1_tr = PlannedAction("P1", "TRANSPORT", 1, "02:380:12", "02:380:11", "Urgent save", executable_now=True)
        p2_raid = PlannedAction(
            "P2", "ATTACK", 1, "02:380:12", "[02:381:05] Raider", "Raid 5,000,000 res/h", executable_now=True
        )
        p2_rec = PlannedAction(
            "P2", "RECYCLE", 1, "02:380:12", "02:381:16", "Rubble 9,260,000 res/h", executable_now=True
        )
        p2_tr = PlannedAction("P2", "TRANSPORT", 1, "02:380:12", "02:380:08", "Hub supply", executable_now=True)

        rk_tm = ai_tick_rank_key(tm_p1, set(), recycle_floor_rph=500_000.0)
        self.assertLess(ai_tick_rank_key(p0_esc, set()), rk_tm)
        self.assertLess(ai_tick_rank_key(p1_build, set()), rk_tm)
        self.assertLess(ai_tick_rank_key(p1_tr, set()), rk_tm)
        self.assertLess(rk_tm, ai_tick_rank_key(p2_raid, set()))
        self.assertLess(rk_tm, ai_tick_rank_key(p2_rec, set(), recycle_floor_rph=500_000.0))
        self.assertLess(rk_tm, ai_tick_rank_key(p2_tr, set()))
        # Normal P2 baseline remains Tier 4 so cold-start tutorial fights stay ahead of daily transmitter.
        self.assertEqual(action_value_tier(tm_fresh), 4)
