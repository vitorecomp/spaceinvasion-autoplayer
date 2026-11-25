"""Unit tests for Step 2 form-control inspection helpers, redaction, and `COLONIZE_INSPECT` guards."""

from __future__ import annotations

from unittest.mock import MagicMock

from bs4 import BeautifulSoup
import pytest

from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.api.handlers._exec_fleet import ColonizeParams
from backend.runtime.api.validation import ApiRequestError, coerce_params
from backend.session.executor import ActionExecutor
from backend.session.executor._fleet_step2_controls import collect_step2_form_controls, redact_step2_html
from backend.session.executor._types import DRY_INSPECT_KINDS, SUPPORTED_EXECUTOR_KINDS


def test_colonize_params_inspect_flag_validation() -> None:
    registry = build_command_registry()
    spec = registry.get("colonize")
    assert spec is not None and spec.params_type is ColonizeParams

    parsed_default = coerce_params(ColonizeParams, {"target_coords": "02:289:08"})
    assert parsed_default.inspect is False
    assert parsed_default.dry_run is False

    parsed_inspect = coerce_params(ColonizeParams, {"target_coords": "02:289:08", "inspect": True})
    assert parsed_inspect.inspect is True

    with pytest.raises(ApiRequestError):
        coerce_params(ColonizeParams, {"target_coords": "02:289:08", "inspect": "true"})


def test_redact_step2_html_and_collect_controls_all_markup_shapes() -> None:
    raw_html = """
    <html><body>
      <form id="fav_form" action="indexInternal.es?action=internalFleet&sid=SECRET_QS_SID" method="POST">
        <button type="submit">Save Fav</button>
      </form>
      <form id="send_fleet_form" action="indexInternal.es?action=internalSendFleet&step=launch&sid=SECRET_QS_SID" method="POST">
        <input type="hidden" name="sid" value="SECRET_HIDDEN_VAL"/>
        <input type="hidden" value="SECRET_VAL_FIRST" id="token"/>
        <label><input type="radio" id="mission_4" name="mission" value="4"/> Colonize</label>
        <table><tr><td><input type="checkbox" id="rk_cb" name="raid_colony" value="1"/></td><td>[RK] Raid colony (max 2)</td></tr></table>
        <label for="rk_mode">Settlement mode</label>
        <select id="rk_mode" name="rk_mode">
          <option value="0" selected="selected">Normal colony</option>
          <option value="1">Raid colony [RK]</option>
        </select>
        <input type="text" name="roheisen" value="0" aria-label="Pig iron cargo"/>
        <input type="submit" value="Launch Fleet"/>
      </form>
    </body></html>
    """
    redacted_html = redact_step2_html(raw_html)
    assert "SECRET_QS_SID" not in redacted_html
    assert "SECRET_HIDDEN_VAL" not in redacted_html
    assert "SECRET_VAL_FIRST" not in redacted_html
    assert "sid=REDACTED" in redacted_html

    soup = BeautifulSoup(redacted_html, "html.parser")
    controls = collect_step2_form_controls(
        soup,
        'form[action*="internalSendFleet"]',
        selected_radio_id="mission_4",
        selected_radio_val="4",
        selected_radio_checked=True,
    )
    by_name = {c["name"] or c["id"] or c["type"]: c for c in controls}

    assert by_name["sid"]["value"] == "REDACTED"
    assert by_name["sid"]["hidden"] is True
    assert by_name["token"]["value"] == "REDACTED"

    radio_m4 = next(c for c in controls if c["id"] == "mission_4")
    assert radio_m4["checked"] is True
    assert radio_m4["label"] == "Colonize"
    assert radio_m4["in_send_form"] is True

    cb_rk = by_name["raid_colony"]
    assert cb_rk["type"] == "checkbox"
    assert cb_rk["checked"] is False
    assert "[RK] Raid colony (max 2)" in str(cb_rk["label"])

    sel_rk = by_name["rk_mode"]
    assert sel_rk["tag"] == "select"
    assert sel_rk["label"] == "Settlement mode"
    assert sel_rk["options"] == [
        {"value": "0", "text": "Normal colony", "selected": True, "disabled": False},
        {"value": "1", "text": "Raid colony [RK]", "selected": False, "disabled": False},
    ]

    fav_btn = next(c for c in controls if c["tag"] == "button")
    assert fav_btn["in_send_form"] is False
    assert fav_btn["label"] == "Save Fav"


def test_colonize_inspect_kind_never_launches_even_when_executor_not_dry_run() -> None:
    assert "COLONIZE_INSPECT" in SUPPORTED_EXECUTOR_KINDS
    assert "COLONIZE_INSPECT" in DRY_INSPECT_KINDS
    assert "COLONIZE" not in DRY_INSPECT_KINDS

    p0 = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=100,
        fields_max=250,
        resources=Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(500, 200),
        ships={"s8": 0},
    )
    st = GameState(universe_id=31, user_id=103603, nickname="op", timestamp=1_700_000_000.0, planets=(p0,))
    act = PlannedAction(
        "P2",
        "COLONIZE_INSPECT",
        101,
        "02:380:12",
        "Colonize -> 02:289:08",
        "API colonize inspect",
        target_id=8,
        target_level=1,
        executable_now=True,
    )
    ex = ActionExecutor(dry_run=False, allow_colonize=False, action_delay_range=(0.0, 0.0))
    res = ex.execute_action(MagicMock(), st, act)
    assert res.executed is False
    assert res.dry_run is True
    assert "no colony ship (s8)" in res.message
