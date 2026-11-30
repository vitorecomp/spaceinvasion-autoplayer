"""Step 2 (`internalSendFleet`) dry-run inspection: select radio, fill optional cargo, never launch."""

from __future__ import annotations

from collections.abc import Mapping

from bs4 import BeautifulSoup
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By

from backend.core.model import PlannedAction
from backend.parsing.fleet_page import parse_send_fleet_mission_block
from backend.parsing.models import Resources
from backend.session.client._protocols import WebElementLike, supports_direct_dom_selectors
from backend.session.executor._dom import click_visible_element, safe_click
from backend.session.executor._fleet_errors import pick_send_fleet_form_css
from backend.session.executor._fleet_radio import (
    collect_available_mission_radio_values,
    match_mission_radio,
    resolve_mission_radio_selector,
)
from backend.session.executor._fleet_step2 import (
    build_launch_css,
    collect_cargo_input_names,
    fill_cargo_inputs_with_readback,
)
from backend.session.executor._fleet_step2_controls import build_step2_inspect_details
from backend.session.executor._fleet_step2_speed import select_step2_speed_pct
from backend.session.executor._protocols import BrowserClientLike
from backend.session.executor._types import ExecutionResult


def _cargo_dict(cargo: Resources) -> dict[str, int]:
    return {
        "pig_iron": max(0, int(cargo.pig_iron)),
        "metal": max(0, int(cargo.metal)),
        "kryptonite": max(0, int(cargo.kryptonite)),
        "spice": max(0, int(cargo.spice)),
    }


def _select_step2_radio(
    client: BrowserClientLike,
    send_soup: BeautifulSoup,
    form_css: str,
    mission_kind: str,
) -> tuple[WebElementLike | None, bool, str | None, str | None, str | None]:
    mission_radio = None
    if supports_direct_dom_selectors(client.driver):
        if radio_css := resolve_mission_radio_selector(send_soup, form_css, mission_kind):
            try:
                matched = list(client.driver.find_elements(By.CSS_SELECTOR, radio_css))
                mission_radio = matched[0] if len(matched) == 1 else None
            except WebDriverException:
                mission_radio = None
    if mission_radio is None:
        try:
            radios = list(client.driver.find_elements(By.CSS_SELECTOR, f'{form_css} input[type="radio"]'))
        except WebDriverException:
            radios = []
        mission_radio = match_mission_radio(send_soup, form_css, radios, mission_kind)
    if mission_radio is None:
        return None, False, None, None, None
    radio_val: str | None = None
    radio_id: str | None = None
    radio_name: str | None = None
    radio_selected = False
    try:
        radio_val = str(mission_radio.get_attribute("value") or "")
        radio_id = str(mission_radio.get_attribute("id") or "")
        radio_name = str(mission_radio.get_attribute("name") or "")
        if not mission_radio.is_selected():
            if mission_kind == "COLONIZE-RK":
                click_visible_element(client, mission_radio)
            else:
                safe_click(client, mission_radio)
        radio_selected = bool(mission_radio.is_selected())
    except WebDriverException:
        radio_selected = False
    return mission_radio, radio_selected, radio_val, radio_id, radio_name


def _fill_inspect_cargo(
    client: BrowserClientLike,
    eff_form_css: str,
    mission_kind: str,
    cargo_resources: Resources | None,
    *,
    send_soup: BeautifulSoup | None = None,
) -> tuple[bool, list[str], dict[str, int] | None, dict[str, str] | None]:
    if cargo_resources is None or cargo_resources.is_zero():
        return True, [], None, None
    cargo_requested = _cargo_dict(cargo_resources)
    try:
        cargo_ok, seen_inputs, filled_cargo = fill_cargo_inputs_with_readback(
            client,
            eff_form_css,
            cargo_resources,
            require_visible=(mission_kind in ("COLONIZE", "COLONIZE-RK")),
            send_soup=send_soup,
        )
    except WebDriverException:
        return False, [], cargo_requested, {}
    return cargo_ok, seen_inputs, cargo_requested, filled_cargo


def inspect_step2_mission_form(
    client: BrowserClientLike,
    *,
    action: PlannedAction,
    send_html: str,
    send_soup: BeautifulSoup,
    form_css: str,
    mission_kind: str,
    ships_to_send: Mapping[str, int],
    coords_s: str,
    target_coords: str,
    cargo_resources: Resources | None = None,
    speed_pct: int | None = None,
) -> ExecutionResult:
    """Walk Step 2 (`internalSendFleet`), select mission radio + optional speed/cargo without launching."""
    client._switch_frame("F_Hauptframe")
    mission_radio, radio_selected, radio_val, radio_id, radio_name = _select_step2_radio(
        client, send_soup, form_css, mission_kind
    )
    spd_ok, sel_spd, spd_opts = select_step2_speed_pct(client, send_soup, form_css, speed_pct)
    try:
        live_html = str(client.driver.page_source or "")
    except WebDriverException:
        live_html = ""
    eff_html = live_html if live_html.strip() else send_html
    eff_soup = BeautifulSoup(eff_html or "", "html.parser")
    eff_form_css = pick_send_fleet_form_css(eff_soup) or form_css
    eff_launch_css = build_launch_css(eff_form_css)

    cargo_ok, seen_cargo_inputs, cargo_requested, filled_cargo = _fill_inspect_cargo(
        client, eff_form_css, mission_kind, cargo_resources, send_soup=eff_soup
    )
    try:
        launch_btn_found = bool(list(client.driver.find_elements(By.CSS_SELECTOR, eff_launch_css)))
    except WebDriverException:
        launch_btn_found = eff_soup.select_one(eff_launch_css) is not None

    block = parse_send_fleet_mission_block(eff_html, mission_kind)
    val_ok = (
        (mission_radio is not None)
        and launch_btn_found
        and (block is None)
        and cargo_ok
        and (speed_pct is None or spd_ok)
    )
    val_err: str | None = block[0] if block is not None else None
    if val_err is None and mission_radio is None:
        val_err = f"{mission_kind.title()} mission radio not found on internalSendFleet."
    if val_err is None and not cargo_ok:
        val_err = (
            "Resource cargo inputs could not be confirmed on internalSendFleet "
            f"(found inputs: {', '.join(seen_cargo_inputs[:10]) or 'none'})."
        )
    if val_err is None and not launch_btn_found:
        val_err = f"{mission_kind.title()} launch button not found on internalSendFleet."
    if val_err is None and speed_pct is not None and not spd_ok:
        val_err = f"Speed {speed_pct}% option not found on internalSendFleet."

    details = build_step2_inspect_details(
        origin_planet_id=int(action.planet_id),
        coords_s=coords_s,
        target_coords=target_coords,
        ships_to_send=ships_to_send,
        eff_form_css=eff_form_css,
        launch_btn_found=launch_btn_found,
        available_missions=collect_available_mission_radio_values(eff_soup),
        cargo_inputs_found=collect_cargo_input_names(eff_soup, eff_form_css),
        step2_block=block[0] if block is not None else None,
        eff_html=eff_html,
        eff_soup=eff_soup,
        mission_kind=mission_kind,
        mission_radio_found=mission_radio is not None,
        radio_selected=radio_selected,
        radio_val=radio_val,
        radio_id=radio_id,
        speed_pct=sel_spd,
        speed_selected=spd_ok if speed_pct is not None else None,
        speed_options=spd_opts,
        radio_name=radio_name,
        cargo_requested=cargo_requested,
        filled_cargo=filled_cargo,
    )
    spd_note = f", speed {sel_spd}%" if sel_spd is not None else ""
    msg = (
        f"[DRY-RUN] {mission_kind.title()} Step 2 ready on [{coords_s}] -> [{target_coords}] "
        f"({sum(int(v) for v in ships_to_send.values() if int(v) > 0)} ships{spd_note}, launch not clicked)."
        if val_ok
        else f"[DRY-RUN] {mission_kind.title()} Step 2 incomplete on [{coords_s}] -> [{target_coords}]: {val_err}"
    )
    return ExecutionResult(
        executed=False,
        dry_run=True,
        action=action,
        message=msg,
        validated=val_ok,
        validation_error=val_err,
        details=details,
    )


__all__ = ["inspect_step2_mission_form"]
