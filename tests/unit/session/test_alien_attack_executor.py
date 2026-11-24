"""Unit tests for `alien_scan` and `alien_attack` session executors."""

from __future__ import annotations

import json
import shutil
import subprocess

from backend.core.model import PlannedAction
from backend.core.page_purpose import PAGE_LEDGER
from backend.parsing.models import EnergyBalance, GameState, PlanetState, Resources
from backend.session.client import GameBrowserClient
from backend.session.client.frames import frame_matches_expected_action
from backend.session.executor import (
    ActionExecutor,
    execute_alien_attack_impl,
    execute_alien_scan_impl,
    format_alien_attack_spec,
    navi_has_alien_entry,
    read_live_origin_fleet_slot_status,
)
from backend.session.executor._alien_attack_helpers import READ_HOLE_STATE_JS, READ_PLAN_STATE_JS
from backend.session.executor._alien_probe import execute_alien_probe_impl
from backend.session.executor._protocols import ExecutorContext
from backend.session.limiter import PageViewLimiter
from tests.e2e.harness import FakeDriver, FakeSpaceInvasionServer


def _make_state() -> GameState:
    return GameState(
        timestamp=100.0,
        universe_id=1,
        user_id=1,
        nickname="tester",
        planets=(
            PlanetState(
                planet_id=101,
                name="Home",
                coords="02:380:12",
                planet_type="normal",
                temperature=15,
                fields_used=50,
                fields_max=250,
                resources=Resources(1000, 1000, 1000, 1000),
                storage=Resources(100_000, 100_000, 100_000, 100_000),
                energy=EnergyBalance(produced=500, used=200),
            ),
        ),
        active_planet_id=101,
    )


def _attack_action(*, galaxy: int = 2, system: int = 380, ships: dict[int, int] | None = None) -> PlannedAction:
    return PlannedAction(
        priority="P1",
        kind="ALIEN_ATTACK",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=None,
        target_name=format_alien_attack_spec(galaxy=galaxy, system=system, ships=ships),
        reason="Test alien_attack",
        executable_now=True,
    )


def _make_session(
    server: FakeSpaceInvasionServer,
) -> tuple[FakeDriver, GameBrowserClient, ExecutorContext]:
    driver = FakeDriver(server)
    limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=10_000)
    client = GameBrowserClient(driver, page_limiter=limiter)
    ctx = ExecutorContext(page_limiter=limiter, action_delay_range=(0.0, 0.0))
    return (driver, client, ctx)


def test_alien_scan_returns_assembled_stats_and_holes_under_alien_purpose() -> None:
    server = FakeSpaceInvasionServer()
    server.alien_fleet_assembled = True
    _, client, _ = _make_session(server)
    before = float(PAGE_LEDGER.snapshot()["by_purpose"].get("alien", 0.0))

    res = execute_alien_scan_impl(client)
    assert res["hole_count"] == 2
    alien = res["alien"]
    assert isinstance(alien, dict)
    assert alien["fleet_assembled"] is True
    assert alien["attacks_used"] == 0 and alien["attacks_max"] == 100
    assert alien["spice_limit"] == 500_000
    assert len(alien["assembled_ships"]) == 3
    holes = res["holes"]
    assert isinstance(holes, list)
    assert holes[0]["hole_id"] == 9001
    assert holes[1]["other_rewards"] == {"mentor_star": 13}
    assert float(PAGE_LEDGER.snapshot()["by_purpose"].get("alien", 0.0)) >= before + 2.0


def test_alien_attack_dry_and_eligibility_refusals() -> None:
    state = _make_state()
    server = FakeSpaceInvasionServer(account_points=5_000_000)
    _, client, ctx = _make_session(server)

    dry = ActionExecutor(dry_run=True, page_limiter=client.page_limiter, action_delay_range=(0.0, 0.0)).execute_action(
        client, state, _attack_action()
    )
    assert dry.executed is False
    assert dry.dry_run is True
    assert dry.validated is True
    assert dry.details is not None
    assert dry.details["invisible_attack"] is True
    assert dry.details["hole_level"] == 0
    assert dry.details["issue"] is True
    assert "hole_level=0" in dry.message and "issue=True" in dry.message
    assert server.launched_fleets == []

    # Level 1 black hole refused when si.getBlackHoleIssue() reports Attack zone mismatch (< 25M points).
    server.alien_holes[(2, 381)] = {
        "id": 9002,
        "g": 2,
        "s": 381,
        "l": 1,
        "att": False,
        "al": 2,
        "t": {"p": 200, "s": {}},
        "r": {"s": 1000, "e": 1, "o": {}},
    }
    lvl1_low = execute_alien_attack_impl(ctx, client, state, _attack_action(galaxy=2, system=381), dry_run=False)
    assert lvl1_low.executed is False and lvl1_low.validated is False
    assert "Attack zone mismatch" in lvl1_low.message
    assert "hole.l=1" in lvl1_low.message and "25000000" in lvl1_low.message

    # When si.getBlackHoleIssue() returns True, hole is accepted regardless of hole.l/points heuristic.
    orig_exec_fn = client.driver.execute_script
    client.driver.execute_script = lambda s, *a: (  # type: ignore[method-assign]
        {**dict(orig_exec_fn(s, *a)), "issue": True}
        if ("getBlackHoleIssue" in str(s) and "shipdata" in str(s) and isinstance(orig_exec_fn(s, *a), dict))
        else orig_exec_fn(s, *a)
    )
    try:
        lvl1_true = execute_alien_attack_impl(ctx, client, state, _attack_action(galaxy=2, system=381), dry_run=True)
    finally:
        client.driver.execute_script = orig_exec_fn  # type: ignore[method-assign]
    assert lvl1_true.validated is True
    assert lvl1_true.details is not None and lvl1_true.details["hole_level"] == 1
    assert "hole_level=1" in lvl1_true.message and "issue=True" in lvl1_true.message

    # Already attacked or zero attacks left refused cleanly.
    server.alien_holes[(2, 380)]["att"] = True
    att_refused = execute_alien_attack_impl(ctx, client, state, _attack_action(), dry_run=False)
    assert att_refused.executed is False and "getBlackHoleIssue" in att_refused.message


def test_alien_attack_live_hidden_and_unhidden_uses_native_clicks_only() -> None:
    state = _make_state()

    # Case A: ha.l > 0 -> #plan-hidden stays checked, native clicks only, fleet launches.
    server_vis = FakeSpaceInvasionServer(account_points=5_000_000)
    driver_vis, client_vis, _ = _make_session(server_vis)
    live_ok = ActionExecutor(
        dry_run=False, page_limiter=client_vis.page_limiter, action_delay_range=(0.0, 0.0)
    ).execute_action(client_vis, state, _attack_action())
    assert live_ok.executed is True
    assert live_ok.validated is True
    assert live_ok.action.target_id == 9001
    assert driver_vis.js_click_log == []
    assert any("clickBlackHole" in c for c in driver_vis.native_click_log)
    assert any("planBlackHoleAttack" in c for c in driver_vis.native_click_log)
    assert any("startPlanFlight" in c for c in driver_vis.native_click_log)
    assert len(server_vis.launched_fleets) == 1
    assert server_vis.launched_fleets[0]["hidden"] is True

    # Case B: ha.l == 0 -> #plan-hidden checked=False & si.planHiddenFlight=False; sticky checkbox aborts.
    server_noha = FakeSpaceInvasionServer(account_points=5_000_000)
    server_noha.alien_ha_left = 0
    _, client_noha, ctx_noha = _make_session(server_noha)
    res_noha = execute_alien_attack_impl(ctx_noha, client_noha, state, _attack_action(), dry_run=False)
    assert res_noha.executed is True
    assert server_noha.launched_fleets[0]["hidden"] is False

    # Case C: sticky #plan-hidden mismatch (box stays checked when ha.l == 0) aborts before startPlanFlight.
    server_stick = FakeSpaceInvasionServer(account_points=5_000_000)
    server_stick.alien_ha_left = 0
    server_stick.alien_force_hidden_checkbox_stick = True
    d_stick, c_stick, ctx_stick = _make_session(server_stick)
    orig_open_panel = d_stick._open_bh_plan_panel

    def _stale_checked_open_panel(frame: Any) -> None:
        orig_open_panel(frame)
        frame.window_vars["__siPlanHidden"] = True
        d_stick._render_bh_plan_start(frame)

    d_stick._open_bh_plan_panel = _stale_checked_open_panel  # type: ignore[method-assign]
    r_stick = execute_alien_attack_impl(ctx_stick, c_stick, state, _attack_action(), dry_run=False)
    assert r_stick.executed is False
    assert "#plan-hidden" in r_stick.message
    assert not any("startPlanFlight" in x for x in d_stick.native_click_log)


def test_alien_attack_aborts_on_planship_mismatch_flight_error_and_forbidden_button() -> None:
    state = _make_state()

    # 1) si.planShips read-back mismatch aborts before clicking start.
    s_mis = FakeSpaceInvasionServer()
    s_mis.alien_force_plan_ships_mismatch = {"4": 99}
    d_mis, c_mis, ctx_mis = _make_session(s_mis)
    r_mis = execute_alien_attack_impl(ctx_mis, c_mis, state, _attack_action(), dry_run=False)
    assert r_mis.executed is False and "planShips" in r_mis.message
    assert not any("startPlanFlight" in x for x in d_mis.native_click_log)

    # 2) si.lastAlienFlightError surfaces cleanly without retry.
    s_err = FakeSpaceInvasionServer()
    s_err.alien_flight_error = "Not enough deuterium on wave planet"
    d_err, c_err, ctx_err = _make_session(s_err)
    r_err = execute_alien_attack_impl(ctx_err, c_err, state, _attack_action(), dry_run=False)
    assert r_err.executed is False
    assert r_err.details is not None
    assert "Not enough deuterium" in str(r_err.details["last_alien_flight_error"])
    assert sum(1 for x in d_err.native_click_log if "startPlanFlight" in x) == 1

    # 3) Forbidden markers on start button are refused.
    for bad in ("urplasma", "pay", "extended", "explode", "startflight"):
        s_bad = FakeSpaceInvasionServer()
        s_bad.alien_forbidden_start_marker = bad
        d_bad, c_bad, ctx_bad = _make_session(s_bad)
        r_bad = execute_alien_attack_impl(ctx_bad, c_bad, state, _attack_action(), dry_run=False)
        assert r_bad.executed is False
        assert bad in r_bad.message.lower()
        assert not any("startPlanFlight" in x for x in d_bad.native_click_log)


def test_navi_has_alien_entry_and_normal_priority_scan_and_live_fleet_slot_read() -> None:
    server = FakeSpaceInvasionServer()
    server.alien_fleet_assembled = True
    _, client, ctx = _make_session(server)
    views_before = len(server.page_view_log)

    # No internalAlien link in F_Navi -> False, ZERO page views triggered!
    assert navi_has_alien_entry(client) is False
    assert len(server.page_view_log) == views_before

    # With internalAlien menu item in F_Navi -> True, still zero page views!
    navi_frame = client.driver._frames["F_Navi"]
    navi_frame.html = navi_frame.html.replace(
        "</body>",
        '<a href="indexInternal.es?action=internalAlien&sid=S1">Alien</a></body>',
    )
    from bs4 import BeautifulSoup

    navi_frame.soup = BeautifulSoup(navi_frame.html, "html.parser")
    assert navi_has_alien_entry(client) is True
    assert len(server.page_view_log) == views_before

    # Periodic scan accepts priority="normal" cleanly and logs under "alien".
    res = execute_alien_scan_impl(client, priority="normal")
    assert res["alien"]["fleet_assembled"] is True and res["hole_count"] == 2

    # Live origin fleet slot reader confirms matching planet coords and slot counts.
    state = _make_state()
    orig_render = server._render_fleet_step1_html
    server._render_fleet_step1_html = (  # type: ignore[method-assign]
        lambda ap, sq_amp: orig_render(ap, sq_amp).replace(
            "</body>",
            "<div>Fleet bases (available: 3, filled: 1) Only flights from here: [02:380:12]</div></body>",
        )
    )
    assert read_live_origin_fleet_slot_status(ctx, client, state, state.planets[0]) == (3, 1)

    # Mismatched planet coords in internalFleet rejects confirmation (returns None).
    server._render_fleet_step1_html = (  # type: ignore[method-assign]
        lambda ap, sq_amp: orig_render(ap, sq_amp).replace(
            "</body>",
            "<div>Fleet bases (available: 3, filled: 1) Only flights from here: [02:999:01]</div></body>",
        )
    )
    assert read_live_origin_fleet_slot_status(ctx, client, state, state.planets[0]) is None


def test_alien_attack_polls_up_to_8s_for_async_si_result_and_reports_raw_facts_on_missing(monkeypatch: object) -> None:
    import pytest

    mp = pytest.MonkeyPatch() if not hasattr(monkeypatch, "setattr") else monkeypatch  # type: ignore[arg-type]
    server = FakeSpaceInvasionServer()
    server.alien_fleet_assembled = True
    server.alien_holes[(2, 385)] = {
        "id": 727534,
        "g": 2,
        "s": 385,
        "l": 0,
        "att": False,
        "al": 3,
        "t": {"p": 28, "s": {}},
        "r": {"s": 6588, "e": 3, "o": {}},
    }
    _, client, ctx = _make_session(server)
    state = _make_state()
    action = PlannedAction(
        priority="P1",
        kind="ALIEN_ATTACK",
        planet_id=101,
        planet_coords="02:380:12",
        target_name=format_alien_attack_spec(galaxy=2, system=385),
        reason="Delayed si.result poll",
        executable_now=True,
    )

    fake_clock = [100.0]
    sleeps: list[float] = []
    mp.setattr("backend.session.executor._alien_attack._exec_monotonic", lambda: fake_clock[0])  # type: ignore[union-attr]

    def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        fake_clock[0] += float(sec)

    mp.setattr("backend.session.executor._alien_attack._exec_sleep", _fake_sleep)  # type: ignore[union-attr]

    # Case 1: poll 1 has stub si.result object WITHOUT .position; poll 2 has wrong system; poll 3 ready (NO extra page load).
    orig_exec_script = client.driver.execute_script
    hole_calls = [0]

    def _delayed_exec(script: str, *args: object) -> object:
        if "getBlackHoleIssue" in script and "shipdata" in script:
            hole_calls[0] += 1
            if hole_calls[0] == 1:
                return {
                    "ready": True,
                    "hasResult": True,
                    "hasPosition": False,
                    "hasStartTime": False,
                    "resultType": "object",
                    "resultKeys": [],
                    "holeType": "undefined",
                    "siHoleJson": "undefined",
                    "resultHoleJson": "undefined",
                    "siGalaxy": 2,
                    "siSun": 385,
                    "resultGalaxy": None,
                    "resultSun": None,
                    "holeContainerDisplayed": True,
                    "hasHole": False,
                    "hole": None,
                    "my": None,
                    "shipdata": None,
                    "issue": None,
                }
            if hole_calls[0] == 2:
                return {
                    "ready": True,
                    "hasResult": True,
                    "hasPosition": True,
                    "hasStartTime": True,
                    "resultType": "object",
                    "resultKeys": ["position", "planets", "my", "sun"],
                    "holeType": "boolean",
                    "siHoleJson": "false",
                    "resultHoleJson": "false",
                    "siGalaxy": 2,
                    "siSun": 380,
                    "resultGalaxy": 2,
                    "resultSun": 380,
                    "holeContainerDisplayed": False,
                    "hasHole": False,
                    "hole": None,
                    "my": None,
                    "shipdata": None,
                    "issue": None,
                }
        return orig_exec_script(script, *args)

    views_before = len(server.page_view_log)
    client.driver.execute_script = _delayed_exec  # type: ignore[method-assign]
    r_ok = execute_alien_attack_impl(ctx, client, state, action, dry_run=True)
    galaxy_views = [v for v in server.page_view_log[views_before:] if v.get("action") == "internalGalaxy"]
    assert len(galaxy_views) == 1
    assert hole_calls[0] == 3
    assert sleeps == [0.25, 0.25]
    assert r_ok.validated is True
    assert r_ok.details is not None and r_ok.details["expected_rewards"] == {"spice": 6588, "emblems": 3, "other": {}}

    # Case 2: if si.hole stays missing after 8s, returns raw si diagnostics in response & message.
    fake_clock[0] = 200.0
    sleeps.clear()
    timeout_calls = [0]

    def _missing_after_wait(script: str, *args: object) -> object:
        if "getBlackHoleIssue" in script and "shipdata" in script:
            timeout_calls[0] += 1
            return {
                "ready": False,
                "hasResult": True,
                "hasPosition": False,
                "hasStartTime": False,
                "resultType": "object",
                "resultKeys": ["b", "sun"],
                "holeType": "boolean",
                "siHoleJson": "false",
                "resultHoleJson": '{"id": 9003}',
                "siGalaxy": 2,
                "siSun": 385,
                "resultGalaxy": None,
                "resultSun": None,
                "holeContainerDisplayed": True,
                "hasHole": False,
                "hole": None,
                "my": None,
                "shipdata": None,
                "issue": None,
            }
        return orig_exec_script(script, *args)

    client.driver.execute_script = _missing_after_wait  # type: ignore[method-assign]
    r_miss = execute_alien_attack_impl(ctx, client, state, action, dry_run=True)
    assert r_miss.validated is False
    assert r_miss.executed is False
    assert r_miss.details is not None
    assert r_miss.details["si_galaxy"] == 2 and r_miss.details["si_sun"] == 385
    assert r_miss.details["result_type"] == "object"
    assert r_miss.details["has_position"] is False
    assert r_miss.details["has_start_time"] is False
    assert r_miss.details["result_keys"] == ["b", "sun"]
    assert r_miss.details["hole_type"] == "boolean"
    assert r_miss.details["si_hole_json"] == "false"
    assert r_miss.details["result_hole_json"] == '{"id": 9003}'
    assert r_miss.details["hole_container_displayed"] is True
    assert int(r_miss.details["polls"]) == timeout_calls[0] > 1
    assert (
        "si.galaxy=2" in r_miss.message
        and "hole_type='boolean'" in r_miss.message
        and "result_keys=['b', 'sun']" in r_miss.message
    )


def test_alien_attack_js_plain_converts_php_array_with_named_keys() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None
    js_harness = f"""
const runHole = new Function({json.dumps(READ_HOLE_STATE_JS)});
const runPlan = new Function({json.dumps(READ_PLAN_STATE_JS)});
function makePhpArr(props) {{
  const a = [];
  for (const [k, v] of Object.entries(props)) a[k] = v;
  return a;
}}
const shipReq = makePhpArr({{ '5': makePhpArr({{ a: 126 }}) }});
const holeTarget = makePhpArr({{ p: 72, s: shipReq }});
const holeReward = makePhpArr({{ s: 100000, e: 5, a: 13 }});
const holeArr = makePhpArr({{ l: 0, t: holeTarget, al: 3, att: false, distance: 2, up: 1200, r: holeReward }});
const planMap = makePhpArr({{ '5': 150, '13': 10 }});
const myArr = makePhpArr({{ points: 18450, ships: makePhpArr({{ plan: planMap }}) }});
const shipdataArr = makePhpArr({{ '5': makePhpArr({{ damage: 90, capacity: 500 }}) }});
const planShipsArr = makePhpArr({{ '5': 126 }});
globalThis.document = {{ getElementById: () => null }};
globalThis.window = {{}};
globalThis.si = {{
  galaxy: 2,
  sun: 380,
  startTime: 1700000000000,
  _getStatus: false,
  hole: holeArr,
  shipdata: shipdataArr,
  planShips: planShipsArr,
  planHiddenFlight: true,
  result: {{ position: {{ galaxy: 2, system: 380 }}, my: myArr, hole: holeArr }},
  getBlackHoleIssue: () => true,
}};
const rawJson = JSON.stringify(holeArr);
const holeRes = runHole(2, 380);
const planRes = runPlan();
globalThis.si.hole = [];
globalThis.si.result.hole = [];
const emptyRes = runHole(2, 380);
console.log(JSON.stringify({{ rawJson, holeRes, planRes, emptyRes }}));
"""
    proc = subprocess.run([node_bin, "-e", js_harness], capture_output=True, text=True, check=True)
    out = json.loads(proc.stdout)
    assert out["rawJson"] == "[]"
    hr = out["holeRes"]
    assert hr["ready"] is True
    assert hr["hasHole"] is True
    assert hr["holeKeys"] == ["al", "att", "distance", "l", "r", "t", "up"]
    assert hr["hole"]["t"]["s"]["5"]["a"] == 126
    assert hr["my"]["ships"]["plan"]["5"] == 150
    assert hr["shipdata"]["5"]["damage"] == 90
    assert '"t":{"p":72' in hr["siHoleJson"]
    assert out["planRes"] == {"planShips": {"5": 126}, "planHiddenFlight": True}
    er = out["emptyRes"]
    assert er["ready"] is True and er["hasHole"] is False and er["hole"] is None and er["holeKeys"] == []


def test_alien_attack_accepts_plain_dict_snapshot_and_handles_empty_list_or_false_target() -> None:
    state = _make_state()
    server = FakeSpaceInvasionServer(account_points=5_000_000)
    _, client, ctx = _make_session(server)
    orig_exec = client.driver.execute_script

    # Case 1: legacy/raw Selenium empty list [] -> reported as missing hole with hole_keys == [].
    client.driver.execute_script = lambda s, *a: (  # type: ignore[method-assign]
        {
            "ready": True,
            "hasResult": True,
            "hasPosition": True,
            "hasStartTime": True,
            "resultType": "object",
            "resultKeys": ["position", "my", "hole"],
            "holeType": "object",
            "holeKeys": [],
            "siHoleJson": "[]",
            "resultHoleJson": "[]",
            "siGalaxy": 2,
            "siSun": 380,
            "resultGalaxy": 2,
            "resultSun": 380,
            "holeContainerDisplayed": True,
            "hasHole": True,
            "hole": [],
            "my": None,
            "shipdata": None,
            "issue": "",
        }
        if ("getBlackHoleIssue" in str(s) and "shipdata" in str(s))
        else orig_exec(s, *a)
    )
    r_empty = execute_alien_attack_impl(ctx, client, state, _attack_action(), dry_run=True)
    assert r_empty.validated is False
    assert r_empty.details is not None and r_empty.details["hole_keys"] == []
    assert "hole_keys=[]" in r_empty.message

    # Case 2: nested plain() dict with string ship keys ("5", "13") and live numeric-string shipdata.
    client.driver.execute_script = lambda s, *a: (  # type: ignore[method-assign]
        {
            "ready": True,
            "hasResult": True,
            "hasPosition": True,
            "hasStartTime": True,
            "resultType": "object",
            "resultKeys": ["position", "my", "hole"],
            "holeType": "object",
            "holeKeys": ["al", "att", "distance", "l", "r", "t", "up"],
            "siHoleJson": '{"l":1}',
            "resultHoleJson": '{"l":1}',
            "siGalaxy": 2,
            "siSun": 380,
            "resultGalaxy": 2,
            "resultSun": 380,
            "holeContainerDisplayed": True,
            "hasHole": True,
            "hole": {
                "l": 1,
                "al": 3,
                "att": False,
                "distance": 2,
                "up": 1000,
                "t": {"p": 400, "s": {"5": {"a": 126}}},
                "r": {"s": 100000, "e": 20},
            },
            "my": {"points": 18450, "ships": {"plan": {"5": 150, "13": 10}}, "alien": {"ha": {"l": 2, "m": 2}}},
            "shipdata": {"5": {"damage": "90", "capacity": "500"}},
            "issue": True,
        }
        if ("getBlackHoleIssue" in str(s) and "shipdata" in str(s))
        else orig_exec(s, *a)
    )
    r_plain = execute_alien_attack_impl(ctx, client, state, _attack_action(), dry_run=True)
    assert r_plain.validated is True
    assert r_plain.details is not None
    assert r_plain.details["hole_keys"] == ["al", "att", "distance", "l", "r", "t", "up"]
    assert r_plain.details["planned_ships"] == {"5": 126}

    # Case 3: hole.t === false (issue == "") refuses cleanly with explicit message & hole_level.
    client.driver.execute_script = lambda s, *a: (  # type: ignore[method-assign]
        {
            "ready": True,
            "hasResult": True,
            "hasPosition": True,
            "hasStartTime": True,
            "resultType": "object",
            "resultKeys": ["position", "my", "hole"],
            "holeType": "object",
            "holeKeys": ["al", "att", "l", "r", "t"],
            "siGalaxy": 2,
            "siSun": 380,
            "resultGalaxy": 2,
            "resultSun": 380,
            "holeContainerDisplayed": True,
            "hasHole": True,
            "hole": {"l": 1, "al": 3, "att": False, "t": False, "r": {"s": 0, "e": 0}},
            "my": {"points": 18450, "ships": {"plan": {"5": 150}}},
            "shipdata": {"5": {"damage": 90, "capacity": 500}},
            "issue": "",
        }
        if ("getBlackHoleIssue" in str(s) and "shipdata" in str(s))
        else orig_exec(s, *a)
    )
    r_no_t = execute_alien_attack_impl(ctx, client, state, _attack_action(), dry_run=True)
    client.driver.execute_script = orig_exec  # type: ignore[method-assign]
    assert r_no_t.validated is False and r_no_t.executed is False
    assert r_no_t.details is not None and r_no_t.details["hole_level"] == 1
    assert "hole has no target data (t === false)" in r_no_t.message


def test_frame_matches_expected_action_exact_boundary() -> None:
    base = "https://uni31.bitmeup.com/indexInternal.es"
    assert frame_matches_expected_action("internalAlien", f"{base}?action=internalAlien&sid=ABC") is True
    assert frame_matches_expected_action("internalAlien", f"{base}?action=internalAlien") is True
    assert frame_matches_expected_action("internalAlien", f"{base}?action=internalAlienScan&sid=ABC") is False
    assert frame_matches_expected_action("internalAlien", f"{base}?action=internalAlienShop&sid=ABC") is False
    assert frame_matches_expected_action("internalAlien", f"{base}?action=internalAlienBossRanking&sid=ABC") is False
    assert frame_matches_expected_action("internalSendFleet", f"{base}?action=fleetErr.show&sid=ABC") is True
    assert frame_matches_expected_action("internalTransmitter", f"{base}?sid=ABC", '<form id="tm.form"></form>') is True


def test_alien_probe_unassembled_empty_plan_verdicts() -> None:
    state = _make_state()
    server = FakeSpaceInvasionServer(account_points=252_727)
    _, client, ctx = _make_session(server)
    probe_act = PlannedAction(
        priority="P2",
        kind="ALIEN_PROBE",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=9001,
        target_name="g=2,s=380",
        reason="Probe l1",
        executable_now=True,
    )
    orig_exec = client.driver.execute_script

    # Unassembled wave fleet (empty ships.plan) + incorrect attack zone -> verdict blocked_zone without launch.
    client.driver.execute_script = lambda s, *a: (  # type: ignore[method-assign]
        {
            "ready": True,
            "hasResult": True,
            "hasPosition": True,
            "hasStartTime": True,
            "resultType": "object",
            "resultKeys": ["position", "my", "hole"],
            "holeType": "object",
            "holeKeys": ["l", "t", "r"],
            "siHoleJson": '{"l":1}',
            "resultHoleJson": '{"l":1}',
            "siGalaxy": 2,
            "siSun": 380,
            "resultGalaxy": 2,
            "resultSun": 380,
            "holeContainerDisplayed": True,
            "hasHole": True,
            "hole": {"id": 9001, "l": 1, "t": {"p": 500, "s": {}}, "r": {"s": 1000, "e": 5}},
            "my": {"points": 252_727, "ships": {"plan": {}}},
            "issue": "incorrect attack zone!",
        }
        if "getBlackHoleIssue" in str(s)
        else orig_exec(s, *a)
    )
    r_zone = execute_alien_probe_impl(ctx, client, state, probe_act)
    assert r_zone.validated is True and r_zone.executed is False
    assert r_zone.details is not None and r_zone.details["verdict"] == "blocked_zone"
    assert r_zone.details["hole_level"] == 1
    assert server.launched_fleets == []

    # Zone passed + missing fleet/attackpower issue -> verdict ok!
    client.driver.execute_script = lambda s, *a: (  # type: ignore[method-assign]
        {
            "ready": True,
            "hasResult": True,
            "hasPosition": True,
            "hasStartTime": True,
            "resultType": "object",
            "resultKeys": ["position", "my", "hole"],
            "holeType": "object",
            "holeKeys": ["l", "t", "r"],
            "siHoleJson": '{"l":1}',
            "resultHoleJson": '{"l":1}',
            "siGalaxy": 2,
            "siSun": 380,
            "resultGalaxy": 2,
            "resultSun": 380,
            "holeContainerDisplayed": True,
            "hasHole": True,
            "hole": {"id": 9001, "l": 1, "t": {"p": 500, "s": {}}, "r": {"s": 1000, "e": 5}},
            "my": {"points": 252_727, "ships": {"plan": {}}},
            "issue": "Your fleet has not been setted up!",
        }
        if "getBlackHoleIssue" in str(s)
        else orig_exec(s, *a)
    )
    r_ok = execute_alien_probe_impl(ctx, client, state, probe_act)
    client.driver.execute_script = orig_exec  # type: ignore[method-assign]
    assert r_ok.validated is True and r_ok.executed is False
    assert r_ok.details is not None and r_ok.details["verdict"] == "ok"
