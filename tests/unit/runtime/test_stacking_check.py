"""Tests for 1-minute multi-production stacking check (Page 18 Sections 1.2-1.4, #1326)."""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from backend.core.economy_stacking import (
    classify_stacking_reading,
    parse_multi_production_win_text,
    reading_active_bucket_and_factor,
)
from backend.core.model import EnergyBalance, GameState, PlannedAction, PlanetState, Resources
from backend.parsing.pages import parse_economy_stacking_reading
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.space_pass_auto import record_space_pass_claim_outcome
from backend.session.executor import ExecutionResult

REPO_ROOT = Path(__file__).resolve().parents[3]


def _fmt_dot(val: int) -> str:
    neg = val < 0
    s = f"{abs(val):,}".replace(",", ".")
    return f"-{s}" if neg else s


def _economy_html(
    *,
    planet_id: int = 12476,
    bf_pct: int = 100,
    bf_burn: int = -421668,
    bf_metal: int = 210834,
    per_hour: tuple[int, int, int, int] = (452204, 210834, 381297, 0),
    base: tuple[int, int, int, int] = (42421, 10335, 18157, 2794),
    speedup_x: int = 19,
    speedup: tuple[int, int, int, int] = (805999, 196365, 344983, 53086),
    intermediate: tuple[int, int, int, int] = (848420, 206700, 363140, 55880),
    multi_row: tuple[str, str, int, int, int, int] | None = None,
    upgrades: tuple[tuple[int, int], tuple[int, int], tuple[int, int], tuple[int, int]] = (
        (0, 0),
        (0, 0),
        (3, 10894),
        (3, 1676),
    ),
    synth: tuple[tuple[int, int], tuple[int, int], tuple[int, int], tuple[int, int]] = (
        (3, 25452),
        (2, 4134),
        (2, 7262),
        (2, 1117),
    ),
    total: tuple[int, int, int, int] = (873872, 210834, 381297, 58674),
    prod_left: int | str | None = None,
    event_left: int | str | None = None,
    global_time: int = 10,
) -> str:
    pl_js = "null" if prod_left is None else (str(prod_left) if isinstance(prod_left, int) else f'"{prod_left}"')
    ev_js = "null" if event_left is None else (str(event_left) if isinstance(event_left, int) else f'"{event_left}"')
    multi_tr = ""
    if multi_row is not None:
        m_lbl, m_fac, mp, mm, mk, ms = multi_row
        multi_tr = (
            f"<tr><td>{m_lbl}</td><td>{m_fac}</td>"
            f"<td>{_fmt_dot(mp)}</td><td>{_fmt_dot(mm)}</td><td>{_fmt_dot(mk)}</td><td>{_fmt_dot(ms)}</td></tr>"
        )
    bf_opts = "".join(f'<option value="{p}"{" selected" if p == bf_pct else ""}>{p}%</option>' for p in (100, 90, 0))
    return f"""
    <html><body>
      <script>window.SI_TPL=window.SI_TPL||{{}};
      SI_TPL.headerLoad={{planetID:{planet_id}}};
      SI_TPL.ecoOverview={{globalTime:{global_time},sid:"REDACTED",prodLeft:{pl_js},eventLeft:{ev_js}}};</script>
      <form name="fselect"><select name="planet">
        <option value="indexInternal.es?action=internalEconomy&amp;newPlanet={planet_id}" selected>Hub</option>
      </select></form>
      <form action="/indexInternal.es?action=internalEconomy" method="POST">
        <table>
          <tr><td>Blast furnace Level 26</td><td>{_fmt_dot(bf_burn)}</td><td>{_fmt_dot(bf_metal)}</td><td>-</td><td>-</td><td>1.968</td><td><select name="resource2">{bf_opts}</select></td></tr>
          <tr><td>Production per hour:</td><td>{_fmt_dot(per_hour[0])}</td><td>{_fmt_dot(per_hour[1])}</td><td>{_fmt_dot(per_hour[2])}</td><td>{_fmt_dot(per_hour[3])}</td><td>2.840</td><td>Teleporter</td></tr>
          <tr><td>Production factor = 100 %</td></tr>
        </table>
      </form>
      <table>
        <tr><td>base production</td><td>{_fmt_dot(base[0])}</td><td>{_fmt_dot(base[1])}</td><td>{_fmt_dot(base[2])}</td><td>{_fmt_dot(base[3])}</td></tr>
        <tr><td>+&nbsp;&nbsp; SpeedUp Bonus</td><td>x{speedup_x}</td><td>{_fmt_dot(speedup[0])}</td><td>{_fmt_dot(speedup[1])}</td><td>{_fmt_dot(speedup[2])}</td><td>{_fmt_dot(speedup[3])}</td></tr>
        <tr><td>Intermediate Result</td><td>{_fmt_dot(intermediate[0])}</td><td>{_fmt_dot(intermediate[1])}</td><td>{_fmt_dot(intermediate[2])}</td><td>{_fmt_dot(intermediate[3])}</td></tr>
        {multi_tr}
        <tr><td>+&nbsp;&nbsp; Building upgrades</td>{"".join(f"<td>{pct}% {_fmt_dot(val)}</td>" for pct, val in upgrades)}</tr>
        <tr><td>+&nbsp;&nbsp; Synth Bonus</td>{"".join(f"<td>{pct}% {_fmt_dot(val)}</td>" for pct, val in synth)}</tr>
        <tr><td>Total Production</td><td>{_fmt_dot(total[0])}</td><td>{_fmt_dot(total[1])}</td><td>{_fmt_dot(total[2])}</td><td>{_fmt_dot(total[3])}</td></tr>
      </table>
    </body></html>
    """


def _tm_win_html(*, reward_text: str, date_str: str = "2026-11-29 14:00:00", charges: int = 9) -> str:
    return f"""
    <html><body>
      <script>_freeSpins={charges};_games=0;window.SI_TPL={{transmitterSpin:{{autoAddSpin:false}}}};</script>
      <div data-idt-teil="meldung"></div>
      <form action="/indexInternal.es" id="tm.form" method="POST">
        <div class="idt-mach-badge"><span>x</span>3 event bonus</div>
        <table><tr><td data-idt-teil="k-frei">charges: {charges}</td></tr></table>
        <div data-idt-teil="knoepfe">
          <input name="action" type="hidden" value="internalTransmitter"/>
          <input id="tm.play" name="play" type="hidden" value="1"/>
          <input name="idtSrc" type="hidden" value="1"/>
          <a class="idt-srcpick__opt is-on" href="indexInternal.es?action=internalTransmitter&amp;idtSrc=1">charges<b>{charges}</b></a>
          <button type="button" id="tm.submit"><span class="buy__label">FREE</span><span class="buy__inner"> activate immediately </span></button>
        </div>
      </form>
      <div data-idt-teil="gewinn"><div id="winning">{reward_text}</div></div>
      <div data-idt-teil="unten"><table>
        <tr><td class="rahmen">date</td><td class="rahmen">winning</td><td class="rahmen">energy reserves</td><td class="rahmen">free activation</td></tr>
        <tr class="hover-gray"><td>{date_str}</td><td>{reward_text}</td><td>-</td><td>x</td></tr>
      </table></div>
    </body></html>
    """


class _SubmitButton:
    def __init__(self, drv: _StackingDriver) -> None:
        self._drv = drv

    def is_displayed(self) -> bool:
        return True

    def is_enabled(self) -> bool:
        return True

    def click(self) -> None:
        self._drv.on_tm_click()


class _StackingDriver:
    def __init__(self, *, tm_before: str, tm_after: str, econ_pages: list[str], freeze_probe: bool = False) -> None:
        self.tm_before = tm_before
        self.tm_after = tm_after
        self.tm_spun = False
        self.freeze_probe = freeze_probe
        self.probe_calls = 0
        self.econ_pages = list(econ_pages)
        self.econ_idx = 0
        self.page_source = tm_before
        self.current_url = "https://uni.spaceinvasion/indexInternal.es?action=internalHome"
        self.econ_navs = 0

    def on_tm_click(self) -> None:
        self.tm_spun = True
        if not self.freeze_probe:
            self.page_source = self.tm_after

    def find_elements(self, _by: object, _value: str) -> list[object]:
        return []

    def find_element(self, _by: object, value: str) -> _SubmitButton:
        if value == "tm.submit":
            return _SubmitButton(self)
        raise LookupError(value)

    def execute_script(self, script: str, *_args: object) -> object:
        if "getElementById('tm.form')" in script:
            return {"ok": True}
        if "ok_probe" in script:
            self.probe_calls += 1
            if self.tm_spun and not self.freeze_probe:
                return {
                    "ok_probe": True,
                    "charges": 9,
                    "winning": "you obtain: 2x multi production (12 h)",
                    "meldung": "",
                    "gewinn": "you obtain: 2x multi production (12 h)",
                    "top_date": "2026-11-29 14:00:00",
                    "top_reward": "you obtain: 2x multi production (12 h)",
                }
            return {
                "ok_probe": True,
                "charges": 10,
                "winning": "you obtain: 962640 Spice (x3)",
                "meldung": "",
                "gewinn": "you obtain: 962640 Spice (x3)",
                "top_date": "2026-11-29 13:55:00",
                "top_reward": "you obtain: 962640 Spice (x3)",
            }
        return True


class _StackingClient:
    def __init__(self, driver: _StackingDriver, *, now_ts: float) -> None:
        self.driver = driver
        self.last_home_daily_bonus_info: dict[str, object] | None = None
        self.last_economy_stacking_reading: dict[str, object] | None = None
        self._state = GameState(
            universe_id=31,
            user_id=7,
            nickname="Tester",
            timestamp=now_ts,
            planets=[
                PlanetState(
                    planet_id=12476,
                    name="Hub",
                    coords="02:380:12",
                    planet_type="normal",
                    fields_used=50,
                    fields_max=320,
                    temperature=40,
                    resources=Resources(1000, 1000, 1000, 25_600_000),
                    storage=Resources(112_640_000, 51_200_000, 102_400_000, 25_600_000),
                    energy=EnergyBalance(22842, 20000),
                    buildings={"b1": 28, "b2": 26, "b3": 27, "b4": 21},
                )
            ],
            active_planet_id=12476,
        )

    def __enter__(self) -> _StackingClient:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def ensure_in_game(self, **_kwargs: object) -> None:
        return None

    def _switch_frame(self, _name: str) -> None:
        return None

    def _check_page_guards(self, _html: str) -> None:
        return None

    def _capture_nav_token(self) -> str:
        return "tok-sc"

    def _try_read_landed_frame(self, _frame: str, _action: str, *, nav_token: str | None = None) -> str | None:
        _ = nav_token
        return None

    def navigate_menu(self, action: str, **_kwargs: object) -> str:
        self.driver.current_url = f"https://uni.spaceinvasion/indexInternal.es?action={action}"
        if action == "internalHome":
            return "<html><body><div>Command Central</div></body></html>"
        if action == "internalTransmitter":
            html = self.driver.tm_after if self.driver.tm_spun else self.driver.tm_before
            self.driver.page_source = html
            return html
        if action == "internalEconomy":
            self.driver.econ_navs += 1
            idx = min(self.driver.econ_idx, len(self.driver.econ_pages) - 1)
            html = self.driver.econ_pages[idx]
            self.driver.econ_idx += 1
            self.driver.page_source = html
            return html
        return ""

    def read_planets_overview(self) -> GameState:
        return self._state

    def read_full_snapshot(self, **_kwargs: object) -> GameState:
        return self._state


class TestStackingCheck(unittest.TestCase):
    def test_parse_multi_production_win_text(self) -> None:
        self.assertEqual(parse_multi_production_win_text("you obtain: 2x multi production (12 h)"), (True, 2, 12))
        self.assertEqual(parse_multi_production_win_text("x3 Mehrfachproduktion (24 Stunden)"), (True, 3, 24))
        self.assertEqual(parse_multi_production_win_text("Normal Multi Production: 1 x5 1 D 00:00:00"), (True, 5, 24))
        self.assertEqual(parse_multi_production_win_text("you obtain: 962640 Spice (x3)"), (False, None, None))

    def test_parse_econ_hub_0525_parity_and_classify_1a_1b_2_and_q3(self) -> None:
        base_html = _economy_html()
        base_read = parse_economy_stacking_reading(base_html)
        assert base_read is not None
        self.assertEqual(base_read["planet_id"], 12476)
        self.assertEqual(base_read["blast_furnace_pct"], 100)
        self.assertEqual(base_read["blast_furnace_pig_burn"], -421668)
        self.assertEqual(base_read["production_per_hour"]["spice"], 0)
        self.assertEqual(base_read["total_production"]["spice"], 58674)

        # Outcome 1A (x2): P/K/S & M & BF burn all double (2.00x); fixed vs scaled upgrades/synth (Q3).
        html_1a_scaled = _economy_html(
            bf_burn=-843336,
            bf_metal=421668,
            per_hour=(904408, 421668, 762594, 0),
            multi_row=("+ Multi Production", "x2", 848420, 206700, 363140, 55880),
            upgrades=((0, 0), (0, 0), (3, 21788), (3, 3352)),
            synth=((3, 50904), (2, 8268), (2, 14524), (2, 2234)),
            total=(1747744, 421668, 762594, 117348),
            prod_left=7140,
        )
        v_1a = classify_stacking_reading(base_read, parse_economy_stacking_reading(html_1a_scaled) or {})
        self.assertEqual(v_1a["outcome"], "1A")
        self.assertEqual(v_1a["decision"], "GO_16_DEC_PREP_A")
        self.assertEqual(v_1a["subcheck_q3"], "scaled")

        # Outcome 1B (x2): P/K/S double (~1.97x with Q3 fixed), Metal & BF burn stay 1.00x.
        html_1b_fixed = _economy_html(
            bf_burn=-421668,
            bf_metal=210834,
            per_hour=(1300560, 210834, 744437, 0),
            total=(1722228, 210834, 744437, 114554),
            prod_left=7140,
        )
        v_1b = classify_stacking_reading(
            base_read, parse_economy_stacking_reading(html_1b_fixed) or {}, expected_factor=2
        )
        self.assertEqual(v_1b["outcome"], "1B")
        self.assertEqual(v_1b["decision"], "GO_16_DEC_PREP_B")
        self.assertEqual(v_1b["subcheck_q3"], "fixed")

        # Outcome 2 (additive on 1x base): x2 gives ~1.05x (+5%), x5 gives ~1.20x (+20%).
        html_2_x2 = _economy_html(
            bf_burn=-421668,
            bf_metal=210834,
            total=(917565, 210834, 400361, 61607),
            prod_left=7140,
        )
        v_2_x2 = classify_stacking_reading(
            base_read, parse_economy_stacking_reading(html_2_x2) or {}, expected_factor=2
        )
        self.assertEqual(v_2_x2["outcome"], "2")
        self.assertEqual(v_2_x2["decision"], "NO_GO_ABORT_16_DEC_HOLD_5X")

        html_2_x5 = _economy_html(
            bf_burn=-506001,
            bf_metal=253000,
            total=(1048646, 253000, 457556, 70408),
            event_left=86340,
        )
        v_2_x5 = classify_stacking_reading(
            base_read, parse_economy_stacking_reading(html_2_x5) or {}, expected_factor=5
        )
        self.assertEqual(v_2_x5["outcome"], "2")
        self.assertEqual(v_2_x5["bucket"], "event")

    def test_idt_detection_waits_60s_then_reads_hub_once_logs_action_and_one_warning_bell(self) -> None:
        base_html = _economy_html()
        post_html = _economy_html(
            bf_burn=-843336,
            bf_metal=421668,
            multi_row=("+ Multi Production", "x2", 848420, 206700, 363140, 55880),
            total=(1747744, 421668, 762594, 117348),
            prod_left=43140,
        )
        tm_before = _tm_win_html(
            reward_text="you obtain: 962640 Spice (x3)", date_str="2026-11-29 13:55:00", charges=10
        )
        tm_after = _tm_win_html(reward_text="you obtain: 2x multi production (12 h)", charges=9)
        clock = [datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc).timestamp()]
        mono = [1000.0]
        driver = _StackingDriver(tm_before=tm_before, tm_after=tm_after, econ_pages=[base_html, post_html])
        client = _StackingClient(driver, now_ts=clock[0])

        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("time.time", side_effect=lambda: clock[0]),
            mock.patch("time.monotonic", side_effect=lambda: mono[0]),
            mock.patch("time.sleep", return_value=None),
        ):
            cfg = Path(td) / "cfg.json"
            cfg.write_text(json.dumps({"planner_mode": "priority", "allow_transmitter": True}), encoding="utf-8")
            bridge = GameApiBridge(
                config_path=cfg,
                db_path=Path(td) / "sc.db",
                log_dir=None,
                client_factory=lambda _p: client,
                ensure_session_fn=lambda: None,
            )
            bridge.ctx.last_state = client._state
            bridge.ctx.last_state_ts = clock[0]
            try:
                assert bridge.ctx.db is not None
                # 1. Store passive daily baseline via navigate?action=internalEconomy (1 page, 0 alerts).
                bridge.handle_command({"command": "navigate", "action": "internalEconomy"})
                self.assertEqual(driver.econ_navs, 1)
                self.assertEqual(len(bridge.handle_command({"command": "notifications_list"})["items"]), 0)

                # 2. Spin wins "2x multi production (12 h)" -> detected immediately; < 60s -> 0 economy checks.
                tx_res = bridge.handle_command({"command": "activate_transmitter", "dry_run": False})
                self.assertTrue(tx_res["executed"], tx_res)
                with mock.patch.object(bridge.plan_assembly, "plan_with_context", return_value=[]):
                    clock[0] += 30.0
                    mono[0] += 120.0
                    bridge.handle_command({"command": "tick_once", "dry_run": False})
                    self.assertEqual(driver.econ_navs, 1)

                    # 3. >= 60s elapsed -> next tick_once reads Hub internalEconomy ONCE, logs action & 1 bell alert.
                    clock[0] += 35.0
                    mono[0] += 120.0
                    bridge.handle_command({"command": "tick_once", "dry_run": False})
                    self.assertEqual(driver.econ_navs, 2)

                    meta_st = bridge.ctx.db.load_meta_json("economy_stacking_state")
                    assert isinstance(meta_st, dict)
                    self.assertEqual(meta_st["last_result"]["outcome"], "1A")
                    self.assertTrue(meta_st["active_detection"]["completed"])

                    ah = [a for a in bridge.ctx.db.get_recent_actions(limit=20) if a.get("kind") == "STACKING_CHECK"]
                    self.assertEqual(len(ah), 1)
                    self.assertTrue(ah[0]["executed"])

                    notifs = [
                        n
                        for n in bridge.handle_command({"command": "notifications_list"})["items"]
                        if n.get("category") == "stacking_check"
                    ]
                    self.assertEqual(len(notifs), 1)
                    self.assertEqual(notifs[0]["severity"], "warning")
                    self.assertIs(notifs[0]["details"]["requires_action"], False)

                    # 4. Subsequent tick_once refreshes never re-read internalEconomy for this completed detection.
                    clock[0] += 120.0
                    mono[0] += 120.0
                    bridge.handle_command({"command": "tick_once", "dry_run": False})
                    self.assertEqual(driver.econ_navs, 2)
            finally:
                bridge.close()

    def test_passive_event_detection_daily_baseline_dedup_space_pass_and_captures(self) -> None:
        base_html = _economy_html()
        ev_first_html = _economy_html(
            bf_burn=-506001,
            bf_metal=253000,
            total=(1048646, 253000, 457556, 70408),
            event_left=86380,
        )
        ev_post_html = _economy_html(
            bf_burn=-506001,
            bf_metal=253000,
            total=(1048646, 253000, 457556, 70408),
            event_left=86300,
        )
        clock = [datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc).timestamp()]
        mono = [500.0]
        driver = _StackingDriver(
            tm_before="", tm_after="", econ_pages=[base_html, base_html, ev_first_html, ev_post_html]
        )
        client = _StackingClient(driver, now_ts=clock[0])

        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("time.time", side_effect=lambda: clock[0]),
            mock.patch("time.monotonic", side_effect=lambda: mono[0]),
        ):
            cfg = Path(td) / "cfg.json"
            cfg.write_text(json.dumps({"planner_mode": "priority"}), encoding="utf-8")
            bridge = GameApiBridge(
                config_path=cfg,
                db_path=Path(td) / "sc2.db",
                log_dir=None,
                client_factory=lambda _p: client,
                ensure_session_fn=lambda: None,
            )
            bridge.ctx.last_state = client._state
            bridge.ctx.last_state_ts = clock[0]
            try:
                assert bridge.ctx.db is not None
                # 1. Baseline recorded once per UTC day; second same-day passive read keeps recorded_ts unchanged.
                bridge.handle_command({"command": "navigate", "action": "internalEconomy"})
                first_meta = bridge.ctx.db.load_meta_json("economy_stacking_state")
                assert isinstance(first_meta, dict)
                self.assertEqual(first_meta["baseline"]["day_key"], "2026-11-29")
                first_ts = first_meta["baseline"]["recorded_ts"]
                clock[0] += 300.0
                bridge.handle_command({"command": "navigate", "action": "internalEconomy"})
                second_meta = bridge.ctx.db.load_meta_json("economy_stacking_state")
                assert isinstance(second_meta, dict)
                self.assertEqual(second_meta["baseline"]["recorded_ts"], first_ts)

                # 2. Passive eventLeft > 0 detection via internalEconomy, then >= 60s wait triggers 1 Hub check -> Outcome 2.
                clock[0] += 300.0
                bridge.handle_command({"command": "navigate", "action": "internalEconomy"})
                clock[0] += 70.0
                mono[0] += 120.0
                with mock.patch.object(bridge.plan_assembly, "plan_with_context", return_value=[]):
                    bridge.handle_command({"command": "tick_once", "dry_run": False})
                self.assertEqual(driver.econ_navs, 4)
                st_ev = bridge.ctx.db.load_meta_json("economy_stacking_state")
                assert isinstance(st_ev, dict)
                self.assertEqual(st_ev["last_result"]["outcome"], "2")
                self.assertEqual(st_ev["last_result"]["bucket"], "event")

                # 3. Space Pass multi-production reward claim creates a fresh active_detection immediately.
                clock[0] += 500.0
                act = PlannedAction(
                    priority="P2",
                    kind="SPACE_PASS_CLAIM",
                    planet_id=12476,
                    planet_coords="02:380:12",
                    target_name="2x multi production (12 h)",
                    reason="claim",
                )
                record_space_pass_claim_outcome(
                    bridge.ctx,
                    None,
                    ExecutionResult(
                        executed=True,
                        dry_run=False,
                        action=act,
                        message="Claimed: 2x multi production (12 h)",
                        validated=True,
                    ),
                    dry_run=False,
                    now_ts=clock[0],
                )
                st_sp = bridge.ctx.db.load_meta_json("economy_stacking_state")
                assert isinstance(st_sp, dict)
                self.assertEqual(st_sp["active_detection"]["source"], "space_pass")
                self.assertEqual(st_sp["active_detection"]["factor"], 2)
                self.assertFalse(st_sp["active_detection"]["completed"])
            finally:
                bridge.close()

        # Verify real captured Hub/GG HTMLs when available in coordinator scratch directory.
        hub_cap = Path(
            "/usr/local/google/home/vieiravitor/.gemini/jetski/brain/"
            "026d1b30-9575-4530-9d39-3a9b581bb0a6/scratch/econ_hub_0525.html"
        )
        gg_cap = Path(
            "/usr/local/google/home/vieiravitor/.gemini/jetski/brain/"
            "026d1b30-9575-4530-9d39-3a9b581bb0a6/scratch/econ_gg_0530.html"
        )
        if hub_cap.exists():
            hub_r = parse_economy_stacking_reading(hub_cap.read_text(encoding="utf-8"))
            assert hub_r is not None
            self.assertEqual(hub_r["planet_id"], 12476)
            self.assertEqual(hub_r["blast_furnace_pct"], 100)
            self.assertEqual(hub_r["total_production"]["pig_iron"], 873872)
        if gg_cap.exists():
            gg_r = parse_economy_stacking_reading(gg_cap.read_text(encoding="utf-8"))
            assert gg_r is not None
            self.assertEqual(gg_r["planet_id"], 12487)
            self.assertEqual(gg_r["blast_furnace_pct"], 0)

    def test_no_bonus_inventory_activation_controls_anywhere_in_stacking_check(self) -> None:
        for rel in (
            "backend/core/economy_stacking.py",
            "backend/parsing/_economy_stacking.py",
            "backend/runtime/bridge/_stacking_check.py",
        ):
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("enableProd", src)
            self.assertNotIn("enableAlienBonus", src)
            self.assertNotIn("setting-multi", src)
            tree = ast.parse(src, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute):
                    self.assertNotEqual(node.attr, "click")

    def test_ajax_wait_returns_not_confirmed_on_frozen_clock(self) -> None:
        tm_before = _tm_win_html(
            reward_text="you obtain: 962640 Spice (x3)", date_str="2026-11-29 13:55:00", charges=10
        )
        now_ts = datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc).timestamp()
        driver = _StackingDriver(tm_before=tm_before, tm_after=tm_before, econ_pages=[], freeze_probe=True)
        client = _StackingClient(driver, now_ts=now_ts)

        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("time.time", return_value=now_ts),
            mock.patch("time.monotonic", return_value=1000.0),
            mock.patch("time.sleep", return_value=None),
        ):
            cfg = Path(td) / "cfg.json"
            cfg.write_text(json.dumps({"planner_mode": "priority", "allow_transmitter": True}), encoding="utf-8")
            bridge = GameApiBridge(
                config_path=cfg,
                db_path=Path(td) / "sc_frozen.db",
                log_dir=None,
                client_factory=lambda _p: client,
                ensure_session_fn=lambda: None,
            )
            bridge.ctx.last_state = client._state
            bridge.ctx.last_state_ts = client._state.timestamp
            try:
                res = bridge.handle_command({"command": "activate_transmitter", "dry_run": False})
                self.assertFalse(res["executed"], res)
                self.assertIn("could not be confirmed", str(res["message"]).lower())
                # 1 pre-click probe + ceil(20.0 / 0.3) + 5 = 73 bounded probe calls despite frozen monotonic().
                self.assertEqual(driver.probe_calls, 73)
            finally:
                bridge.close()

    def test_first_reading_after_boot_and_timer_required_never_trigger_on_global_time(self) -> None:
        # globalTime=28 with prodLeft=null and eventLeft=null is NEVER an active boost, even if a table row exists.
        no_timer_html = _economy_html(
            multi_row=("+ Production bonus", "x1", 0, 0, 0, 0),
            prod_left=None,
            event_left=None,
            global_time=28,
        )
        no_timer_r = parse_economy_stacking_reading(no_timer_html)
        assert no_timer_r is not None
        self.assertEqual(no_timer_r["eco_overview"]["global_time"], 28)
        self.assertEqual(reading_active_bucket_and_factor(no_timer_r), (None, 1))

        # First reading after an API boot is always baseline-only (never records a boost start even with prod_left > 0).
        active_first_html = _economy_html(prod_left=3600, global_time=28)
        clock = [datetime(2026, 11, 29, 18, 58, 13, tzinfo=timezone.utc).timestamp()]
        mono = [100.0]
        driver = _StackingDriver(
            tm_before="", tm_after="", econ_pages=[active_first_html, no_timer_html, no_timer_html]
        )
        client = _StackingClient(driver, now_ts=clock[0])

        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("time.time", side_effect=lambda: clock[0]),
            mock.patch("time.monotonic", side_effect=lambda: mono[0]),
        ):
            cfg = Path(td) / "cfg.json"
            cfg.write_text(json.dumps({"planner_mode": "priority"}), encoding="utf-8")
            bridge = GameApiBridge(
                config_path=cfg,
                db_path=Path(td) / "sc_boot.db",
                log_dir=None,
                client_factory=lambda _p: client,
                ensure_session_fn=lambda: None,
            )
            bridge.ctx.last_state = client._state
            bridge.ctx.last_state_ts = clock[0]
            try:
                assert bridge.ctx.db is not None
                clock[0] += 61.0
                bridge.handle_command({"command": "navigate", "action": "internalEconomy"})
                bridge.handle_command({"command": "navigate", "action": "internalEconomy"})
                meta_st = bridge.ctx.db.load_meta_json("economy_stacking_state")
                assert isinstance(meta_st, dict)
                self.assertNotIn("active_detection", meta_st)
                self.assertIn("baseline", meta_st)

                clock[0] += 700.0
                mono[0] += 700.0
                with mock.patch.object(bridge.plan_assembly, "plan_with_context", return_value=[]):
                    bridge.handle_command({"command": "tick_once", "dry_run": False})
                ah = [a for a in bridge.ctx.db.get_recent_actions(limit=20) if a.get("kind") == "STACKING_CHECK"]
                self.assertEqual(ah, [])
                self.assertEqual(len(bridge.handle_command({"command": "notifications_list"})["items"]), 0)
            finally:
                bridge.close()

    def test_inconclusive_without_boost_day_is_info_stored_as_read_and_defers_boot_probation(self) -> None:
        base_html = _economy_html(prod_left=None, event_left=None, global_time=28)
        inconcl_html = _economy_html(prod_left=None, event_left=None, global_time=28)
        boot_ts = datetime(2026, 11, 29, 18, 58, 13, tzinfo=timezone.utc).timestamp()
        clock = [boot_ts]
        mono = [200.0]

        for boost_day, exp_sev, exp_status, exp_unread in (
            ("", "info", "read", 0),
            ("2026-12-16T14:00:00Z", "warning", "unread", 1),
        ):
            clock[0] = boot_ts
            mono[0] = 200.0
            driver = _StackingDriver(tm_before="", tm_after="", econ_pages=[base_html, inconcl_html])
            client = _StackingClient(driver, now_ts=boot_ts)
            with (
                tempfile.TemporaryDirectory() as td,
                mock.patch("time.time", side_effect=lambda: clock[0]),
                mock.patch("time.monotonic", side_effect=lambda: mono[0]),
            ):
                cfg = Path(td) / "cfg.json"
                cfg_data: dict[str, object] = {"planner_mode": "priority"}
                if boost_day:
                    cfg_data["boost_day_start_utc"] = boost_day
                cfg.write_text(json.dumps(cfg_data), encoding="utf-8")
                bridge = GameApiBridge(
                    config_path=cfg,
                    db_path=Path(td) / "sc_quiet.db",
                    log_dir=None,
                    client_factory=lambda _p: client,
                    ensure_session_fn=lambda: None,
                )
                bridge.ctx.last_state = client._state
                bridge.ctx.last_state_ts = boot_ts
                try:
                    assert bridge.ctx.db is not None
                    # Seed a stale passive detection from 61s earlier: must wait out boot probation first.
                    bridge.ctx.db.save_meta_json(
                        "economy_stacking_state",
                        {
                            "active_detection": {
                                "detection_id": f"2026-11-29:{int(boot_ts)}:normal",
                                "source": "eco_overview",
                                "bucket": "normal",
                                "started_ts": boot_ts - 61.0,
                                "detected_ts": boot_ts - 61.0,
                                "last_attempt_ts": 0.0,
                                "attempts": 0,
                                "completed": False,
                            }
                        },
                        ts=boot_ts - 61.0,
                    )
                    clock[0] = boot_ts + 90.0
                    mono[0] += 120.0
                    with mock.patch.object(bridge.plan_assembly, "plan_with_context", return_value=[]):
                        bridge.handle_command({"command": "tick_once", "dry_run": False})
                        self.assertEqual(driver.econ_navs, 0)

                        # After 10m boot probation ends, inconclusive check classifies & follows boost_day rule.
                        clock[0] = boot_ts + 620.0
                        mono[0] += 600.0
                        bridge.handle_command({"command": "tick_once", "dry_run": False})
                        self.assertEqual(driver.econ_navs, 1)

                    nl = bridge.handle_command({"command": "notifications_list"})
                    sc_notifs = [n for n in nl["items"] if n.get("category") == "stacking_check"]
                    self.assertEqual(len(sc_notifs), 1)
                    self.assertEqual(sc_notifs[0]["severity"], exp_sev)
                    self.assertEqual(sc_notifs[0]["status"], exp_status)
                    self.assertEqual(nl["unread_count"], exp_unread)
                    self.assertIn("prodLeft/eventLeft", sc_notifs[0]["message"])
                finally:
                    bridge.close()


if __name__ == "__main__":
    unittest.main()
