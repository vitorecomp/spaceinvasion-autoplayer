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

from backend.core import catalog
from backend.core.model import PlannedAction
from backend.core.redaction import redact_sensitive
from backend.parsing.models import Resources
from backend.session.client._protocols import WebElementLike, note_client_hauptframe_action
from backend.session.executor._dom import click_visible_element, safe_click, set_text_input_value
from backend.session.executor._fleet_errors import log_fleet_diag, pick_send_fleet_form_css
from backend.session.executor._fleet_radio import match_mission_radio
from backend.session.executor._fleet_step1 import pace_and_mark_nav
from backend.session.executor._fleet_step2_checks import build_missing_radio_result
from backend.session.executor._fleet_step2_controls import (
    collect_cargo_input_names as collect_cargo_input_names_for_candidates,
)
from backend.session.executor._fleet_step2_escape import fill_escape_step2_cargo
from backend.session.executor._fleet_step2_speed import select_step2_speed_pct
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import ExecutionResult

_TRANSPORT_INPUT_CANDIDATES: dict[str, tuple[str, ...]] = {
    "pig_iron": (
        "fleet_roh",
        "fleet_roheisen",
        "roheisen",
        "roh",
        "pig_iron",
        "pigiron",
        "res1",
        "res_1",
        "resource1",
        "resource_1",
        "r1",
        "eisen",
    ),
    "metal": (
        "fleet_met",
        "fleet_metall",
        "fleet_metal",
        "metall",
        "met",
        "metal",
        "res2",
        "res_2",
        "resource2",
        "resource_2",
        "r2",
    ),
    "kryptonite": (
        "fleet_kry",
        "fleet_krypt",
        "fleet_kryp",
        "fleet_kryptonit",
        "fleet_kryptonite",
        "kryptonit",
        "krypt",
        "kryp",
        "kry",
        "kryptonite",
        "res3",
        "res_3",
        "resource3",
        "resource_3",
        "r3",
    ),
    "spice": (
        "fleet_spi",
        "fleet_spice",
        "spice",
        "spi",
        "res4",
        "res_4",
        "resource4",
        "resource_4",
        "r4",
    ),
}


def build_launch_css(form_css: str) -> str:
    """Build the multi-dialect CSS selector for the Step 2 fleet LAUNCH submit button."""
    return (
        f'{form_css} input[type="submit"], '
        f'{form_css} button[type="submit"], '
        f"{form_css} input#goButton, "
        f"{form_css} input.fleet-start-button, "
        f'{form_css} input[onclick*="startFleet"]'
    )


def _input_is_visible(el: WebElementLike) -> bool:
    try:
        return bool(el.is_displayed())
    except AttributeError:
        return True
    except WebDriverException:
        return False


def fill_cargo_inputs_with_readback(
    client: BrowserClientLike,
    form_css: str,
    cargo_resources: Resources,
    *,
    require_visible: bool = False,
) -> tuple[bool, list[str], dict[str, str]]:
    """Populate Step 2 resource inputs and return `(ok, seen_input_names, filled_values_by_input_name)`."""
    desired = {
        "pig_iron": max(0, int(cargo_resources.pig_iron)),
        "metal": max(0, int(cargo_resources.metal)),
        "kryptonite": max(0, int(cargo_resources.kryptonite)),
        "spice": max(0, int(cargo_resources.spice)),
    }
    if sum(desired.values()) <= 0:
        return True, [], {}

    form_inputs = client.driver.find_elements(
        By.CSS_SELECTOR,
        f'{form_css} input[type="text"], {form_css} input[type="number"], {form_css} input:not([type])',
    )
    by_key: dict[str, tuple[WebElementLike, str]] = {}
    seen_names: list[str] = []
    for inp in form_inputs:
        raw_nm = str(inp.get_attribute("name") or "").strip()
        raw_id = str(inp.get_attribute("id") or "").strip()
        nm = raw_nm.lower()
        iid = raw_id.lower()
        if nm:
            seen_names.append(nm)
        if nm in ("gal", "sun", "pla", "sid", "todo") or any(k in nm for k in ("ship", "procent", "percent", "speed")):
            continue
        if require_visible and not _input_is_visible(inp):
            continue
        for rk, cands in _TRANSPORT_INPUT_CANDIDATES.items():
            if rk in by_key:
                continue
            if nm in cands or iid in cands or any(c in (nm.replace("-", "_"), iid.replace("-", "_")) for c in cands):
                by_key[rk] = (inp, raw_nm or raw_id or rk)
                break

    if any(val > 0 and rk not in by_key for rk, val in desired.items()):
        return False, seen_names, {}

    filled_values: dict[str, str] = {}
    for rk, val in desired.items():
        pair = by_key.get(rk)
        if pair is None:
            continue
        el, ctrl_key = pair
        if val <= 0 and str(el.get_attribute("value") or "").strip() in ("", "0"):
            continue
        target_str = str(max(0, catalog.cap_json_int(val)))
        set_text_input_value(client, el, target_str)
        readback = str(el.get_attribute("value") or "").strip()
        filled_values[ctrl_key] = readback or target_str
    return True, seen_names, filled_values


def fill_transport_cargo_inputs(
    client: BrowserClientLike,
    form_css: str,
    cargo_resources: Resources,
    *,
    require_visible: bool = False,
) -> tuple[bool, list[str]]:
    """Populate the 4 resource inputs on `internalSendFleet` after selecting the mission radio."""
    cargo_ok, seen_names, _filled = fill_cargo_inputs_with_readback(
        client, form_css, cargo_resources, require_visible=require_visible
    )
    return cargo_ok, seen_names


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
) -> ExecutionResult | None:
    ctx.sleeper(0.15)
    cargo_ok, seen_cargo_inputs = fill_transport_cargo_inputs(
        client, form_css, cargo_resources, require_visible=require_visible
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
            radios = client.driver.find_elements(By.CSS_SELECTOR, f'{form_css} input[type="radio"]')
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
                nav_token2 = pace_and_mark_nav(ctx, client)
                paced2 = True
            safe_click(client, launch_btn)
            note_client_hauptframe_action(client, "internalSendFleetFinish")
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


def collect_cargo_input_names(eff_soup: BeautifulSoup, eff_form_css: str) -> dict[str, str]:
    """Return `{resource_key: input_name}` for matching cargo inputs present in `eff_form_css`."""
    return collect_cargo_input_names_for_candidates(eff_soup, eff_form_css, _TRANSPORT_INPUT_CANDIDATES)
