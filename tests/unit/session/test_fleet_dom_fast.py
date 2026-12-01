"""Hermetic unit tests for `fleet-dom-fast` (#1923): batched JS Step 1/2 fills, readback, and fallback."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

import pytest
from selenium.common.exceptions import WebDriverException

from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.session.client import GameBrowserClient
from backend.session.executor import ActionExecutor
from backend.session.limiter import PageViewLimiter
from tests.e2e.harness import FakeDriver, FakeSpaceInvasionServer


def _make_state() -> GameState:
    p1 = PlanetState(
        planet_id=12476,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=25,
        fields_used=40,
        fields_max=250,
        resources=Resources(400_000, 300_000, 200_000, 150_000),
        storage=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000),
        energy=EnergyBalance(500, 120),
        buildings={"b1": 10, "b10": 6},
        ships={"s1": 30, "s2": 20, "s3": 40, "s4": 15, "s7": 8, "s8": 2, "s10": 10, "s11": 25},
    )
    p2 = PlanetState(
        planet_id=12477,
        name="ColonyA",
        coords="02:381:07",
        planet_type="normal",
        temperature=20,
        fields_used=20,
        fields_max=220,
        resources=Resources(100_000, 100_000, 100_000, 100_000),
        storage=Resources(1_000_000, 1_000_000, 1_000_000, 1_000_000),
        energy=EnergyBalance(400, 100),
        buildings={"b1": 6, "b10": 4},
        ships={"s1": 10},
    )
    return GameState(31, 103603, "tester", 1_796_000_000.0, (p1, p2), active_planet_id=12476)


def _make_harness(
    *,
    action_delay: float = 0.25,
    speed_select: bool = True,
) -> tuple[FakeSpaceInvasionServer, FakeDriver, GameBrowserClient, ActionExecutor, list[float], dict[str, int]]:
    planets = {
        12476: {
            "planet_id": 12476,
            "name": "Hub",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 25,
            "fields_max": 250,
            "resources": [400_000, 300_000, 200_000, 150_000],
            "storage": [2_000_000, 2_000_000, 2_000_000, 2_000_000],
            "energy": {"produced": 500, "used": 120},
            "buildings": {"b1": 10, "b10": 6},
            "ships": {"s1": 30, "s2": 20, "s3": 40, "s4": 15, "s7": 8, "s8": 2, "s10": 10, "s11": 25},
            "defense": {},
            "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100, "resource5": 100},
            "building_queue": [],
        },
        12477: {
            "planet_id": 12477,
            "name": "ColonyA",
            "coords": "02:381:07",
            "planet_type": "normal",
            "temperature": 20,
            "fields_max": 220,
            "resources": [100_000, 100_000, 100_000, 100_000],
            "storage": [1_000_000, 1_000_000, 1_000_000, 1_000_000],
            "energy": {"produced": 400, "used": 100},
            "buildings": {"b1": 6, "b10": 4},
            "ships": {"s1": 10},
            "defense": {},
            "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100, "resource5": 100},
            "building_queue": [],
        },
    }
    srv = FakeSpaceInvasionServer(
        planets=planets,
        active_planet_id=12476,
        sid_mode="prefixed",
        fleet_form_dialect="standard",
    )
    srv.fleet_step2_speed_select = speed_select
    drv = FakeDriver(srv)
    counts: dict[str, int] = {"find_element": 0, "find_elements": 0, "execute_script": 0}
    orig_fe = drv.find_element
    orig_fes = drv.find_elements
    orig_js = drv.execute_script

    def _fe(by: object, val: object) -> object:
        counts["find_element"] += 1
        return orig_fe(by, val)

    def _fes(by: object, val: object) -> object:
        counts["find_elements"] += 1
        return orig_fes(by, val)

    def _js(script: str, *args: object) -> object:
        counts["execute_script"] += 1
        return orig_js(script, *args)

    drv.find_element = _fe  # type: ignore[method-assign]
    drv.find_elements = _fes  # type: ignore[method-assign]
    drv.execute_script = _js  # type: ignore[method-assign]

    sleeps: list[float] = []
    lim = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=240, reserved_interactive_views=12)
    client = GameBrowserClient(drv, page_limiter=lim, min_nav_delay=(0.0, 0.0), timeout=1.0)
    ex = ActionExecutor(
        dry_run=False,
        action_delay_range=(action_delay, action_delay),
        allow_transport=True,
        allow_raids=True,
        allow_fleetsave=True,
        allow_colonize=True,
        sleeper=lambda s: sleeps.append(round(float(s), 3)),
    )
    return srv, drv, client, ex, sleeps, counts


def test_normal_fleet_dispatches_batch_js_preserve_pacing_and_skip_015_sleep() -> None:
    """TRANSPORT/ATTACK/RECYCLE/SPY/STATION use batched JS fill + readback while keeping action_delay_range pacing."""
    srv, _drv, client, ex, sleeps, counts = _make_harness(action_delay=0.25)
    js_tags: list[str] = []

    def _rec_hook(tag: str, _spec: object, _frame: object, out: dict[str, object] | None) -> dict[str, object] | None:
        js_tags.append(tag)
        return out

    srv.p0_fast_batch_js_hook = _rec_hook
    orig_render = srv._render_frame_inner

    def _with_station_radio(fid: str, url: str, form_data: dict[str, str] | None = None) -> tuple[str, str]:
        u, body = orig_render(fid, url, form_data=form_data)
        if fid == "F_Hauptframe" and "action=internalSendFleet" in u and "step=launch" not in u:
            body = body.replace(
                "Escape flight</label>",
                'Escape flight</label><label><input type="radio" name="mission" value="4" id="mission_4"/> Station</label>',
                1,
            )
        return u, body

    srv._render_frame_inner = _with_station_radio  # type: ignore[method-assign]
    state = _make_state()

    cases = (
        (
            PlannedAction(
                priority="P2",
                kind="TRANSPORT",
                planet_id=12476,
                planet_coords="02:380:12",
                target_id=12477,
                target_name="Transport -> 02:381:07 (ColonyA)",
                cost=Resources(pig_iron=12_000, metal=8_000, kryptonite=5_000, spice=2_000),
                reason="Full 4-resource transport",
                executable_now=True,
            ),
            {"mission": "3", "cargo": {"pig_iron": 12_000, "metal": 8_000, "kryptonite": 5_000, "spice": 2_000}},
        ),
        (
            PlannedAction(
                priority="P2",
                kind="ATTACK",
                planet_id=12476,
                planet_coords="02:380:12",
                target_name="02:382:04 (InactiveTarget)",
                reason="Multi-hull raid [10x s3, 5x s4, 3x s7, 4x s1]",
                executable_now=True,
            ),
            {"mission": "1", "min_hulls": 4},
        ),
        (
            PlannedAction(
                priority="P2",
                kind="RECYCLE",
                planet_id=12476,
                planet_coords="02:380:12",
                target_name="Rubble -> 02:383:05 [6x s11]",
                reason="Harvest debris [6x s11]",
                executable_now=True,
            ),
            {"mission": "2", "ships_key": "s11"},
        ),
        (
            PlannedAction(
                priority="P2",
                kind="SPY",
                planet_id=12476,
                planet_coords="02:380:12",
                target_name="02:384:09 [A] (AstroTarget)",
                reason="Spy asteroid target",
                executable_now=True,
            ),
            {"mission": "6", "ships_key": "s10"},
        ),
        (
            PlannedAction(
                priority="P2",
                kind="STATION",
                planet_id=12476,
                planet_coords="02:380:12",
                target_id=12477,
                target_name="Station -> 02:381:07 (ColonyA) [5x s1, 4x s2]",
                reason="Station ships [5x s1, 4x s2]",
                executable_now=True,
            ),
            {"mission": "4", "min_hulls": 2},
        ),
    )

    for act, expected in cases:
        js_tags.clear()
        sleeps.clear()
        for k in counts:
            counts[k] = 0
        res = ex.execute_action(client, state, act, active_planet_confirmed=True)
        assert res.executed is True, f"{act.kind}: {res.message}"
        assert js_tags == [
            "__SI_P0_STEP1_FILL__",
            "__SI_P0_STEP1_READBACK__",
            "__SI_P0_STEP2_FILL__",
            "__SI_P0_STEP2_READBACK__",
        ], f"{act.kind}: unexpected tags {js_tags}"
        assert 0.25 in sleeps, f"{act.kind}: non-P0 action_delay_range must stay intact"
        assert 0.15 not in sleeps, f"{act.kind}: arbitrary 0.15s cargo sleep must be skipped"
        launched = srv.launched_fleets[-1]
        assert launched["mission"] == expected["mission"]
        if "cargo" in expected:
            assert launched["cargo"] == expected["cargo"]
        if "min_hulls" in expected:
            assert len(launched["ships"]) >= int(expected["min_hulls"])  # type: ignore[arg-type]
        if "ships_key" in expected:
            assert int(launched["ships"].get(str(expected["ships_key"]), 0)) >= 1
        # Zero per-input native find_elements scans during Step 1/Step 2 fill.
        assert counts["find_elements"] <= 2


def test_colonize_rk_keeps_native_click_visible_element_and_skips_015_sleep() -> None:
    """`COLONIZE-RK` keeps ordinary native radio click (`click_visible_element`) and `require_visible` cargo fill."""
    srv, drv, client, ex, sleeps, _counts = _make_harness(action_delay=0.25)
    srv.colonize_step2_override_html = (
        "<html><body>"
        '<form id="fleet" name="fleet" action="indexInternal.es?action=internalSendFleetFinish{sq_amp}" method="POST">'
        "<table>"
        '<tr><td><input name="todo" onclick="javascript:goFleet(this.value)" type="radio" value="COLONIZE"/></td><td>Colonization</td></tr>'
        '<tr><td><input name="todo" onclick="javascript:goFleet(this.value)" type="radio" value="COLONIZE-RK"/></td><td>Raid-Colony</td></tr>'
        "</table>"
        '<input type="text" name="roheisen" style="display:none" value="0"/>'
        '<input id="fleet_roh" name="fleet_roh" type="text" value="0"/>'
        '<input id="fleet_met" name="fleet_met" type="text" value="0"/>'
        '<input id="fleet_kry" name="fleet_kry" type="text" value="0"/>'
        '<input id="fleet_spi" name="fleet_spi" type="text" value="0"/>'
        '<input class="fleet-start-button" id="goButton" onclick="startFleet()" type="button" value="LAUNCH"/>'
        "</form></body></html>"
    )
    js_tags: list[str] = []

    def _rec_hook(tag: str, _spec: object, _frame: object, out: dict[str, object] | None) -> dict[str, object] | None:
        js_tags.append(tag)
        return out

    srv.p0_fast_batch_js_hook = _rec_hook
    state = _make_state()
    act_rk = PlannedAction(
        priority="P2",
        kind="COLONIZE",
        planet_id=12476,
        planet_coords="02:380:12",
        target_name="Raid-Colony -> 02:385:08 [RK]",
        cost=Resources(pig_iron=10_000, metal=40_000, kryptonite=20_000, spice=5_000),
        reason="Raid colony launch [raid-colony] [ships: 1x s8, 5x s3]",
        executable_now=True,
    )
    res = ex.execute_action(client, state, act_rk, active_planet_confirmed=True)
    assert res.executed is True, res.message
    assert srv.launched_fleets[-1]["mission"] == "COLONIZE-RK"
    assert srv.launched_fleets[-1]["cargo"] == {
        "pig_iron": 10_000,
        "metal": 40_000,
        "kryptonite": 20_000,
        "spice": 5_000,
    }
    # Step 1 uses batched JS, while Step 2 stays strictly native (click_visible_element + require_visible).
    assert js_tags == ["__SI_P0_STEP1_FILL__", "__SI_P0_STEP1_READBACK__"]
    assert "javascript:goFleet(this.value)" in drv.native_click_log
    assert "javascript:goFleet(this.value)" not in drv.js_click_log
    assert 0.25 in sleeps
    assert 0.15 not in sleeps


def test_non_p0_batch_fallback_on_error_and_webdriver_exception() -> None:
    """JS failure or `WebDriverException` during Step 1/2 batch falls back natively and completes dispatch."""
    srv, drv, client, ex, _sleeps, _counts = _make_harness(action_delay=0.0)
    state = _make_state()
    act_tr = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=12476,
        planet_coords="02:380:12",
        target_id=12477,
        target_name="Transport -> 02:381:07 (ColonyA)",
        cost=Resources(pig_iron=9_000, metal=4_000),
        reason="Fallback transport test",
        executable_now=True,
    )

    # 1. Batch JS returns {ok: false} -> falls back cleanly to native WebDriver
    def _fail_hook(tag: str, _spec: object, _frame: object, out: dict[str, object] | None) -> dict[str, object] | None:
        if tag in ("__SI_P0_STEP1_FILL__", "__SI_P0_STEP2_FILL__"):
            return {"ok": False, "reason": "simulated_error"}
        return out

    srv.p0_fast_batch_js_hook = _fail_hook
    res1 = ex.execute_action(client, state, act_tr, active_planet_confirmed=True)
    assert res1.executed is True, res1.message
    assert srv.launched_fleets[-1]["cargo"] == {"pig_iron": 9_000, "metal": 4_000, "kryptonite": 0, "spice": 0}

    # 2. execute_script raises WebDriverException on batch markers -> falls back cleanly
    srv.p0_fast_batch_js_hook = None
    orig_js = drv.execute_script

    def _raise_on_batch(script: str, *args: object) -> object:
        if "__SI_P0_STEP1_FILL__" in script or "__SI_P0_STEP2_FILL__" in script:
            raise WebDriverException("simulated js error")
        return orig_js(script, *args)

    drv.execute_script = _raise_on_batch  # type: ignore[method-assign]
    res2 = ex.execute_action(client, state, act_tr, active_planet_confirmed=True)
    assert res2.executed is True, res2.message
    assert srv.launched_fleets[-1]["cargo"] == {"pig_iron": 9_000, "metal": 4_000, "kryptonite": 0, "spice": 0}


@pytest.mark.parametrize("tamper", ["step1_target", "step2_radio", "step2_cargo"])
def test_non_p0_readback_mismatch_aborts_without_launching(tamper: str) -> None:
    """Tampered Step 1/2 readback on non-P0 dispatches aborts cleanly without launching any fleet."""
    srv, _drv, client, ex, _sleeps, _counts = _make_harness(action_delay=0.0)
    state = _make_state()

    def _tamper_hook(
        tag: str, _spec: object, _frame: object, out: dict[str, object] | None
    ) -> dict[str, object] | None:
        if not isinstance(out, Mapping):
            return out
        d = dict(out)
        if tamper == "step1_target" and tag == "__SI_P0_STEP1_READBACK__":
            tgts = dict(d.get("targets") or {})  # type: ignore[call-overload]
            tgts["pla"] = "99"
            d["targets"] = tgts
        elif tamper == "step2_radio" and tag == "__SI_P0_STEP2_READBACK__":
            d["radio_checked"] = False
        elif tamper == "step2_cargo" and tag == "__SI_P0_STEP2_READBACK__":
            d["cargo"] = {"pig_iron": "1"}
        return d

    srv.p0_fast_batch_js_hook = _tamper_hook
    act = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=12476,
        planet_coords="02:380:12",
        target_id=12477,
        target_name="Transport -> 02:381:07 (ColonyA)",
        cost=Resources(pig_iron=15_000),
        reason="Readback tamper check",
        executable_now=True,
    )
    res = ex.execute_action(client, state, act, active_planet_confirmed=True)
    assert res.executed is False
    assert "readback" in res.message.lower()
    assert srv.launched_fleets == []


def test_recycle_rubblefield_checkbox_and_prefilled_zero_cargo_cleared() -> None:
    """RECYCLE handles Step 1 `rubblefield` checkbox cleanly; TRANSPORT clears pre-filled non-zero 0-desired cargo."""
    srv, _drv, client, ex, _sleeps, _counts = _make_harness(action_delay=0.0)
    orig_render = srv._render_frame_inner

    def _with_rubble_and_prefilled(fid: str, url: str, form_data: dict[str, str] | None = None) -> tuple[str, str]:
        u, body = orig_render(fid, url, form_data=form_data)
        if fid == "F_Hauptframe" and "action=internalFleet" in u and "internalSendFleet" not in u:
            body = body.replace(
                '<input type="submit"',
                '<input type="checkbox" name="rubblefield" value="1"/><input type="submit"',
                1,
            )
        elif fid == "F_Hauptframe" and "action=internalSendFleet" in u and "step=launch" not in u:
            body = body.replace('name="metall" value="0"', 'name="metall" value="777"')
        return u, body

    srv._render_frame_inner = _with_rubble_and_prefilled  # type: ignore[method-assign]
    state = _make_state()

    # 1. RECYCLE sees `rubblefield` checkbox; FakeDriver stub lacks `rubble_is_checkbox` -> clean fallback & check!
    rec_act = PlannedAction(
        priority="P2",
        kind="RECYCLE",
        planet_id=12476,
        planet_coords="02:380:12",
        target_name="Rubble -> 02:383:05",
        reason="Harvest [ships: 5x s11]",
        executable_now=True,
    )
    res_rec = ex.execute_action(client, state, rec_act, active_planet_confirmed=True)
    assert res_rec.executed is True, res_rec.message
    assert srv.launched_fleets[-1]["mission"] == "2"

    # 2. TRANSPORT wants pig_iron=10k, metal=0 while HTML pre-fills metall="777" -> batched JS clears metall to "0"!
    tr_act = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=12476,
        planet_coords="02:380:12",
        target_id=12477,
        target_name="Transport -> 02:381:07 (ColonyA)",
        cost=Resources(pig_iron=10_000),
        reason="Clear pre-filled metal",
        executable_now=True,
    )
    res_tr = ex.execute_action(client, replace(state, active_planet_id=12476), tr_act, active_planet_confirmed=True)
    assert res_tr.executed is True, res_tr.message
    assert srv.launched_fleets[-1]["cargo"] == {"pig_iron": 10_000, "metal": 0, "kryptonite": 0, "spice": 0}

    # 3. RECYCLE readback reports rubblefield checkbox still unchecked -> aborts without launching.
    def _unchecked_rubble(
        tag: str, _spec: object, _frame: object, out: dict[str, object] | None
    ) -> dict[str, object] | None:
        if tag == "__SI_P0_STEP1_READBACK__" and isinstance(out, Mapping):
            return {**out, "rubble_is_checkbox": True, "rubble": False}
        return out

    srv.p0_fast_batch_js_hook = _unchecked_rubble
    before_n = len(srv.launched_fleets)
    res_rb_abort = ex.execute_action(client, state, rec_act, active_planet_confirmed=True)
    assert res_rb_abort.executed is False
    assert "readback" in res_rb_abort.message.lower()
    assert len(srv.launched_fleets) == before_n


def test_colonize_non_rk_skips_hidden_cargo_and_checks_visibility_in_batch() -> None:
    """Non-RK COLONIZE filters inline-hidden inputs in batch spec and falls back cleanly if visibility is unconfirmed."""
    srv, _drv, client, ex, _sleeps, _counts = _make_harness(action_delay=0.0)
    srv.colonize_step2_override_html = (
        "<html><body>"
        '<form id="fleet" name="fleet" action="indexInternal.es?action=internalSendFleetFinish{sq_amp}" method="POST">'
        '<input type="radio" name="todo" value="COLONIZE"/> Colonization'
        '<input type="text" name="roheisen" style="display:none" value="0"/>'
        '<input id="fleet_roh" name="fleet_roh" type="text" value="0"/>'
        '<input id="fleet_met" name="fleet_met" type="text" value="0"/>'
        '<input class="fleet-start-button" id="goButton" onclick="startFleet()" type="button" value="LAUNCH"/>'
        "</form></body></html>"
    )
    seen_specs: list[object] = []

    def _vis_hook(tag: str, spec: object, _frame: object, out: dict[str, object] | None) -> dict[str, object] | None:
        if tag == "__SI_P0_STEP2_FILL__":
            seen_specs.append(spec)
        if tag == "__SI_P0_STEP2_READBACK__" and isinstance(out, Mapping):
            return {**out, "cargo_visible": True}
        return out

    srv.p0_fast_batch_js_hook = _vis_hook
    state = _make_state()
    act = PlannedAction(
        priority="P2",
        kind="COLONIZE",
        planet_id=12476,
        planet_coords="02:380:12",
        target_name="Colonize -> 02:385:09",
        cost=Resources(pig_iron=7_500, metal=3_500),
        reason="Regular colonize [ships: 1x s8, 2x s1]",
        executable_now=True,
    )
    res = ex.execute_action(client, state, act, active_planet_confirmed=True)
    assert res.executed is True, res.message
    assert len(seen_specs) == 1
    cargo_sent = seen_specs[0]["cargo"]  # type: ignore[index]
    assert cargo_sent["pig_iron"]["name"] == "fleet_roh"
    assert srv.launched_fleets[-1]["cargo"] == {"pig_iron": 7_500, "metal": 3_500, "kryptonite": 0, "spice": 0}
