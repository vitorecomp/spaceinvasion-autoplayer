"""Regression tests for Case (b) single-retry, strict planet verification, and switch-blocked holds."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from selenium.common.exceptions import ElementNotInteractableException

from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.page_purpose import PAGE_LEDGER, page_purpose
from backend.session.client import GameBrowserClient, PageViewLimiter
from backend.session.executor import ActionExecutor


def _two_planet_state(*, active_pid: int = 12487) -> GameState:
    p_a = PlanetState(
        planet_id=12487,
        name="Alpha",
        coords="02:381:07",
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        resources=Resources(100_000, 100_000, 100_000, 50_000),
        storage=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000),
        energy=EnergyBalance(produced=2000, used=500),
        buildings={"b1": 10, "b2": 10},
        ships={"s3": 30},
    )
    p_b = PlanetState(
        planet_id=12472,
        name="Beta",
        coords="02:380:08",
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        resources=Resources(100_000, 100_000, 100_000, 50_000),
        storage=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000),
        energy=EnergyBalance(produced=2000, used=500),
        buildings={"b1": 10, "b2": 10},
        ships={"s3": 30},
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Tester",
        timestamp=1_796_000_000.0,
        planets=(p_a, p_b),
        active_planet_id=active_pid,
    )


def _fleet_page_html(*, selected_pid: int, origin_coords: str, has_modal: bool = False) -> str:
    sel_a = ' selected="selected"' if selected_pid == 12487 else ""
    sel_b = ' selected="selected"' if selected_pid == 12472 else ""
    modal = (
        '<div id="bmu-q-overlay"><div class="bmu-q-win"><span class="bmu-q-win-x">x</span></div></div>'
        if has_modal
        else ""
    )
    return (
        f"<html><body>{modal}"
        '<form name="fselect"><select name="planet">'
        f'<option{sel_a} value="indexInternal.es?action=internalFleet&newPlanet=12487">Alpha [02:381:07]</option>'
        f'<option{sel_b} value="indexInternal.es?action=internalFleet&newPlanet=12472">Beta [02:380:08]</option>'
        "</select></form>"
        f"<div>Fleet on [{origin_coords}]</div>"
        '<form name="fleet" action="indexInternal.es?action=internalSendFleet">'
        '<input type="text" name="ship_3" value="0">'
        '<input type="text" name="gal" value="2"><input type="text" name="sun" value="380"><input type="text" name="pla" value="6">'
        '<input type="submit" value="Next"></form></body></html>'
    )


def _buildings_page_html(*, selected_pid: int, has_modal: bool = False) -> str:
    sel_a = ' selected="selected"' if selected_pid == 12487 else ""
    sel_b = ' selected="selected"' if selected_pid == 12472 else ""
    modal = (
        '<div id="bmu-q-overlay"><div class="bmu-q-win"><span class="bmu-q-win-x">x</span></div></div>'
        if has_modal
        else ""
    )
    return (
        f"<html><body>{modal}"
        '<form name="fselect"><select name="planet">'
        f'<option{sel_a} value="indexInternal.es?action=internalBuildings&newPlanet=12487">Alpha</option>'
        f'<option{sel_b} value="indexInternal.es?action=internalBuildings&newPlanet=12472">Beta</option>'
        "</select></form>"
        '<a class="bau" href="indexInternal.es?action=internalBuildItem&buildingID=1">Build</a>'
        "</body></html>"
    )


def test_case_b_fleet_dead_retry_recovers_after_overlay_dismissal() -> None:
    """Fleet Case (b): closing a known mission overlay + 1 re-switch retry recovers on 12472."""
    state = _two_planet_state(active_pid=12487)
    action = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=12472,
        planet_coords="02:380:08",
        target_id=12487,
        target_name="Alpha [02:381:07]",
        reason="Deliver Cargo -> [02:381:07] (10,000P via 2x s3)",
        cost=Resources(pig_iron=10_000),
        executable_now=True,
    )
    html_a_modal = _fleet_page_html(selected_pid=12487, origin_coords="02:381:07", has_modal=True)
    html_a_clean = _fleet_page_html(selected_pid=12487, origin_coords="02:381:07", has_modal=False)
    html_b_step1 = _fleet_page_html(selected_pid=12472, origin_coords="02:380:08", has_modal=False)
    step2_html = (
        '<form name="fleet2" action="indexInternal.es?action=internalSendFleetFinish">'
        '<input type="radio" id="m_tr" name="mission" value="3"><label for="m_tr">Transport</label>'
        '<input type="text" name="r1" value="0"><input type="submit" value="Send"></form>'
    )
    sent_html = "<div>Fleet sent</div>"

    modal_open = {"active": True}

    close_btn = MagicMock()
    close_btn.is_displayed.return_value = True
    close_btn.text = "x"
    close_btn.get_attribute.side_effect = lambda attr: {
        "class": "bmu-q-win-x",
        "id": "",
        "href": "",
        "onclick": "",
        "aria-label": "close",
        "title": "close",
    }.get(attr, "")

    def _close_modal() -> None:
        modal_open["active"] = False

    close_btn.click.side_effect = _close_modal

    opt_a = MagicMock()
    opt_a.get_attribute.return_value = "indexInternal.es?action=internalFleet&newPlanet=12487"
    opt_a.is_selected.return_value = True
    opt_b = MagicMock()
    opt_b.get_attribute.return_value = "indexInternal.es?action=internalFleet&newPlanet=12472"
    opt_b.is_selected.return_value = False
    sel_el = MagicMock()
    sel_el.find_elements.return_value = [opt_a, opt_b]

    def _select_by_value_effect(_val: str) -> None:
        if modal_open["active"]:
            raise ElementNotInteractableException("blocked by #bmu-q-overlay")

    opt_b.click.side_effect = lambda: _select_by_value_effect("opt")

    radio_tr = MagicMock()
    radio_tr.get_attribute.side_effect = lambda attr: {"value": "3", "id": "m_tr", "name": "mission"}.get(attr, "")
    radio_tr.is_selected.return_value = True

    r1_el = MagicMock()
    r1_el.get_attribute.side_effect = lambda attr: {
        "name": "r1",
        "id": "r1",
        "type": "text",
        "value": "10000",
    }.get(attr, "")
    r1_el.is_displayed.return_value = True

    def _fleet_find_elements(_by: object, val: object) -> list[MagicMock]:
        vs = str(val)
        if "bmu-q-overlay" in vs and modal_open["active"]:
            return [close_btn]
        if vs == "mission":
            return [radio_tr]
        if 'input[type="text"]' in vs or "input:not([type])" in vs:
            return [r1_el]
        if vs in ("ship_3", "gal", "sun", "pla", "r1") or "submit" in vs or "internalSendFleet" in vs:
            return [MagicMock()]
        return []

    client = MagicMock(spec=GameBrowserClient)
    client.page_limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=60)
    client.driver = MagicMock()
    client.driver.switch_to = MagicMock()
    client.driver.find_element.side_effect = lambda by, val: sel_el if "planet" in str(val) else MagicMock()
    client.driver.find_elements.side_effect = _fleet_find_elements
    type(client.driver).page_source = property(lambda _self: html_a_modal if modal_open["active"] else html_a_clean)
    client.navigate_menu.side_effect = lambda act, **_kw: html_a_modal if act == "internalFleet" else ""
    client._wait_frame_ready.side_effect = [html_b_step1, step2_html, sent_html]
    client.read_planets_overview.return_value = _two_planet_state(active_pid=12472)

    ex = ActionExecutor(dry_run=False, allow_transport=True, action_delay_range=(0.0, 0.0))
    with patch("backend.session.executor.Select") as mock_sel:
        mock_sel.return_value.select_by_value.side_effect = _select_by_value_effect
        res = ex.execute_action(client, state, action, active_planet_confirmed=True)

    assert res.executed is True, res.message
    close_btn.click.assert_called_once()


def test_case_b_build_dead_retry_recovers_on_second_switch() -> None:
    """Build Case (b): server bounce back to 12500 on 1st attempt recovers on single retry + verify."""
    p_a = PlanetState(
        planet_id=12500,
        name="Alpha",
        coords="02:381:09",
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        resources=Resources(100_000, 100_000, 100_000, 50_000),
        storage=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000),
        energy=EnergyBalance(produced=2000, used=500),
        buildings={"b1": 10},
    )
    p_b = PlanetState(
        planet_id=12440,
        name="Beta",
        coords="02:380:06",
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        resources=Resources(100_000, 100_000, 100_000, 50_000),
        storage=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000),
        energy=EnergyBalance(produced=2000, used=500),
        buildings={"b1": 10},
    )
    state = GameState(31, 1, "T", 1_796_000_000.0, (p_a, p_b), active_planet_id=12500)
    act = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=12440,
        planet_coords="02:380:06",
        target_id=1,
        target_name="Pig iron mine",
        reason="Upgrade Pig iron mine -> L11",
        target_level=11,
        executable_now=True,
    )
    html_12500_modal = (
        '<html><body><div id="bmu-q-overlay"><div class="bmu-q-win"><span class="bmu-q-win-x">x</span></div></div>'
        '<form name="fselect"><select name="planet">'
        '<option selected="selected" value="indexInternal.es?action=internalBuildings&newPlanet=12500">Alpha</option>'
        '<option value="indexInternal.es?action=internalBuildings&newPlanet=12440">Beta</option>'
        "</select></form></body></html>"
    )
    html_12500_clean = html_12500_modal.replace(
        '<div id="bmu-q-overlay"><div class="bmu-q-win"><span class="bmu-q-win-x">x</span></div></div>', ""
    )
    html_12440 = (
        '<html><body><form name="fselect"><select name="planet">'
        '<option value="indexInternal.es?action=internalBuildings&newPlanet=12500">Alpha</option>'
        '<option selected="selected" value="indexInternal.es?action=internalBuildings&newPlanet=12440">Beta</option>'
        "</select></form>"
        '<table><tr><td><a href="indexInternal.es?action=internalDetail&type=building&id=1">Pig iron mine</a></td>'
        "<td>Required: 500 Pig iron 200 Metal</td>"
        '<td><a class="bau" href="indexInternal.es?action=internalBuildItem&buildingID=1">Build level 11</a></td></tr></table>'
        "</body></html>"
    )
    after_build_html = "<html><body><div>Building in progress ... Cancel</div></body></html>"

    modal_open = {"active": True}
    close_btn = MagicMock()
    close_btn.is_displayed.return_value = True
    close_btn.text = "x"
    close_btn.get_attribute.side_effect = lambda attr: {
        "class": "bmu-q-win-x",
        "id": "",
        "href": "",
        "onclick": "",
        "aria-label": "close",
        "title": "close",
    }.get(attr, "")
    close_btn.click.side_effect = lambda: modal_open.__setitem__("active", False)

    opt_a = MagicMock()
    opt_a.get_attribute.return_value = "indexInternal.es?action=internalBuildings&newPlanet=12500"
    opt_a.is_selected.return_value = True
    opt_b = MagicMock()
    opt_b.get_attribute.return_value = "indexInternal.es?action=internalBuildings&newPlanet=12440"
    opt_b.is_selected.return_value = False
    sel_el = MagicMock()
    sel_el.find_elements.return_value = [opt_a, opt_b]

    def _select_effect(_val: str) -> None:
        if modal_open["active"]:
            raise ElementNotInteractableException("blocked by #bmu-q-overlay")

    opt_b.click.side_effect = lambda: _select_effect("opt")

    link_el = MagicMock()
    link_el.is_displayed.return_value = True

    client = MagicMock(spec=GameBrowserClient)
    client.page_limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=60)
    client.driver = MagicMock()
    client.driver.switch_to = MagicMock()
    client.driver.find_element.return_value = sel_el
    client.driver.find_elements.side_effect = lambda by, val: (
        [close_btn]
        if ("bmu-q-overlay" in str(val) and modal_open["active"])
        else [link_el]
        if "internalBuildItem" in str(val)
        else []
    )
    type(client.driver).page_source = property(
        lambda _s: html_12500_modal if modal_open["active"] else html_12500_clean
    )
    client.navigate_menu.return_value = html_12500_modal
    client._wait_frame_ready.side_effect = [html_12440, after_build_html]
    client.read_planets_overview.return_value = GameState(
        31, 1, "T", 1_796_000_005.0, (p_a, p_b), active_planet_id=12440
    )

    ex = ActionExecutor(dry_run=False, allow_transport=True, action_delay_range=(0.0, 0.0))
    with patch("backend.session.executor.Select") as mock_sel:
        mock_sel.return_value.select_by_value.side_effect = _select_effect
        res = ex.execute_action(client, state, act)

    assert res.executed is True, res.message
    close_btn.click.assert_called_once()


def test_case_b_persistent_failure_costs_single_retry_zero_extra_verify_views() -> None:
    """Persistent Case (b) switch failure retries once (2 total attempts) with 0 extra verify views."""
    state = _two_planet_state(active_pid=12487)
    action = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=12472,
        planet_coords="02:380:08",
        target_id=12487,
        target_name="Alpha [02:381:07]",
        reason="Deliver Cargo -> [02:381:07]",
        cost=Resources(pig_iron=10_000),
        executable_now=True,
    )
    html_a = _fleet_page_html(selected_pid=12487, origin_coords="02:381:07", has_modal=False)

    opt_a = MagicMock()
    opt_a.get_attribute.return_value = "indexInternal.es?action=internalFleet&newPlanet=12487"
    opt_a.is_selected.return_value = True
    opt_b = MagicMock()
    opt_b.get_attribute.return_value = "indexInternal.es?action=internalFleet&newPlanet=12472"
    opt_b.is_selected.return_value = False
    sel_el = MagicMock()
    sel_el.find_elements.return_value = [opt_a, opt_b]

    client = MagicMock(spec=GameBrowserClient)
    limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=60)
    client.page_limiter = limiter
    client.driver = MagicMock()
    client.driver.switch_to = MagicMock()
    client.driver.find_element.return_value = sel_el
    client.driver.find_elements.return_value = []
    type(client.driver).page_source = property(lambda _self: html_a)
    client.navigate_menu.side_effect = lambda *_a, **_kw: (limiter.acquire(priority="interactive", cost=1), html_a)[1]
    # Server bounces both Attempt 1 and Attempt 2 back to 12487
    client._wait_frame_ready.side_effect = [html_a, html_a]

    views_before = limiter.total_views()
    raw_by_p = PAGE_LEDGER.snapshot().get("by_purpose")
    ledger_before = int(raw_by_p.get("transport", 0)) if isinstance(raw_by_p, dict) else 0
    ex = ActionExecutor(dry_run=False, allow_transport=True, action_delay_range=(0.0, 0.0))
    try:
        with patch("backend.session.executor.Select") as mock_sel, page_purpose("TRANSPORT", rank=1):
            res = ex.execute_action(client, state, action, active_planet_confirmed=True)

        assert res.executed is False
        assert mock_sel.return_value.select_by_value.call_count == 2
        assert client.navigate_menu.call_count == 1
        assert client.read_planets_overview.call_count == 0
        # 1 initial internalFleet load + 2 switch attempts (attempt 1 + single retry) = 3 limiter views & ledger delta
        assert limiter.total_views() - views_before == 3
        raw_after = PAGE_LEDGER.snapshot().get("by_purpose")
        ledger_after = int(raw_after.get("transport", 0)) if isinstance(raw_after, dict) else 0
        assert ledger_after - ledger_before == 3
        assert isinstance(res.details, dict)
        assert res.details["planet_mismatch_case"] == "switch_failed"
        assert res.details["switch_attempts"] == 2
        assert res.details["observed_active_planet_id"] == 12487
    finally:
        PAGE_LEDGER.reset()


def test_case_b_unverified_blank_or_502_reload_never_confirms_switch() -> None:
    """Finding 2: `verify_page_planet_id is None` (blank/502/missing selector) retries once and aborts."""
    state = _two_planet_state(active_pid=12487)
    action = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=12472,
        planet_coords="02:380:08",
        target_id=1,
        target_name="Pig iron mine",
        reason="Upgrade Pig iron mine -> L11",
        target_level=11,
        executable_now=True,
    )
    html_a = _buildings_page_html(selected_pid=12487)
    html_502 = "<html><body><h1>502 Bad Gateway</h1></body></html>"

    opt_a = MagicMock()
    opt_a.get_attribute.return_value = "indexInternal.es?action=internalBuildings&newPlanet=12487"
    opt_a.is_selected.return_value = True
    opt_b = MagicMock()
    opt_b.get_attribute.return_value = "indexInternal.es?action=internalBuildings&newPlanet=12472"
    opt_b.is_selected.return_value = False
    sel_el = MagicMock()
    sel_el.find_elements.return_value = [opt_a, opt_b]

    client = MagicMock(spec=GameBrowserClient)
    client.page_limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=60)
    client.driver = MagicMock()
    client.driver.switch_to = MagicMock()
    client.driver.find_element.return_value = sel_el
    client.driver.find_elements.return_value = []
    type(client.driver).page_source = property(lambda _s: html_a)
    client.navigate_menu.return_value = html_a
    # Both initial switch and single retry return 502/blank HTML (no selected planet selector)
    client._wait_frame_ready.side_effect = [html_502, ""]

    ex = ActionExecutor(dry_run=False, action_delay_range=(0.0, 0.0))
    with patch("backend.session.executor.Select") as mock_sel:
        res = ex.execute_action(client, state, action, active_planet_confirmed=True)

    assert res.executed is False
    assert mock_sel.return_value.select_by_value.call_count == 2
    assert res.observed_active_planet_confirmed is False
    assert isinstance(res.details, dict)
    assert res.details["planet_mismatch_case"] == "switch_failed"
    assert res.details["switch_attempts"] == 2


def test_stale_switch_failed_diag_resets_before_subsequent_actions() -> None:
    """#1678 finding 1: `reset_observed_planet()` clears stale `switch_failed` diag across subsequent actions."""
    state = _two_planet_state(active_pid=12487)
    build_action = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=12472,
        planet_coords="02:380:08",
        target_id=1,
        target_name="Pig iron mine",
        reason="Upgrade Pig iron mine -> L11",
        target_level=11,
        executable_now=True,
    )
    html_a = _buildings_page_html(selected_pid=12487)
    opt_a = MagicMock()
    opt_a.get_attribute.return_value = "indexInternal.es?action=internalBuildings&newPlanet=12487"
    opt_a.is_selected.return_value = True
    opt_b = MagicMock()
    opt_b.get_attribute.return_value = "indexInternal.es?action=internalBuildings&newPlanet=12472"
    opt_b.is_selected.return_value = False
    sel_el = MagicMock()
    sel_el.find_elements.return_value = [opt_a, opt_b]

    client = MagicMock(spec=GameBrowserClient)
    client.page_limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=60)
    client.driver = MagicMock()
    client.driver.switch_to = MagicMock()
    client.driver.find_element.return_value = sel_el
    client.driver.find_elements.return_value = []
    type(client.driver).page_source = property(lambda _s: html_a)
    client.navigate_menu.return_value = html_a
    client._wait_frame_ready.side_effect = [html_a, html_a]

    ex = ActionExecutor(dry_run=False, allow_fleetsave=True, action_delay_range=(0.0, 0.0))
    with patch("backend.session.executor.Select"):
        res_fail = ex.execute_action(client, state, build_action, active_planet_confirmed=True)
    assert res_fail.executed is False
    assert isinstance(res_fail.details, dict)
    assert res_fail.details["planet_mismatch_case"] == "switch_failed"
    assert res_fail.details["switch_attempts"] == 2

    # Next action 1: SPACE_PASS_CLAIM on already-selected 12487 must NOT abort with stale switch_failed.
    sp_html = (
        '<form name="fselect"><select name="planet">'
        '<option selected value="indexInternal.es?action=internalSpacePass&newPlanet=12487">Alpha</option>'
        "</select></form><div>Space-Pass</div>"
    )
    client.navigate_menu.return_value = sp_html
    sp_act = PlannedAction(
        priority="P2",
        kind="SPACE_PASS_CLAIM",
        planet_id=12487,
        planet_coords="02:381:07",
        target_name="Daily task",
        reason="Claim daily task",
        executable_now=True,
    )
    res_sp = ex.execute_action(client, state, sp_act, active_planet_confirmed=True)
    assert "failed to select planet" not in res_sp.message

    # Trigger switch_failed again, then run ESCAPE_FLIGHT where navigate_menu transiently returns "".
    client.navigate_menu.return_value = html_a
    client._wait_frame_ready.side_effect = [html_a, html_a]
    with patch("backend.session.executor.Select"):
        res_fail2 = ex.execute_action(client, state, build_action, active_planet_confirmed=True)
    assert isinstance(res_fail2.details, dict)
    assert res_fail2.details["planet_mismatch_case"] == "switch_failed"

    client.navigate_menu.return_value = ""
    esc_act = PlannedAction(
        priority="P0",
        kind="ESCAPE_FLIGHT",
        planet_id=12487,
        planet_coords="02:381:07",
        target_name="Save -> [02:380:08]",
        reason="Hostile arrival [02:381:07]",
        executable_now=True,
    )
    res_esc = ex.execute_action(client, state, esc_act, active_planet_confirmed=True)
    assert res_esc.executed is False
    assert not (isinstance(res_esc.details, dict) and res_esc.details.get("planet_mismatch_case") == "switch_failed")


def test_buildings_fallback_never_accepts_502_or_selectorless_html() -> None:
    """#1678 finding 2: `internalFleet` -> `internalBuildings` fallback aborts `switch_failed` on 502/selectorless HTML."""
    state = _two_planet_state(active_pid=12487)
    action = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=12472,
        planet_coords="02:380:08",
        target_id=12487,
        target_name="Alpha [02:381:07]",
        reason="Deliver Cargo -> [02:381:07]",
        cost=Resources(pig_iron=10_000),
        executable_now=True,
    )
    html_502 = "<html><body><h1>502 Bad Gateway</h1></body></html>"

    client = MagicMock(spec=GameBrowserClient)
    client.page_limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=60)
    client.driver = MagicMock()
    client.driver.switch_to = MagicMock()
    client.driver.find_elements.return_value = []
    type(client.driver).page_source = property(lambda _s: html_502)
    # 1st call: internalFleet returns 502 (no header switcher); 2nd call: internalBuildings ALSO returns 502.
    client.navigate_menu.side_effect = [html_502, html_502]

    ex = ActionExecutor(dry_run=False, allow_transport=True, action_delay_range=(0.0, 0.0))
    res = ex.execute_action(client, state, action, active_planet_confirmed=True)

    assert res.executed is False
    assert [c.args[0] for c in client.navigate_menu.call_args_list] == ["internalFleet", "internalBuildings"]
    assert res.observed_active_planet_confirmed is False
    assert isinstance(res.details, dict)
    assert res.details["planet_mismatch_case"] == "switch_failed"
    assert res.details["observed_active_planet_id"] is None
