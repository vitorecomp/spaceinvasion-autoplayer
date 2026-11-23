"""Unit tests for the header speed-bonus HTML parser and GameState codec round trip."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from zoneinfo import ZoneInfo

from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    Resources,
    SpeedBonusStatus,
    SpeedBonusTier,
    game_state_from_dict,
    game_state_to_dict,
)
from backend.parsing import parse_home_metadata, parse_speed_bonus

ACTIVE_SPEED_BONUS_HTML = """
<html><body>
<table class="ecoshadow"><tbody>
  <tr onmouseover="onShowSpeedUpInfo();" onmouseout="onHideSpeedUpInfo();">
    <td class="nachricht"></td>
    <td class="nachricht"> speed bonus: <b><span style="color:#11B16E"> active </span></b></td>
    <td class="nachricht"></td>
  </tr>
</tbody></table>
<div style="display:none;position:relative;" id="speedup.info">
  <table style="width:100%"><tbody><tr>
    <td><div>The SpaceInvasion Speed-Up System</div></td>
    <td>
      <table class="ecoshadow"><tbody>
        <tr><td class="nachricht"></td><td class="nachricht"> active factor: </td><td class="nachricht"></td><td class="nachricht" stlye="white-space:nowrap;"> x20.0 </td><td class="nachricht"></td></tr>
        <tr><td class="nachricht"></td><td class="nachricht"> active until: </td><td class="nachricht"></td><td class="nachricht" stlye="white-space:nowrap;"> 2026-11-24 06:00:26 </td><td class="nachricht"></td></tr>
        <tr><td class="nachricht"></td><td class="nachricht"> Spice 1st: </td><td class="nachricht"></td><td class="nachricht" stlye="white-space:nowrap;"> 7.899.048.086.714 </td><td class="nachricht"></td></tr>
        <tr><td class="nachricht"></td><td class="nachricht"> Spice (own Account): </td><td class="nachricht"></td><td class="nachricht" stlye="white-space:nowrap;"> 142.645.239 </td><td class="nachricht"></td></tr>
        <tr><td class="nachricht"></td><td class="nachricht"> current factor: </td><td class="nachricht"></td><td class="nachricht" stlye="white-space:nowrap;"> x20 (0%) </td><td class="nachricht"></td></tr>
        <tr><td class="rahmen" colspan="5" align="center"> points for next activation </td></tr>
        <tr><td class="nachricht"></td><td class="nachricht" align="right" colspan="3" stlye="white-space:nowrap;"> 192.632 [left 1.908] </td><td class="nachricht"></td></tr>
      </tbody></table>
    </td>
    <td>
      <table class="chat_background"><tbody>
        <tr><td colspan="2"> RETRO - SpeedUp </td></tr>
        <tr><td>&lt;0.2%: </td><td> 20x </td></tr>
        <tr><td>&lt;0.5%: </td><td> 10x </td></tr>
        <tr><td>&lt;1%: </td><td> 5x </td></tr>
        <tr><td>&lt;2%: </td><td> 3x </td></tr>
        <tr><td>&lt;5%: </td><td> 2x </td></tr>
        <tr><td>&lt;10%: </td><td> 1.5x </td></tr>
      </tbody></table>
    </td>
  </tr></tbody></table>
</div>
</body></html>
"""

INACTIVE_SPEED_BONUS_HTML = """
<html><body>
<table><tbody>
  <tr onmouseover="onShowSpeedUpInfo();">
    <td class="nachricht"> speed bonus: <b><span style="color:#CC3333"> inactive </span></b></td>
  </tr>
</tbody></table>
<div id="speedup.info">
  <table><tbody>
    <tr><td> active factor: </td><td> - </td></tr>
    <tr><td> active until: </td><td> - </td></tr>
    <tr><td> Spice 1st: </td><td> 7.899.048.086.714 </td></tr>
    <tr><td> Spice (own Account): </td><td> 142.645.239 </td></tr>
    <tr><td> current factor: </td><td> x20 (0%) </td></tr>
    <tr><td colspan="2"> points for next activation </td></tr>
    <tr><td colspan="2"> 192.632 [left 1.908] </td></tr>
  </tbody></table>
</div>
</body></html>
"""


def test_parse_speed_bonus_full_active_block() -> None:
    sb = parse_speed_bonus(ACTIVE_SPEED_BONUS_HTML)
    assert sb is not None
    assert sb.active is True
    assert sb.active_factor == 20.0
    assert sb.active_until_text == "2026-11-24 06:00:26"
    expected_ts = datetime(2026, 11, 24, 6, 0, 26, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()
    assert sb.active_until_ts == expected_ts
    assert datetime.fromtimestamp(sb.active_until_ts, tz=timezone.utc) == datetime(
        2026, 11, 24, 5, 0, 26, tzinfo=timezone.utc
    )
    assert sb.spice_first == 7_899_048_086_714
    assert sb.spice_own == 142_645_239
    assert sb.current_factor == 20.0
    assert sb.points_goal == 192_632
    assert sb.points_left == 1_908
    assert sb.tiers == (
        SpeedBonusTier(0.2, 20.0),
        SpeedBonusTier(0.5, 10.0),
        SpeedBonusTier(1.0, 5.0),
        SpeedBonusTier(2.0, 3.0),
        SpeedBonusTier(5.0, 2.0),
        SpeedBonusTier(10.0, 1.5),
    )

    # parse_home_metadata keeps returning speedup_factor as before.
    _pid, spd, _newbie, _queues, _alerts = parse_home_metadata(ACTIVE_SPEED_BONUS_HTML)
    assert spd == 20.0


def test_parse_speed_bonus_missing_block_returns_none() -> None:
    assert parse_speed_bonus("") is None
    assert parse_speed_bonus("<html><body><div>Hello world</div></body></html>") is None
    # Legacy minimal test HTML with only "active factor" and body text mentioning "fleet speed bonus".
    minimal = (
        "<html><body><div>active factor: x4.0</div>"
        "<div>The points 'fleet speed bonus' are activated later.</div></body></html>"
    )
    assert parse_speed_bonus(minimal) is None


def test_parse_speed_bonus_inactive_block() -> None:
    sb = parse_speed_bonus(INACTIVE_SPEED_BONUS_HTML)
    assert sb is not None
    assert sb.active is False
    assert sb.active_factor is None
    assert sb.active_until_text is None
    assert sb.active_until_ts is None
    assert sb.spice_first == 7_899_048_086_714
    assert sb.spice_own == 142_645_239
    assert sb.current_factor == 20.0
    assert sb.points_goal == 192_632
    assert sb.points_left == 1_908
    assert sb.tiers == ()

    # Status row alone with "not active" also yields active=False and None fields.
    status_only = '<table><tr onmouseover="onShowSpeedUpInfo();"><td>speed bonus: not active</td></tr></table>'
    sb_only = parse_speed_bonus(status_only)
    assert sb_only == SpeedBonusStatus(active=False)


def test_parse_speed_bonus_odd_html_never_raises() -> None:
    assert parse_speed_bonus(None) is None
    assert parse_speed_bonus(12345) is None
    odd_html = (
        '<tr onmouseover="onShowSpeedUpInfo();"><td>speed bonus: ???</td></tr>'
        '<div id="speedup.info"><table>'
        f"<tr><td>active factor:</td><td>x{'9' * 500}</td></tr>"
        "<tr><td>active until:</td><td>2026-99-99 99:99:99</td></tr>"
        "<tr><td>Spice 1st:</td><td>not-a-number</td></tr>"
        "<tr><td>Spice (own Account):</td><td></td></tr>"
        "<tr><td>current factor:</td><td>nope</td></tr>"
        "<tr><td>points for next activation</td></tr>"
        "<tr><td>192.632</td></tr>"
        "<tr><td>&lt;bad%:</td><td>20x</td></tr>"
        "<tr><td>&lt;0.5%:</td><td>badx</td></tr>"
        "</table></div>"
    )
    sb = parse_speed_bonus(odd_html)
    assert sb is not None
    assert sb.active is None
    assert sb.active_factor is None
    assert sb.active_until_text == "2026-99-99 99:99:99"
    assert sb.active_until_ts is None
    assert sb.spice_first is None
    assert sb.spice_own is None
    assert sb.current_factor is None
    assert sb.points_goal == 192_632
    assert sb.points_left is None
    assert sb.tiers == ()


def test_game_state_codec_round_trip_with_speed_bonus() -> None:
    sb = parse_speed_bonus(ACTIVE_SPEED_BONUS_HTML)
    assert sb is not None
    planet = PlanetState(
        planet_id=12476,
        name="Home",
        coords="02:380:12",
        planet_type="normal",
        temperature=25,
        fields_used=50,
        fields_max=250,
        resources=Resources(1000, 2000, 3000, 4000),
        storage=Resources(100000, 100000, 100000, 100000),
        energy=EnergyBalance(1000, 500),
    )
    state = GameState(
        universe_id=31,
        user_id=103603,
        nickname="cmdr",
        timestamp=1_795_400_000.0,
        planets=(planet,),
        active_planet_id=12476,
        speedup_factor=20.0,
        speed_bonus=sb,
    )
    encoded = json.dumps(game_state_to_dict(state), allow_nan=False)
    decoded = game_state_from_dict(json.loads(encoded))
    assert decoded.speed_bonus == sb
    assert decoded.speedup_factor == 20.0

    # Legacy serialized state without speed_bonus key decodes cleanly to None.
    legacy = game_state_to_dict(state)
    legacy.pop("speed_bonus")
    assert game_state_from_dict(legacy).speed_bonus is None

    # Corrupt speed_bonus payload never raises.
    corrupt = game_state_to_dict(state)
    corrupt["speed_bonus"] = {
        "active": "yes",
        "active_factor": "nan",
        "spice_first": -5,
        "points_left": "bad",
        "tiers": [{"max_spice_share_pct": "bad", "factor": 20}, {"max_spice_share_pct": 0.2, "factor": 20.0}],
    }
    decoded_corrupt = game_state_from_dict(corrupt)
    assert decoded_corrupt.speed_bonus is not None
    assert decoded_corrupt.speed_bonus.active is None
    assert decoded_corrupt.speed_bonus.active_factor is None
    assert decoded_corrupt.speed_bonus.spice_first == 0
    assert decoded_corrupt.speed_bonus.points_left is None
    assert decoded_corrupt.speed_bonus.tiers == (SpeedBonusTier(0.2, 20.0),)
