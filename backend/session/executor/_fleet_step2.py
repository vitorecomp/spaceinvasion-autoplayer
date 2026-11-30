"""Step 2 (`internalSendFleet`) transport cargo input filling and LAUNCH form submission."""

from __future__ import annotations

from bs4 import BeautifulSoup
from selenium.common.exceptions import (
    ElementNotInteractableException,
    NoSuchElementException,
    StaleElementReferenceException,
    WebDriverException,
)
from selenium.webdriver.common.by import By

from backend.core.model import PlannedAction
from backend.core.page_purpose import note_requested_page
from backend.core.redaction import redact_sensitive
from backend.parsing.models import Resources
from backend.session.client._protocols import WebElementLike, supports_direct_dom_selectors
from backend.session.executor._dom import click_visible_element, safe_click
from backend.session.executor._fleet_errors import log_fleet_diag, pick_send_fleet_form_css
from backend.session.executor._fleet_radio import match_mission_radio, resolve_mission_radio_selector
from backend.session.executor._fleet_step1 import pace_and_mark_nav
from backend.session.executor._fleet_step2_cargo import (
    TRANSPORT_INPUT_CANDIDATES as _TRANSPORT_INPUT_CANDIDATES,
)
from backend.session.executor._fleet_step2_cargo import (
    collect_cargo_input_names,
    fill_cargo_inputs_with_readback,
    fill_transport_cargo_inputs,
)
from backend.session.executor._fleet_step2_checks import build_missing_radio_result
from backend.session.executor._fleet_step2_escape import fill_escape_step2_cargo
from backend.session.executor._fleet_step2_speed import select_step2_speed_pct
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import ExecutionResult


def build_launch_css(form_css: str) -> str:
    """Build the multi-dialect CSS selector for the Step 2 fleet LAUNCH submit button."""
    return (
        f'{form_css} input[type="submit"], '
        f'{form_css} button[type="submit"], '
        f"{form_css} input#goButton, "
        f"{form_css} input.fleet-start-button, "
        f'{form_css} input[onclick*="startFleet"]'
    )


def _fill_step2_cargo_or_abort(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    *,
    action: PlannedAction,
    mission_kind: str,
    form_css: str,
    tname_s: str,
    cargo_resources: Resources,
    require_visible: bool = False,
    send_soup: BeautifulSoup | None = None,
) -> ExecutionResult | None:
    ctx.sleeper(0.15)
    cargo_ok, seen_cargo_inputs = fill_transport_cargo_inputs(
        client, form_css, cargo_resources, require_visible=require_visible, send_soup=send_soup
    )
    if cargo_ok:
        return None
    log_fleet_diag(
        "transport_cargo_inputs_missing",
        {
            "mission_kind": mission_kind,
            "target": tname_s,
            "form_css": form_css,
            "seen_inputs": seen_cargo_inputs[:30],
            "cargo": {
                "pig_iron": cargo_resources.pig_iron,
                "metal": cargo_resources.metal,
                "kryptonite": cargo_resources.kryptonite,
                "spice": cargo_resources.spice,
            },
        },
    )
    label = "Transport" if mission_kind in ("TRANSPORT", "TELEPORT") else "Colonize"
    return ExecutionResult(
        executed=False,
        dry_run=False,
        action=action,
        message=(
            f"Aborted: {label} resource inputs could not be confirmed on internalSendFleet "
            f"(found inputs: {', '.join(seen_cargo_inputs[:10]) or 'none'})."
        ),
        validated=False,
        validation_error=f"{label} resource inputs missing on internalSendFleet.",
    )


def _log_missing_launch_button(
    client: BrowserClientLike,
    *,
    send_html: str,
    mission_kind: str,
    tname_s: str,
    form_css: str,
    mission_radio: WebElementLike | None,
) -> None:
    post_click_html = str(client.driver.page_source or send_html or "")
    post_soup = BeautifulSoup(post_click_html, "html.parser")
    log_fleet_diag(
        "launch_button_missing",
        {
            "mission_kind": mission_kind,
            "target": tname_s,
            "selected_radio_val": str(mission_radio.get_attribute("value") or "") if mission_radio else None,
            "selected_radio_id": str(mission_radio.get_attribute("id") or "") if mission_radio else None,
            "selected_radio_name": str(mission_radio.get_attribute("name") or "") if mission_radio else None,
            "form_css": form_css,
            "forms_tail": [str(redact_sensitive(str(f)))[-3500:] for f in post_soup.find_all("form")],
            "page_text": " ".join(post_soup.get_text(" ", strip=True).split())[:1500],
        },
    )


def _apply_step2_speed_and_cargo(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    *,
    action: PlannedAction,
    send_soup: BeautifulSoup,
    form_css: str,
    mission_kind: str,
    tname_s: str,
    cargo_resources: Resources | None,
    speed_pct: int | None,
) -> ExecutionResult | None:
    if speed_pct is not None:
        spd_ok, _sel_spd, _avail_spd = select_step2_speed_pct(client, send_soup, form_css, speed_pct)
        if not spd_ok:
            msg = f"Aborted: Speed {speed_pct}% option could not be selected on internalSendFleet."
            return ExecutionResult(False, False, action, msg, validated=False, validation_error=msg)
    if cargo_resources is None or cargo_resources.is_zero():
        return None
    if mission_kind in ("TRANSPORT", "TELEPORT", "COLONIZE", "COLONIZE-RK"):
        return _fill_step2_cargo_or_abort(
            ctx,
            client,
            action=action,
            mission_kind=mission_kind,
            form_css=form_css,
            tname_s=tname_s,
            cargo_resources=cargo_resources,
            require_visible=(mission_kind in ("COLONIZE", "COLONIZE-RK")),
            send_soup=send_soup,
        )
    if mission_kind == "ESCAPE":
        fill_escape_step2_cargo(
            ctx,
            client,
            form_css=form_css,
            tname_s=tname_s,
            cargo_resources=cargo_resources,
            available_inputs=collect_cargo_input_names(send_soup, form_css),
            fill_fn=fill_transport_cargo_inputs,
            send_soup=send_soup,
        )
    return None


def submit_step2_launch(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    *,
    action: PlannedAction,
    send_html: str,
    send_soup: BeautifulSoup,
    form_css: str,
    mission_kind: str,
    tname_s: str,
    cargo_resources: Resources | None,
    speed_pct: int | None = None,
) -> tuple[str | None, ExecutionResult | None]:
    """Select Step 2 mission radio, optional speed/cargo, and click LAUNCH."""
    client._switch_frame("F_Hauptframe")
    launch_css = build_launch_css(form_css)
    nav_token2: str | None = None
    paced2 = False
    mission_radio: WebElementLike | None = None

    for attempt in range(2):
        try:
            mission_radio = None
            radios: list[WebElementLike] = []
            if supports_direct_dom_selectors(client.driver):
                if radio_css := resolve_mission_radio_selector(send_soup, form_css, mission_kind):
                    matched = list(client.driver.find_elements(By.CSS_SELECTOR, radio_css))
                    mission_radio = matched[0] if len(matched) == 1 else None
            if mission_radio is None:
                radios = list(client.driver.find_elements(By.CSS_SELECTOR, f'{form_css} input[type="radio"]'))
                mission_radio = match_mission_radio(send_soup, form_css, radios, mission_kind)
            if mission_radio is None:
                return None, build_missing_radio_result(
                    send_html,
                    send_soup,
                    radios,
                    action=action,
                    mission_kind=mission_kind,
                    tname_s=tname_s,
                    form_css=form_css,
                )
            if not mission_radio.is_selected():
                if mission_kind == "COLONIZE-RK":
                    click_visible_element(client, mission_radio)
                else:
                    safe_click(client, mission_radio)
            step2_err = _apply_step2_speed_and_cargo(
                ctx,
                client,
                action=action,
                send_soup=send_soup,
                form_css=form_css,
                mission_kind=mission_kind,
                tname_s=tname_s,
                cargo_resources=cargo_resources,
                speed_pct=speed_pct,
            )
            if step2_err is not None:
                return None, step2_err
            launch_btn = client.driver.find_element(By.CSS_SELECTOR, launch_css)
            if not paced2:
                note_requested_page("internalSendFleetFinish")
                nav_token2 = pace_and_mark_nav(ctx, client)
                paced2 = True
            safe_click(client, launch_btn)
            return nav_token2, None
        except StaleElementReferenceException:
            if attempt == 1:
                msg = f"Aborted: {mission_kind.title()} mission controls became stale on internalSendFleet."
                return None, ExecutionResult(False, False, action, msg)
            client._switch_frame("F_Hauptframe")
            refreshed_html = str(client.driver.page_source or "")
            if refreshed_html.strip():
                send_html = refreshed_html
                send_soup = BeautifulSoup(send_html, "html.parser")
                form_css = pick_send_fleet_form_css(send_soup)
                launch_css = build_launch_css(form_css)
        except NoSuchElementException:
            _log_missing_launch_button(
                client,
                send_html=send_html,
                mission_kind=mission_kind,
                tname_s=tname_s,
                form_css=form_css,
                mission_radio=mission_radio,
            )
            msg = f"Aborted: {mission_kind.title()} mission launch button not found on internalSendFleet."
            return None, ExecutionResult(False, False, action, msg)
        except (ElementNotInteractableException, WebDriverException) as exc:
            msg = (
                f"Aborted: {mission_kind.title()} mission controls not interactable on internalSendFleet "
                f"({type(exc).__name__})."
            )
            return None, ExecutionResult(False, False, action, msg)
    return nav_token2, None


__all__ = [
    "_TRANSPORT_INPUT_CANDIDATES",
    "build_launch_css",
    "collect_cargo_input_names",
    "fill_cargo_inputs_with_readback",
    "fill_transport_cargo_inputs",
    "submit_step2_launch",
]
