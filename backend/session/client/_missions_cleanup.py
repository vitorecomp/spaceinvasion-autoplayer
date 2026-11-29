"""Post-click mission dialog cleanup and header planet-switch verification."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import re

from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support.ui import Select

from backend.core.redaction import redact_text
from backend.parsing.missions import (
    HeaderPlanetOption,
    parse_header_planet_options,
)
from backend.session.client._messages_dom import hover_element, scroll_into_view
from backend.session.client._missions_overlay_cleanup import (
    context_has_visible_modal,
    dismiss_leftover_alert,
    is_displayed_safe,
    reload_top_document,
    try_close_dialog_stack,
)
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
)
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator


@dataclass(frozen=True)
class MissionPageCleanupResult:
    """Recorded cleanup outcome, overlay-gone proof, and verified live planet-switch proof."""

    cleanup_ok: bool
    cleanup_method: str
    dialog_closed: bool
    frame_reloaded: bool
    planet_switch_verified: bool
    planet_options_count: int
    probe_planet_from: int | None
    probe_planet_to: int | None
    final_planet_id: int | None
    cleanup_error: str
    overlay_gone: bool = True
    top_reloaded: bool = False


def _active_option_pid(opts: tuple[HeaderPlanetOption, ...]) -> int | None:
    for opt in opts:
        if opt.selected:
            return opt.planet_id
    return opts[0].planet_id if opts else None


def _find_matching_chooser_cells(driver: WebDriverLike, target_pid: int) -> list[WebElementLike]:
    target_re = re.compile(rf"newplanet={int(target_pid)}(?!\d)", re.IGNORECASE | re.ASCII)
    matching: list[WebElementLike] = []
    try:
        cells = list(driver.find_elements(By.CSS_SELECTOR, "#planet-chooser [onclick]") or ())
    except SELENIUM_NAV_ERRORS:
        return []
    for cell in cells:
        try:
            onclick_s = str(cell.get_attribute("onclick") or "")
        except SELENIUM_NAV_ERRORS:
            continue
        if target_re.search(onclick_s):
            matching.append(cell)
    return matching


def _open_and_pick_chooser_cell(driver: WebDriverLike, target_pid: int) -> WebElementLike | None:
    if not _find_matching_chooser_cells(driver, target_pid):
        return None
    triggers: list[WebElementLike] = []
    for css in ('table[onmouseover*="planet-chooser"] .chat_background', 'table[onmouseover*="planet-chooser"]'):
        try:
            triggers = list(driver.find_elements(By.CSS_SELECTOR, css) or ())
        except SELENIUM_NAV_ERRORS:
            triggers = []
        if triggers:
            break
    if triggers:
        scroll_into_view(driver, triggers[0])
        hover_element(driver, triggers[0])
    matching = _find_matching_chooser_cells(driver, target_pid)
    preferred = [c for c in matching if str(c.text or "").strip()] or matching
    visible = [c for c in preferred if is_displayed_safe(c)]
    return visible[0] if visible else None


def _select_has_newplanet_option(select_el: WebElementLike) -> bool:
    try:
        opts = list(select_el.find_elements(By.TAG_NAME, "option") or ())
        return any("newplanet=" in str(opt.get_attribute("value") or "").lower() for opt in opts)
    except SELENIUM_NAV_ERRORS:
        return False


def _locate_header_select(driver: WebDriverLike) -> WebElementLike | None:
    """Locate header `<select name='planet'>` even inside a hidden `form[name='fselect']` wrapper."""
    for sel, require_newplanet in (
        ('form[name="fselect"] select[name="planet"]', False),
        ('select[name="planet"]', True),
    ):
        try:
            cands = list(driver.find_elements(By.CSS_SELECTOR, sel) or ())
        except SELENIUM_NAV_ERRORS:
            continue
        valid = [c for c in cands if not require_newplanet or _select_has_newplanet_option(c)]
        if not valid:
            continue
        displayed = [c for c in valid if is_displayed_safe(c)]
        return displayed[0] if displayed else valid[0]
    return None


def _switch_header_planet_once(
    state: ClientSessionState,
    frames: FrameNavigator,
    target: HeaderPlanetOption,
) -> tuple[bool, int | None, str]:
    driver = state.driver
    frames.switch_frame("F_Hauptframe")
    has_chooser = bool(_find_matching_chooser_cells(driver, target.planet_id))
    has_select = _locate_header_select(driver) is not None
    if not has_chooser and not has_select:
        return False, None, "Header planet chooser and select[name='planet'] not found."
    nav_token = frames.mark_frame_navigation("F_Hauptframe")
    state.pace(priority="interactive")
    chooser_cell = _open_and_pick_chooser_cell(driver, target.planet_id)
    if chooser_cell is not None:
        chooser_cell.click()
    else:
        select_el = _locate_header_select(driver)
        if select_el is None:
            return False, None, "Header planet chooser and select[name='planet'] not found."
        if not is_displayed_safe(select_el):
            msg = (
                "Header #planet-chooser not visible after hover and select[name='planet'] is hidden."
                if has_chooser
                else "Header select[name='planet'] is hidden (not interactable)."
            )
            return False, None, msg
        if isinstance(select_el, WebElement):
            Select(select_el).select_by_value(target.option_value)
        else:
            matched_opt = None
            for opt_el in select_el.find_elements(By.TAG_NAME, "option") or ():
                if str(opt_el.get_attribute("value") or "") == target.option_value:
                    matched_opt = opt_el
                    break
            if matched_opt is None:
                return False, None, f"Option for newPlanet={target.planet_id} missing from DOM select."
            matched_opt.click()
    updated_html = frames.wait_frame_ready("F_Hauptframe", nav_token=nav_token)
    obs_pid = _active_option_pid(parse_header_planet_options(updated_html))
    if obs_pid != target.planet_id:
        return False, obs_pid, f"Expected active planet {target.planet_id} after switch, observed {obs_pid}."
    return True, obs_pid, ""


def _verify_planet_switch_cycle(
    state: ClientSessionState,
    frames: FrameNavigator,
    *,
    preferred_planet_id: int | None,
) -> tuple[bool, int, int | None, int | None, int | None, str]:
    frames.switch_frame("F_Hauptframe")
    opts = parse_header_planet_options(str(state.driver.page_source or ""))
    if len(opts) < 2:
        cur_pid = _active_option_pid(opts)
        return (
            False,
            len(opts),
            cur_pid,
            None,
            cur_pid,
            f"Cannot verify switch: header has {len(opts)} planet option(s).",
        )
    orig_opt = next((o for o in opts if o.planet_id == preferred_planet_id), None) or next(
        (o for o in opts if o.selected), opts[0]
    )
    probe_opt = next(o for o in opts if o.planet_id != orig_opt.planet_id)
    try:
        ok1, obs1, err1 = _switch_header_planet_once(state, frames, probe_opt)
    except SELENIUM_NAV_ERRORS as exc:
        return False, len(opts), orig_opt.planet_id, probe_opt.planet_id, orig_opt.planet_id, redact_text(str(exc))
    if not ok1:
        return False, len(opts), orig_opt.planet_id, probe_opt.planet_id, obs1, err1
    try:
        ok2, obs2, err2 = _switch_header_planet_once(state, frames, orig_opt)
    except SELENIUM_NAV_ERRORS as exc:
        return False, len(opts), orig_opt.planet_id, probe_opt.planet_id, obs1, redact_text(str(exc))
    if not ok2:
        return False, len(opts), orig_opt.planet_id, probe_opt.planet_id, obs2, err2
    return True, len(opts), orig_opt.planet_id, probe_opt.planet_id, obs2, ""


def cleanup_and_verify_mission_page_impl(
    state: ClientSessionState,
    frames: FrameNavigator,
    *,
    navigate_menu_fn: Callable[..., str],
    preferred_planet_id: int | None = None,
    menu_action: str = "internalUniverse",
) -> MissionPageCleanupResult:
    """Leave top + `F_Hauptframe` free of overlays/modals and verify planet switching works."""
    driver = state.driver
    dismiss_leftover_alert(driver)
    methods: list[str] = []
    dialog_closed = False
    frame_reloaded = False
    top_reloaded = False

    try:
        modal_hf, closed_hf = try_close_dialog_stack(driver, frames, in_top=False)
        modal_top, closed_top = try_close_dialog_stack(driver, frames, in_top=True)
        frames.switch_frame("F_Hauptframe")
        if (modal_hf and closed_hf) or (modal_top and closed_top):
            methods.append("dialog_close")
            dialog_closed = True
        if (modal_hf and not closed_hf) or (not modal_hf and not modal_top):
            navigate_menu_fn(menu_action, priority="interactive")
            methods.append("frame_reload")
            frame_reloaded = True
        if (modal_top and not closed_top) or context_has_visible_modal(driver, frames, in_top=True):
            reload_top_document(state, driver, frames)
            methods.append("top_reload")
            top_reloaded = True

        verified, n_opts, p_from, p_to, p_final, sw_err = _verify_planet_switch_cycle(
            state, frames, preferred_planet_id=preferred_planet_id
        )
        if not verified:
            top_still = context_has_visible_modal(driver, frames, in_top=True)
            if top_still and not top_reloaded:
                reload_top_document(state, driver, frames)
                methods.append("top_reload")
                top_reloaded = True
            elif not frame_reloaded and not top_reloaded:
                navigate_menu_fn(menu_action, priority="interactive")
                methods.append("frame_reload")
                frame_reloaded = True
            verified, n_opts, p_from, p_to, p_final, sw_err = _verify_planet_switch_cycle(
                state, frames, preferred_planet_id=preferred_planet_id
            )

        overlay_gone = (not context_has_visible_modal(driver, frames, in_top=True)) and (
            not context_has_visible_modal(driver, frames, in_top=False)
        )
        if not overlay_gone and not top_reloaded:
            reload_top_document(state, driver, frames)
            methods.append("top_reload")
            top_reloaded = True
            overlay_gone = (not context_has_visible_modal(driver, frames, in_top=True)) and (
                not context_has_visible_modal(driver, frames, in_top=False)
            )
            if overlay_gone and not verified:
                verified, n_opts, p_from, p_to, p_final, sw_err = _verify_planet_switch_cycle(
                    state, frames, preferred_planet_id=preferred_planet_id
                )

        frames.switch_frame("F_Hauptframe")
        err_out = sw_err
        if not overlay_gone:
            ov_err = "Quest overlay/modal still visible after cleanup."
            err_out = f"{ov_err} {sw_err}".strip() if sw_err else ov_err
        return MissionPageCleanupResult(
            cleanup_ok=bool(overlay_gone and verified),
            cleanup_method="+".join(methods) or "none",
            dialog_closed=dialog_closed,
            frame_reloaded=frame_reloaded,
            planet_switch_verified=verified,
            planet_options_count=n_opts,
            probe_planet_from=p_from,
            probe_planet_to=p_to,
            final_planet_id=p_final,
            cleanup_error=err_out,
            overlay_gone=overlay_gone,
            top_reloaded=top_reloaded,
        )
    except SELENIUM_NAV_ERRORS as exc:
        err_msg = redact_text(f"{type(exc).__name__}: {exc}")
        return MissionPageCleanupResult(
            cleanup_ok=False,
            cleanup_method="+".join(methods) or "cleanup_failed",
            dialog_closed=dialog_closed,
            frame_reloaded=frame_reloaded,
            planet_switch_verified=False,
            planet_options_count=0,
            probe_planet_from=preferred_planet_id,
            probe_planet_to=None,
            final_planet_id=preferred_planet_id,
            cleanup_error=err_msg,
            overlay_gone=False,
            top_reloaded=top_reloaded,
        )


__all__ = ["MissionPageCleanupResult", "cleanup_and_verify_mission_page_impl"]
