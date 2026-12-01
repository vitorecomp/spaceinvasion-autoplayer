"""Step 2 batched JS DOM fill, single readback verification, and fallback for P0 escapes."""

from __future__ import annotations

from collections.abc import Mapping

from bs4 import BeautifulSoup, Tag
from selenium.common.exceptions import WebDriverException

from backend.core.hostile_fast import is_p0_escape_fast_active
from backend.core.model import PlannedAction
from backend.parsing.models import Resources
from backend.session.client._protocols import WebElementLike
from backend.session.executor._fleet_errors import pick_send_fleet_form_css
from backend.session.executor._fleet_p0_fast import (
    BatchedOutcome,
    extract_clickable_element,
    norm_num_str,
    wait_complete_frame_fallback_once,
)
from backend.session.executor._fleet_p0_js import (
    STEP2_BATCH_FILL_JS as _STEP2_BATCH_FILL_JS,
)
from backend.session.executor._fleet_p0_js import (
    STEP2_BATCH_READBACK_JS as _STEP2_BATCH_READBACK_JS,
)
from backend.session.executor._fleet_radio import match_mission_radio
from backend.session.executor._fleet_step2_cargo import resolve_step2_batch_cargo_spec
from backend.session.executor._fleet_step2_speed import _parse_option_pct
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import ExecutionResult


class _SoupRadioElement:
    """Minimal BS4 radio wrapper reusing `_fleet_radio.match_mission_radio` without Selenium calls."""

    def __init__(self, tag: Tag) -> None:
        self._tag = tag
        self.text: str = tag.get_text(" ", strip=True)

    def get_attribute(self, name: str) -> str | None:
        val = self._tag.get(name)
        if val is None:
            return None
        if isinstance(val, list):
            return " ".join(str(x) for x in val)
        return str(val)

    def is_selected(self) -> bool:
        return self._tag.has_attr("checked")

    def is_displayed(self) -> bool:
        return True

    def is_enabled(self) -> bool:
        return not self._tag.has_attr("disabled")

    def clear(self) -> None:
        return None

    def send_keys(self, *_value: str) -> None:
        return None

    def click(self) -> None:
        return None

    def find_element(self, by: str, value: str) -> WebElementLike:
        _ = by, value
        raise NotImplementedError

    def find_elements(self, by: str, value: str) -> list[WebElementLike]:
        _ = by, value
        return []


def _resolve_step2_speed_spec(send_soup: BeautifulSoup, form_css: str, want_pct: int) -> dict[str, str] | None:
    sel = (send_soup.select_one(f'{form_css} select[name="speed"]') if form_css else None) or send_soup.select_one(
        'select[name="speed"]'
    )
    if sel is not None:
        for opt in sel.find_all("option"):
            ov = str(opt.get("value") or "").strip()
            ot = opt.get_text(" ", strip=True)
            if _parse_option_pct(ov, ot) == want_pct:
                return {"kind": "select", "value": ov, "id": ""}
    rad_sel = f'{form_css} input[type="radio"][name="speed"]' if form_css else 'input[type="radio"][name="speed"]'
    for rad in send_soup.select(rad_sel):
        parent_txt = rad.parent.get_text(" ", strip=True) if rad.parent is not None else ""
        ov = str(rad.get("value") or "").strip()
        if _parse_option_pct(ov, parent_txt, is_radio=True) == want_pct:
            return {"kind": "radio", "value": ov, "id": str(rad.get("id") or "")}
    return None


def step2_missing_escape_radio_in_soup(send_soup: BeautifulSoup, form_css: str, mission_kind: str) -> bool:
    """Return True when `send_soup` does not yet contain a selectable radio for `mission_kind`."""
    radio_tags = (
        send_soup.select(f'{form_css} input[type="radio"]') if form_css else send_soup.select('input[type="radio"]')
    )
    soup_radios: list[WebElementLike] = [_SoupRadioElement(t) for t in radio_tags]
    return match_mission_radio(send_soup, form_css, soup_radios, mission_kind) is None


def maybe_wait_complete_step2_html(
    client: BrowserClientLike,
    send_html: str,
    send_soup: BeautifulSoup,
    form_css: str,
    *,
    mission_kind: str,
    step1_blocked: bool,
) -> tuple[str, BeautifulSoup]:
    """If P0 Step 2 `interactive` HTML lacks a mission radio before blocks, wait once for `complete`."""
    if (
        not step1_blocked
        and is_p0_escape_fast_active()
        and mission_kind == "ESCAPE"
        and step2_missing_escape_radio_in_soup(send_soup, form_css, mission_kind)
    ):
        complete_html = wait_complete_frame_fallback_once(client, expected_action="internalSendFleet")
        if complete_html.strip():
            return complete_html, BeautifulSoup(complete_html, "html.parser")
    return send_html, send_soup


def _validate_step2_readback(
    action: PlannedAction,
    read_resp: Mapping[str, object],
    *,
    speed_spec: Mapping[str, str] | None,
    cargo_spec: Mapping[str, Mapping[str, str]],
    require_visible: bool,
    mission_label: str,
) -> BatchedOutcome:
    if require_visible and cargo_spec and not bool(read_resp.get("cargo_visible")):
        return BatchedOutcome("fallback")
    if not bool(read_resp.get("radio_checked")):
        msg = f"Aborted: Step 2 {mission_label} mission radio readback unchecked; refusing to launch."
        return BatchedOutcome(
            "abort", ExecutionResult(False, False, action, msg, validated=False, validation_error=msg)
        )
    if speed_spec is not None and str(read_resp.get("speed_value") or "").strip() != speed_spec["value"]:
        msg = (
            f"Aborted: Step 2 {mission_label} speed readback mismatch "
            f"(expected={speed_spec['value']!r}, actual={read_resp.get('speed_value')!r}); refusing to launch."
        )
        return BatchedOutcome(
            "abort", ExecutionResult(False, False, action, msg, validated=False, validation_error=msg)
        )

    raw_cargo_rb: object = read_resp.get("cargo")
    actual_cargo: Mapping[str, object] = raw_cargo_rb if isinstance(raw_cargo_rb, Mapping) else {}
    cargo_diffs = {
        rk: (entry["value"], norm_num_str(actual_cargo.get(rk)))
        for rk, entry in cargo_spec.items()
        if norm_num_str(actual_cargo.get(rk)) != entry["value"]
    }
    if cargo_diffs:
        msg = f"Aborted: Step 2 {mission_label} cargo readback mismatch ({cargo_diffs}); refusing to launch."
        return BatchedOutcome(
            "abort", ExecutionResult(False, False, action, msg, validated=False, validation_error=msg)
        )
    return BatchedOutcome("ok", submit_el=extract_clickable_element(read_resp.get("launch_el")))


def try_fast_step2_batch(
    client: BrowserClientLike,
    action: PlannedAction,
    *,
    send_soup: BeautifulSoup,
    form_css: str,
    mission_kind: str,
    cargo_resources: Resources | None,
    speed_pct: int | None,
    available_cargo_inputs: Mapping[str, str],
    launch_css: str = "",
    is_p0_fast: bool = True,
    require_visible: bool = False,
) -> BatchedOutcome:
    """Execute batched JS Step 2 fill + single readback check; abort on cargo/mission mismatch."""
    if mission_kind == "COLONIZE-RK":
        return BatchedOutcome("fallback")
    radio_tags = (
        send_soup.select(f'{form_css} input[type="radio"]') if form_css else send_soup.select('input[type="radio"]')
    )
    soup_radios: list[WebElementLike] = [_SoupRadioElement(t) for t in radio_tags]
    matched_radio = match_mission_radio(send_soup, form_css, soup_radios, mission_kind)
    if matched_radio is None:
        return BatchedOutcome("fallback")
    radio_spec = {
        "name": str(matched_radio.get_attribute("name") or ""),
        "value": str(matched_radio.get_attribute("value") or ""),
        "id": str(matched_radio.get_attribute("id") or ""),
    }

    speed_spec: dict[str, str] | None = None
    if speed_pct is not None:
        speed_spec = _resolve_step2_speed_spec(send_soup, form_css, speed_pct)
        if speed_spec is None:
            return BatchedOutcome("fallback")

    eff_cargo = (
        cargo_resources if mission_kind in ("TRANSPORT", "TELEPORT", "COLONIZE", "COLONIZE-RK", "ESCAPE") else None
    )
    cargo_spec = resolve_step2_batch_cargo_spec(
        send_soup,
        form_css,
        eff_cargo,
        available_cargo_inputs,
        is_escape=(mission_kind == "ESCAPE"),
        require_visible=require_visible,
    )
    if cargo_spec is None:
        return BatchedOutcome("fallback")

    spec = {
        "form_css": form_css,
        "radio": radio_spec,
        "speed": speed_spec,
        "cargo": cargo_spec,
        "require_visible": bool(require_visible),
        "launch_css": launch_css,
    }
    try:
        fill_resp = client.driver.execute_script(_STEP2_BATCH_FILL_JS, spec)
    except WebDriverException:
        return BatchedOutcome("fallback")
    if not isinstance(fill_resp, Mapping) or not fill_resp.get("ok"):
        return BatchedOutcome("fallback")

    try:
        read_resp = client.driver.execute_script(_STEP2_BATCH_READBACK_JS, spec)
    except WebDriverException:
        return BatchedOutcome("fallback")
    if not isinstance(read_resp, Mapping) or not read_resp.get("ok"):
        return BatchedOutcome("fallback")

    mission_label = "Escape" if (is_p0_fast or mission_kind == "ESCAPE") else mission_kind
    return _validate_step2_readback(
        action,
        read_resp,
        speed_spec=speed_spec,
        cargo_spec=cargo_spec,
        require_visible=require_visible,
        mission_label=mission_label,
    )


def prepare_step2_fast_or_fallback(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    action: PlannedAction,
    *,
    send_soup: BeautifulSoup,
    form_css: str,
    mission_kind: str,
    cargo_resources: Resources | None,
    speed_pct: int | None,
    available_cargo_inputs: Mapping[str, str],
    launch_css: str = "",
    is_p0_fast: bool = True,
    require_visible: bool = False,
) -> tuple[str, str | None, WebElementLike | None, ExecutionResult | None]:
    """Run Step 2 batched JS fill/readback; on P0 failure before launch wait `complete` once."""
    res = try_fast_step2_batch(
        client,
        action,
        send_soup=send_soup,
        form_css=form_css,
        mission_kind=mission_kind,
        cargo_resources=cargo_resources,
        speed_pct=speed_pct,
        available_cargo_inputs=available_cargo_inputs,
        launch_css=launch_css,
        is_p0_fast=is_p0_fast,
        require_visible=require_visible,
    )
    if res.status != "fallback":
        return res.status, None, res.submit_el, res.abort_result
    if not is_p0_fast:
        return "fallback", None, None, None
    ctx.add_fallback_notice("P0 Step 2 fast path unavailable; falling back to standard DOM fill once.")
    html_complete = wait_complete_frame_fallback_once(client, expected_action="internalSendFleet")
    return "fallback", (html_complete if html_complete.strip() else None), None, None


def build_launch_css(form_css: str) -> str:
    """Build the multi-dialect CSS selector for the Step 2 fleet LAUNCH submit button."""
    return (
        f'{form_css} input[type="submit"], '
        f'{form_css} button[type="submit"], '
        f"{form_css} input#goButton, "
        f"{form_css} input.fleet-start-button, "
        f'{form_css} input[onclick*="startFleet"]'
    )


def run_step2_fast_phase(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    action: PlannedAction,
    *,
    send_html: str,
    send_soup: BeautifulSoup,
    form_css: str,
    launch_css: str,
    mission_kind: str,
    cargo_resources: Resources | None,
    speed_pct: int | None,
    available_cargo_inputs: Mapping[str, str],
    is_p0_fast: bool = True,
    require_visible: bool = False,
) -> tuple[bool, str, BeautifulSoup, str, str, WebElementLike | None, ExecutionResult | None]:
    """Run Step 2 fast batch/readback; on fallback return updated Step 2 DOM/selectors."""
    st2, re_html2, launch_el, f_abort2 = prepare_step2_fast_or_fallback(
        ctx,
        client,
        action,
        send_soup=send_soup,
        form_css=form_css,
        mission_kind=mission_kind,
        cargo_resources=cargo_resources,
        speed_pct=speed_pct,
        available_cargo_inputs=available_cargo_inputs,
        launch_css=launch_css,
        is_p0_fast=is_p0_fast,
        require_visible=require_visible,
    )
    if f_abort2 is not None:
        return False, send_html, send_soup, form_css, launch_css, None, f_abort2
    if st2 == "ok":
        return True, send_html, send_soup, form_css, launch_css, launch_el, None
    if re_html2 is not None:
        send_html = re_html2
        send_soup = BeautifulSoup(send_html, "html.parser")
        form_css = pick_send_fleet_form_css(send_soup)
        launch_css = build_launch_css(form_css)
    return False, send_html, send_soup, form_css, launch_css, None, None


__all__ = [
    "build_launch_css",
    "maybe_wait_complete_step2_html",
    "prepare_step2_fast_or_fallback",
    "run_step2_fast_phase",
    "step2_missing_escape_radio_in_soup",
    "try_fast_step2_batch",
]
