"""Post-click mission dialog cleanup and header planet-switch verification."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import re

from selenium.common.exceptions import NoAlertPresentException
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support.ui import Select

from backend.core.redaction import redact_text
from backend.parsing.missions import (
    DialogCloseInspection,
    HeaderPlanetOption,
    has_visible_mission_modal,
    inspect_dialog_close_candidates,
    parse_header_planet_options,
)
from backend.session.client._messages_dom import hover_element, scroll_into_view
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    client_monotonic,
    client_sleep,
)
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator

_CLOSE_CTRL_CSS = (
    '.bmu-q-modal button, .bmu-q-modal a, .bmu-q-modal [role="button"], .bmu-q-modal [data-dismiss], '
    '.bmu-modal button, .bmu-modal a, [role="dialog"] button, [role="dialog"] a, [role="dialog"] [role="button"], '
    ".se-modal button, .se-modal [data-close], .se-modal [data-oddsclose], "
    ".ui-dialog button, .ui-dialog .ui-dialog-titlebar-close, .modal button, .modal [data-dismiss]"
)
_FORBIDDEN_CLICK_RE = re.compile(
    r"(?:\b(?:confirm|start|accept|pick|choose|submit|ok|yes|ja|buy|price|cost|urplasma|bits|weekly|spend|claim)\b|[€$£])",
    re.IGNORECASE | re.ASCII,
)
_CLOSE_LABELS: frozenset[str] = frozenset(
    {"close", "schließen", "schliessen", "cancel", "abbrechen", "abort", "dismiss", "×", "✕", "✖", "x"}
)
_CLEANUP_NAV_ERRORS: tuple[type[BaseException], ...] = (NoAlertPresentException, AttributeError, *SELENIUM_NAV_ERRORS)


@dataclass(frozen=True)
class MissionPageCleanupResult:
    """Recorded cleanup outcome and verified live planet-switch proof."""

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


def _dismiss_leftover_alert(driver: WebDriverLike) -> None:
    try:
        driver.switch_to.alert.dismiss()
    except _CLEANUP_NAV_ERRORS:
        pass


def _is_displayed_safe(el: WebElementLike) -> bool:
    try:
        return bool(el.is_displayed())
    except SELENIUM_NAV_ERRORS:
        return False


def _matching_close_element(driver: WebDriverLike, spec: DialogCloseInspection) -> WebElementLike | None:
    try:
        candidates = list(driver.find_elements(By.CSS_SELECTOR, _CLOSE_CTRL_CSS) or ())
    except SELENIUM_NAV_ERRORS:
        return None
    matched: list[WebElementLike] = []
    for el in candidates:
        if not _is_displayed_safe(el):
            continue
        txt = " ".join(str(el.text or "").split()).lower()
        aria = " ".join(str(el.get_attribute("aria-label") or "").split()).lower()
        title = " ".join(str(el.get_attribute("title") or "").split()).lower()
        cls = str(el.get_attribute("class") or "").lower()
        href = str(el.get_attribute("href") or "")
        onclick = str(el.get_attribute("onclick") or "")
        dismiss = str(
            el.get_attribute("data-dismiss")
            or el.get_attribute("data-bs-dismiss")
            or el.get_attribute("data-close")
            or el.get_attribute("data-oddsclose")
            or ""
        )
        if _FORBIDDEN_CLICK_RE.search(" ".join((txt, aria, title, href, onclick))):
            continue
        if (
            (spec.close_id and str(el.get_attribute("id") or "") == spec.close_id)
            or (spec.dismiss_attr and dismiss == spec.dismiss_attr)
            or (spec.close_label and txt == spec.close_label.lower())
            or txt in _CLOSE_LABELS
            or aria in _CLOSE_LABELS
            or "close" in cls
            or "dismiss" in cls
        ):
            matched.append(el)
    return matched[0] if len(matched) == 1 else None


def _try_close_dialog_in_context(driver: WebDriverLike, frames: FrameNavigator, *, in_top: bool) -> tuple[bool, bool]:
    """Return `(dialog_was_present, closed_cleanly)` using only an unambiguous visible close control."""
    if in_top:
        driver.switch_to.default_content()
    else:
        frames.switch_frame("F_Hauptframe")
    html = str(driver.page_source or "")
    spec = inspect_dialog_close_candidates(html)
    if not spec.modal_present:
        return False, True
    if not spec.unambiguous:
        return True, False
    ctrl = _matching_close_element(driver, spec)
    if ctrl is None:
        return True, False
    try:
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", ctrl)
    except SELENIUM_NAV_ERRORS:
        pass
    try:
        ctrl.click()
    except SELENIUM_NAV_ERRORS:
        return True, False
    deadline = client_monotonic() + 1.2
    while True:
        after_html = str(driver.page_source or "")
        if not has_visible_mission_modal(after_html):
            return True, True
        now = client_monotonic()
        if now >= deadline:
            return True, False
        client_sleep(min(0.15, max(0.01, deadline - now)))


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
    visible = [c for c in preferred if _is_displayed_safe(c)]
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
        displayed = [c for c in valid if _is_displayed_safe(c)]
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
        if not _is_displayed_safe(select_el):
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
    """Leave `F_Hauptframe` clean (dialog close or frame reload) and verify planet switching works."""
    driver = state.driver
    _dismiss_leftover_alert(driver)
    methods: list[str] = []
    dialog_closed = False
    frame_reloaded = False

    try:
        modal_hf, closed_hf = _try_close_dialog_in_context(driver, frames, in_top=False)
        modal_top, closed_top = _try_close_dialog_in_context(driver, frames, in_top=True)
        frames.switch_frame("F_Hauptframe")
        if (modal_hf and closed_hf) or (modal_top and closed_top):
            methods.append("dialog_close")
            dialog_closed = True
        need_reload = (modal_hf and not closed_hf) or (modal_top and not closed_top) or (not modal_hf and not modal_top)
        if need_reload:
            navigate_menu_fn(menu_action, priority="interactive")
            methods.append("frame_reload")
            frame_reloaded = True

        verified, n_opts, p_from, p_to, p_final, sw_err = _verify_planet_switch_cycle(
            state, frames, preferred_planet_id=preferred_planet_id
        )
        if not verified and not frame_reloaded:
            navigate_menu_fn(menu_action, priority="interactive")
            methods.append("frame_reload")
            frame_reloaded = True
            verified, n_opts, p_from, p_to, p_final, sw_err = _verify_planet_switch_cycle(
                state, frames, preferred_planet_id=preferred_planet_id
            )
        frames.switch_frame("F_Hauptframe")
        return MissionPageCleanupResult(
            cleanup_ok=verified,
            cleanup_method="+".join(methods) or "none",
            dialog_closed=dialog_closed,
            frame_reloaded=frame_reloaded,
            planet_switch_verified=verified,
            planet_options_count=n_opts,
            probe_planet_from=p_from,
            probe_planet_to=p_to,
            final_planet_id=p_final,
            cleanup_error=sw_err,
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
        )


__all__ = ["MissionPageCleanupResult", "cleanup_and_verify_mission_page_impl"]
