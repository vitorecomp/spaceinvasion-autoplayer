"""Unit tests for `fleet-nav-once` (`b4` pre-fleet planet switch + `b6` parsed-HTML selectors)."""

from __future__ import annotations

from dataclasses import replace

from selenium.webdriver.common.by import By

from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.page_purpose import PAGE_LEDGER, RANK_ACTION, fleet_views_snapshot, page_purpose
from backend.session.client import GameBrowserClient
from backend.session.executor import ActionExecutor
from backend.session.limiter import PageViewLimiter
from tests.e2e.harness import FakeDriver, FakeSpaceInvasionServer


def _multi_planet_state(*, active_pid: int = 12476) -> GameState:
    planets = (
        PlanetState(
            planet_id=12476,
            name="Hub",
            coords="02:380:12",
            planet_type="normal",
            temperature=31,
            fields_used=20,
            fields_max=230,
            resources=Resources(100_000, 100_000, 100_000, 100_000),
            storage=Resources(500_000, 500_000, 500_000, 500_000),
            energy=EnergyBalance(500, 120),
            buildings={"b1": 5, "b10": 3},
            ships={"s3": 20, "s4": 10},
        ),
        PlanetState(
            planet_id=12477,
            name="ColonyA",
            coords="02:381:07",
            planet_type="normal",
            temperature=24,
            fields_used=15,
            fields_max=200,
            resources=Resources(100_000, 100_000, 100_000, 100_000),
            storage=Resources(500_000, 500_000, 500_000, 500_000),
            energy=EnergyBalance(400, 100),
            buildings={"b1": 4, "b10": 3},
            ships={"s3": 20, "s4": 10},
        ),
        PlanetState(
            planet_id=12478,
            name="ColonyB",
            coords="02:382:09",
            planet_type="normal",
            temperature=18,
            fields_used=12,
            fields_max=190,
            resources=Resources(100_000, 100_000, 100_000, 100_000),
            storage=Resources(500_000, 500_000, 500_000, 500_000),
            energy=EnergyBalance(300, 90),
            buildings={"b1": 3, "b10": 3},
            ships={"s3": 20, "s4": 10},
        ),
    )
    return GameState(31, 103603, "tester", 1_796_000_000.0, planets, active_planet_id=active_pid)


def _server_planets() -> dict[int, dict[str, object]]:
    specs = [
        (12476, "Hub", "02:380:12", 31, 230, 500, 120, 5),
        (12477, "ColonyA", "02:381:07", 24, 200, 400, 100, 4),
        (12478, "ColonyB", "02:382:09", 18, 190, 300, 90, 3),
    ]
    return {
        pid: {
            "planet_id": pid,
            "name": name,
            "coords": coords,
            "planet_type": "normal",
            "temperature": temp,
            "fields_max": fmax,
            "resources": [100_000, 100_000, 100_000, 100_000],
            "storage": [500_000, 500_000, 500_000, 500_000],
            "energy": {"produced": prod, "used": used},
            "buildings": {"b1": b1, "b10": 3},
            "ships": {"s3": 20, "s4": 10},
            "defense": {},
            "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100, "resource5": 100},
            "building_queue": [],
        }
        for pid, name, coords, temp, fmax, prod, used, b1 in specs
    }


def _make_setup(
    *,
    active_pid: int = 12476,
    speed_select: bool = False,
    fleet_direct_planet_open: bool = True,
    sid_mode: str = "prefixed",
) -> tuple[FakeSpaceInvasionServer, FakeDriver, GameBrowserClient, ActionExecutor]:
    srv = FakeSpaceInvasionServer(
        planets=_server_planets(),
        active_planet_id=active_pid,
        sid_mode=sid_mode,
        fleet_form_dialect="standard",
    )
    srv.fleet_step2_speed_select = speed_select
    drv = FakeDriver(srv)
    lim = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=120, reserved_interactive_views=12)
    client = GameBrowserClient(drv, page_limiter=lim, min_nav_delay=(0.0, 0.0), timeout=1.0)
    ex = ActionExecutor(
        dry_run=False,
        action_delay_range=(0.0, 0.0),
        allow_transport=True,
        allow_raids=True,
        allow_fleetsave=True,
        fleet_direct_planet_open=fleet_direct_planet_open,
    )
    return srv, drv, client, ex


def test_b4_direct_open_off_fleet_loads_internal_fleet_once_and_toggle_reverts() -> None:
    """Option B opens `internalFleet&newPlanet=<id>` once (3 views total) while `fleet_direct_planet_open=False` reverts."""
    PAGE_LEDGER.reset()
    srv, drv, client, ex = _make_setup(active_pid=12476, fleet_direct_planet_open=True)
    state = _multi_planet_state(active_pid=12476)
    act = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=12477,
        planet_coords="02:381:07",
        target_id=12476,
        target_name="Transport -> 02:380:12 (Hub)",
        cost=Resources(pig_iron=10_000),
        reason="Deliver cargo to Hub",
        executable_now=True,
    )
    views_before = len(srv.page_view_log)
    with page_purpose("transport", rank=RANK_ACTION):
        res = ex.execute_action(client, state, act, active_planet_confirmed=True)

    assert res.executed is True, res.message
    assert srv.launched_fleets[-1]["origin_planet_id"] == 12477
    haupt = [v for v in srv.page_view_log[views_before:] if v["frame"] == "F_Hauptframe"]
    assert [v["action"] for v in haupt] == ["internalFleet", "internalSendFleet", "internalSendFleet"]
    assert "newPlanet=12477" in haupt[0]["url"]
    assert not any("newPlanet=" in c for c in drv.native_click_log)
    assert drv.js_click_log == []
    fv = fleet_views_snapshot()
    assert fv["total"] == 1 and fv["by_purpose"]["transport"] == 1

    # Toggle off -> legacy menu + #planet-chooser click (loads internalFleet twice when off-fleet)
    srv2, drv2, client2, ex2 = _make_setup(active_pid=12476, fleet_direct_planet_open=False)
    views_2 = len(srv2.page_view_log)
    res2 = ex2.execute_action(client2, state, act, active_planet_confirmed=True)
    assert res2.executed is True, res2.message
    haupt2 = [v["action"] for v in srv2.page_view_log[views_2:] if v["frame"] == "F_Hauptframe"]
    assert haupt2 == ["internalFleet", "internalFleet", "internalSendFleet", "internalSendFleet"]
    assert any("newPlanet=12477" in c for c in drv2.native_click_log)


def test_b4_direct_open_switch_failure_aborts_cleanly_and_missing_sid_falls_back() -> None:
    """Case (b) bounce aborts `switch_failed`; missing `sid` falls back cleanly to menu + `#planet-chooser`."""
    srv, _drv, client, ex = _make_setup(active_pid=12476)
    orig_apply = srv._apply_new_planet_param
    srv._apply_new_planet_param = lambda _qs: None  # type: ignore[method-assign]
    try:
        state = _multi_planet_state(active_pid=12476)
        act = PlannedAction(
            priority="P2",
            kind="TRANSPORT",
            planet_id=12477,
            planet_coords="02:381:07",
            target_id=12476,
            target_name="Transport -> 02:380:12 (Hub)",
            cost=Resources(pig_iron=10_000),
            reason="Deliver cargo to Hub",
            executable_now=True,
        )
        res = ex.execute_action(client, state, act, active_planet_confirmed=True)
        assert res.executed is False
        assert isinstance(res.details, dict)
        assert res.details["planet_mismatch_case"] == "switch_failed"
    finally:
        srv._apply_new_planet_param = orig_apply  # type: ignore[method-assign]

    # Without sid in F_Navi/F_Hauptframe, open_internal_fleet falls back cleanly to menu + chooser
    srv_ns, drv_ns, client_ns, ex_ns = _make_setup(active_pid=12476, sid_mode="empty")
    views_ns = len(srv_ns.page_view_log)
    res_ns = ex_ns.execute_action(client_ns, _multi_planet_state(active_pid=12476), act, active_planet_confirmed=True)
    assert res_ns.executed is True, res_ns.message
    haupt_ns = [v["action"] for v in srv_ns.page_view_log[views_ns:] if v["frame"] == "F_Hauptframe"]
    assert haupt_ns == ["internalFleet", "internalFleet", "internalSendFleet", "internalSendFleet"]
    assert any("newPlanet=12477" in c for c in drv_ns.native_click_log)


def test_b6_planet_select_reads_options_and_chooser_without_full_table_scans() -> None:
    """`_select_planet_if_needed` reads header `<option>`s from HTML (0 option scans) and targets chooser cell."""
    srv, drv, client, ex = _make_setup(active_pid=12476)
    orig_render = srv._render_frame_inner
    find_calls: list[tuple[object, object]] = []
    orig_find_elements = drv.find_elements

    def _tracked_find_elements(by: object, val: object):
        find_calls.append((by, val))
        return orig_find_elements(by, val)

    drv.find_elements = _tracked_find_elements  # type: ignore[method-assign]

    # Case 1: header uses #planet-chooser -> direct td[onclick*='newPlanet=12477'] lookup (no full td[onclick] scan)
    html_home = client.navigate_menu("internalHome", priority="interactive")
    find_calls.clear()
    switched_chooser, _ = ex._select_planet_if_needed(client, 12477, html=html_home, require_confirm=True)
    assert switched_chooser is True
    assert any("newPlanet=12477" in str(v) for _, v in find_calls)
    assert not any(str(v) == "#planet-chooser td[onclick]" for _, v in find_calls)

    # Case 2: header uses <select name="planet"> only (no #planet-chooser) -> 0 option tag scans via HTML parse
    def _select_only_switcher(fid: str, url: str, form_data=None):
        u, body = orig_render(fid, url, form_data=form_data)
        if fid == "F_Hauptframe" and 'id="planet-chooser"' in body:
            body = body.replace('id="planet-chooser"', 'id="chooser-off"')
        return u, body

    srv._render_frame_inner = _select_only_switcher  # type: ignore[method-assign]
    html_sel = client.navigate_menu("internalHome", priority="interactive")
    find_calls.clear()
    switched_sel, _ = ex._select_planet_if_needed(client, 12478, html=html_sel, require_confirm=True)
    assert switched_sel is True
    assert not any(b == By.TAG_NAME and str(v) == "option" for b, v in find_calls)


def test_b6_step2_radio_speed_and_cargo_read_from_html_avoid_per_element_scans() -> None:
    """Step 2 mission radio, speed `<select>`, and partial cargo fill use HTML selectors without scanning siblings."""
    srv, drv, client, ex = _make_setup(active_pid=12476, speed_select=True)
    find_calls: list[tuple[object, object]] = []
    find_single_calls: list[tuple[object, object]] = []
    orig_find_elements = drv.find_elements
    orig_find_element = drv.find_element

    def _tracked_find_elements(by: object, val: object):
        find_calls.append((by, val))
        return orig_find_elements(by, val)

    def _tracked_find_element(by: object, val: object):
        find_single_calls.append((by, val))
        return orig_find_element(by, val)

    drv.find_elements = _tracked_find_elements  # type: ignore[method-assign]
    drv.find_element = _tracked_find_element  # type: ignore[method-assign]

    state = _multi_planet_state(active_pid=12476)
    act = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=12476,
        planet_coords="02:380:12",
        target_id=12477,
        target_name="Transport -> 02:381:07 (ColonyA)",
        cost=Resources(pig_iron=10_000, kryptonite=5_000),
        reason="Partial cargo",
        executable_now=True,
    )
    res = ex.execute_action(client, state, act, active_planet_confirmed=True)

    assert res.executed is True, res.message
    launched = srv.launched_fleets[-1]
    assert launched["mission"] == "3"
    assert launched["cargo"] == {"pig_iron": 10_000, "metal": 0, "kryptonite": 5_000, "spice": 0}
    # Step 2 mission radio fetched directly by resolved selector, not broad radio scan
    assert not any(str(v).endswith('input[type="radio"]') for _, v in find_calls)
    # Cargo inputs fetched directly (no broad Step 2 text-input scan; metall/spice 0-pre-filled skipped)
    assert not any('input[type="text"]' in str(v) and "roheisen" not in str(v) for _, v in find_calls)
    cargo_single = [
        str(v) for _, v in find_single_calls if any(k in str(v) for k in ("roheisen", "metall", "kryptonit", "spice"))
    ]
    assert len(cargo_single) == 2
    assert any("roheisen" in s for s in cargo_single)
    assert any("kryptonit" in s for s in cargo_single)

    # Speed `<select>` 60% via ESCAPE_FLIGHT -> 0 TAG_NAME=option scans via Selenium
    find_calls.clear()
    esc_act = PlannedAction(
        priority="P1",
        kind="ESCAPE_FLIGHT",
        planet_id=12476,
        planet_coords="02:380:12",
        target_name="Save -> 02:381:07",
        target_level=60,
        reason="Standing save [speed: 60%] [save]",
        executable_now=True,
    )
    res_esc = ex.execute_action(client, state, esc_act, active_planet_confirmed=True)
    assert res_esc.executed is True, res_esc.message
    assert srv.launched_fleets[-1]["speed"] == "60"
    assert not any(str(v).endswith('input[type="radio"]') for _, v in find_calls)
    assert not any(b == By.TAG_NAME and str(v) == "option" for b, v in find_calls)


def test_b4_preswitch_skips_stale_page_missing_target_option() -> None:
    """If current off-fleet page lacks `newPlanet=<target>`, skip pre-switch cleanly instead of triggering `switch_failed`."""
    srv, _drv, client, ex = _make_setup(active_pid=12476)
    orig_render = srv._render_frame_inner

    def _stale_home(fid: str, url: str, form_data=None):
        u, body = orig_render(fid, url, form_data=form_data)
        if fid == "F_Hauptframe" and "action=internalHome" in u:
            body = body.replace("newPlanet=12477", "newPlanet=99999")
        return u, body

    srv._render_frame_inner = _stale_home  # type: ignore[method-assign]
    client.navigate_menu("internalHome", priority="interactive")
    state = _multi_planet_state(active_pid=12476)
    act = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=12477,
        planet_coords="02:381:07",
        target_name="02:380:04 (Target)",
        reason="Inactive raid",
        executable_now=True,
    )
    res = ex.execute_action(client, state, act, active_planet_confirmed=True)

    assert res.executed is True, res.message
    assert srv.launched_fleets[-1]["origin_planet_id"] == 12477
    assert res.details is None or res.details.get("planet_mismatch_case") is None


def test_b6_uppercase_todo_radio_values_and_hidden_cargo_fallback() -> None:
    """Uppercase live `todo` values without `id` match directly; hidden preceding cargo input falls back under `COLONIZE`."""
    planets = _server_planets()
    planets[12476]["ships"] = {"s3": 20, "s4": 10, "s8": 2}
    srv = FakeSpaceInvasionServer(planets=planets, active_planet_id=12476, fleet_form_dialect="standard")
    srv.colonize_step2_override_html = (
        "<html><body>"
        '<form id="fleet" name="fleet" action="indexInternal.es?action=internalSendFleetFinish{sq_amp}" method="POST">'
        "<table>"
        '<tr><td><input name="todo" type="radio" value="ATTACK_deadbeef"/></td><td>Attack</td></tr>'
        '<tr><td><input name="todo" type="radio" value="TRANSPORT"/></td><td>Transport</td></tr>'
        '<tr><td><input name="todo" type="radio" value="SAVE"/></td><td>Escape flight</td></tr>'
        '<tr><td><input name="todo" type="radio" value="COLONIZE"/></td><td>Colonization</td></tr>'
        "</table>"
        '<input type="text" name="roheisen" style="display:none" value="0"/>'
        '<input type="text" id="fleet_roh" name="fleet_roh" value="0"/>'
        '<input type="text" id="fleet_met" name="metall" value="0"/>'
        '<input type="text" id="fleet_kry" name="kryptonit" value="0"/>'
        '<input type="text" id="fleet_spi" name="spice" value="0"/>'
        '<input type="submit" value="Send Fleet"/>'
        "</form></body></html>"
    )
    drv = FakeDriver(srv)
    lim = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=120, reserved_interactive_views=12)
    client = GameBrowserClient(drv, page_limiter=lim, min_nav_delay=(0.0, 0.0), timeout=1.0)
    ex = ActionExecutor(
        dry_run=False, action_delay_range=(0.0, 0.0), allow_transport=True, allow_colonize=True, allow_fleetsave=True
    )
    find_calls: list[tuple[object, object]] = []
    orig_find_elements = drv.find_elements

    def _tracked_find_elements(by: object, val: object):
        find_calls.append((by, val))
        return orig_find_elements(by, val)

    drv.find_elements = _tracked_find_elements  # type: ignore[method-assign]

    st = _multi_planet_state(active_pid=12476)
    st = replace(st, planets=(replace(st.planets[0], ships={"s3": 20, "s4": 10, "s8": 2}), *st.planets[1:]))
    tr_act = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=12476,
        planet_coords="02:380:12",
        target_id=12477,
        target_name="Transport -> 02:381:07 (ColonyA)",
        cost=Resources(metal=4_000),
        reason="Uppercase radio TRANSPORT",
        executable_now=True,
    )
    res_tr = ex.execute_action(client, st, tr_act, active_planet_confirmed=True)
    assert res_tr.executed is True, res_tr.message
    assert srv.launched_fleets[-1]["mission"] == "TRANSPORT"
    assert srv.launched_fleets[-1]["cargo"]["metal"] == 4_000
    assert not any(str(v).endswith('input[type="radio"]') for _, v in find_calls)

    # COLONIZE uses require_visible=True: hidden `roheisen` preceding visible `fleet_roh` falls back instead of aborting
    col_act = PlannedAction(
        priority="P2",
        kind="COLONIZE",
        planet_id=12476,
        planet_coords="02:380:12",
        target_name="Colonize -> 02:380:08",
        cost=Resources(pig_iron=4_000),
        reason="Hidden roheisen fallback",
        executable_now=True,
    )
    res_col = ex.execute_action(client, st, col_act, active_planet_confirmed=True)
    assert res_col.executed is True, res_col.message
    assert srv.launched_fleets[-1]["mission"] == "COLONIZE"
    assert srv.launched_fleets[-1]["cargo"]["pig_iron"] == 4_000
