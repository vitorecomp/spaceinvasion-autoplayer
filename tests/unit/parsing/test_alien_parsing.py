"""Unit tests for `backend.parsing.alien` (`parse_alien_page`, `extract_visible_main_text`)."""

from __future__ import annotations

from backend.parsing import extract_visible_main_text, parse_alien_page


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
