"""Unit tests for `backend.parsing.alien` (`parse_alien_page`, `extract_visible_main_text`)."""

from __future__ import annotations

from backend.core.alien_status import alien_status_from_scan_result
from backend.core.config import StrategyConfig
from backend.parsing import extract_visible_main_text, parse_alien_page, parse_alien_scanner
from backend.parsing.alien_scanner import parse_alien_start_strength
from backend.parsing.models import EnergyBalance, GameState, PlanetState, Resources
from backend.planner.alien_wave_rules import plan_alien_attack_action


def test_parse_alien_page_not_assembled_hand_made_fixture() -> None:
    html = """
    <html><body>
      <div class="header-wrapper"><a href="indexInternal.es?action=internalHome&sid=SECRET123">Home</a></div>
      <div class="page-content">
        <div class="wave-box">
          <span>active attack wave</span>
          <span>left: <span id="counter-wave">03:17:53:07</span></span>
          <span>2026-11-20 => 2026-11-26</span>
        </div>
        <div>You haven't compose a fleet for this weeks attack wave!</div>
        <form action="indexInternal.es?action=internalAlien&create=1" method="POST" id="fleet-create">
          <input type="hidden" name="sid" value="SECRET123">
          <table>
            <tr>
              <td>Small transport</td>
              <td><input type="text" value="0" id="ship-1" name="ship1"> / <a href="javascript:app.setShip(1, 47);">47</a></td>
            </tr>
            <tr>
              <td>Large transport</td>
              <td><input type="text" value="0" id="ship-2" name="ship2"> / <a href="javascript:app.setShip(2, 104);">104</a></td>
            </tr>
            <tr>
              <td>Small fighter</td>
              <td><input type="text" value="0" id="ship-4" name="ship4"> / <a href="javascript:app.setShip(4, 145);">145</a></td>
            </tr>
          </table>
          <div>fleet power: <span id="fleet-dmg">0</span> available (tactical) fleet strength (25%): 10.168</div>
        </form>
        <div id="acc-overview">Planet Sidebar 02:380:12</div>
      </div>
      <script>
        window.SI_TPL = window.SI_TPL || {};
        SI_TPL.alien={beta:false,mypower:10168,ships:[ [1,{"s":0,"a":47,"p":2,"min":0}],[2,{"s":0,"a":104,"p":5,"min":0}],[4,{"s":0,"a":145,"p":50,"min":0}],]};
      </script>
    </body></html>
    """
    parsed = parse_alien_page(html)

    assert parsed.fleet_assembled is False
    assert parsed.wave_window == "2026-11-20 => 2026-11-26"
    assert parsed.time_left == "03:17:53:07"
    assert parsed.time_left_seconds == (3 * 86400 + 17 * 3600 + 53 * 60 + 7)
    assert parsed.mypower == 10168.0
    assert isinstance(parsed.mypower, float)
    assert parsed.current_fleet_strength == 0
    assert parsed.current_fleet_strength_text == "0"
    assert parsed.available_fleet_strength_text == "10.168"
    assert parsed.page_text == ""
    assert [s.ship_id for s in parsed.ships] == [1, 2, 4]
    assert parsed.ships[0].name == "Small transport"
    assert parsed.ships[0].available == 47
    assert parsed.ships[0].power_per_ship == 2
    assert parsed.ships[1].available == 104
    assert parsed.ships[2].power_per_ship == 50


def test_parse_alien_page_dom_fallback_without_si_tpl() -> None:
    html = """
    <html><body>
      <div class="page-content">
        <div>active attack wave 2026-11-20 => 2026-11-26 left: 01:02:03:04</div>
        <div>You haven't compose a fleet for this weeks attack wave!</div>
        <form id="fleet-create" action="indexInternal.es?action=internalAlien&create=1">
          <div>Transmitter <input id="ship-3" value="2"> / <a href="javascript:app.setShip(3, 7);">7</a></div>
          <div>current fleet strength: 260 | available (tactical) fleet strength (25%): 5.000</div>
        </form>
      </div>
    </body></html>
    """
    parsed = parse_alien_page(html)

    assert parsed.fleet_assembled is False
    assert parsed.mypower == 5000
    assert parsed.current_fleet_strength == 260
    assert parsed.time_left == "01:02:03:04"
    assert parsed.time_left_seconds == 86400 + 7200 + 180 + 4
    assert len(parsed.ships) == 1
    assert parsed.ships[0].ship_id == 3
    assert parsed.ships[0].name == "Transmitter"
    assert parsed.ships[0].available == 7
    assert parsed.ships[0].selected == 2
    assert parsed.ships[0].power_per_ship > 0


def test_parse_alien_page_assembled_extracts_truncated_redacted_page_text() -> None:
    long_line = "BlackHoleTarget " * 600
    html = f"""
    <html><body>
      <div class="header-wrapper">HeaderSecretBar sid=SHOULD_NOT_APPEAR</div>
      <div class="page-content">
        <div>active attack wave left: <span id="counter-wave">02:05:10:00</span> 2026-11-20 => 2026-11-26</div>
        <div style="display:none;">Hidden setup box should not appear</div>
        <div>Your alien fleet is ready. <a href="indexInternal.es?action=internalAlienScan&sid=ABC999XYZ">Scan</a></div>
        <div>{long_line}</div>
        <div id="acc-overview">SidebarPlanetsHiddenFromMain</div>
      </div>
    </body></html>
    """
    parsed = parse_alien_page(html)

    assert parsed.fleet_assembled is True
    assert parsed.wave_window == "2026-11-20 => 2026-11-26"
    assert parsed.time_left == "02:05:10:00"
    assert len(parsed.page_text) == 6000
    assert "Your alien fleet is ready." in parsed.page_text
    assert "Hidden setup box" not in parsed.page_text
    assert "HeaderSecretBar" not in parsed.page_text
    assert "SidebarPlanetsHiddenFromMain" not in parsed.page_text

    snippet = extract_visible_main_text(
        '<div class="page-content">visit indexInternal.es?action=internalAlien&sid=TOK12345</div>',
        max_chars=500,
    )
    assert "TOK12345" not in snippet
    assert "sid=REDACTED" in snippet


def test_parse_alien_page_never_raises_on_odd_html() -> None:
    for odd in (
        "",
        "   ",
        "<div><broken<<tag",
        "<div>Plain unrelated home page</div>",
        "<html><span id='counter-wave'>--:--</span></html>",
    ):
        parsed = parse_alien_page(odd)
        assert parsed.fleet_assembled is False
        assert parsed.ships == ()
        assert parsed.current_fleet_strength_text is None
        assert parsed.available_fleet_strength_text is None


def test_parse_alien_page_float_mypower_and_plain_js_ship_ints() -> None:
    html = """
    <html><body>
      <div class="page-content">
        <div>active attack wave 2026-11-20 => 2026-11-26 left: <span id="counter-wave">03:14:44:00</span></div>
        <div>You haven't compose a fleet for this weeks attack wave!</div>
        <form action="indexInternal.es?action=internalAlien&create=1" method="POST" id="fleet-create">
          <tr><td>Small transport</td><td><input id="ship-1" value="0"> / <a href="javascript:app.setShip(1, 35);">35</a></td></tr>
          <tr><td>Small fighter</td><td><input id="ship-4" value="0"> / <a href="javascript:app.setShip(4, 145);">145</a></td></tr>
          <tr><td> current fleet strength: </td><td><span id="fleet-dmg">0</span></td></tr>
          <tr><td> available (tactical) fleet strength (25%): </td><td> 10.167 </td></tr>
        </form>
      </div>
      <script>
        SI_TPL.alien={beta:false,mypower:10167.5,ships:[ [1,{"s":0,"a":35,"p":2,"min":0}],[4,{"s":0,"a":145,"p":50,"min":0}],]};
      </script>
    </body></html>
    """
    parsed = parse_alien_page(html)

    assert parsed.fleet_assembled is False
    assert parsed.mypower == 10167.5
    assert isinstance(parsed.mypower, float)
    assert parsed.current_fleet_strength == 0
    assert parsed.current_fleet_strength_text == "0"
    assert parsed.available_fleet_strength_text == "10.167"
    assert [s.available for s in parsed.ships] == [35, 145]
    assert [s.power_per_ship for s in parsed.ships] == [2, 50]

    int_html = html.replace("mypower:10167.5", "mypower:10168").replace("10.167", "10.168")
    parsed_int = parse_alien_page(int_html)
    assert parsed_int.mypower == 10168.0
    assert isinstance(parsed_int.mypower, float)
    assert parsed_int.available_fleet_strength_text == "10.168"


def test_parse_alien_scanner_handles_hidden_containers_and_ship_variants() -> None:
    html = """
    <html><body><div class="page-content">
      <div class="bh-container bh-bg-l0" id="hole-487660" style="display: none;">
        <div class="bh-header" onclick="openGalaxyMapView(3, 198)">03:198</div>
        <div class="bh-container-normal"><div class="header">Attack:</div> 15.000</div>
        <div class="bh-container-normal"><div class="header">Ships:</div> no ships</div>
        <div class="bh-container-normal"><div class="header">rewards:</div> 1.250.000 Spice 4 <img src="emblem.png"></div>
      </div>
      <div class="bh-container bh-bg-l0" id="hole-487661" style="display: none;">
        <div class="bh-header" onclick="openGalaxyMapView(2, 380)">02:380</div>
        <div class="bh-container-normal"><div class="header">Attack:</div> 12.000</div>
        <div class="bh-container-normal"><div class="header">Ships:</div> 106x Warship</div>
        <div class="bh-container-normal"><div class="header">rewards:</div> 500.000 Spice 8 emblem.png</div>
      </div>
      <div class="bh-container bh-bg-l2" id="hole-487662" style="display: none;">
        <div class="bh-header" onclick="openGalaxyMapView(1, 55)">01:055</div>
        <div class="bh-container-normal"><div class="header">Attack:</div> 45.000</div>
        <div class="bh-container-normal"><div class="header">Ships:</div> 2x Small fighter, 3x Battleship</div>
        <div class="bh-container-normal">
          <div class="header">rewards:</div> 900.000 Spice 12 emblem.png <span class="mentor_star"></span>13
        </div>
      </div>
    </div></body></html>
    """
    holes = parse_alien_scanner(html)
    assert len(holes) == 3

    h0, h1, h2 = holes
    assert (h0.hole_id, h0.galaxy, h0.system, h0.level_class) == (487660, 3, 198, 0)
    assert (h0.required_power, h0.required_ships, h0.required_ship_ids) == (15_000, {}, {})
    assert (h0.reward_spice, h0.reward_emblems, h0.other_rewards) == (1_250_000, 4, {})

    assert (h1.hole_id, h1.galaxy, h1.system) == (487661, 2, 380)
    assert h1.required_ships == {"Warship": 106}
    assert h1.required_ship_ids == {5: 106}
    assert (h1.reward_spice, h1.reward_emblems) == (500_000, 8)

    assert (h2.hole_id, h2.galaxy, h2.system, h2.level_class) == (487662, 1, 55, 2)
    assert h2.required_ships == {"Small fighter": 2, "Battleship": 3}
    assert h2.required_ship_ids == {4: 2, 13: 3}
    assert h2.other_rewards == {"mentor_star": 13}

    assert parse_alien_scanner("") == ()
    assert parse_alien_scanner('<div class="bh-container"><broken') == ()


def test_parse_alien_page_assembled_extracts_counters_strength_and_start_fleets() -> None:
    html = """
    <html><body><div class="page-content">
      <div>active attack wave left: <span id="counter-wave">02:01:02:03</span> 2026-11-20 => 2026-11-26</div>
      <table>
        <tr><td>Attacks:</td><td>0 / 100</td></tr>
        <tr><td>emblems looted:</td><td>0 / 1.500</td></tr>
        <tr><td>spice looted:</td><td><div id="alien-spice-limit-info">Base 100.000 limit</div>0 / 1.903.946.951</td></tr>
      </table>
      <div>fleet strength (start): 5.000 (100%)</div>
      <div>fleet strength (current): 4.800 (96%)</div>
      <table>
        <tr><td>Ship</td><td>remaining fleets / Start-Fleets</td></tr>
        <tr><td><a href="indexInternal.es?action=internalDetail&type=ship&id=1">Small transport</a></td><td>40 / 47</td></tr>
        <tr><td><a href="indexInternal.es?action=internalDetail&type=ship&id=13">Battleship</a></td><td>12 / 12</td></tr>
      </table>
    </div></body></html>
    """
    parsed = parse_alien_page(html)
    assert parsed.fleet_assembled is True
    assert (parsed.attacks_used, parsed.attacks_max) == (0, 100)
    assert (parsed.emblems_looted, parsed.emblems_max) == (0, 1500)
    assert (parsed.spice_looted, parsed.spice_limit) == (0, 1_903_946_951)
    assert parsed.current_fleet_strength == 4800
    assert parsed.current_fleet_strength_text == "4.800"
    assert parsed.start_fleet_strength == 5000
    assert [(r.ship_id, r.name, r.remaining, r.start) for r in parsed.assembled_ships] == [
        (1, "Small transport", 40, 47),
        (13, "Battleship", 12, 12),
    ]
    assert parse_alien_start_strength("<div><b>fleet strength (start):</b> 4.800 (100%)</div>") == 4800
    assert parse_alien_start_strength("<div>fleet strength (current): 4.800</div>") is None
    assert parse_alien_start_strength("") is None


def test_parse_alien_page_live_nested_table_structure_maps_all_13_ships_and_counters() -> None:
    ship_rows = [
        (1, "Small transport", 0, 0),
        (2, "Large transport", 0, 0),
        (3, "Transmitter", 0, 0),
        (4, "Small fighter", 0, 0),
        (5, "Warship", 0, 0),
        (6, "Starcruiser", 0, 0),
        (7, "Phoenix", 0, 0),
        (8, "Colony ship", 0, 0),
        (11, "Recycler", 0, 0),
        (13, "Battleship", 16, 16),
        (14, "Stealth bomber", 0, 0),
        (15, "Destroyer", 0, 0),
        (16, "Imperial Starbase", 0, 0),
    ]
    tr_ships = "".join(
        f'<tr class="nachricht hover-gray">'
        f'<td><div><div><a href="indexInternal.es?action=internalDetail&amp;type=ship&amp;id={sid}&amp;sid=SEC">'
        f'<img src="/img/ships/new/icons/ship_{sid}.webp" alt="{name}"></a></div></div>'
        f"<span>{name}</span></td>"
        f"<td></td><td> {rem} </td><td>/</td><td> {st} </td></tr>"
        for sid, name, rem, st in ship_rows
    )
    html = (
        '<html><body><div class="page-content"><table><tbody>'
        '<tr><td>active attack wave</td><td>left: <span id="counter-wave">03:14:16:10</span></td></tr>'
        '<tr><td colspan="4">2026-11-20 =&gt; 2026-11-26</td></tr>'
        '<tr class="rahmen"><td colspan="4"><table style="width:100%"><tbody><tr><td align="center">'
        '<table style="width:90%"><tbody>'
        '<tr><td>fleet strength (start):</td><td align="right">4.800</td><td></td></tr>'
        '<tr><td>fleet strength (current):</td><td align="right">4.800</td><td>(100%)</td></tr>'
        "</tbody></table>"
        '<table style="width:90%"><tbody>'
        "<tr><td>white (&lt; 25 M points) attacked:</td><td></td><td>0</td></tr>"
        "<tr><td><b>Attacks:</b></td><td></td><td>0 / 100</td></tr>"
        "</tbody></table>"
        '<table style="width:90%"><tbody>'
        '<tr><td>spice looted:</td><td></td><td><div style="position:relative;">'
        '<div id="alien-spice-limit-info"><table><tbody>'
        "<tr><td>= Spice Limit (sum):</td><td>1.903.946.951</td></tr>"
        "<tr><td>+ Extras: <span>0%</span></td><td>0</td></tr>"
        "<tr><td>= Final Limit</td><td>1.903.946.951</td></tr>"
        "</tbody></table></div>"
        "<div>?</div></div> 0 <span>/ 1.903.946.951</span></td></tr>"
        "<tr><td>emblems looted:</td><td></td><td><table><tbody><tr>"
        "<td><span>0</span></td><td></td><td>/ 1.500</td>"
        "</tr></tbody></table></td></tr>"
        "</tbody></table>"
        '</td><td></td><td valign="top">'
        '<div class="ecoshadow"><table style="width:100%"><tbody>'
        '<tr class="rahmen"><td></td><td></td><td>remaining fleets</td><td></td><td>Start-Fleets</td></tr>'
        f"{tr_ships}"
        "</tbody></table></div></td></tr></tbody></table></td></tr></tbody></table></div></body></html>"
    )
    parsed = parse_alien_page(html)
    assert parsed.fleet_assembled is True
    assert (parsed.attacks_used, parsed.attacks_max) == (0, 100)
    assert (parsed.emblems_looted, parsed.emblems_max) == (0, 1500)
    assert (parsed.spice_looted, parsed.spice_limit) == (0, 1_903_946_951)
    assert (parsed.start_fleet_strength, parsed.current_fleet_strength) == (4800, 4800)
    assert [(r.ship_id, r.name, r.remaining, r.start) for r in parsed.assembled_ships] == ship_rows

    # Confirm plan_alien_attack_action checks hole required_ships against the parsed Battleship rows.
    scan_dict = {
        "alien": {
            "wave_window": parsed.wave_window,
            "time_left": parsed.time_left,
            "time_left_seconds": parsed.time_left_seconds,
            "fleet_assembled": True,
            "start_fleet_strength": parsed.start_fleet_strength,
            "current_fleet_strength": parsed.current_fleet_strength,
            "attacks_used": parsed.attacks_used,
            "attacks_max": parsed.attacks_max,
            "emblems_looted": parsed.emblems_looted,
            "emblems_max": parsed.emblems_max,
            "spice_looted": parsed.spice_looted,
            "spice_limit": parsed.spice_limit,
            "assembled_ships": [
                {"ship_id": r.ship_id, "name": r.name, "remaining": r.remaining, "start": r.start}
                for r in parsed.assembled_ships
            ],
        },
        "holes": [
            {
                "hole_id": 701,
                "galaxy": 2,
                "system": 390,
                "level_class": 1,
                "required_power": 3000,
                "required_ships": {"Battleship": 10},
                "required_ship_ids": {"13": 10},
                "reward_spice": 50_000,
                "reward_emblems": 25,
                "other_rewards": {},
            },
            {
                "hole_id": 702,
                "galaxy": 2,
                "system": 391,
                "level_class": 1,
                "required_power": 6000,
                "required_ships": {"Battleship": 20},
                "required_ship_ids": {"13": 20},
                "reward_spice": 90_000,
                "reward_emblems": 99,
                "other_rewards": {},
            },
        ],
    }
    status = alien_status_from_scan_result(scan_dict, scanned_at_ts=1_700_000_000.0, navi_has_alien=True)
    assert status["remaining_ships"] == {str(sid): rem for sid, _, rem, _ in ship_rows}
    state = GameState(
        timestamp=1_700_000_000.0,
        universe_id=31,
        user_id=103603,
        nickname="tester",
        active_planet_id=200,
        planets=(
            PlanetState(
                planet_id=200,
                name="Prime",
                coords="02:380:12",
                planet_type="normal",
                temperature=15,
                fields_used=60,
                fields_max=280,
                resources=Resources(),
                storage=Resources(100_000, 100_000, 100_000, 100_000),
                energy=EnergyBalance(500, 200),
                buildings={"b10": 3},
            ),
        ),
    )
    assert (
        plan_alien_attack_action(
            state, StrategyConfig(allow_alien_attacks=True), alien_status=status, now_ts=1_700_000_000.0
        )
        is None
    )
    from backend.core.alien_probe import apply_alien_class_verdict_to_status

    probed = apply_alien_class_verdict_to_status(status, level_class=1, verdict="ok", now_ts=1_700_000_000.0)
    act = plan_alien_attack_action(
        state, StrategyConfig(allow_alien_attacks=True), alien_status=probed, now_ts=1_700_000_000.0
    )
    assert act is not None and act.kind == "ALIEN_ATTACK"
    assert act.target_id == 701 and act.target_name == "g=2,s=390"
    assert "Battleship" in act.reason


def test_partial_alien_scan_preserves_assembled_fields_and_explicit_unassembled_clears() -> None:
    prev = alien_status_from_scan_result(
        {
            "alien": {
                "wave_window": "2026-11-20 => 2026-11-26",
                "time_left": "02:10:00:00",
                "time_left_seconds": 208_800,
                "fleet_assembled": True,
                "start_fleet_strength": 4800,
                "current_fleet_strength": 4800,
                "attacks_used": 2,
                "attacks_max": 100,
                "emblems_looted": 8,
                "emblems_max": 1500,
                "spice_looted": 12_007,
                "spice_limit": 500_000,
                "assembled_ships": [{"ship_id": 13, "name": "Battleship", "remaining": 16, "start": 16}],
            },
            "holes": [{"hole_id": 1, "galaxy": 2, "system": 378, "level_class": 1, "required_power": 1000}],
        },
        scanned_at_ts=1_700_000_000.0,
        navi_has_alien=True,
    )
    assert prev["fleet_assembled"] is True and prev["attacks_used"] == 2

    # Partial / wrong-frame internalAlien response lacking explicit unassembled markers preserves full prior state.
    partial_after = alien_status_from_scan_result(
        {
            "alien_partial": True,
            "holes_partial": True,
            "alien": {
                "wave_window": "",
                "time_left": "",
                "fleet_assembled": False,
                "unassembled_explicit": False,
                "current_fleet_strength": 0,
                "ships": [],
            },
            "holes": [],
        },
        prev_status=prev,
        scanned_at_ts=1_700_000_600.0,
        navi_has_alien=True,
    )
    assert partial_after["fleet_assembled"] is True
    assert partial_after["attacks_used"] == 2
    assert partial_after["attacks_max"] == 100
    assert partial_after["strength_start"] == 4800
    assert partial_after["strength_current"] == 4800
    assert partial_after["remaining_ships"] == {"13": 16}
    assert len(partial_after["holes"]) == 1

    # Explicit unassembled signal parsed from live "You haven't compose a fleet" page flips fleet_assembled -> False.
    unassembled_html = (
        '<div class="page-content">active attack wave left: 03:17:53:07 2026-11-20 => 2026-11-26 '
        "You haven't compose a fleet for this weeks attack wave! "
        '<form id="fleet-create" action="indexInternal.es?action=internalAlien&create=1">'
        '<input type="text" id="ship-1" name="ship1" value="0">'
        "</form><script>SI_TPL.alien={mypower:10168,ships:[[1,{'s':0,'a':47,'p':2,'min':0}]]};</script></div>"
    )
    parsed_unassm = parse_alien_page(unassembled_html)
    assert parsed_unassm.unassembled_explicit is True
    assert parsed_unassm.fleet_assembled is False

    reset_after = alien_status_from_scan_result(
        {
            "alien": {
                "wave_window": parsed_unassm.wave_window,
                "time_left": parsed_unassm.time_left,
                "time_left_seconds": parsed_unassm.time_left_seconds,
                "fleet_assembled": False,
                "unassembled_explicit": True,
                "current_fleet_strength": 0,
                "ships": [{"ship_id": 1, "name": "Small transport", "available": 47, "power_per_ship": 2}],
            },
            "holes": [],
        },
        prev_status=prev,
        scanned_at_ts=1_700_001_200.0,
        navi_has_alien=True,
    )
    assert reset_after["fleet_assembled"] is False
    assert reset_after["remaining_ships"] == {}
