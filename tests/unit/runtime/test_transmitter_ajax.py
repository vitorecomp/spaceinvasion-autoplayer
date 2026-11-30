"""Tests for v=1665 AJAX Interdimensional Transmitter spins, failure cooldowns, and CET win reconciliation."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

import requests

from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.db.queries import query_hub_ledger
from backend.parsing.account_pages import parse_transmitter_page
from backend.runtime.api.http_server import create_modular_api_server
from backend.runtime.bridge import GameApiBridge
from backend.session.client import GameBrowserClient
from backend.session.executor import ActionExecutor


def _ajax_tm_html(
    *,
    charges: int,
    script_free: int | None = None,
    energy_reserves: int = 0,
    mult: int = 3,
    winning: str = "",
    meldung: str = "",
    rows: list[tuple[str, str, str, str]] | None = None,
    include_multi_buttons: bool = True,
) -> str:
    js_free = charges if script_free is None else script_free
    win_block = f'<div id="winning">{winning}</div>' if winning else ""
    extra_btns = (
        '<button type="button" id="tm.submit.1"><span class="buy__label">FREE</span><span>x5</span></button>'
        '<button type="button" id="tm.submit.2"><span class="buy__label">FREE</span><span>x10</span></button>'
        if include_multi_buttons
        else ""
    )
    row_html = "".join(
        f'<tr class="hover-gray"><td class="nachricht">{d}</td><td class="nachricht">{w}</td>'
        f'<td class="nachricht">{e}</td><td class="nachricht">{f}</td></tr>'
        for d, w, e, f in (rows or [])
    )
    return f"""
    <html><body>
      <script>_freeSpins={js_free};_games=0;window.SI_TPL={{transmitterSpin:{{autoAddSpin:false}}}};</script>
      <div data-idt-teil="meldung">{meldung}</div>
      <form action="/indexInternal.es" id="tm.form" method="POST">
        <div class="idt-mach-badge"><span>x</span>{mult} event bonus</div>
        <table><tr>
          <td data-idt-teil="k-frei">charges: {charges}</td>
          <td data-idt-teil="k-res">energy reserves: {energy_reserves}</td>
        </tr></table>
        <div data-idt-teil="knoepfe">
          <input name="action" type="hidden" value="internalTransmitter"/>
          <input id="tm.play" name="play" type="hidden" value="1"/>
          <input name="idtSrc" type="hidden" value="1"/>
          <a class="idt-srcpick__opt is-on" href="indexInternal.es?action=internalTransmitter&amp;idtSrc=1">charges<b>{charges}</b></a>
          <a class="idt-srcpick__opt" href="indexInternal.es?action=internalTransmitter&amp;idtSrc=3">Urplasma<b>0</b></a>
          <button type="button" id="tm.submit"><span class="buy__label">FREE</span><span class="buy__inner"> activate immediately </span></button>
          {extra_btns}
        </div>
      </form>
      <div data-idt-teil="gewinn">{win_block}</div>
      <div data-idt-teil="unten">
        <table>
          <tr><td class="rahmen">date</td><td class="rahmen">winning</td><td class="rahmen">energy reserves</td><td class="rahmen">free activation</td></tr>
          {row_html}
        </table>
      </div>
    </body></html>
    """


class _AjaxButton:
    def __init__(self, drv: _AjaxDriver, btn_id: str) -> None:
        self._drv = drv
        self.btn_id = btn_id

    def is_displayed(self) -> bool:
        return True

    def is_enabled(self) -> bool:
        return True

    def click(self) -> None:
        self._drv.on_click(self.btn_id)


class _AjaxDriver:
    def __init__(
        self,
        *,
        initial_html: str,
        probe_seq: list[dict[str, object]],
        post_html: str | None = None,
        reload_html: str | None = None,
    ) -> None:
        self.page_source = initial_html
        self.current_url = "https://uni.spaceinvasion/indexInternal.es?action=internalTransmitter"
        self._probe_seq = list(probe_seq)
        self._post_html = post_html
        self._reload_html = reload_html
        self._after_click = False
        self.polls = 0
        self.clicked_ids: list[str] = []
        self.script_calls: list[str] = []

    def on_click(self, btn_id: str) -> None:
        self.clicked_ids.append(btn_id)
        self._after_click = True

    def find_elements(self, _by: object, _value: str) -> list[object]:
        return []

    def find_element(self, _by: object, value: str) -> _AjaxButton:
        if value in ("tm.submit", "tm.submit.1", "tm.submit.2"):
            return _AjaxButton(self, value)
        raise LookupError(value)

    def execute_script(self, script: str, *_args: object) -> object:
        self.script_calls.append(script)
        if "getElementById('tm.form')" in script:
            return {"ok": True}
        if "ok_probe" in script:
            if not self._after_click:
                return dict(self._probe_seq[0])
            idx = min(self.polls, len(self._probe_seq) - 1)
            probe = dict(self._probe_seq[idx])
            if idx == len(self._probe_seq) - 1 and self._post_html is not None:
                self.page_source = self._post_html
            return probe
        return True


class _AjaxClient:
    def __init__(self, driver: _AjaxDriver, *, timestamp: float = 1_700_000_000.0) -> None:
        self.driver = driver
        self.last_home_daily_bonus_info: dict[str, object] | None = None
        self._state = GameState(
            user_id=1,
            universe_id=26,
            nickname="Tester",
            timestamp=timestamp,
            active_planet_id=101,
            planets=[
                PlanetState(
                    planet_id=101,
                    name="Homeworld",
                    coords="2:380:12",
                    planet_type="normal",
                    fields_used=20,
                    fields_max=320,
                    temperature=40,
                    resources=Resources(5000, 5000, 5000, 5000),
                    storage=Resources(500_000, 500_000, 500_000, 500_000),
                    energy=EnergyBalance(100, 50),
                    buildings={"b1": 10},
                )
            ],
        )

    def __enter__(self) -> _AjaxClient:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def _switch_frame(self, _name: str) -> None:
        return None

    def _check_page_guards(self, _html: str) -> None:
        return None

    def _capture_nav_token(self) -> str:
        return "tok-1"

    def _try_read_landed_frame(self, _frame: str, _action: str, *, nav_token: str | None = None) -> str | None:
        _ = nav_token
        self.driver.polls += 1
        if self.driver._reload_html and self.driver.polls >= 2:
            self.driver.page_source = self.driver._reload_html
            return self.driver._reload_html
        return None

    def ensure_in_game(self) -> None:
        return None

    def navigate_menu(self, action: str, **_kwargs: object) -> str:
        if action == "internalHome":
            return "<html><body><div>Command Central</div></body></html>"
        self.driver.current_url = f"https://uni.spaceinvasion/indexInternal.es?action={action}"
        return self.driver.page_source

    def get_internal_page(self, action: str, **_kwargs: object) -> str:
        return self.navigate_menu(action, **_kwargs)

    def select_planet(self, _pid: int) -> None:
        return None

    def read_planets_overview(self) -> GameState:
        return self._state

    def read_full_snapshot(self, **_kwargs: object) -> GameState:
        return self._state

    def fetch_game_state(self, *, full_fleet_probe: bool = False) -> GameState:
        _ = full_fleet_probe
        return self._state


def _open_bridge(tmp_dir: Path, client: _AjaxClient, *, allow_transmitter: bool = True) -> GameApiBridge:
    cfg_path = tmp_dir / "cfg.json"
    cfg_path.write_text(
        json.dumps({"planner_mode": "priority", "allow_transmitter": allow_transmitter}), encoding="utf-8"
    )
    bridge = GameApiBridge(
        config_path=cfg_path,
        db_path=tmp_dir / "test.db",
        log_dir=None,
        client_factory=lambda _port: client,
        ensure_session_fn=lambda: None,
    )
    bridge.ctx.last_state = client._state
    bridge.ctx.last_state_ts = client._state.timestamp
    return bridge


def _tm_action() -> PlannedAction:
    return PlannedAction(
        priority="P1",
        kind="ACTIVATE_TRANSMITTER",
        planet_id=101,
        planet_coords="2:380:12",
        target_name="Interdimensional Transmitter",
        reason="Test transmitter AJAX flow",
        executable_now=True,
    )


class TestTransmitterAjax(unittest.TestCase):
    def test_parse_v1665_ajax_dom_prefers_k_frei_energy_reserves_badge_and_ignores_x5_x10(self) -> None:
        html = _ajax_tm_html(
            charges=10,
            script_free=12,
            energy_reserves=3,
            mult=3,
            winning="you obtain: 962640 Spice (x3)",
            meldung="<script>if(top.Navi && !window.idtUpSetzen){top.Navi.location.reload(true);}</script>",
            rows=[("2026-11-28 22:50:21", "you obtain: 962640 Spice (x3)", "-", "x")],
        )
        parsed = parse_transmitter_page(html)
        self.assertEqual(parsed["charges"], 10)
        self.assertEqual(parsed["free_spins"], 10)
        self.assertEqual(parsed["energy_reserves"], 3)
        self.assertEqual(parsed["yield_multiplier"], 3)
        self.assertEqual(parsed["latest_reward"], "you obtain: 962640 Spice (x3)")
        self.assertEqual(parsed["latest_date"], "2026-11-28 22:50:21")
        self.assertTrue(parsed["can_activate_free"])

    def test_ajax_spin_succeeds_in_place_without_reload_and_never_clicks_x5_x10(self) -> None:
        self.assertTrue(hasattr(GameBrowserClient, "_try_read_landed_frame"))
        before_html = _ajax_tm_html(
            charges=11,
            mult=3,
            rows=[("2026-11-28 22:37:19", "you obtain: 3903900 Kryptonite (x3)", "-", "x")],
        )
        after_html = _ajax_tm_html(
            charges=10,
            mult=3,
            winning="you obtain: 962640 Spice (x3)",
            meldung="<script>if(top.Navi && !window.idtUpSetzen){top.Navi.location.reload(true);}</script>",
            rows=[
                ("2026-11-28 22:50:21", "you obtain: 962640 Spice (x3)", "-", "x"),
                ("2026-11-28 22:37:19", "you obtain: 3903900 Kryptonite (x3)", "-", "x"),
            ],
        )
        driver = _AjaxDriver(
            initial_html=before_html,
            probe_seq=[
                {
                    "ok_probe": True,
                    "charges": 11,
                    "winning": "",
                    "meldung": "",
                    "gewinn": "",
                    "top_date": "2026-11-28 22:37:19",
                    "top_reward": "you obtain: 3903900 Kryptonite (x3)",
                },
                {
                    "ok_probe": True,
                    "charges": 11,
                    "winning": "",
                    "meldung": "",
                    "gewinn": "",
                    "top_date": "2026-11-28 22:37:19",
                    "top_reward": "you obtain: 3903900 Kryptonite (x3)",
                },
                {
                    "ok_probe": True,
                    "charges": 10,
                    "winning": "you obtain: 962640 Spice (x3)",
                    "meldung": "",
                    "gewinn": "you obtain: 962640 Spice (x3)",
                    "top_date": "2026-11-28 22:50:21",
                    "top_reward": "you obtain: 962640 Spice (x3)",
                },
            ],
            post_html=after_html,
        )
        client = _AjaxClient(driver)
        ex = ActionExecutor(dry_run=False, allow_transmitter=True)
        with mock.patch("time.sleep", return_value=None):
            res = ex.execute_action(client, client._state, _tm_action())
        self.assertTrue(res.executed, res.message)
        self.assertTrue(res.validated)
        self.assertIn("962640 Spice (x3)", res.message)
        self.assertEqual(driver.clicked_ids, ["tm.submit"])
        self.assertEqual(ex.last_transmitter_info["free_spins"], 10)
        self.assertTrue(any("document.getElementById('tm.form')" in s for s in driver.script_calls))

    def test_reload_race_succeeds_when_frame_reload_lands_first(self) -> None:
        before_html = _ajax_tm_html(charges=4, mult=1)
        reload_html = _ajax_tm_html(
            charges=3,
            mult=1,
            rows=[("2026-11-28 22:55:00", "you obtain: 50000 Metal", "-", "x")],
        )
        probe_same = {
            "ok_probe": True,
            "charges": 4,
            "winning": "",
            "meldung": "",
            "gewinn": "",
            "top_date": "",
            "top_reward": "",
        }
        driver = _AjaxDriver(initial_html=before_html, probe_seq=[probe_same, probe_same], reload_html=reload_html)
        client = _AjaxClient(driver)
        with mock.patch("time.sleep", return_value=None):
            res = ActionExecutor(dry_run=False, allow_transmitter=True).execute_action(
                client, client._state, _tm_action()
            )
        self.assertTrue(res.executed, res.message)
        self.assertTrue(res.validated)
        self.assertIn("50000 Metal", res.message)

    def test_unconfirmed_timeout_returns_http_200_failed_result_30m_then_utc_day_lock_and_one_alert(self) -> None:
        before_html = _ajax_tm_html(charges=11, mult=3)
        probe_same = {
            "ok_probe": True,
            "charges": 11,
            "winning": "",
            "meldung": "",
            "gewinn": "",
            "top_date": "",
            "top_reward": "",
        }
        driver = _AjaxDriver(initial_html=before_html, probe_seq=[probe_same])
        client = _AjaxClient(driver)
        clock = [datetime(2026, 11, 28, 21, 50, 0, tzinfo=timezone.utc).timestamp()]
        mono = [100.0]

        def _advance_sleep(_s: float) -> None:
            mono[0] += 6.0

        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("time.time", side_effect=lambda: clock[0]),
            mock.patch("time.monotonic", side_effect=lambda: mono[0]),
            mock.patch("time.sleep", side_effect=_advance_sleep),
        ):
            bridge = _open_bridge(Path(td), client)
            srv = create_modular_api_server(bridge, host="127.0.0.1", port=0)
            t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
            t_srv.start()
            try:
                resp = requests.post(
                    f"http://127.0.0.1:{srv.server_address[1]}/command",
                    json={"command": "activate_transmitter", "dry_run": False},
                    timeout=10,
                )
                self.assertEqual(resp.status_code, 200)
                r1 = resp.json()
                self.assertFalse(r1["executed"])
                self.assertFalse(r1["validated"])
                st1 = bridge.ledgers.get_transmitter_status_locked(now_ts=clock[0])
                self.assertEqual(st1["consecutive_failures"], 1)
                self.assertFalse(st1["due"])
                self.assertAlmostEqual(float(st1["failure_cooldown_until_ts"]), clock[0] + 1800.0, delta=2.0)
                notifs_1 = bridge.handle_command({"command": "notifications_list"})["items"]
                self.assertEqual(len(notifs_1), 0)

                # Still on 30m cooldown at +1700s -> due=False; unlocks at +1801s -> due=True.
                self.assertFalse(bridge.ledgers.get_transmitter_status_locked(now_ts=clock[0] + 1700.0)["due"])
                self.assertTrue(bridge.ledgers.get_transmitter_status_locked(now_ts=clock[0] + 1801.0)["due"])

                # 2nd consecutive failure locks until next UTC midnight + emits 1 deduped notification.
                clock[0] += 1805.0
                r2 = bridge.handle_command({"command": "activate_transmitter", "dry_run": False})
                self.assertFalse(r2["executed"])
                st2 = bridge.ledgers.get_transmitter_status_locked(now_ts=clock[0])
                self.assertEqual(st2["consecutive_failures"], 2)
                self.assertFalse(st2["due"])
                next_mid = datetime(2026, 11, 29, 0, 0, 0, tzinfo=timezone.utc).timestamp()
                self.assertAlmostEqual(float(st2["failure_cooldown_until_ts"]), next_mid, delta=2.0)
                self.assertFalse(bridge.ledgers.get_transmitter_status_locked(now_ts=next_mid - 10.0)["due"])
                self.assertTrue(bridge.ledgers.get_transmitter_status_locked(now_ts=next_mid + 5.0)["due"])

                notifs_2 = bridge.handle_command({"command": "notifications_list"})["items"]
                self.assertEqual(len(notifs_2), 1)
                self.assertEqual(notifs_2[0]["dedupe_key"], "transmitter_fail_day:2026-11-28")
                ah = bridge.ctx.db.get_recent_actions(limit=20)
                fail_rows = [a for a in ah if a.get("kind") == "ACTIVATE_TRANSMITTER" and not a.get("executed")]
                self.assertEqual(len(fail_rows), 2)
            finally:
                srv.shutdown()
                srv.server_close()
                t_srv.join(timeout=2.0)
                bridge.close()

    def test_cet_win_table_reconciliation_12_missing_rows_71s_pairs_idempotent_and_scoreboard(self) -> None:
        # 12 missing CET rows matching #1259 capture (including 71s-apart and 78s-apart pairs) + 2 pre-logged rows.
        rows = [
            ("2026-11-28 22:50:21", "you obtain: 962640 Spice (x3)", "-", "x"),
            ("2026-11-28 22:37:19", "you obtain: 3903900 Kryptonite (x3)", "-", "x"),
            ("2026-11-28 22:22:20", "you obtain: 803460 Metal (x3)", "-", "x"),
            ("2026-11-28 22:20:03", "you obtain: 4649820 Metal (x3)", "-", "x"),
            ("2026-11-28 22:16:37", "you obtain: 2069760 Spice (x3)", "-", "x"),
            ("2026-11-28 22:15:19", "you obtain: 1176420 Pig iron (x3)", "-", "x"),
            ("2026-11-28 22:03:15", "you obtain: 724920 Pig iron (x3)", "-", "x"),
            ("2026-11-28 22:02:04", "you obtain: 762300 Pig iron (x3)", "-", "x"),
            ("2026-11-28 21:58:03", "you obtain: 1238580 Spice (x3)", "-", "x"),
            ("2026-11-28 21:56:42", "you obtain: 1253280 Kryptonite (x3)", "-", "x"),
            ("2026-11-28 21:52:10", "you obtain: 1684200 Kryptonite (x3)", "-", "x"),
            ("2026-11-28 21:50:58", "you obtain: 2149560 Spice (x3)", "-", "x"),
            ("2026-11-28 21:47:26", "you obtain: 1004220 Kryptonite (x3)", "-", "x"),
            ("2026-11-28 21:45:13", "you obtain: 1889580 Pig iron (x3)", "-", "x"),
        ]
        html = _ajax_tm_html(charges=10, mult=3, rows=rows)
        driver = _AjaxDriver(initial_html=html, probe_seq=[])
        now_ts = datetime(2026, 11, 28, 21, 51, 30, tzinfo=timezone.utc).timestamp()
        client = _AjaxClient(driver, timestamp=now_ts - 7200.0)

        with tempfile.TemporaryDirectory() as td, mock.patch("time.time", side_effect=lambda: now_ts):
            bridge = _open_bridge(Path(td), client)
            try:
                assert bridge.ctx.db is not None
                bridge.ctx.db.record_state_snapshot(client._state)
                bridge.ctx.db.record_state_snapshot(replace(client._state, timestamp=now_ts))
                for ts_cet, rew in (
                    (
                        datetime(2026, 11, 28, 20, 45, 13, tzinfo=timezone.utc).timestamp(),
                        "you obtain: 1889580 Pig iron (x3)",
                    ),
                    (
                        datetime(2026, 11, 28, 20, 47, 26, tzinfo=timezone.utc).timestamp(),
                        "you obtain: 1004220 Kryptonite (x3)",
                    ),
                ):
                    bridge.ctx.db.record_action(
                        ts=ts_cet,
                        source="bridge",
                        command="activate_transmitter",
                        action=_tm_action(),
                        executed=True,
                        dry_run=False,
                        message=f"Interdimensional Transmitter activated on Homeworld [2:380:12] — Won: {rew}.",
                    )

                bridge.handle_command({"command": "navigate", "action": "internalTransmitter"})
                ah_1 = bridge.ctx.db.get_recent_actions(limit=50)
                tx_1 = [a for a in ah_1 if a.get("kind") == "ACTIVATE_TRANSMITTER" and a.get("executed")]
                self.assertEqual(len(tx_1), 14)
                st_1 = bridge.ledgers.get_transmitter_status_locked(now_ts=now_ts)
                self.assertEqual(st_1["activations_today"], 14)
                self.assertEqual(st_1["activations_last_hour"], 11)
                self.assertFalse(st_1["hourly_rate_limited"])
                self.assertEqual(st_1["total_activations"], 12)

                # 2nd read is strictly idempotent: zero new rows, zero double-counted spins.
                bridge.handle_command({"command": "navigate", "action": "internalTransmitter"})
                tx_2 = [
                    a
                    for a in bridge.ctx.db.get_recent_actions(limit=50)
                    if a.get("kind") == "ACTIVATE_TRANSMITTER" and a.get("executed")
                ]
                self.assertEqual(len(tx_2), 14)
                st_2 = bridge.ledgers.get_transmitter_status_locked(now_ts=now_ts)
                self.assertEqual(st_2["activations_last_hour"], 11)
                self.assertEqual(st_2["total_activations"], 12)

                with bridge.ctx.db._store.session() as session:
                    ledger = query_hub_ledger(
                        session,
                        since_ts=now_ts - 7200.0,
                        until_ts=now_ts + 60.0,
                        hub_planet_id=101,
                    )
                wins = ledger["hub"]["totals"]["in_flow"]["transmitter_wins"]
                self.assertEqual(wins["pig_iron"], 1889580 + 762300 + 724920 + 1176420)
                self.assertEqual(wins["metal"], 4649820 + 803460)
                self.assertEqual(wins["kryptonite"], 1004220 + 1684200 + 1253280 + 3903900)
                self.assertEqual(wins["spice"], 2149560 + 1238580 + 2069760 + 962640)
            finally:
                bridge.close()


if __name__ == "__main__":
    unittest.main()
