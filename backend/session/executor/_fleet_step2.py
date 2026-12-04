"""Step 2 (`internalSendFleet`) transport cargo input filling and LAUNCH form submission."""

from __future__ import annotations

import contextlib

from bs4 import BeautifulSoup
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By

from backend.core.hostile_fast import is_p0_escape_fast_active, p0_escape_fast_scope
from backend.core.model import PlannedAction
from backend.core.page_purpose import note_requested_page
from backend.core.page_timing import timed_deliberate_sleep
from backend.parsing.models import Resources
from backend.session.client._protocols import (
    WebElementLike,
    note_client_hauptframe_action,
    supports_direct_dom_selectors,
)
from backend.session.executor._dom import click_visible_element, safe_click, timed_nav_safe_click
from backend.session.executor._fleet_errors import log_fleet_diag
from backend.session.executor._fleet_p0_step2 import build_launch_css as build_launch_css
from backend.session.executor._fleet_p0_step2 import run_step2_fast_phase
from backend.session.executor._fleet_radio import match_mission_radio, resolve_mission_radio_selector
from backend.session.executor._fleet_step1 import pace_and_mark_nav
from backend.session.executor._fleet_step2_cargo import (
    TRANSPORT_INPUT_CANDIDATES as _TRANSPORT_INPUT_CANDIDATES,
)
from backend.session.executor._fleet_step2_cargo import (
    collect_cargo_input_names as collect_cargo_input_names,
)
from backend.session.executor._fleet_step2_cargo import (
    fill_cargo_inputs_with_readback as fill_cargo_inputs_with_readback,
)
from backend.session.executor._fleet_step2_cargo import (
    fill_transport_cargo_inputs as fill_transport_cargo_inputs,
)
from backend.session.executor._fleet_step2_cargo import (
    has_text_cargo_inputs_in_soup,
)
from backend.session.executor._fleet_step2_checks import build_missing_radio_result, map_step2_submit_exception
from backend.session.executor._fleet_step2_escape import fill_escape_step2_cargo
from backend.session.executor._fleet_step2_speed import select_step2_speed_pct
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import ExecutionResult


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
    inputs_in_dom = has_text_cargo_inputs_in_soup(send_soup, form_css)
    if not inputs_in_dom and ctx.action_delay_range != (0.0, 0.0):
        timed_deliberate_sleep(ctx.sleeper, 0.15, clock_fn=ctx.clock)
    cargo_ok, seen_cargo_inputs = fill_transport_cargo_inputs(
        client, form_css, cargo_resources, require_visible=require_visible, send_soup=send_soup
    )
    if not cargo_ok and inputs_in_dom and supports_direct_dom_selectors(client.driver):
        if ctx.action_delay_range != (0.0, 0.0):
            timed_deliberate_sleep(ctx.sleeper, 0.15, clock_fn=ctx.clock)
        cargo_ok, seen_cargo_inputs = fill_transport_cargo_inputs(
            client, form_css, cargo_resources, require_visible=require_visible, send_soup=None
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


def _select_native_step2_controls(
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
    speed_pct: int | None,
) -> tuple[WebElementLike | None, ExecutionResult | None]:
    mission_radio: WebElementLike | None = None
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
        (click_visible_element if mission_kind == "COLONIZE-RK" else safe_click)(client, mission_radio)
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
    return mission_radio, step2_err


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
    paced2, mission_radio = False, None
    is_p0_fast = is_p0_escape_fast_active() and mission_kind == "ESCAPE"
    req_vis = mission_kind in ("COLONIZE", "COLONIZE-RK")
    use_batch_js = (mission_kind != "COLONIZE-RK") and (is_p0_fast or supports_direct_dom_selectors(client.driver))
    did_fallback = False

    for attempt in range(2):
        try:
            with p0_escape_fast_scope(False) if did_fallback else contextlib.nullcontext():
                fast_ok, fast_launch_el = False, None
                if use_batch_js:
                    fast_ok, send_html, send_soup, form_css, launch_css, fast_launch_el, f_abort2 = (
                        run_step2_fast_phase(
                            ctx,
                            client,
                            action,
                            send_html=send_html,
                            send_soup=send_soup,
                            form_css=form_css,
                            launch_css=launch_css,
                            mission_kind=mission_kind,
                            cargo_resources=cargo_resources,
                            speed_pct=speed_pct,
                            available_cargo_inputs=collect_cargo_input_names(send_soup, form_css),
                            is_p0_fast=is_p0_fast,
                            require_visible=req_vis,
                        )
                    )
                    if f_abort2 is not None:
                        return None, f_abort2
                    if not fast_ok:
                        use_batch_js, did_fallback = False, (did_fallback or is_p0_fast)
                if not fast_ok:
                    mission_radio, step2_err = _select_native_step2_controls(
                        ctx,
                        client,
                        action=action,
                        send_html=send_html,
                        send_soup=send_soup,
                        form_css=form_css,
                        mission_kind=mission_kind,
                        tname_s=tname_s,
                        cargo_resources=cargo_resources,
                        speed_pct=speed_pct,
                    )
                    if step2_err is not None:
                        return None, step2_err
                launch_btn = (
                    fast_launch_el
                    if fast_launch_el is not None
                    else client.driver.find_element(By.CSS_SELECTOR, launch_css)
                )
                if not paced2:
                    note_requested_page("internalSendFleetFinish")
                    nav_token2 = pace_and_mark_nav(ctx, client, page_kind="internalSendFleetFinish")
                    paced2 = True
                timed_nav_safe_click(
                    client,
                    launch_btn,
                    page_kind="internalSendFleetFinish",
                    clock_fn=ctx.clock,
                    already_scrolled=(fast_launch_el is not None),
                )
                note_client_hauptframe_action(client, "internalSendFleetFinish")
                return nav_token2, None
        except WebDriverException as exc:
            send_html, send_soup, form_css, launch_css, err_res2 = map_step2_submit_exception(
                client,
                action,
                exc,
                attempt=attempt,
                send_html=send_html,
                send_soup=send_soup,
                form_css=form_css,
                launch_css=launch_css,
                mission_kind=mission_kind,
                tname_s=tname_s,
                mission_radio=mission_radio,
                build_launch_css_fn=build_launch_css,
            )
            if err_res2 is not None:
                return None, err_res2
    return nav_token2, None


__all__ = [
    "_TRANSPORT_INPUT_CANDIDATES",
    "build_launch_css",
    "collect_cargo_input_names",
    "fill_cargo_inputs_with_readback",
    "fill_transport_cargo_inputs",
    "submit_step2_launch",
]
