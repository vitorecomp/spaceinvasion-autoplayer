"""Unit tests for raid-colony (`COLONIZE-RK`) mission radio matching, allowance, parsing, and executor."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from bs4 import BeautifulSoup
import pytest

from backend.combat.specs import (
    raid_colony_allowance_for_specs,
    raid_colony_allowance_from_internal_specs,
)
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
    extract_in_flight_colonize_coords,
    extract_in_flight_raid_colonize_coords,
    is_in_flight_raid_colonize_job,
    is_raid_colony_action,
)
from backend.parsing.fleet_page import parse_send_fleet_mission_block
from backend.parsing.overview import parse_home_fadata_fleets
from backend.runtime.api.handlers._exec_fleet import ColonizeParams
from backend.runtime.api.handlers._exec_fleet_colonize import (
    build_colonize_planned_action,
    check_raid_colony_allowance_error,
    parse_colonize_cargo,
    parse_colonize_escort_ships,
    select_colonize_origin_planet,
)
from backend.runtime.api.validation import ApiRequestError, coerce_params
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge.specialization import record_specialization_observed
from backend.session.client import GameBrowserClient
from backend.session.executor import ActionExecutor
from backend.session.executor._fleet_radio import match_mission_radio
from backend.session.executor._missions_helpers import resolve_colonize_ships_and_cargo
from backend.session.executor._types import format_dry_run_suffix


def _mk_el(attrs: dict[str, object] | None = None, *, displayed: bool = True, selected: bool = False) -> MagicMock:
    el = MagicMock()
    amap: dict[str, object] = dict(attrs or {})
    el.is_displayed.return_value = displayed
    el.is_enabled.return_value = not bool(amap.get("disabled"))
    el.is_selected.return_value = selected

    def _get_attr(key: str) -> object:
        return amap.get(key, "")

    el.get_attribute.side_effect = _get_attr
    return el


def _radios_from_html(
    html: str, form_css: str = 'form[action*="internalSendFleetFinish"]'
) -> tuple[BeautifulSoup, list[MagicMock]]:
    soup = BeautifulSoup(html, "html.parser")
    form = soup.select_one(form_css)
    assert form is not None
    radios: list[MagicMock] = []
    for tag in form.select('input[type="radio"]'):
        attrs: dict[str, object] = {
            "name": str(tag.get("name") or ""),
            "value": str(tag.get("value") or ""),
            "id": str(tag.get("id") or ""),
        }
        if tag.has_attr("disabled"):
            attrs["disabled"] = "disabled"
        radios.append(_mk_el(attrs))
    return soup, radios


def _planet(
    pid: int,
    coords: str,
    *,
    name: str = "Planet",
    ptype: str = "normal",
    ships: dict[str, int] | None = None,
    resources: Resources | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type=ptype,
        temperature=20,
        fields_used=40,
        fields_max=250,
        resources=resources or Resources(500_000, 500_000, 500_000, 500_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b1": 10, "b10": 4},
        ships=dict(ships or {}),
    )


def test_match_mission_radio_colonize_and_colonize_rk_exact_both_directions() -> None:
    live_shape_html = """
    <form id="fleet" action="indexInternal.es?action=internalSendFleetFinish" method="POST">
      <input type="radio" name="todo" value="SAVE"/> Escape flight
      <input type="radio" name="todo" value="COLONIZE"/> Colonization
      <input type="radio" name="todo" value="COLONIZE-RK"/> Raid-Colony
    </form>
    """
    soup, radios = _radios_from_html(live_shape_html)
    assert match_mission_radio(soup, 'form[action*="internalSendFleetFinish"]', radios, "COLONIZE") is radios[1]
    assert match_mission_radio(soup, 'form[action*="internalSendFleetFinish"]', radios, "COLONIZE-RK") is radios[2]

    # Reversed order: COLONIZE-RK listed BEFORE COLONIZE -> plain COLONIZE must NEVER pick COLONIZE-RK.
    reversed_html = """
    <form id="fleet" action="indexInternal.es?action=internalSendFleetFinish" method="POST">
      <input type="radio" name="todo" value="COLONIZE-RK"/> Raid-Colony
      <input type="radio" name="todo" value="COLONIZE"/> Colonization
      <input type="radio" name="todo" value="SAVE"/> Escape flight
    </form>
    """
    soup_rev, radios_rev = _radios_from_html(reversed_html)
    assert (
        match_mission_radio(soup_rev, 'form[action*="internalSendFleetFinish"]', radios_rev, "COLONIZE")
        is radios_rev[1]
    )
    assert (
        match_mission_radio(soup_rev, 'form[action*="internalSendFleetFinish"]', radios_rev, "COLONIZE-RK")
        is radios_rev[0]
    )

    # Only COLONIZE-RK present -> plain COLONIZE returns None (never clicks COLONIZE-RK).
    only_rk_html = """
    <form id="fleet" action="indexInternal.es?action=internalSendFleetFinish" method="POST">
      <input type="radio" name="todo" value="SAVE"/> Escape flight
      <input type="radio" name="todo" value="COLONIZE-RK"/> Raid-Colony
    </form>
    """
    soup_rk, radios_rk = _radios_from_html(only_rk_html)
    assert match_mission_radio(soup_rk, 'form[action*="internalSendFleetFinish"]', radios_rk, "COLONIZE") is None
    assert (
        match_mission_radio(soup_rk, 'form[action*="internalSendFleetFinish"]', radios_rk, "COLONIZE-RK")
        is radios_rk[1]
    )

    # Only plain COLONIZE present -> COLONIZE-RK returns None (never clicks plain COLONIZE).
    only_plain_html = """
    <form id="fleet" action="indexInternal.es?action=internalSendFleetFinish" method="POST">
      <input type="radio" name="todo" value="SAVE"/> Escape flight
      <input type="radio" name="todo" value="COLONIZE"/> Colonization
    </form>
    """
    soup_pl, radios_pl = _radios_from_html(only_plain_html)
    assert (
        match_mission_radio(soup_pl, 'form[action*="internalSendFleetFinish"]', radios_pl, "COLONIZE") is radios_pl[1]
    )
    assert match_mission_radio(soup_pl, 'form[action*="internalSendFleetFinish"]', radios_pl, "COLONIZE-RK") is None

    # Disabled COLONIZE-RK and unknown COLONIZE-E are both ignored.
    edge_html = """
    <form id="fleet" action="indexInternal.es?action=internalSendFleetFinish" method="POST">
      <input type="radio" name="todo" value="COLONIZE-E"/> Colonization special
      <input type="radio" name="todo" value="COLONIZE-RK" disabled="disabled"/> Raid-Colony
    </form>
    """
    soup_edge, radios_edge = _radios_from_html(edge_html)
    assert match_mission_radio(soup_edge, 'form[action*="internalSendFleetFinish"]', radios_edge, "COLONIZE") is None
    assert match_mission_radio(soup_edge, 'form[action*="internalSendFleetFinish"]', radios_edge, "COLONIZE-RK") is None

    # Legacy numeric radio `value="4"` works for plain COLONIZE, never for COLONIZE-RK or [RK]-labeled radio.
    legacy_html = """
    <form id="fleet" action="indexInternal.es?action=internalSendFleetFinish" method="POST">
      <label><input type="radio" name="mission" value="9"/> [RK] Raid-Colony</label>
      <label><input type="radio" name="mission" value="4"/> Colonize</label>
    </form>
    """
    soup_leg, radios_leg = _radios_from_html(legacy_html)
    assert (
        match_mission_radio(soup_leg, 'form[action*="internalSendFleetFinish"]', radios_leg, "COLONIZE")
        is radios_leg[1]
    )
    assert match_mission_radio(soup_leg, 'form[action*="internalSendFleetFinish"]', radios_leg, "COLONIZE-RK") is None


def test_raid_colony_allowance_helpers_all_tiers_and_unknowns() -> None:
    expected = {0: 0, 1: 1, 2: 2, 3: 3, 4: 3}
    for tier, want in expected.items():
        assert raid_colony_allowance_for_specs({"fleeter": tier, "researcher": 4, "miner": 4}) == want
        assert raid_colony_allowance_for_specs({"fleeter": str(tier)}) == want

    for bad in (
        None,
        {},
        {"miner": 4},
        {"fleeter": None},
        {"fleeter": True},
        {"fleeter": 1.5},
        {"fleeter": -1},
        {"fleeter": 5},
        {"fleeter": "two"},
    ):
        assert raid_colony_allowance_for_specs(bad) is None  # type: ignore[arg-type]

    for bad_meta in (
        None,
        {},
        {"tiers": {"fleeter": 2}},
        {"last_read_ts": None, "tiers": {"fleeter": 2}},
        {"last_read_ts": 0.0, "tiers": {"fleeter": 2}},
        {"last_read_ts": False, "tiers": {"fleeter": 2}},
        {"last_read_ts": float("nan"), "tiers": {"fleeter": 2}},
        {"last_read_ts": 1_700_000_000.0, "tiers": {}},
    ):
        assert raid_colony_allowance_from_internal_specs(bad_meta) is None  # type: ignore[arg-type]

    # ±365-day timestamp shift invariance for valid internalSpecs metadata.
    base_ts = 1_700_000_000.0
    for delta in (-365 * 86_400.0, 0.0, 365 * 86_400.0):
        assert (
            raid_colony_allowance_from_internal_specs({"last_read_ts": base_ts + delta, "tiers": {"fleeter": 2}}) == 2
        )


def test_colonize_params_escorts_cargo_origin_selection_and_allowance_guard() -> None:
    parsed = coerce_params(
        ColonizeParams,
        {
            "target_coords": "02:289:08",
            "raid_colony": True,
            "ships": {"s3": 20},
            "cargo": {"metal": 100_000, "kryptonite": 50_000, "spice": 10_000},
            "inspect": True,
        },
    )
    assert parsed.raid_colony is True
    assert parsed.inspect is True
    assert parse_colonize_escort_ships(parsed.ships) == {"s3": 20}
    assert parse_colonize_escort_ships({"s8": 1, "s3": 5, "s4": 10}) == {"s3": 5, "s4": 10}
    assert parse_colonize_escort_ships("20x s3, 1x s8") == {"s3": 20}
    assert parse_colonize_cargo(parsed.cargo) == Resources(0, 100_000, 50_000, 10_000)

    with pytest.raises(ApiRequestError):
        coerce_params(ColonizeParams, {"target_coords": "02:289:08", "raid_colony": "yes"})
    for bad_ships in ({"s9": 5}, {"s8": 2}, {"s999": 1}, {"s3": -1}, {"s3": True}, "not-a-ship", 123):
        with pytest.raises(ApiRequestError):
            parse_colonize_escort_ships(bad_ships)
    for bad_cargo in ({"unknown": 10}, {"metal": -5}, {"spice": True}, [1, 2, 3]):
        with pytest.raises(ApiRequestError):
            parse_colonize_cargo(bad_cargo)

    # Origin selection prefers a normal planet holding BOTH s8 and requested escort ships.
    p_raid = _planet(101, "02:380:01", name="Raid", ptype="raid", ships={"s8": 1, "s3": 50})
    p_s8_only = _planet(102, "02:380:02", name="S8Only", ships={"s8": 1, "s3": 2})
    p_full = _planet(103, "02:380:03", name="Ready", ships={"s8": 1, "s3": 25})
    st = GameState(
        universe_id=31, user_id=1, nickname="op", timestamp=1_700_000_000.0, planets=(p_raid, p_s8_only, p_full)
    )

    class _FakeCtx:
        db = None

        def invalidate_dashboard_cache(self) -> None:
            return None

        @staticmethod
        def resolve_planet(s: GameState, pid: int | None) -> PlanetState:
            return BridgeContext.resolve_planet(s, pid)

    fake_ctx = _FakeCtx()
    bridge_stub = SimpleNamespace(ctx=fake_ctx)
    picked = select_colonize_origin_planet(bridge_stub, st, None, {"s3": 20})  # type: ignore[arg-type]
    assert picked.planet_id == 103

    # Allowance guard: unknown -> refused; Fleeter T1 with 1 owned raid -> refused; Fleeter T2 with 1 owned + 1 in-flight -> refused; T2 with 1 owned -> allowed.
    assert "unknown" in (check_raid_colony_allowance_error(bridge_stub, st) or "").lower()  # type: ignore[arg-type]
    record_specialization_observed(fake_ctx, {"tiers": {"fleeter": 1}, "free_points": 0}, ts=1_700_000_000.0)  # type: ignore[arg-type]
    assert "1/1" in (check_raid_colony_allowance_error(bridge_stub, st) or "")  # type: ignore[arg-type]

    record_specialization_observed(fake_ctx, {"tiers": {"fleeter": 2}, "free_points": 0}, ts=1_700_000_010.0)  # type: ignore[arg-type]
    assert check_raid_colony_allowance_error(bridge_stub, st) is None  # type: ignore[arg-type]

    rk_job = QueueJob(
        category="fleet",
        name="Raid-Colony -> 02:289:08",
        detail="Fleet en route (outbound)",
        remaining_seconds=600.0,
        origin_coords="02:380:03",
    )
    st_inflight = GameState(
        universe_id=31,
        user_id=1,
        nickname="op",
        timestamp=1_700_000_000.0,
        planets=(p_raid, p_full),
        active_queues=(rk_job,),
    )
    assert "2/2" in (check_raid_colony_allowance_error(bridge_stub, st_inflight) or "")  # type: ignore[arg-type]


def test_in_flight_raid_colony_isolation_and_parsers() -> None:
    p_home = _planet(101, "02:380:12", ships={"s8": 1, "s3": 20})
    normal_act = build_colonize_planned_action(
        p_home, "02:289:05", raid_colony=False, inspect=False, escort_ships={}, cargo_res=Resources()
    )
    rk_act = build_colonize_planned_action(
        p_home,
        "02:289:08",
        raid_colony=True,
        inspect=False,
        escort_ships={"s3": 20},
        cargo_res=Resources(0, 50_000, 25_000, 5_000),
    )
    assert is_raid_colony_action(normal_act) is False
    assert is_raid_colony_action(rk_act) is True
    assert format_dry_run_suffix(normal_act) == " (1x s8)"
    rk_suffix = format_dry_run_suffix(rk_act)
    assert "Raid-Colony" in rk_suffix and "1x s8" in rk_suffix and "20x s3" in rk_suffix and "80,000 res" in rk_suffix

    j_norm = QueueJob(
        category="fleet",
        name="Colonize -> 02:289:05",
        detail="Fleet en route (outbound)",
        remaining_seconds=1200.0,
        origin_coords="02:380:12",
    )
    j_rk = QueueJob(
        category="fleet",
        name="Raid-Colony -> 02:289:08",
        detail="Fleet en route (outbound)",
        remaining_seconds=1500.0,
        origin_coords="02:380:12",
    )
    j_rk_ret = QueueJob(
        category="fleet",
        name="Raid-Colony -> 02:289:08",
        detail="Returning · 1x Colony ship",
        remaining_seconds=900.0,
        origin_coords="02:380:12",
    )
    assert is_in_flight_raid_colonize_job(j_norm) is False
    assert is_in_flight_raid_colonize_job(j_rk) is True
    assert is_in_flight_raid_colonize_job(j_rk_ret) is False

    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="op",
        timestamp=1_700_000_000.0,
        planets=(p_home,),
        active_queues=(j_norm, j_rk, j_rk_ret),
    )
    assert extract_in_flight_colonize_coords(st) == frozenset({"02:289:05"})
    assert extract_in_flight_raid_colonize_coords(st) == frozenset({"02:289:08"})

    # Forbidden mission text parser covers COLONIZE-RK.
    assert (
        parse_send_fleet_mission_block("<div>Raid-Colony (forbidden): Limit reached</div>", "COLONIZE-RK") is not None
    )
    assert parse_send_fleet_mission_block("<div>Colonization (forbidden): Limit reached</div>", "COLONIZE") is not None

    # Overview faData parser maps "a": "COLONIZE-RK" -> "Raid-Colony → ...".
    overview_html = """
    <html><body>
      <script>
        var faData = [
          {
            "title": "Own fleets",
            "data": [
              {
                "id": 991,
                "t": 1200,
                "a": "COLONIZE-RK",
                "return": false,
                "start": "[02:380:12] Home",
                "dest": "[02:289:08] Uninhabited",
                "tt": "1x Colony ship<br/>20x Large Transporter"
              }
            ]
          }
        ];
      </script>
    </body></html>
    """
    rk_jobs = parse_home_fadata_fleets(overview_html, ref_now=1_700_000_000.0)
    assert len(rk_jobs) == 1
    assert rk_jobs[0].name.startswith("Raid-Colony")
    assert "02:289:08" in rk_jobs[0].name
    assert is_in_flight_raid_colonize_job(rk_jobs[0]) is True


def test_execute_colonize_rk_validates_escorts_cargo_and_uses_ordinary_click() -> None:
    p_home = _planet(
        101,
        "02:380:12",
        name="Home",
        ships={"s8": 1, "s3": 20},
        resources=Resources(500_000, 500_000, 500_000, 100_000),
    )
    st = GameState(
        universe_id=31, user_id=1, nickname="op", timestamp=1_700_000_000.0, planets=(p_home,), active_planet_id=101
    )

    # 1. Insufficient escort ships -> abort.
    too_many_escorts = build_colonize_planned_action(
        p_home, "02:289:08", raid_colony=True, inspect=False, escort_ships={"s3": 50}, cargo_res=Resources()
    )
    _ships, _cargo, err_esc = resolve_colonize_ships_and_cargo(st, p_home, too_many_escorts, dry_run=False)
    assert err_esc is not None and "insufficient s3" in err_esc.message.lower()

    # 2. Cargo exceeds origin stock -> abort.
    too_much_stock = build_colonize_planned_action(
        p_home,
        "02:289:08",
        raid_colony=True,
        inspect=False,
        escort_ships={"s3": 20},
        cargo_res=Resources(0, 900_000, 0, 0),
    )
    _ships, _cargo, err_stk = resolve_colonize_ships_and_cargo(st, p_home, too_much_stock, dry_run=False)
    assert err_stk is not None and "insufficient metal" in err_stk.message.lower()

    # 3. Cargo exceeds fleet hold capacity (1x s8 = 25k + 1x s3 = 250k -> 275k) -> abort.
    too_much_cap = build_colonize_planned_action(
        p_home,
        "02:289:08",
        raid_colony=True,
        inspect=False,
        escort_ships={"s3": 1},
        cargo_res=Resources(0, 300_000, 0, 0),
    )
    _ships, _cargo, err_cap = resolve_colonize_ships_and_cargo(st, p_home, too_much_cap, dry_run=False)
    assert err_cap is not None and "exceeds fleet cargo capacity" in err_cap.message.lower()

    # 4. Live execution of COLONIZE-RK with escort + cargo: ordinary click on COLONIZE-RK, fills visible fleet_* inputs only.
    step1_html = """
    <form action="indexInternal.es?action=internalSendFleet">
      <input name="ship_8" type="text" value="0"/>
      <input name="ship_3" type="text" value="0"/>
      <input name="gal" type="text"/><input name="sun" type="text"/><input name="pla" type="text"/>
      <input type="submit" value="Continue"/>
    </form>
    """
    step2_html = """
    <input type="hidden" id="roheisen" name="roheisen" value="500000"/>
    <input type="hidden" id="metall" name="metall" value="500000"/>
    <form id="fleet" action="indexInternal.es?action=internalSendFleetFinish">
      <input type="radio" name="todo" value="SAVE"/> Escape
      <input type="radio" name="todo" value="COLONIZE"/> Colonization
      <input type="radio" name="todo" value="COLONIZE-RK"/> Raid-Colony
      <input type="text" id="fleet_roh" name="fleet_roh" value="0"/>
      <input type="text" id="fleet_met" name="fleet_met" value="0"/>
      <input type="text" id="fleet_kry" name="fleet_kry" value="0"/>
      <input type="text" id="fleet_spi" name="fleet_spi" value="0"/>
      <input type="button" id="goButton" value="LAUNCH"/>
    </form>
    """
    r_save = _mk_el({"name": "todo", "value": "SAVE"})
    r_col = _mk_el({"name": "todo", "value": "COLONIZE"})
    r_rk = _mk_el({"name": "todo", "value": "COLONIZE-RK"})
    rk_selected = {"v": False}
    r_rk.is_selected.side_effect = lambda: rk_selected["v"]

    def _rk_click() -> None:
        rk_selected["v"] = True

    r_rk.click.side_effect = _rk_click

    inp_hidden_met = _mk_el({"id": "metall", "name": "metall", "type": "hidden"}, displayed=False)
    inp_roh = _mk_el({"id": "fleet_roh", "name": "fleet_roh", "type": "text", "value": "0"})
    inp_met = _mk_el({"id": "fleet_met", "name": "fleet_met", "type": "text", "value": "0"})
    inp_kry = _mk_el({"id": "fleet_kry", "name": "fleet_kry", "type": "text", "value": "0"})
    inp_spi = _mk_el({"id": "fleet_spi", "name": "fleet_spi", "type": "text", "value": "0"})
    launch_btn = _mk_el({"id": "goButton", "type": "button", "value": "LAUNCH"})

    drv = MagicMock()

    def _find_elements(by: object, sel: object) -> list[MagicMock]:
        s = str(sel)
        if by == "name" and s in ("ship_8", "ship_3"):
            return [_mk_el({"name": s})]
        if 'input[type="radio"]' in s:
            return [r_save, r_col, r_rk]
        if 'input[type="text"]' in s:
            return [inp_hidden_met, inp_roh, inp_met, inp_kry, inp_spi]
        return []

    drv.find_elements.side_effect = _find_elements
    drv.find_element.side_effect = lambda by, sel: launch_btn if "goButton" in str(sel) else _mk_el({"name": str(sel)})
    drv.page_source = step2_html

    cli = MagicMock(spec=GameBrowserClient)
    cli.driver = drv
    cli.navigate_menu.return_value = step1_html
    cli._wait_frame_ready.side_effect = [step2_html, "<html><body>Fleet launched</body></html>"]
    cli.read_planets_overview.return_value = GameState(
        universe_id=31,
        user_id=1,
        nickname="op",
        timestamp=1_700_000_010.0,
        planets=(_planet(101, "02:380:12", name="Home", ships={"s8": 0, "s3": 0}),),
        active_planet_id=101,
        active_queues=(
            QueueJob(
                category="fleet",
                name="Raid-Colony -> 02:289:08",
                detail="Fleet en route (outbound)",
                remaining_seconds=900.0,
                origin_coords="02:380:12",
            ),
        ),
    )

    act_ok = build_colonize_planned_action(
        p_home,
        "02:289:08",
        raid_colony=True,
        inspect=False,
        escort_ships={"s3": 20},
        cargo_res=Resources(pig_iron=10_000, metal=100_000, kryptonite=50_000, spice=20_000),
    )
    ex = ActionExecutor(dry_run=False, allow_colonize=True, action_delay_range=(0.0, 0.0))
    res = ex.execute_action(cli, st, act_ok)
    assert res.executed is True
    assert res.validated is True
    assert r_rk.click.call_count == 1
    assert r_col.click.call_count == 0
    # Ordinary click on COLONIZE-RK: execute_script must NOT be used to click r_rk.
    for call in drv.execute_script.call_args_list:
        if len(call.args) >= 2 and call.args[1] is r_rk:
            assert ".click(" not in str(call.args[0])
    inp_hidden_met.send_keys.assert_not_called()
    assert inp_met.send_keys.called
    assert inp_kry.send_keys.called
    assert inp_spi.send_keys.called
    assert inp_roh.send_keys.called
