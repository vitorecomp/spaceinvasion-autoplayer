"""Tests for `idt-multi` Part 1 (`play_count=1|5|10`, guards, Urplasma lock, frames, unlock)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import requests
from selenium.common.exceptions import WebDriverException

from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.transmitter_batch import select_transmitter_batch_from_status, select_transmitter_batch_play_count
from backend.parsing.account_pages import parse_transmitter_page
from backend.runtime.api.http_server import create_modular_api_server
from backend.runtime.bridge import GameApiBridge
from backend.runtime.commander.payloads import action_to_command_payload


def _multi_tm_html(
    *,
    charges: int,
    urplasma: int = 125,
    mult: int = 3,
    winning: str = "",
    rows: list[tuple[str, str, str, str]] | None = None,
    x5_style: str = "",
    x5_disabled: bool = False,
    x5_extra: str = "",
    x10_extra: str = "",
    include_x5: bool = True,
    include_x10: bool = True,
    gift_spins: int | None = None,
    idt_src: int = 1,
    sid_token: str = "secret_sid_1234567890abcdef",
) -> str:
    win_block = f'<div id="winning">{winning}</div>' if winning else ""
    dis_attr = " disabled" if x5_disabled else ""
    st_attr = f' style="{x5_style}"' if x5_style else ""
    x5_btn = (
        f'<button type="button" id="tm.submit.1"{st_attr}{dis_attr}>'
        f'<span class="buy__label">FREE</span><span>x5</span>{x5_extra}</button>'
        if include_x5
        else ""
    )
    x10_btn = (
        f'<button type="button" id="tm.submit.2"><span class="buy__label">FREE</span><span>x10</span>{x10_extra}</button>'
        if include_x10
        else ""
    )
    js_free = gift_spins if (gift_spins is not None and idt_src == 2) else charges
    gift_opt = (
        f'<a class="idt-srcpick__opt{" is-on" if idt_src == 2 else ""}" '
        f'href="indexInternal.es?action=internalTransmitter&amp;idtSrc=2&amp;sid={sid_token}">'
        f"Gift spins<b>{gift_spins}</b></a>"
        if gift_spins is not None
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
      <div data-idt-teil="meldung"></div>
      <form action="/indexInternal.es?sid={sid_token}" id="tm.form" method="POST">
        <div class="idt-mach-badge"><span>x</span>{mult} event bonus</div>
        <table><tr>
          <td data-idt-teil="k-frei">charges: {charges}</td>
          <td data-idt-teil="k-res">energy reserves: 0</td>
        </tr></table>
        <div data-idt-teil="knoepfe">
          <input name="action" type="hidden" value="internalTransmitter"/>
          <input id="tm.play" name="play" type="hidden" value="1"/>
          <input name="idtSrc" type="hidden" value="{idt_src}"/>
          <a class="idt-srcpick__opt{" is-on" if idt_src == 1 else ""}" href="indexInternal.es?action=internalTransmitter&amp;idtSrc=1&amp;sid={sid_token}">charges<b>{charges}</b></a>
          {gift_opt}
          <a class="idt-srcpick__opt" href="indexInternal.es?action=internalTransmitter&amp;idtSrc=3&amp;sid={sid_token}">Urplasma<b>{urplasma}</b></a>
          <button type="button" id="tm.submit"><span class="buy__label">FREE</span><span class="buy__inner"> activate immediately </span></button>
          {x5_btn}
          {x10_btn}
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


class _Btn:
    def __init__(
        self,
        drv: _MultiDriver,
        btn_id: str,
        *,
        visible: bool = True,
        disp_exc: BaseException | None = None,
        en_exc: BaseException | None = None,
    ) -> None:
        self._drv = drv
        self.btn_id = btn_id
        self._visible = visible
        self._disp_exc = disp_exc
        self._en_exc = en_exc

    def is_displayed(self) -> bool:
        if self._disp_exc is not None:
            raise self._disp_exc
        return self._visible

    def is_enabled(self) -> bool:
        if self._en_exc is not None:
            raise self._en_exc
        return True

    def click(self) -> None:
        self._drv.on_click(self.btn_id)


_DOM_UNSET = object()


class _MultiDriver:
    def __init__(
        self,
        *,
        initial_html: str,
        after_by_btn: dict[str, str] | None = None,
        after_probe_by_btn: dict[str, dict[str, object]] | None = None,
        hidden_btn_ids: set[str] | None = None,
        sid_token: str = "secret_sid_1234567890abcdef",
        disp_exc: BaseException | None = None,
        en_exc: BaseException | None = None,
        dom_script_override: object = _DOM_UNSET,
        dom_script_exc: BaseException | None = None,
        capture_dom_guard_js: list[str] | None = None,
    ) -> None:
        self.page_source = initial_html
        self.current_url = f"https://uni.spaceinvasion/indexInternal.es?action=internalTransmitter&sid={sid_token}"
        self._after_by_btn = dict(after_by_btn or {})
        self._after_probe_by_btn = dict(after_probe_by_btn or {})
        self._hidden = set(hidden_btn_ids or ())
        self._disp_exc = disp_exc
        self._en_exc = en_exc
        self._has_dom_override = dom_script_override is not _DOM_UNSET
        self._dom_script_override = dom_script_override
        self._dom_script_exc = dom_script_exc
        self._capture_dom_guard_js = capture_dom_guard_js
        self.clicked_ids: list[str] = []
        self.active_btn: str | None = None
        self.nav_hrefs: list[str] = []

    def on_click(self, btn_id: str) -> None:
        self.clicked_ids.append(btn_id)
        self.active_btn = btn_id
        if btn_id in self._after_by_btn:
            self.page_source = self._after_by_btn[btn_id]

    def find_elements(self, _by: object, value: str) -> list[object]:
        if "daily" in str(value) or "bonus" in str(value):
            return []
        return []

    def find_element(self, _by: object, value: str) -> _Btn:
        if value in ("tm.submit", "tm.submit.1", "tm.submit.2"):
            if f'id="{value}"' in self.page_source:
                return _Btn(
                    self,
                    value,
                    visible=value not in self._hidden,
                    disp_exc=self._disp_exc,
                    en_exc=self._en_exc,
                )
        raise LookupError(value)

    def execute_script(self, script: str, *_args: object) -> object:
        m_btn = re.search(r"getElementById\('(tm\.submit(?:\.[12])?)'\)", script)
        if "getElementById('tm.form')" in script and m_btn:
            if self._capture_dom_guard_js is not None:
                self._capture_dom_guard_js.append(script)
            if self._dom_script_exc is not None:
                raise self._dom_script_exc
            if self._has_dom_override:
                return self._dom_script_override
            btn_id = m_btn.group(1)
            if f'id="{btn_id}"' not in self.page_source:
                return {"ok": False, "reason": f"missing_form_or_btn:{btn_id}"}
            if btn_id in self._hidden or f'id="{btn_id}" style="display:none"' in self.page_source:
                return {"ok": False, "reason": f"button_not_visible_or_disabled:{btn_id}"}
            if (
                f'id="{btn_id}"' in self.page_source
                and " disabled>" in self.page_source.split(f'id="{btn_id}"', 1)[1].split("</button>", 1)[0]
            ):
                return {"ok": False, "reason": f"button_not_visible_or_disabled:{btn_id}"}
            btn_seg = self.page_source.split(f'id="{btn_id}"', 1)[1].split("</button>", 1)[0]
            if "urplasma" in btn_seg.lower() or "activate for" in btn_seg.lower():
                return {"ok": False, "reason": "urplasma_button"}
            m_chg = re.search(r"charges:\s*(\d+)", self.page_source)
            charges_val = int(m_chg.group(1)) if m_chg else 0
            need = 10 if btn_id == "tm.submit.2" else (5 if btn_id == "tm.submit.1" else 1)
            if charges_val < need:
                return {"ok": False, "reason": f"insufficient_k_frei:{charges_val}<{need}"}
            return {"ok": True}
        if "ok_probe" in script:
            if self.active_btn and self.active_btn in self._after_probe_by_btn:
                return dict(self._after_probe_by_btn[self.active_btn])
            m_chg = re.search(r"charges:\s*(\d+)", self.page_source)
            return {
                "ok_probe": True,
                "charges": int(m_chg.group(1)) if m_chg else 0,
                "winning": "",
                "meldung": "",
                "gewinn": "",
                "top_date": "2026-11-29 13:55:00",
                "top_reward": "you obtain: 500000 Metal (x3)",
            }
        return True


class _MultiClient:
    def __init__(self, driver: _MultiDriver, *, timestamp: float) -> None:
        self.driver = driver
        self.last_home_daily_bonus_info: dict[str, object] | None = None
        self.nav_calls: list[str] = []
        self._state = GameState(
            user_id=1,
            universe_id=31,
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

    def __enter__(self) -> _MultiClient:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def ensure_in_game(self) -> None:
        return None

    def _switch_frame(self, _name: str) -> None:
        return None

    def _check_page_guards(self, _html: str) -> None:
        return None

    def _capture_nav_token(self) -> str:
        return "tok-multi"

    def _try_read_landed_frame(self, _frame: str, _action: str, *, nav_token: str | None = None) -> str | None:
        _ = nav_token
        return None

    def navigate_menu(self, action: str, **_kwargs: object) -> str:
        self.nav_calls.append(action)
        if action == "internalHome":
            return "<html><body><div>Command Central</div></body></html>"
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


def _open_bridge(tmp_dir: Path, client: _MultiClient, *, allow_transmitter: bool = True) -> GameApiBridge:
    cfg_path = tmp_dir / "cfg.json"
    cfg_path.write_text(
        json.dumps({"planner_mode": "priority", "allow_transmitter": allow_transmitter}), encoding="utf-8"
    )
    bridge = GameApiBridge(
        config_path=cfg_path,
        db_path=tmp_dir / "multi.db",
        log_dir=None,
        client_factory=lambda _p: client,
        ensure_session_fn=lambda: None,
    )
    bridge.ctx.last_state = client._state
    bridge.ctx.last_state_ts = client._state.timestamp
    return bridge


class TestTransmitterMulti(unittest.TestCase):
    def test_parameter_validation_before_lock_and_unlock_command(self) -> None:
        now_ts = datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc).timestamp()
        driver = _MultiDriver(initial_html=_multi_tm_html(charges=10))
        client = _MultiClient(driver, timestamp=now_ts)

        with tempfile.TemporaryDirectory() as td:
            bridge = _open_bridge(Path(td), client)
            srv = create_modular_api_server(bridge, port=0)
            t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
            t_srv.start()
            base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            sess = requests.Session()
            sess.trust_env = False
            try:
                # Hold ctx.lock: invalid parameters MUST fail HTTP 400 validation BEFORE acquiring lock.
                with bridge.ctx.lock:
                    for bad_payload in (
                        {"command": "activate_transmitter", "play_count": 0},
                        {"command": "activate_transmitter", "play_count": 2},
                        {"command": "activate_transmitter", "play_count": 11},
                        {"command": "activate_transmitter", "play_count": 1.5},
                        {"command": "activate_transmitter", "play_count": True},
                        {"command": "activate_transmitter", "play_count": "five"},
                        {"command": "activate_transmitter", "include_frames": "yes"},
                        {"command": "activate_transmitter", "include_frames": 1},
                    ):
                        r = sess.post(f"{base_url}/command", json=bad_payload, timeout=10.0)
                        self.assertEqual(r.status_code, 400, f"payload={bad_payload} got {r.status_code}: {r.text}")
                        body = r.json()
                        self.assertFalse(body["ok"])
                u_res = sess.post(f"{base_url}/command", json={"command": "unlock_transmitter_multi"}, timeout=10.0)
                self.assertEqual(u_res.status_code, 200)
                ub = u_res.json()
                self.assertTrue(ub["ok"])
                self.assertTrue(ub["unlocked"])
                self.assertFalse(ub["was_locked"])
                self.assertFalse(ub["multi_spin_locked"])
            finally:
                sess.close()
                srv.shutdown()
                srv.server_close()
                t_srv.join(timeout=2.0)
                bridge.close()

    def test_dry_run_multi_returns_guard_verdict_redacted_frames_and_clicks_nothing(self) -> None:
        now_ts = datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc).timestamp()
        html = _multi_tm_html(charges=12, urplasma=125, sid_token="secret_sid_1234567890abcdef")
        driver = _MultiDriver(initial_html=html)
        client = _MultiClient(driver, timestamp=now_ts)

        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("time.time", return_value=now_ts),
        ):
            bridge = _open_bridge(Path(td), client)
            try:
                # Play_count=1 + dry_run=True (without include_frames) keeps legacy zero-browser dry run.
                r1 = bridge.handle_command({"command": "activate_transmitter", "dry_run": True})
                self.assertFalse(r1["executed"])
                self.assertEqual(client.nav_calls, [])

                # Play_count=5/10 + dry_run=True evaluates guard and captures sid-redacted before-frames; 0 clicks.
                r5 = bridge.handle_command(
                    {"command": "activate_transmitter", "play_count": 5, "dry_run": True, "include_frames": True}
                )
                self.assertTrue(r5["ok"])
                self.assertFalse(r5["executed"])
                self.assertTrue(r5["dry_run"])
                self.assertEqual(driver.clicked_ids, [])
                self.assertNotIn("internalHome", client.nav_calls)
                self.assertEqual(r5["play_count"], 5)
                self.assertTrue(r5["guard_verdict"]["allowed"])
                self.assertEqual(r5["guard_verdict"]["button_id"], "tm.submit.1")
                fb = r5["frames_before"]
                self.assertIsNotNone(fb)
                self.assertIsNone(r5["frames_after"])
                dumped = json.dumps(r5)
                self.assertNotIn("secret_sid_1234567890abcdef", dumped)
                self.assertIn("sid=REDACTED", dumped)
            finally:
                bridge.close()

    def test_guard_blocks_missing_hidden_urplasma_insufficient_charges_and_caps(self) -> None:
        now_ts = datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc).timestamp()
        cases = [
            ("missing_btn", _multi_tm_html(charges=10, include_x5=False), set(), 0, 5),
            ("hidden_btn", _multi_tm_html(charges=10, x5_style="display:none"), {"tm.submit.1"}, 0, 5),
            ("disabled_btn", _multi_tm_html(charges=10, x5_disabled=True), set(), 0, 5),
            (
                "urplasma_icon_on_btn",
                _multi_tm_html(charges=10, x5_extra='<span class="urplasma-icon-30">20 Urplasma</span>'),
                set(),
                0,
                5,
            ),
            ("low_charges", _multi_tm_html(charges=4), set(), 0, 5),
            ("hourly_cap_tight", _multi_tm_html(charges=12), set(), 12, 5),
        ]
        for label, html, hidden_ids, pre_logged_hour, req_cnt in cases:
            with (
                self.subTest(case=label),
                tempfile.TemporaryDirectory() as td,
                mock.patch("time.time", return_value=now_ts),
            ):
                driver = _MultiDriver(initial_html=html, hidden_btn_ids=hidden_ids)
                client = _MultiClient(driver, timestamp=now_ts - 600.0)
                bridge = _open_bridge(Path(td), client)
                try:
                    if pre_logged_hour > 0:
                        bridge.ledgers.record_transmitter_state_locked(
                            activated=True,
                            activation_count=pre_logged_hour,
                            free_spins_remaining=12,
                            ts=now_ts - 300.0,
                        )
                    res = bridge.handle_command(
                        {"command": "activate_transmitter", "play_count": req_cnt, "dry_run": False}
                    )
                    self.assertFalse(res["executed"], f"{label}: {res}")
                    self.assertEqual(driver.clicked_ids, [], label)
                    self.assertFalse(res["guard_verdict"]["allowed"], label)
                finally:
                    bridge.close()

        # Normal daily cap (10/day when mult == 1): 8 logged today -> headroom 2 < 5 blocks x5 with 0 clicks.
        with tempfile.TemporaryDirectory() as td, mock.patch("time.time", return_value=now_ts):
            html_norm = _multi_tm_html(charges=12, mult=1)
            driver = _MultiDriver(initial_html=html_norm)
            client = _MultiClient(driver, timestamp=now_ts - 7200.0)
            bridge = _open_bridge(Path(td), client)
            try:
                bridge.ledgers.record_transmitter_state_locked(
                    activated=True,
                    activation_count=8,
                    free_spins_remaining=12,
                    yield_multiplier=1,
                    ts=now_ts - 4200.0,
                )
                res_day = bridge.handle_command({"command": "activate_transmitter", "play_count": 5, "dry_run": False})
                self.assertFalse(res_day["executed"])
                self.assertEqual(driver.clicked_ids, [])
                self.assertFalse(res_day["guard_verdict"]["allowed"])
            finally:
                bridge.close()

    def test_x5_and_x10_live_spins_advance_counters_keep_duplicate_prizes_and_redact_frames(self) -> None:
        now_ts = datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc).timestamp()
        base_rows = [("2026-11-26 22:50:21", "you obtain: 500000 Metal (x3)", "-", "x")]
        x5_rows = [
            ("2026-11-29 14:00:01", "you obtain: 962640 Spice (x3)", "-", "x"),
            ("2026-11-29 14:00:01", "you obtain: 962640 Spice (x3)", "-", "x"),
            ("2026-11-29 14:00:01", "you obtain: 1200000 Metal (x3)", "-", "x"),
            ("2026-11-29 14:00:01", "you obtain: 800000 Pig iron (x3)", "-", "x"),
            ("2026-11-29 14:00:01", "you obtain: 400000 Kryptonite (x3)", "-", "x"),
            *base_rows,
        ]
        x10_rows = [
            ("2026-11-29 14:01:05", "you obtain: 1500000 Kryptonite (x3)", "-", "x"),
            *x5_rows,
        ]
        html_15 = _multi_tm_html(charges=15, urplasma=125, rows=base_rows, sid_token="secret_sid_x5")
        html_10 = _multi_tm_html(
            charges=10, urplasma=125, winning="you obtain: 962640 Spice (x3)", rows=x5_rows, sid_token="secret_sid_x5"
        )
        html_0 = _multi_tm_html(
            charges=0,
            urplasma=125,
            winning="you obtain: 1500000 Kryptonite (x3)",
            rows=x10_rows,
            sid_token="secret_sid_x5",
        )
        driver = _MultiDriver(
            initial_html=html_15,
            after_by_btn={"tm.submit.1": html_10, "tm.submit.2": html_0},
            after_probe_by_btn={
                "tm.submit.1": {
                    "ok_probe": True,
                    "charges": 10,
                    "winning": "you obtain: 962640 Spice (x3)",
                    "meldung": "",
                    "gewinn": "you obtain: 962640 Spice (x3)",
                    "top_date": "2026-11-29 14:00:01",
                    "top_reward": "you obtain: 962640 Spice (x3)",
                },
                "tm.submit.2": {
                    "ok_probe": True,
                    "charges": 0,
                    "winning": "you obtain: 1500000 Kryptonite (x3)",
                    "meldung": "",
                    "gewinn": "you obtain: 1500000 Kryptonite (x3)",
                    "top_date": "2026-11-29 14:01:05",
                    "top_reward": "you obtain: 1500000 Kryptonite (x3)",
                },
            },
            sid_token="secret_sid_x5",
        )
        client = _MultiClient(driver, timestamp=now_ts)

        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("time.time", side_effect=lambda: now_ts),
            mock.patch("time.sleep", return_value=None),
        ):
            bridge = _open_bridge(Path(td), client)
            try:
                r5 = bridge.handle_command(
                    {"command": "activate_transmitter", "play_count": 5, "dry_run": False, "include_frames": True}
                )
                self.assertTrue(r5["executed"], r5)
                self.assertEqual(driver.clicked_ids, ["tm.submit.1"])
                self.assertEqual(r5["play_count"], 5)
                self.assertEqual(r5["charges_before"], 15)
                self.assertEqual(r5["charges_after"], 10)
                self.assertEqual(r5["charges_dropped"], 5)
                self.assertFalse(r5["urplasma_changed"])
                self.assertEqual(len(r5["prizes"]), 5)
                self.assertEqual(r5["prizes"].count("you obtain: 962640 Spice (x3)"), 2)
                self.assertIn("962640 Spice", r5["raw_banner_text"])
                self.assertIsNotNone(r5["frames_before"])
                self.assertIsNotNone(r5["frames_after"])
                self.assertNotIn("secret_sid_x5", json.dumps(r5))

                st5 = bridge.ledgers.get_transmitter_status_locked(now_ts=now_ts)
                self.assertEqual(st5["activations_today"], 5)
                self.assertEqual(st5["activations_last_hour"], 5)
                self.assertEqual(st5["total_activations"], 5)
                self.assertEqual(len(st5["recent_activation_timestamps"]), 5)

                now_ts += 60.0
                client._state = GameState(
                    user_id=1,
                    universe_id=31,
                    nickname="Tester",
                    timestamp=now_ts,
                    active_planet_id=101,
                    planets=client._state.planets,
                )
                r10 = bridge.handle_command({"command": "activate_transmitter", "play_count": 10, "dry_run": False})
                self.assertTrue(r10["executed"], r10)
                self.assertEqual(driver.clicked_ids, ["tm.submit.1", "tm.submit.2"])
                self.assertEqual(r10["charges_dropped"], 10)
                st15 = bridge.ledgers.get_transmitter_status_locked(now_ts=now_ts)
                self.assertEqual(st15["activations_today"], 15)
                self.assertEqual(st15["activations_last_hour"], 15)
                self.assertEqual(st15["total_activations"], 15)
                self.assertTrue(st15["hourly_rate_limited"])
            finally:
                bridge.close()

    def test_partial_drop_records_actual_drop_and_emits_warning_bell(self) -> None:
        now_ts = datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc).timestamp()
        base_rows = [("2026-11-26 22:50:21", "you obtain: 500000 Metal (x3)", "-", "x")]
        part_rows = [
            ("2026-11-29 14:00:01", "you obtain: 962640 Spice (x3)", "-", "x"),
            ("2026-11-29 14:00:01", "you obtain: 962640 Spice (x3)", "-", "x"),
            ("2026-11-29 14:00:01", "you obtain: 1200000 Metal (x3)", "-", "x"),
            *base_rows,
        ]
        driver = _MultiDriver(
            initial_html=_multi_tm_html(charges=10, urplasma=125, rows=base_rows),
            after_by_btn={
                "tm.submit.1": _multi_tm_html(
                    charges=7, urplasma=125, winning="you obtain: 962640 Spice (x3)", rows=part_rows
                )
            },
            after_probe_by_btn={
                "tm.submit.1": {
                    "ok_probe": True,
                    "charges": 7,
                    "winning": "you obtain: 962640 Spice (x3)",
                    "meldung": "",
                    "gewinn": "you obtain: 962640 Spice (x3)",
                    "top_date": "2026-11-29 14:00:01",
                    "top_reward": "you obtain: 962640 Spice (x3)",
                }
            },
        )
        client = _MultiClient(driver, timestamp=now_ts)

        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("time.time", return_value=now_ts),
            mock.patch("time.sleep", return_value=None),
        ):
            bridge = _open_bridge(Path(td), client)
            try:
                res = bridge.handle_command({"command": "activate_transmitter", "play_count": 5, "dry_run": False})
                self.assertTrue(res["executed"], res)
                self.assertEqual(res["charges_dropped"], 3)
                self.assertEqual(len(res["prizes"]), 3)
                st = bridge.ledgers.get_transmitter_status_locked(now_ts=now_ts)
                self.assertEqual(st["activations_today"], 3)
                self.assertEqual(st["total_activations"], 3)
                notifs = [
                    n
                    for n in bridge.handle_command({"command": "notifications_list"})["items"]
                    if n.get("category") == "transmitter_multi_partial"
                ]
                self.assertEqual(len(notifs), 1)
                self.assertEqual(notifs[0]["severity"], "warning")
            finally:
                bridge.close()

    def test_urplasma_change_locks_multi_emits_critical_allows_single_and_unlocks(self) -> None:
        now_ts = datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc).timestamp()
        base_rows = [("2026-11-29 13:55:00", "you obtain: 500000 Metal (x3)", "-", "x")]
        bad_after = _multi_tm_html(
            charges=15,
            urplasma=105,
            winning="you obtain: 962640 Spice (x3)",
            rows=[("2026-11-29 14:00:01", "you obtain: 962640 Spice (x3)", "-", "x"), *base_rows],
        )
        single_after = _multi_tm_html(
            charges=14,
            urplasma=105,
            winning="you obtain: 700000 Metal (x3)",
            rows=[("2026-11-29 14:01:00", "you obtain: 700000 Metal (x3)", "-", "x"), *base_rows],
        )
        driver = _MultiDriver(
            initial_html=_multi_tm_html(charges=15, urplasma=125, rows=base_rows),
            after_by_btn={"tm.submit.1": bad_after, "tm.submit": single_after},
            after_probe_by_btn={
                "tm.submit.1": {
                    "ok_probe": True,
                    "charges": 15,
                    "winning": "you obtain: 962640 Spice (x3)",
                    "meldung": "",
                    "gewinn": "you obtain: 962640 Spice (x3)",
                    "top_date": "2026-11-29 14:00:01",
                    "top_reward": "you obtain: 962640 Spice (x3)",
                },
                "tm.submit": {
                    "ok_probe": True,
                    "charges": 14,
                    "winning": "you obtain: 700000 Metal (x3)",
                    "meldung": "",
                    "gewinn": "you obtain: 700000 Metal (x3)",
                    "top_date": "2026-11-29 14:01:00",
                    "top_reward": "you obtain: 700000 Metal (x3)",
                },
            },
        )
        client = _MultiClient(driver, timestamp=now_ts)

        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("time.time", side_effect=lambda: now_ts),
            mock.patch("time.sleep", return_value=None),
        ):
            td_path = Path(td)
            bridge = _open_bridge(td_path, client)
            try:
                r5 = bridge.handle_command({"command": "activate_transmitter", "play_count": 5, "dry_run": False})
                self.assertTrue(r5["urplasma_changed"])
                self.assertTrue(r5["multi_spin_locked"])

                crit = [
                    n
                    for n in bridge.handle_command({"command": "notifications_list"})["items"]
                    if n.get("category") == "transmitter_urplasma_changed"
                ]
                self.assertEqual(len(crit), 1)
                self.assertEqual(crit[0]["severity"], "critical")

                # Locked across restart: 5/10 refused with 0 clicks, while single-spin (play_count=1) works!
                bridge.close()
                bridge = _open_bridge(td_path, client)
                driver.clicked_ids.clear()
                r5_blk = bridge.handle_command({"command": "activate_transmitter", "play_count": 5, "dry_run": True})
                self.assertFalse(r5_blk["executed"])
                self.assertTrue(r5_blk["multi_spin_locked"])
                self.assertFalse(r5_blk["guard_verdict"]["allowed"])

                r1_ok = bridge.handle_command({"command": "activate_transmitter", "play_count": 1, "dry_run": False})
                self.assertTrue(r1_ok["executed"], r1_ok)
                self.assertEqual(driver.clicked_ids, ["tm.submit"])

                # unlock_transmitter_multi clears lock so x5 passes dry_run guard again.
                un = bridge.handle_command({"command": "unlock_transmitter_multi"})
                self.assertTrue(un["was_locked"])
                self.assertTrue(un["unlocked"])
                self.assertFalse(un["multi_spin_locked"])
                r5_ok = bridge.handle_command({"command": "activate_transmitter", "play_count": 5, "dry_run": True})
                self.assertTrue(r5_ok["guard_verdict"]["allowed"])
                self.assertFalse(r5_ok["multi_spin_locked"])
            finally:
                bridge.close()

    def test_planner_and_commander_auto_batch_selection(self) -> None:
        self.assertEqual(select_transmitter_batch_play_count(13), 10)
        self.assertEqual(select_transmitter_batch_play_count(8), 5)
        self.assertEqual(select_transmitter_batch_play_count(3), 1)
        self.assertEqual(select_transmitter_batch_play_count(13, multi_spin_locked=True), 1)
        self.assertEqual(
            select_transmitter_batch_from_status(
                {"spendable_spins": 13, "activations_last_hour": 10, "activations_today": 10, "daily_spin_cap": 40}
            ),
            5,
        )
        self.assertEqual(
            select_transmitter_batch_from_status(
                {"spendable_spins": 13, "activations_last_hour": 0, "activations_today": 36, "daily_spin_cap": 40}
            ),
            1,
        )

        act_cmd = PlannedAction(
            priority="P1",
            kind="ACTIVATE_TRANSMITTER",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="Interdimensional Transmitter",
            reason="test",
            target_level=10,
        )
        cmd_payload = action_to_command_payload(act_cmd, dry_run=False)
        self.assertEqual(
            cmd_payload, {"command": "activate_transmitter", "planet_id": 101, "dry_run": False, "auto_batch": True}
        )

        now_ts = datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc).timestamp()
        for charges, expected_tgt in ((13, 10), (8, 5), (3, None)):
            driver = _MultiDriver(initial_html=_multi_tm_html(charges=charges, mult=3))
            client = _MultiClient(driver, timestamp=now_ts)
            with tempfile.TemporaryDirectory() as td, mock.patch("time.time", return_value=now_ts):
                bridge = _open_bridge(Path(td), client)
                try:
                    bridge.handle_command({"command": "navigate", "action": "internalTransmitter"})
                    plan_res = bridge.handle_command({"command": "plan"})
                    tx = [a for a in plan_res["actions"] if a.get("kind") == "ACTIVATE_TRANSMITTER"]
                    self.assertEqual(len(tx), 1)
                    self.assertEqual(tx[0]["target_level"], expected_tgt)
                    self.assertNotIn("play_count", tx[0])
                finally:
                    bridge.close()

        # When x5/x10 is locked via persisted Urplasma lock, planner drops recommendation back to single spin.
        locked_drv = _MultiDriver(initial_html=_multi_tm_html(charges=13, mult=3))
        locked_cli = _MultiClient(locked_drv, timestamp=now_ts)
        with tempfile.TemporaryDirectory() as td, mock.patch("time.time", return_value=now_ts):
            bridge = _open_bridge(Path(td), locked_cli)
            try:
                assert bridge.ctx.db is not None
                bridge.ctx.db.save_meta_json(
                    "transmitter_multi_lock",
                    {"locked": True, "locked_ts": now_ts, "reason": "urplasma_balance_changed"},
                    ts=now_ts,
                )
                bridge.handle_command({"command": "navigate", "action": "internalTransmitter"})
                plan_res = bridge.handle_command({"command": "plan"})
                tx = [a for a in plan_res["actions"] if a.get("kind") == "ACTIVATE_TRANSMITTER"]
                self.assertEqual(len(tx), 1)
                self.assertIsNone(tx[0]["target_level"])
            finally:
                bridge.close()

    def test_fail_closed_on_selenium_visibility_and_dom_guard_errors(self) -> None:
        now_ts = datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc).timestamp()
        html = _multi_tm_html(charges=12, mult=3)
        cases: list[tuple[str, dict[str, object], int]] = [
            ("is_displayed_exc", {"disp_exc": WebDriverException("stale")}, 5),
            ("is_enabled_exc", {"en_exc": WebDriverException("stale")}, 5),
            ("dom_script_exc_x5", {"dom_script_exc": WebDriverException("eval err")}, 5),
            ("dom_script_none_x5", {"dom_script_override": None}, 5),
            ("dom_script_true_x5", {"dom_script_override": True}, 5),
            ("dom_script_bad_ok_x5", {"dom_script_override": {"ok": "yes"}}, 5),
            ("dom_script_exc_x1", {"dom_script_exc": WebDriverException("eval err")}, 1),
            ("dom_script_none_x1", {"dom_script_override": None}, 1),
            ("dom_script_bad_ok_x1", {"dom_script_override": {"ok": "yes"}}, 1),
        ]
        for label, drv_kw, play_cnt in cases:
            with (
                self.subTest(case=label),
                tempfile.TemporaryDirectory() as td,
                mock.patch("time.time", return_value=now_ts),
            ):
                driver = _MultiDriver(initial_html=html, **drv_kw)  # type: ignore[arg-type]
                client = _MultiClient(driver, timestamp=now_ts)
                bridge = _open_bridge(Path(td), client)
                try:
                    res = bridge.handle_command(
                        {"command": "activate_transmitter", "play_count": play_cnt, "dry_run": False}
                    )
                    self.assertFalse(res["executed"], f"{label}: {res}")
                    self.assertEqual(driver.clicked_ids, [], label)
                    if play_cnt in (5, 10):
                        self.assertFalse(res["guard_verdict"]["allowed"], label)
                finally:
                    bridge.close()

    def test_dom_guard_js_requires_idt_src_k_frei_free_spins_and_free_label(self) -> None:
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node binary not available")
        now_ts = datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc).timestamp()
        captured_x5: list[str] = []
        captured_x10: list[str] = []
        for play_cnt, bucket in ((5, captured_x5), (10, captured_x10)):
            with tempfile.TemporaryDirectory() as td, mock.patch("time.time", return_value=now_ts):
                driver = _MultiDriver(initial_html=_multi_tm_html(charges=12, mult=3), capture_dom_guard_js=bucket)
                client = _MultiClient(driver, timestamp=now_ts)
                bridge = _open_bridge(Path(td), client)
                try:
                    bridge.handle_command({"command": "activate_transmitter", "play_count": play_cnt, "dry_run": True})
                finally:
                    bridge.close()
        self.assertTrue(captured_x5 and captured_x10)
        js_x5, js_x10 = captured_x5[0], captured_x10[0]

        harness = """
        const fs = require('fs');
        const cfg = JSON.parse(fs.readFileSync(0, 'utf8'));
        const mkBtn = (id, text, par) => ({
          id,
          innerText: text,
          textContent: text,
          disabled: false,
          style: {display: '', visibility: ''},
          parentElement: par,
          getAttribute: () => null,
          querySelector: () => cfg.hasUp ? {} : null,
        });
        const formPar = {
          tagName: 'FORM',
          innerText: 'charges: 12 Urplasma 0',
          textContent: 'charges: 12 Urplasma 0',
          querySelectorAll: (sel) => (sel === 'button' ? [btn] : (sel === 'a' ? [{}] : [])),
          querySelector: () => null,
        };
        const btn = mkBtn(cfg.btnId, cfg.btnText, cfg.parentKind === 'form' ? formPar : null);
        const srcEl = cfg.idtSrc === null ? null : {value: String(cfg.idtSrc)};
        const kFreiEl = cfg.kFrei === null ? null : {innerText: 'charges: ' + cfg.kFrei};
        global.window = {
          _freeSpins: cfg.freeSpins,
          getComputedStyle: () => ({display: 'inline-block', visibility: 'visible'}),
        };
        global.document = {
          getElementById: (id) => {
            if (id === 'tm.form') {
              return {
                querySelector: (sel) => sel.indexOf('idtSrc') !== -1 ? srcEl : null,
              };
            }
            if (id === cfg.btnId) return btn;
            return null;
          },
          querySelector: (sel) => sel.indexOf('k-frei') !== -1 ? kFreiEl : null,
        };
        const fn = new Function(cfg.script);
        process.stdout.write(JSON.stringify(fn()));
        """
        dom_cases = [
            (
                "missing_idtSrc",
                js_x5,
                {"btnId": "tm.submit.1", "btnText": "FREE x5", "idtSrc": None, "kFrei": 12, "freeSpins": 12},
                False,
            ),
            (
                "wrong_idtSrc",
                js_x5,
                {"btnId": "tm.submit.1", "btnText": "FREE x5", "idtSrc": 2, "kFrei": 12, "freeSpins": 12},
                False,
            ),
            (
                "k_frei_low_even_when_js_high",
                js_x5,
                {"btnId": "tm.submit.1", "btnText": "FREE x5", "idtSrc": 1, "kFrei": 3, "freeSpins": 12},
                False,
            ),
            (
                "js_free_spins_low_even_when_k_frei_high",
                js_x5,
                {"btnId": "tm.submit.1", "btnText": "FREE x5", "idtSrc": 1, "kFrei": 12, "freeSpins": 3},
                False,
            ),
            (
                "missing_free_label_bare_x5",
                js_x5,
                {"btnId": "tm.submit.1", "btnText": "x5", "idtSrc": 1, "kFrei": 12, "freeSpins": 12},
                False,
            ),
            (
                "free_x10_plus_price_digits",
                js_x10,
                {"btnId": "tm.submit.2", "btnText": "FREE x10 + 50", "idtSrc": 1, "kFrei": 12, "freeSpins": 12},
                False,
            ),
            (
                "valid_form_parent_x10",
                js_x10,
                {
                    "btnId": "tm.submit.2",
                    "btnText": "FREE x10",
                    "idtSrc": 1,
                    "kFrei": 12,
                    "freeSpins": 12,
                    "parentKind": "form",
                },
                True,
            ),
        ]
        for label, script, dom_cfg, exp_ok in dom_cases:
            with self.subTest(case=label):
                payload = json.dumps({"script": script, "hasUp": False, **dom_cfg})
                proc = subprocess.run(
                    [node_bin, "-e", harness],
                    input=payload,
                    text=True,
                    capture_output=True,
                    check=True,
                )
                out = json.loads(proc.stdout)
                self.assertEqual(out.get("ok"), exp_ok, f"{label}: {out}")

    def test_html_parser_requires_free_label_and_rejects_extra_digits_on_free_button(self) -> None:
        now_ts = datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc).timestamp()
        bare_x10 = _multi_tm_html(charges=12, mult=3).replace(
            '<button type="button" id="tm.submit.2"><span class="buy__label">FREE</span><span>x10</span></button>',
            '<button type="button" id="tm.submit.2"><span>x10</span></button>',
        )
        digit_x10 = _multi_tm_html(charges=12, mult=3).replace(
            '<button type="button" id="tm.submit.2"><span class="buy__label">FREE</span><span>x10</span></button>',
            '<button type="button" id="tm.submit.2"><span class="buy__label">FREE</span><span>x10 + 50</span></button>',
        )
        gratis_x5 = _multi_tm_html(charges=12, mult=3).replace(
            '<span class="buy__label">FREE</span><span>x5</span>',
            '<span class="buy__label">GRATIS</span><span>x5</span>',
        )
        single_free_plus_50 = _multi_tm_html(charges=12, mult=3).replace(
            '<button type="button" id="tm.submit"><span class="buy__label">FREE</span><span class="buy__inner"> activate immediately </span></button>',
            '<button type="button" id="tm.submit"><span class="buy__label">FREE</span><span>+ 50</span></button>',
        )
        parsed_single = parse_transmitter_page(single_free_plus_50)
        self.assertTrue(parsed_single["has_urplasma_cost"])
        self.assertFalse(parsed_single["can_activate_free"])

        for label, html, play_cnt, is_dry, exp_ok in (
            ("bare_x10_no_free_label", bare_x10, 10, True, False),
            ("free_x10_plus_50", digit_x10, 10, True, False),
            ("single_free_plus_50", single_free_plus_50, 1, False, False),
            ("gratis_x5_allowed", gratis_x5, 5, True, True),
        ):
            with (
                self.subTest(case=label),
                tempfile.TemporaryDirectory() as td,
                mock.patch("time.time", return_value=now_ts),
            ):
                driver = _MultiDriver(initial_html=html)
                client = _MultiClient(driver, timestamp=now_ts)
                bridge = _open_bridge(Path(td), client)
                try:
                    res = bridge.handle_command(
                        {"command": "activate_transmitter", "play_count": play_cnt, "dry_run": is_dry}
                    )
                    self.assertEqual(res["validated"], exp_ok, f"{label}: {res}")
                    self.assertFalse(res["executed"], label)
                    self.assertEqual(driver.clicked_ids, [], label)
                    if play_cnt in (5, 10):
                        self.assertEqual(res["guard_verdict"]["allowed"], exp_ok, label)
                finally:
                    bridge.close()

    def test_live_auto_batch_probing_and_explicit_strictness(self) -> None:
        now_ts = datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc).timestamp()

        # Case 1: charges=13 with FREE, x5, x10 present -> auto_batch picks x10 (#tm.submit.2).
        html_13 = _multi_tm_html(charges=13, mult=3)
        html_after_10 = _multi_tm_html(charges=3, mult=3, winning="you obtain: 1500000 Kryptonite (x3)")
        drv10 = _MultiDriver(
            initial_html=html_13,
            after_by_btn={"tm.submit.2": html_after_10},
            after_probe_by_btn={
                "tm.submit.2": {
                    "ok_probe": True,
                    "charges": 3,
                    "winning": "you obtain: 1500000 Kryptonite (x3)",
                    "meldung": "",
                    "gewinn": "you obtain: 1500000 Kryptonite (x3)",
                    "top_date": "2026-11-29 14:00:01",
                    "top_reward": "you obtain: 1500000 Kryptonite (x3)",
                }
            },
        )
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("time.time", return_value=now_ts),
            mock.patch("time.sleep", return_value=None),
        ):
            bridge = _open_bridge(Path(td), _MultiClient(drv10, timestamp=now_ts))
            try:
                res10 = bridge.handle_command({"command": "activate_transmitter", "auto_batch": True, "dry_run": False})
                self.assertTrue(res10["executed"], res10)
                self.assertEqual(drv10.clicked_ids, ["tm.submit.2"])
                self.assertEqual(res10["play_count"], 10)
            finally:
                bridge.close()

        # Case 2: charges=8 (x10 hidden/absent) -> auto_batch selects x5 (#tm.submit.1); explicit play_count=10 refuses!
        html_8 = _multi_tm_html(charges=8, mult=3, include_x10=False)
        html_after_5 = _multi_tm_html(charges=3, mult=3, include_x10=False, winning="you obtain: 900000 Spice (x3)")
        drv5 = _MultiDriver(
            initial_html=html_8,
            after_by_btn={"tm.submit.1": html_after_5},
            after_probe_by_btn={
                "tm.submit.1": {
                    "ok_probe": True,
                    "charges": 3,
                    "winning": "you obtain: 900000 Spice (x3)",
                    "meldung": "",
                    "gewinn": "you obtain: 900000 Spice (x3)",
                    "top_date": "2026-11-29 14:00:02",
                    "top_reward": "you obtain: 900000 Spice (x3)",
                }
            },
        )
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("time.time", return_value=now_ts),
            mock.patch("time.sleep", return_value=None),
        ):
            bridge = _open_bridge(Path(td), _MultiClient(drv5, timestamp=now_ts))
            try:
                strict_refuse = bridge.handle_command(
                    {"command": "activate_transmitter", "play_count": 10, "dry_run": False}
                )
                self.assertFalse(strict_refuse["executed"])
                self.assertEqual(drv5.clicked_ids, [])

                res5 = bridge.handle_command({"command": "activate_transmitter", "auto_batch": True, "dry_run": False})
                self.assertTrue(res5["executed"], res5)
                self.assertEqual(drv5.clicked_ids, ["tm.submit.1"])
                self.assertEqual(res5["play_count"], 5)
            finally:
                bridge.close()

        # Case 3: charges=13 while multi_spin_locked=True -> auto_batch falls back to x1 (#tm.submit).
        drv1 = _MultiDriver(
            initial_html=_multi_tm_html(charges=13, mult=3),
            after_by_btn={"tm.submit": _multi_tm_html(charges=12, mult=3, winning="you obtain: 500000 Metal (x3)")},
            after_probe_by_btn={
                "tm.submit": {
                    "ok_probe": True,
                    "charges": 12,
                    "winning": "you obtain: 500000 Metal (x3)",
                    "meldung": "",
                    "gewinn": "you obtain: 500000 Metal (x3)",
                    "top_date": "2026-11-29 14:00:03",
                    "top_reward": "you obtain: 500000 Metal (x3)",
                }
            },
        )
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("time.time", return_value=now_ts),
            mock.patch("time.sleep", return_value=None),
        ):
            bridge = _open_bridge(Path(td), _MultiClient(drv1, timestamp=now_ts))
            try:
                assert bridge.ctx.db is not None
                bridge.ctx.db.save_meta_json(
                    "transmitter_multi_lock",
                    {"locked": True, "locked_ts": now_ts, "reason": "urplasma_balance_changed"},
                    ts=now_ts,
                )
                res_fb = bridge.handle_command(
                    {"command": "activate_transmitter", "auto_batch": True, "dry_run": False}
                )
                self.assertTrue(res_fb["executed"], res_fb)
                self.assertEqual(drv1.clicked_ids, ["tm.submit"])
                self.assertEqual(res_fb.get("play_count", 1), 1)
            finally:
                bridge.close()

    def test_multiset_reconcile_identical_burst_and_duplicate_untracked(self) -> None:
        now_ts = datetime(2026, 11, 29, 13, 0, 5, tzinfo=timezone.utc).timestamp()
        # CET = UTC+1 -> 13:00:00 UTC is 14:00:00 CET; identical timestamps + duplicate "500000 Metal (x3)" inside x5 burst,
        # plus one earlier untracked free row with the same "500000 Metal (x3)" reward string.
        burst_rows = [
            ("2026-11-29 14:00:00", "you obtain: 500000 Metal (x3)", "-", "x"),
            ("2026-11-29 14:00:00", "you obtain: 500000 Metal (x3)", "-", "x"),
            ("2026-11-29 14:00:00", "you obtain: 600000 Crystal (x3)", "-", "x"),
            ("2026-11-29 14:00:00", "you obtain: 900000 Spice (x3)", "-", "x"),
            ("2026-11-29 14:00:00", "you obtain: 150000 Tritium (x3)", "-", "x"),
            ("2026-11-29 13:40:00", "you obtain: 500000 Metal (x3)", "-", "x"),
        ]
        html_before = _multi_tm_html(charges=10, mult=3, rows=burst_rows[-1:])
        html_after = _multi_tm_html(
            charges=5,
            mult=3,
            winning="you obtain: 150000 Tritium (x3)",
            rows=burst_rows,
        )
        driver = _MultiDriver(
            initial_html=html_before,
            after_by_btn={"tm.submit.1": html_after},
            after_probe_by_btn={
                "tm.submit.1": {
                    "ok_probe": True,
                    "charges": 5,
                    "winning": "you obtain: 500000 Metal (x3)",
                    "meldung": "",
                    "gewinn": "you obtain: 500000 Metal (x3)",
                    "top_date": "2026-11-29 14:00:00",
                    "top_reward": "you obtain: 500000 Metal (x3)",
                }
            },
        )
        client = _MultiClient(driver, timestamp=now_ts)
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("time.time", return_value=now_ts),
            mock.patch("time.sleep", return_value=None),
        ):
            bridge = _open_bridge(Path(td), client)
            try:
                r5 = bridge.handle_command({"command": "activate_transmitter", "play_count": 5, "dry_run": False})
                self.assertTrue(r5["executed"], r5)
                st1 = bridge.ledgers.get_transmitter_status_locked(now_ts=now_ts)
                # 5 live burst rows + 1 earlier untracked row = 6 today & 6 in 1h window (never 5+5 or 10!).
                self.assertEqual(st1["activations_today"], 6)
                self.assertEqual(st1["activations_last_hour"], 6)

                # Re-observing the same table twice must be strictly idempotent (even if ActionHistory lacked reconcile keys).
                bridge.handle_command({"command": "navigate", "action": "internalTransmitter"})
                bridge.handle_command({"command": "navigate", "action": "internalTransmitter"})
                assert bridge.ctx.db is not None
                bursts = bridge.ctx.db.get_executed_transmitter_bursts_in_window(
                    since_ts=now_ts - 7200.0, until_ts=now_ts + 60.0
                )
                self.assertEqual(len(bursts), 2)
                self.assertEqual(sorted(b[3] for b in bursts), [1, 5])
                # Even if transmitter_reconciled_keys is evicted, DB burst capacity (5) matches all 5 live rows without dupes.
                bridge.ctx.db.save_meta_json("transmitter_reconciled_keys", [], ts=now_ts)
                bridge.handle_command({"command": "navigate", "action": "internalTransmitter"})
                bursts_after = bridge.ctx.db.get_executed_transmitter_bursts_in_window(
                    since_ts=now_ts - 7200.0, until_ts=now_ts + 60.0
                )
                self.assertEqual(len(bursts_after), 2)
                self.assertEqual(sorted(b[3] for b in bursts_after), [1, 5])
                self.assertEqual(bridge.ledgers.get_transmitter_status_locked(now_ts=now_ts)["activations_today"], 6)
            finally:
                bridge.close()

    def test_pre_lock_guard_returns_immediately_when_browser_lock_held(self) -> None:
        now_ts = datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc).timestamp()
        driver = _MultiDriver(initial_html=_multi_tm_html(charges=10, mult=3))
        client = _MultiClient(driver, timestamp=now_ts)

        # Hold browser_lock in a background thread to verify pre-lock guards do NOT wait for browser_lock.
        for allow_tm, lock_multi, payload, expected_substr in (
            (False, False, {"command": "activate_transmitter", "dry_run": False}, "allow_transmitter=true"),
            (True, True, {"command": "activate_transmitter", "play_count": 5, "dry_run": False}, "multi_spin_locked"),
            (
                True,
                True,
                {"command": "activate_transmitter", "play_count": 5, "auto_batch": True, "dry_run": False},
                "multi_spin_locked",
            ),
        ):
            client.nav_calls.clear()
            with tempfile.TemporaryDirectory() as td, mock.patch("time.time", return_value=now_ts):
                bridge = _open_bridge(Path(td), client, allow_transmitter=allow_tm)
                if lock_multi and bridge.ctx.db is not None:
                    bridge.ctx.db.save_meta_json(
                        "transmitter_multi_lock",
                        {"locked": True, "locked_ts": now_ts, "reason": "urplasma_balance_changed"},
                        ts=now_ts,
                    )
                srv = create_modular_api_server(bridge, host="127.0.0.1", port=0)
                port = int(srv.server_address[1])
                t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
                t_srv.start()
                lock_held = threading.Event()
                release_lock = threading.Event()

                def _hold_browser_lock(
                    b: GameApiBridge = bridge, ev1: threading.Event = lock_held, ev2: threading.Event = release_lock
                ) -> None:
                    with b.ctx.tracked_browser_lock:
                        ev1.set()
                        ev2.wait(timeout=5.0)

                holder = threading.Thread(target=_hold_browser_lock, daemon=True)
                holder.start()
                self.assertTrue(lock_held.wait(timeout=2.0))
                sess = requests.Session()
                sess.trust_env = False
                try:
                    t0 = time.monotonic()
                    resp = sess.post(f"http://127.0.0.1:{port}/command", json=payload, timeout=2.0)
                    elapsed = time.monotonic() - t0
                    self.assertEqual(resp.status_code, 200, resp.text)
                    self.assertLess(elapsed, 1.0)
                    body = resp.json()
                    self.assertTrue(body["ok"])
                    self.assertFalse(body["executed"])
                    self.assertIn(expected_substr, body["message"])
                    self.assertEqual(client.nav_calls, [])
                    if lock_multi:
                        self.assertTrue(body["multi_spin_locked"])
                        self.assertEqual(body["play_count"], 5)
                finally:
                    release_lock.set()
                    holder.join(timeout=2.0)
                    sess.close()
                    srv.shutdown()
                    srv.server_close()
                    t_srv.join(timeout=2.0)
                    bridge.close()

        # dry_run=True + auto_batch=True (warm state, allow_transmitter=False) opens zero browser client.
        with tempfile.TemporaryDirectory() as td, mock.patch("time.time", return_value=now_ts):
            cfg_path = Path(td) / "cfg.json"
            cfg_path.write_text(json.dumps({"planner_mode": "priority", "allow_transmitter": False}), encoding="utf-8")
            broken_client_calls: list[str] = []

            def _fail_client(_p: object) -> object:
                broken_client_calls.append("called")
                raise AssertionError("dry_run=True + auto_batch=True must not call client_factory")

            bridge = GameApiBridge(
                config_path=cfg_path,
                db_path=Path(td) / "tm.db",
                log_dir=None,
                client_factory=_fail_client,  # type: ignore[arg-type]
                ensure_session_fn=lambda: None,
            )
            bridge.ctx.last_state = client._state
            bridge.ctx.last_state_ts = now_ts
            bridge.ctx.last_snapshot_at = now_ts
            try:
                res_dry = bridge.handle_command(
                    {"command": "activate_transmitter", "dry_run": True, "auto_batch": True}
                )
                self.assertTrue(res_dry["ok"], res_dry)
                self.assertFalse(res_dry["executed"], res_dry)
                self.assertTrue(res_dry["validated"], res_dry)
                self.assertEqual(broken_client_calls, [])
            finally:
                bridge.close()

    def test_dry_run_never_races_browser_lock_or_pending_request_cross_thread(self) -> None:
        now_ts = datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc).timestamp()
        driver = _MultiDriver(initial_html=_multi_tm_html(charges=10, mult=3))
        client = _MultiClient(driver, timestamp=now_ts)
        live_req = {"play_count": 5, "auto_batch": False, "include_frames": True}

        for case_lbl, cold_boot, payload in (
            ("cold_boot_blocks_on_lock", True, {"command": "activate_transmitter", "dry_run": True}),
            (
                "refresh_true_blocks_on_lock",
                False,
                {"command": "activate_transmitter", "dry_run": True, "refresh": True},
            ),
            (
                "warm_dry_auto_batch_blocks_on_lock_preserves_pending",
                False,
                {"command": "activate_transmitter", "dry_run": True, "auto_batch": True},
            ),
        ):
            with (
                self.subTest(case=case_lbl),
                tempfile.TemporaryDirectory() as td,
                mock.patch("time.time", return_value=now_ts),
            ):
                bridge = _open_bridge(Path(td), client, allow_transmitter=True)
                if cold_boot:
                    bridge.ctx.last_state = None
                    bridge.ctx.last_state_ts = 0.0
                    bridge.ctx.last_snapshot_at = -1.0
                srv = create_modular_api_server(bridge, host="127.0.0.1", port=0)
                port = int(srv.server_address[1])
                t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
                t_srv.start()
                lock_held = threading.Event()
                release_lock = threading.Event()
                client_called_while_locked: list[bool] = []
                bridge.client_factory = lambda _p, lock_flag=lock_held: (  # type: ignore[assignment]
                    client_called_while_locked.append(lock_flag.is_set() and not release_lock.is_set()) or client
                )

                def _hold_live_tm(
                    b: GameApiBridge = bridge,
                    ev1: threading.Event = lock_held,
                    ev2: threading.Event = release_lock,
                ) -> None:
                    with b.ctx.tracked_browser_lock:
                        b.ctx.pending_transmitter_request = dict(live_req)
                        ev1.set()
                        ev2.wait(timeout=5.0)
                        assert b.ctx.pending_transmitter_request == live_req
                        b.ctx.pending_transmitter_request = None

                holder = threading.Thread(target=_hold_live_tm, daemon=True)
                holder.start()
                self.assertTrue(lock_held.wait(timeout=2.0))
                sess = requests.Session()
                sess.trust_env = False
                resp_box: list[dict[str, object]] = []
                req_done = threading.Event()

                def _post_dry() -> None:
                    r = sess.post(f"http://127.0.0.1:{port}/command", json=payload, timeout=5.0)
                    resp_box.append({"status": r.status_code, "body": r.json()})
                    req_done.set()

                caller = threading.Thread(target=_post_dry, daemon=True)
                caller.start()
                try:
                    # Must remain blocked while live tracked_browser_lock is held (never races Chrome or pending_req).
                    self.assertFalse(req_done.wait(timeout=0.25), case_lbl)
                    self.assertEqual(client_called_while_locked, [], case_lbl)
                    self.assertEqual(bridge.ctx.pending_transmitter_request, live_req, case_lbl)
                    release_lock.set()
                    holder.join(timeout=2.0)
                    self.assertTrue(req_done.wait(timeout=3.0), case_lbl)
                    caller.join(timeout=2.0)
                    self.assertEqual(resp_box[0]["status"], 200, resp_box)
                    body = resp_box[0]["body"]
                    assert isinstance(body, dict)
                    self.assertTrue(body["ok"])
                    self.assertFalse(body["executed"])
                    self.assertTrue(body["validated"])
                    self.assertIsNone(bridge.ctx.pending_transmitter_request)
                finally:
                    release_lock.set()
                    holder.join(timeout=2.0)
                    caller.join(timeout=2.0)
                    sess.close()
                    srv.shutdown()
                    srv.server_close()
                    t_srv.join(timeout=2.0)
                    bridge.close()

    def test_split_pool_gates_auto_batch_to_active_tab_and_partial_drop_capacity(self) -> None:
        now_ts = datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc).timestamp()
        # 6 charges on idtSrc=1 + 6 gift_spins on idtSrc=2 => total free_spins=12, active tab pool=6!
        split_src1 = _multi_tm_html(charges=6, gift_spins=6, idt_src=1, mult=3)
        split_src1_after5 = _multi_tm_html(
            charges=1,
            gift_spins=6,
            idt_src=1,
            mult=3,
            winning="you obtain: 900000 Metal (x3)",
        )
        parsed_split = parse_transmitter_page(split_src1)
        self.assertEqual(parsed_split["free_spins"], 12)
        self.assertEqual(parsed_split["charges"], 6)
        self.assertEqual(parsed_split["gift_spins"], 6)

        # Explicitly asking for x10 on split pool must refuse with 0 clicks (6 < 10 on active tab).
        with tempfile.TemporaryDirectory() as td, mock.patch("time.time", return_value=now_ts):
            drv_explicit10 = _MultiDriver(initial_html=split_src1)
            cli_explicit10 = _MultiClient(drv_explicit10, timestamp=now_ts)
            bridge = _open_bridge(Path(td), cli_explicit10)
            try:
                r10 = bridge.handle_command({"command": "activate_transmitter", "play_count": 10, "dry_run": False})
                self.assertFalse(r10["executed"], r10)
                self.assertEqual(drv_explicit10.clicked_ids, [])
                self.assertFalse(r10["guard_verdict"]["allowed"])
            finally:
                bridge.close()

        # auto_batch=True on split pool (charges=6, gift_spins=6) must select x5 (#tm.submit.1), NEVER x10!
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("time.time", return_value=now_ts),
            mock.patch("time.sleep", return_value=None),
        ):
            drv5 = _MultiDriver(
                initial_html=split_src1,
                after_by_btn={"tm.submit.1": split_src1_after5},
                after_probe_by_btn={
                    "tm.submit.1": {
                        "ok_probe": True,
                        "charges": 1,
                        "winning": "you obtain: 900000 Metal (x3)",
                        "meldung": "",
                        "gewinn": "you obtain: 900000 Metal (x3)",
                        "top_date": "2026-11-29 14:04:01",
                        "top_reward": "you obtain: 900000 Metal (x3)",
                    }
                },
            )
            cli5 = _MultiClient(drv5, timestamp=now_ts)
            bridge = _open_bridge(Path(td), cli5)
            try:
                r_auto = bridge.handle_command(
                    {"command": "activate_transmitter", "auto_batch": True, "dry_run": False}
                )
                self.assertTrue(r_auto["executed"], r_auto)
                self.assertEqual(drv5.clicked_ids, ["tm.submit.1"])
                self.assertEqual(r_auto["play_count"], 5)
            finally:
                bridge.close()

        # Also on active gift tab (idtSrc=2, gift_spins=6, charges=6 => total 12): auto_batch still selects x5, never x10!
        split_src2 = _multi_tm_html(charges=6, gift_spins=6, idt_src=2, mult=3)
        split_src2_after5 = _multi_tm_html(
            charges=6,
            gift_spins=1,
            idt_src=2,
            mult=3,
            winning="you obtain: 900000 Metal (x3)",
        )
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("time.time", return_value=now_ts),
            mock.patch("time.sleep", return_value=None),
        ):
            drv_g5 = _MultiDriver(
                initial_html=split_src2,
                after_by_btn={"tm.submit.1": split_src2_after5},
                after_probe_by_btn={
                    "tm.submit.1": {
                        "ok_probe": True,
                        "charges": 6,
                        "winning": "you obtain: 900000 Metal (x3)",
                        "meldung": "",
                        "gewinn": "you obtain: 900000 Metal (x3)",
                        "top_date": "2026-11-29 14:04:05",
                        "top_reward": "you obtain: 900000 Metal (x3)",
                    }
                },
            )
            cli_g5 = _MultiClient(drv_g5, timestamp=now_ts)
            bridge = _open_bridge(Path(td), cli_g5)
            try:
                r_gauto = bridge.handle_command(
                    {"command": "activate_transmitter", "auto_batch": True, "dry_run": False}
                )
                self.assertTrue(r_gauto["executed"], r_gauto)
                self.assertEqual(drv_g5.clicked_ids, ["tm.submit.1"])
                self.assertEqual(r_gauto["play_count"], 5)
            finally:
                bridge.close()

        # Commander dry-run emits auto_batch=False; live emits auto_batch=True.
        tx_act = PlannedAction(
            priority="P2",
            kind="ACTIVATE_TRANSMITTER",
            planet_id=101,
            planet_coords="2:380:12",
            target_name="Interdimensional Transmitter",
            reason="Free IDT spin",
        )
        self.assertEqual(action_to_command_payload(tx_act, dry_run=True)["auto_batch"], False)
        self.assertEqual(action_to_command_payload(tx_act, dry_run=False)["auto_batch"], True)

        # Partial drop recorded in ActionHistory (play_count=10, charges_dropped=3) uses observed capacity 3, not 10!
        with tempfile.TemporaryDirectory() as td, mock.patch("time.time", return_value=now_ts):
            bridge = _open_bridge(Path(td), _MultiClient(_MultiDriver(initial_html=split_src1), timestamp=now_ts))
            try:
                assert bridge.ctx.db is not None
                bridge.ctx.db.record_action(
                    ts=now_ts - 120.0,
                    source="api",
                    command="activate_transmitter",
                    action={"kind": "ACTIVATE_TRANSMITTER", "planet_id": 101, "planet_coords": "2:380:12"},
                    executed=True,
                    dry_run=False,
                    message="Partial drop",
                    details={"play_count": 10, "charges_dropped": 3, "activation_count": 3},
                )
                bursts = bridge.ctx.db.get_executed_transmitter_bursts_in_window(
                    since_ts=now_ts - 3600.0, until_ts=now_ts + 60.0
                )
                self.assertEqual(len(bursts), 1)
                self.assertEqual(bursts[0][3], 3)
            finally:
                bridge.close()


if __name__ == "__main__":
    unittest.main()
