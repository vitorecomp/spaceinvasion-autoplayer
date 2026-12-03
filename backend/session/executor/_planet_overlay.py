"""Safe known-overlay dismissal and returned-page planet verification helpers for `PlanetSelector`."""

from __future__ import annotations

from collections.abc import Callable
import contextlib
from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Tag

from backend.core import catalog
from backend.core.coords import normalize_coords
from backend.core.model import PlannedAction
from backend.core.page_purpose import note_requested_page
from backend.core.planet_switch_hold import MISMATCH_CASE_SWITCH_FAILED
from backend.parsing.fleet_page import extract_internal_fleet_planet_coords
from backend.parsing.missions import has_visible_mission_modal
from backend.parsing.models import GameState
from backend.session.client._missions_overlay_cleanup import dismiss_leftover_alert, try_close_dialog_stack
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    clear_client_hauptframe_cache,
    is_real_selenium_driver,
    should_skip_client_hauptframe_reuse,
)
from backend.session.client._reader_enrich import extract_selected_planet_id
from backend.session.executor._dom import find_header_planet_select_tag, find_newplanet_switch_target
from backend.session.executor._planet_state import confirmed_planet_mismatch_id, record_observed_planet
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import ExecutionResult, call_with_interactive_priority
from backend.session.limiter import is_server_rate_limit_html

_OVERLAY_EXC: tuple[type[BaseException], ...] = (*SELENIUM_NAV_ERRORS, AttributeError)
_HDR_NEWPLANET_RE = re.compile(r"newplanet=(\d{1,18})\b", re.IGNORECASE)


@dataclass(frozen=True)
class _ClientFrameAdapter:
    """Minimal `FrameNavigator`-compatible adapter delegating `switch_frame` / `wait_frame_ready` to client."""

    client: BrowserClientLike

    def switch_frame(self, frame_id: str) -> None:
        self.client._switch_frame(frame_id)

    def wait_frame_ready(
        self, frame_id: str, *, expected_action: str | None = None, nav_token: str | None = None
    ) -> str:
        return str(self.client._wait_frame_ready(frame_id, expected_action=expected_action, nav_token=nav_token) or "")


def extract_verified_header_planet_id(html: str, menu_action: str = "") -> int | None:
    """Return active planet ID from chooser/fselect or an explicit header `<select name='planet'>` (`selected`)."""
    if not html:
        return None
    sel_pid = extract_selected_planet_id(html, menu_action)
    if sel_pid is not None:
        return sel_pid
    if "newplanet=" not in html.lower():
        return None
    soup = BeautifulSoup(html, "html.parser")
    sel_tag = find_header_planet_select_tag(soup)
    if sel_tag is None:
        return None
    for opt in sel_tag.find_all("option"):
        if not isinstance(opt, Tag) or not opt.has_attr("selected"):
            continue
        match = _HDR_NEWPLANET_RE.search(str(opt.get("value") or ""))
        if match:
            return int(match.group(1))
    return None


def verify_page_planet_id(state: GameState, menu_action: str, html: str) -> int | None:
    """Inspect returned `menu_action` HTML directly (0 extra views) to identify the active planet ID."""
    if not html:
        return None
    sel_pid = extract_verified_header_planet_id(html, menu_action)
    if menu_action != "internalFleet":
        return sel_pid
    obs_coords = normalize_coords(extract_internal_fleet_planet_coords(html))
    coord_pid: int | None = None
    if obs_coords:
        coord_pid = next((p.planet_id for p in state.planets if normalize_coords(p.coords) == obs_coords), None)
    if coord_pid is not None:
        return coord_pid
    return sel_pid


def _has_modal_in_context(client: BrowserClientLike, *, in_top: bool) -> bool:
    try:
        if in_top:
            client.driver.switch_to.default_content()
        else:
            client._switch_frame("F_Hauptframe")
        html = str(client.driver.page_source or "")
    except _OVERLAY_EXC:
        return False
    return bool(html and has_visible_mission_modal(html))


def try_close_known_blocking_overlay(client: BrowserClientLike) -> bool:
    """Invoke existing safe mission-modal dismissal once before Case (b) retry if a known modal is open."""
    try:
        driver = client.driver
    except AttributeError:
        return False
    dismiss_leftover_alert(driver)
    frames = _ClientFrameAdapter(client)
    closed_any = False
    for in_top in (True, False):
        if not _has_modal_in_context(client, in_top=in_top):
            continue
        try:
            saw, closed = try_close_dialog_stack(driver, frames, in_top=in_top)  # type: ignore[arg-type]
            if saw and closed:
                closed_any = True
        except _OVERLAY_EXC:
            continue
    return closed_any


def build_mismatch_abort_result(
    ctx: ExecutorContext,
    action: PlannedAction,
    mismatch_pid: int,
    *,
    fleet_origin: bool,
) -> ExecutionResult:
    """Build canonical planet-mismatch abort result carrying Case (b) switch-failure diagnostics."""
    noun = "origin" if fleet_origin else "planet"
    eff_obs = mismatch_pid if mismatch_pid > 0 else None
    msg = (
        f"Aborted: active planet is {eff_obs}, not requested {noun} {catalog.fmt_compact_int(action.planet_id)}."
        if eff_obs is not None
        else f"Aborted: active planet unconfirmed after retry (requested {noun} {catalog.fmt_compact_int(action.planet_id)})."
    )
    details: dict[str, object] = {
        "planet_mismatch_case": ctx.last_planet_mismatch_case or MISMATCH_CASE_SWITCH_FAILED,
        "observed_active_planet_id": eff_obs,
        "requested_planet_id": action.planet_id,
        "switch_attempts": ctx.last_planet_switch_attempts,
    }
    return ExecutionResult(
        executed=False,
        dry_run=False,
        action=action,
        message=msg,
        observed_active_planet_id=eff_obs,
        observed_active_planet_confirmed=eff_obs is not None,
        details=details,
    )


def _read_live_page_source_safe(client: BrowserClientLike, fallback: str) -> str:
    try:
        client._switch_frame("F_Hauptframe")
        raw = str(client.driver.page_source or "")
        return raw if raw.strip() else fallback
    except _OVERLAY_EXC:
        return fallback


def switch_planet_with_single_retry(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    menu_action: str,
    planet_id: int,
    page_html: str,
    *,
    active_planet_confirmed: bool,
    select_fn: Callable[..., tuple[bool, str | None]],
    fallback_fleet_fn: Callable[[ExecutorContext, BrowserClientLike, int], str] | None = None,
) -> str:
    """Switch active planet with at most 1 modal-aware retry, confirming `verify_page_planet_id == planet_id`."""
    ctx.clear_planet_mismatch_diag()
    pre_obs_pid = verify_page_planet_id(state, menu_action, page_html)
    if pre_obs_pid is not None:
        record_observed_planet(ctx, pre_obs_pid, confirmed=True)

    header_needs_switch, header_target_val = find_newplanet_switch_target(page_html, planet_id)
    needs_confirm = menu_action == "internalFleet" and (not active_planet_confirmed) and len(state.planets) > 1
    needs_by_state = (
        state.active_planet_id != planet_id
        if menu_action == "internalFleet"
        else (state.active_planet_id != planet_id and "newplanet=" in page_html.lower())
    )
    needs_switch = (
        header_needs_switch or needs_by_state or needs_confirm or (pre_obs_pid is not None and pre_obs_pid != planet_id)
    )
    if not needs_switch or (pre_obs_pid == planet_id and not header_needs_switch):
        return page_html

    can_switch_header = (
        header_needs_switch
        or header_target_val is not None
        or (menu_action != "internalFleet" and "newplanet=" in page_html.lower())
    )
    html_1: str | None = None
    html_2: str | None = None
    verified_1: int | None = None
    verified_2: int | None = None
    if can_switch_header:
        note_requested_page(menu_action)
        ctx.last_planet_switch_attempts = 1
        switched_1, html_1 = select_fn(ctx, client, planet_id, html=page_html, require_confirm=True, max_attempts=1)
        verified_1 = verify_page_planet_id(state, menu_action, html_1 or "")
        if switched_1 and verified_1 == planet_id and confirmed_planet_mismatch_id(ctx, planet_id) is None:
            return html_1 if html_1 else page_html

        try_close_known_blocking_overlay(client)
        has_switch_dom = bool(html_1 and ("newplanet=" in html_1.lower() or "planet-chooser" in html_1.lower()))
        retry_src = (
            html_1 if (html_1 and has_switch_dom) else (_read_live_page_source_safe(client, page_html) or page_html)
        )
        if (
            verify_page_planet_id(state, menu_action, retry_src) == planet_id
            and not find_newplanet_switch_target(retry_src, planet_id)[0]
        ):
            record_observed_planet(ctx, planet_id, confirmed=True)
            return retry_src
        ctx.last_planet_switch_attempts = 2
        switched_2, html_2 = select_fn(ctx, client, planet_id, html=retry_src, require_confirm=True, max_attempts=1)
        verified_2 = verify_page_planet_id(state, menu_action, html_2 or "")
        if switched_2 and verified_2 == planet_id and confirmed_planet_mismatch_id(ctx, planet_id) is None:
            return html_2 if html_2 else retry_src

    if menu_action == "internalFleet" and header_target_val is None and fallback_fleet_fn is not None:
        fb_html = fallback_fleet_fn(ctx, client, planet_id)
        fb_pid = verify_page_planet_id(state, menu_action, fb_html)
        fb_ctx_confirmed = ctx.observed_active_planet_id == planet_id and ctx.observed_active_planet_confirmed is True
        if (
            fb_html
            and (fb_pid == planet_id or (fb_pid is None and fb_ctx_confirmed))
            and confirmed_planet_mismatch_id(ctx, planet_id) is None
        ):
            return fb_html

    reload_attempted = (html_1 is not None) or (html_2 is not None)
    obs_fail = verified_2 or verified_1 or (None if reload_attempted else pre_obs_pid)
    if obs_fail is not None and obs_fail != planet_id:
        record_observed_planet(ctx, obs_fail, confirmed=True)
    else:
        record_observed_planet(ctx, None, confirmed=False)
    ctx.last_planet_mismatch_case = MISMATCH_CASE_SWITCH_FAILED
    return ""


def build_missing_ships_abort(
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    coords_s: str,
    slot_status: tuple[int, int] | None,
    build_updated_state_fn: Callable[..., GameState | None],
) -> ExecutionResult:
    """Build canonical Step 1 missing-ships or full-fleet-slots abort result."""
    obs_avail = slot_status[0] if slot_status is not None else None
    obs_filled = slot_status[1] if slot_status is not None else None
    if slot_status is not None and slot_status[1] >= slot_status[0]:
        return ExecutionResult(
            executed=False,
            dry_run=False,
            action=action,
            message=(
                f"Aborted: Fleet bases full ({slot_status[1]}/{slot_status[0]} filled on [{coords_s}]) "
                "— no ship input fields found on internalFleet."
            ),
            observed_fleet_slots_available=obs_avail,
            observed_fleet_slots_filled=obs_filled,
        )
    refreshed_abort_state: GameState | None = None
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        ov_abort = call_with_interactive_priority(client.read_planets_overview, refresh=True)
        refreshed_abort_state = build_updated_state_fn(client, state, action, ov_abort, is_fleet=True)
    return ExecutionResult(
        executed=False,
        dry_run=False,
        action=action,
        message="Aborted: no ship input fields found on internalFleet.",
        updated_state=refreshed_abort_state,
        observed_fleet_slots_available=obs_avail,
        observed_fleet_slots_filled=obs_filled,
    )


def try_reuse_current_hauptframe(
    client: BrowserClientLike,
    menu_action: str,
    *,
    allow_fake_driver: bool = False,
) -> str:
    """Return current `F_Hauptframe` HTML if URL matches `menu_action`, skipping read on known mismatch."""
    if not allow_fake_driver and not is_real_selenium_driver(client.driver):
        return ""
    if should_skip_client_hauptframe_reuse(client, menu_action):
        return ""
    try:
        client._switch_frame("F_Hauptframe")
        raw_url = client.driver.execute_script("return location.href;")
        if not isinstance(raw_url, str):
            return ""
        cur_url_l = raw_url.lower()
        if f"action={menu_action}".lower() not in cur_url_l or "internalbuilditem" in cur_url_l:
            return ""
        raw_html = client.driver.page_source
        if not isinstance(raw_html, str) or not raw_html.strip():
            return ""
        cur_html_l = raw_html.lower()
        if (
            "internalsendfleetfinish" not in cur_html_l
            and not is_server_rate_limit_html(raw_html)
            and "bitmeup-login" not in cur_html_l
        ):
            if menu_action.lower() == "internalfleet" and (
                'name="fleet"' not in cur_html_l and "internalsendfleet" not in cur_html_l
            ):
                return ""
            return raw_html
    except SELENIUM_NAV_ERRORS:
        clear_client_hauptframe_cache(client)
        return ""
    return ""


__all__ = [
    "build_mismatch_abort_result",
    "build_missing_ships_abort",
    "switch_planet_with_single_retry",
    "try_close_known_blocking_overlay",
    "try_reuse_current_hauptframe",
    "verify_page_planet_id",
]
