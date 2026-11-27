"""Unit tests for defender battle-report parsing, unit losses, unparseable loot, and role classification."""

from __future__ import annotations

from backend.parsing import (
    InboxMessage,
    classify_battle_report_defender_role,
    parse_inbox_messages_html,
)


def test_defender_battle_report_preserves_own_coords_against_exclude_coords() -> None:
    """When our planet is attacked, `exclude_coords` must NOT overwrite msg.coords with the attacker's origin."""
    en_html = """
    <table><tr id="msg_8101">
      <td><input type="checkbox" name="check_8101" value="8101"/></td>
      <td>2026-11-27 04:15:00</td>
      <td>Fleet Command</td>
      <td>
        Battle report [02:380:12]
        <div class="si-expanded-body" data-si-expanded="1">
          Attacker FarFoe [02:381:05] against Defender Hero [02:380:12].
          Attacker won the battle!
          Plundered Pig iron: 450.000 Metal: 350.000 Kryptonite: 200.000 Spice: 100.000.
        </div>
      </td>
    </tr></table>
    """
    msgs = parse_inbox_messages_html(en_html, folder_type="battle", exclude_coords=("02:380:12", "02:380:13"))
    assert len(msgs) == 1
    msg = msgs[0]
    assert msg.category == "battle_report"
    assert msg.coords == "02:380:12"
    assert msg.parsed_data["attacker"] == "FarFoe"
    assert msg.parsed_data["defender"] == "Hero"
    assert msg.parsed_data["outcome"] == "win"
    assert msg.parsed_data["loot"] == {
        "pig_iron": 450_000,
        "metal": 350_000,
        "kryptonite": 200_000,
        "spice": 100_000,
    }
    assert "loot_unknown" not in msg.parsed_data

    de_html = """
    <table><tr id="msg_8102">
      <td><input type="checkbox" name="check_8102" value="8102"/></td>
      <td>2026-11-27 04:20:00</td>
      <td>Flottenkommando</td>
      <td>
        Kampfbericht [02:380:12]
        <div class="si-expanded-body" data-si-expanded="1">
          Angreifer Feind [02:399:08] gegen Verteidiger Hero [02:380:12].
          Erbeutet Roheisen: 600.000 Metall: 500.000 Kryptonit: 100.000 Spice: 50.000.
        </div>
      </td>
    </tr></table>
    """
    msgs_de = parse_inbox_messages_html(de_html, folder_type="battle", exclude_coords=("02:380:12",))
    assert len(msgs_de) == 1
    assert msgs_de[0].coords == "02:380:12"
    assert msgs_de[0].parsed_data["attacker"] == "Feind"
    assert msgs_de[0].parsed_data["defender"] == "Hero"
    assert msgs_de[0].parsed_data["loot"] == {
        "pig_iron": 600_000,
        "metal": 500_000,
        "kryptonite": 100_000,
        "spice": 50_000,
    }


def test_parse_defender_ship_and_defense_losses_isolated_from_attacker_losses() -> None:
    """Defender ship/defense unit losses are extracted cleanly without mixing in attacker casualties."""
    popup_html = """
    <table><tr id="msg_8201">
      <td><input type="checkbox" name="check_8201" value="8201"/></td>
      <td>2026-11-27 04:30:00</td>
      <td>Fleet Command</td>
      <td>
        Battle report [02:380:12]
        <div class="si-expanded-body" data-si-expanded="1">
          Attacker RaiderX [02:390:01] against Defender Hero [02:380:12].
          Attacker won the battle!
          Plundered Pig iron: 500.000 Metal: 400.000 Kryptonite: 200.000 Spice: 50.000.
          <table>
            <tr><th colspan="4">Attacker RaiderX</th></tr>
            <tr><th>Unit</th><th>Start</th><th>Remaining</th><th>Lost</th></tr>
            <tr><td>Battleship</td><td>100</td><td>97</td><td>3</td></tr>
            <tr><th colspan="4">Defender Hero</th></tr>
            <tr><th>Unit</th><th>Start</th><th>End</th></tr>
            <tr><td>Small transport</td><td>20</td><td>14</td></tr>
            <tr><td>Solar cells</td><td>50</td><td>40</td></tr>
            <tr><td>Laser cannon battery</td><td>30</td><td>18</td></tr>
          </table>
        </div>
      </td>
    </tr></table>
    """
    msgs = parse_inbox_messages_html(popup_html, folder_type="battle", exclude_coords=("02:380:12",))
    assert len(msgs) == 1
    pd = msgs[0].parsed_data
    assert pd["defender_lost_ships"] == {"s1": 6, "s9": 10}
    assert pd["defender_lost_defense"] == {"d2": 12}
    assert pd["attacker_lost_ships"] == {"s13": 3}

    # Text fallback + JSON self flags also populate defender losses accurately.
    json_html = """
    <table><tr id="msg_8202">
      <td><input type="checkbox" name="check_8202" value="8202"/></td>
      <td>2026-11-27 04:35:00</td>
      <td>Fleet Command</td>
      <td>
        <div class="si-expanded-body" data-si-expanded="1"
             data-battle-json='{"ok":true,"id":8202,"winner":1,"rounds":3,"attacker":{"name":"RaiderX","self":false,"lost":50000,"lost_ships":{"s13":2}},"defender":{"name":"Hero","self":true,"lost":120000,"lost_ships":{"s1":15},"lost_defense":{"d1":40}},"stolen":[{"r":1,"v":500000},{"r":2,"v":600000},{"r":3,"v":0},{"r":4,"v":0}]}'>
          Battle report [02:380:12]
        </div>
      </td>
    </tr></table>
    """
    msgs_j = parse_inbox_messages_html(json_html, folder_type="battle", exclude_coords=("02:380:12",))
    assert len(msgs_j) == 1
    pd_j = msgs_j[0].parsed_data
    assert pd_j["defender_self"] is True
    assert pd_j["defender_lost_ships"] == {"s1": 15}
    assert pd_j["defender_lost_defense"] == {"d1": 40}
    assert pd_j["attacker_lost_ships"] == {"s13": 2}
    assert pd_j["loot"] == {"pig_iron": 500_000, "metal": 600_000, "kryptonite": 0, "spice": 0}


def test_unparseable_vs_known_zero_loot_and_strict_own_raid_rejection() -> None:
    """Unparseable battle reports set `loot_unknown=True`; 0-loot wins/defenses do not; own raids reject."""
    stub_html = """
    <table><tr id="msg_8301">
      <td><input type="checkbox" name="check_8301" value="8301"/></td>
      <td>2026-11-27 04:40:00</td>
      <td>Fleet Command</td>
      <td><a onclick="showBattleReport(8301);">Battle report [02:380:12]</a></td>
    </tr></table>
    """
    msgs_stub = parse_inbox_messages_html(stub_html, folder_type="battle", exclude_coords=("02:380:12",))
    assert len(msgs_stub) == 1
    assert msgs_stub[0].coords == "02:380:12"
    assert msgs_stub[0].parsed_data.get("loot_unknown") is True

    garbled_html = """
    <table><tr id="msg_8302">
      <td><input type="checkbox" name="check_8302" value="8302"/></td>
      <td>2026-11-27 04:41:00</td>
      <td>Fleet Command</td>
      <td>
        Battle report [02:380:12]
        <div class="si-expanded-body" data-si-expanded="1">
          Attacker RaiderY [02:395:02] against Defender Hero [02:380:12].
          Attacker won the battle! Plundered: ???
        </div>
      </td>
    </tr></table>
    """
    msgs_garb = parse_inbox_messages_html(garbled_html, folder_type="battle", exclude_coords=("02:380:12",))
    assert msgs_garb[0].parsed_data.get("loot_unknown") is True

    zero_win_html = """
    <table><tr id="msg_8303">
      <td><input type="checkbox" name="check_8303" value="8303"/></td>
      <td>2026-11-27 04:42:00</td>
      <td>Fleet Command</td>
      <td>
        Battle report [02:380:12]
        <div class="si-expanded-body" data-si-expanded="1">
          Attacker RaiderZ [02:395:03] against Defender Hero [02:380:12].
          Attacker won the battle! Plundered Pig iron: 0 Metal: 0 Kryptonite: 0 Spice: 0.
        </div>
      </td>
    </tr></table>
    """
    msgs_zero = parse_inbox_messages_html(zero_win_html, folder_type="battle", exclude_coords=("02:380:12",))
    assert "loot_unknown" not in msgs_zero[0].parsed_data

    # Strict role classification: own raid MUST be rejected even with poisoned coords.
    poisoned_raid = InboxMessage(
        msg_uid="id:8399",
        server_msg_id="8399",
        folder_type="battle",
        category="battle_report",
        coords="02:380:12",
        subject="Battle report [02:399:01]",
        body_text="Attacker Hero [02:380:12] against Defender Pirate [02:399:01]. Attacker won!",
        parsed_data={"battle_id": "8399", "attacker": "Hero", "defender": "Pirate", "loot": {"metal": 2_000_000}},
    )
    assert classify_battle_report_defender_role(poisoned_raid, own_coords=("02:380:12",), own_nick="Hero") == (
        False,
        "",
    )
