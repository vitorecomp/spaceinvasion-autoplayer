"""Portal universe discovery, DOM clicking, and universe-entry wait helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import logging
import time
from typing import Any, Optional, Protocol, runtime_checkable

from backend.core import catalog as game_data
from backend.core.bounded_poll import WAIT_FRAME_MAX_TIMEOUT_SECONDS, run_bounded_poll
from backend.core.redaction import redact_text
from backend.session._browser_driver import (
    BROWSER_DOM_ERRORS,
    By,
    ElementClickInterceptedException,
    _finite_bounded_timeout,
)
from backend.session._browser_portal_dom import (
    PORTAL_DOM_PROBE_JS,
    format_portal_click_diag,
    is_entered_game_url,
    is_excluded_portal_text,
    matches_uid_in_attr,
)
from backend.session._browser_tabs import (
    _element_if_visible,
    _is_portal_authenticated,
    find_and_switch_game_tab,
    is_in_game_tab,
)
from backend.session.auth import (
    BASE_URL,
    AntiBotChallengeError,
    UniverseOption,
    detect_antibot_challenge,
    extract_universes,
    universes_from_portal_data,
)

_LOGGER = logging.getLogger(__name__)


@runtime_checkable
class _ClickableElement(Protocol):
    def click(self) -> object: ...


class BrowserConfigLike(Protocol):
    """Minimal protocol for `BrowserConfig` consumed by portal helpers."""

    @property
    def headless(self) -> bool: ...

    @property
    def timeout(self) -> float: ...

    @property
    def typing_delay_range(self) -> tuple[float, float]: ...


def _is_real_selenium_driver(driver: object) -> bool:
    return type(driver).__module__.startswith("selenium")


def _resolve_universe_choice(
    universes: tuple[UniverseOption, ...],
    target: str,
) -> Optional[UniverseOption]:
    """Match a configured universe name or numeric ID case-insensitively."""
    needle = target.strip().lower()
    for uni in universes:
        if uni.universe_id is not None and game_data.fmt_compact_int(uni.universe_id) == needle:
            return uni
        if uni.label.strip().lower() == needle:
            return uni
    for uni in universes:
        if needle in uni.label.strip().lower():
            return uni
    return None


def _handle_antibot_or_raise(
    driver: Any,
    config: BrowserConfigLike,
    wait_for_manual_gate: Optional[Callable[[str], None]],
) -> None:
    """Stop automation if a CAPTCHA/anti-bot gate appears; let user act in visible UI."""
    html = driver.page_source or ""
    issue = detect_antibot_challenge(200, html)
    if not issue:
        return
    if not config.headless and wait_for_manual_gate is not None:
        wait_for_manual_gate(f"{issue}. Complete the verification directly in the Chrome window")
        still_blocked = detect_antibot_challenge(200, driver.page_source or "")
        if not still_blocked:
            return
    raise AntiBotChallengeError(f"{issue}. Automation stopped; complete verification manually in a browser.")


def _extract_portal_universes(driver: Any, wait_seconds: float = 2.5) -> tuple[UniverseOption, ...]:
    """Read portal universes from live `window.SI_TPL.startPortal` JS or HTML."""
    wait_s = _finite_bounded_timeout(wait_seconds, default=2.5, min_val=0.05, max_val=WAIT_FRAME_MAX_TIMEOUT_SECONDS)

    def _step() -> tuple[bool, tuple[UniverseOption, ...]]:
        try:
            js_data = driver.execute_script(
                "var p = window.SI_TPL && window.SI_TPL.startPortal;"
                "if (!p || !Array.isArray(p.instances) || p.instances.length === 0) return null;"
                "return {sid: String(p.SID || ''), instances: p.instances};"
            )
        except BROWSER_DOM_ERRORS:
            js_data = None
        cur_url = getattr(driver, "current_url", "") or BASE_URL
        raw_instances = js_data.get("instances") if isinstance(js_data, dict) else None
        if isinstance(raw_instances, (list, tuple)) and raw_instances:
            parsed = universes_from_portal_data(
                game_data.safe_key(js_data.get("sid") or ""), list(raw_instances), cur_url
            )
            if parsed:
                return True, parsed
        parsed_html = extract_universes(getattr(driver, "page_source", "") or "", cur_url)
        if parsed_html:
            return True, parsed_html
        if not _is_portal_authenticated(driver):
            return True, ()
        return False, ()

    res, _ = run_bounded_poll(
        _step,
        timeout_s=wait_s,
        poll_s=0.2,
        max_timeout_s=WAIT_FRAME_MAX_TIMEOUT_SECONDS,
        wait_label="browser_universe.extract_portal_universes",
        clock_fn=lambda: time.monotonic(),
        sleep_fn=lambda s: time.sleep(s),
        emit_timeout_event=True,
    )
    return res or ()


def _click_portal_element(driver: Any, el: Any) -> bool:
    """Click a portal element via trusted CDP mouse events (or `el.click()`), JS fallback only on interception."""
    from backend.session.client._frames_focus import click_element_trusted_fast, is_cdp_fast_click_driver

    try:
        if is_cdp_fast_click_driver(driver):
            click_element_trusted_fast(driver, el)
            return True
        try:
            driver.execute_script("arguments[0].scrollIntoView({block: 'center', inline: 'center'});", el)
        except BROWSER_DOM_ERRORS:
            pass
        el.click()
        return True
    except ElementClickInterceptedException:
        try:
            driver.execute_script("arguments[0].click();", el)
            return True
        except BROWSER_DOM_ERRORS as exc:
            _LOGGER.warning("Portal JS fallback click failed: %s", redact_text(str(exc)))
            return False
    except BROWSER_DOM_ERRORS as exc:
        _LOGGER.warning("Portal element click failed: %s", redact_text(str(exc)))
        return False


def _probe_portal_dom(
    driver: Any,
    mode: str,
    matched: UniverseOption,
    sibling_labels: tuple[str, ...],
) -> tuple[bool, Any, dict[str, object]]:
    label_needle = matched.label.strip().lower()
    uid_str = str(matched.universe_id) if matched.universe_id is not None else ""
    try:
        raw = driver.execute_script(PORTAL_DOM_PROBE_JS, mode, label_needle, uid_str, list(sibling_labels))
    except BROWSER_DOM_ERRORS:
        return False, None, {"reason": "js_probe_error"}
    if not isinstance(raw, Mapping):
        return False, None, {"reason": "js_probe_unavailable"}
    el = raw.get("el")
    valid = (
        el
        if (el is not None and not isinstance(el, (bool, str, int, float, bytes)) and isinstance(el, _ClickableElement))
        else None
    )
    meta: dict[str, object] = {k: v for k, v in raw.items() if k != "el"}
    return True, valid, meta


def _find_direct_uid_launch_fallback(driver: Any, matched: UniverseOption) -> tuple[Any, dict[str, object]]:
    """Fallback direct-launch lookup for non-JS fake drivers (never clicks generic or excluded elements)."""
    uid = matched.universe_id
    if uid is None:
        return None, {"reason": "no_uid_fallback"}
    selectors = (
        f'a[href*="externalLogin"][href*="instance={uid}"]',
        f'a[href*="instance={uid}"]',
        f'[onclick*="externalLogin"][onclick*="instance={uid}"]',
        f'[onclick*="instance={uid}"]',
    )
    for sel in selectors:
        try:
            el = driver.find_element(By.CSS_SELECTOR, sel)
        except BROWSER_DOM_ERRORS:
            continue
        if el is None:
            continue
        disp_fn = getattr(el, "is_displayed", None)
        if callable(disp_fn):
            try:
                if not disp_fn():
                    continue
            except BROWSER_DOM_ERRORS:
                continue
        get_attr = getattr(el, "get_attribute", None)
        href = str(get_attr("href") or "") if callable(get_attr) else ""
        oncl = str(get_attr("onclick") or "") if callable(get_attr) else ""
        title = str(get_attr("title") or "") if callable(get_attr) else ""
        aria = str(get_attr("aria-label") or "") if callable(get_attr) else ""
        txt = str(getattr(el, "text", "") or "")
        if is_excluded_portal_text(f"{txt} {title} {aria}"):
            continue
        if (href and not matches_uid_in_attr(href, uid)) or (not href and oncl and not matches_uid_in_attr(oncl, uid)):
            continue
        meta: dict[str, object] = {
            "reason": "direct_uid_css_fallback",
            "tag": str(getattr(el, "tag_name", "") or "a").lower(),
            "id": str(get_attr("id") or "") if callable(get_attr) else "",
            "cls": str(get_attr("class") or "")[:80] if callable(get_attr) else "",
            "text": txt[:60],
            "href": href[:120],
        }
        return el, meta
    return None, {"reason": "no_css_fallback_match"}


def _has_left_portal(driver: Any, handles_before: Sequence[str], *, was_portal_auth: bool) -> bool:
    cur_handles = list(getattr(driver, "window_handles", None) or [])
    if len(cur_handles) > len(handles_before):
        return True
    cur_url = getattr(driver, "current_url", "") or ""
    if is_entered_game_url(cur_url) and "action=externallogin" not in cur_url.lower():
        return True
    try:
        rs = driver.execute_script("return String(document.readyState || '');")
        if isinstance(rs, str) and rs.strip().lower() == "loading":
            return True
    except BROWSER_DOM_ERRORS:
        pass
    return was_portal_auth and not _is_portal_authenticated(driver)


def _log_portal(level: int, action: str, matched: UniverseOption, meta: Mapping[str, object]) -> None:
    _LOGGER.log(level, "Portal universe entry: %s (%s)", action, format_portal_click_diag(matched, meta))


def click_portal_universe_dom(
    driver: Any,
    matched: UniverseOption,
    *,
    sibling_labels: tuple[str, ...] = (),
    poll_timeout_s: float = 2.0,
) -> bool:
    """Select target universe in BitMeUp portal SPA if needed, then trusted-click its genuine Play button."""
    js_ok, play_el, play_meta = _probe_portal_dom(driver, "find_play", matched, sibling_labels)
    if play_el is not None:
        if _click_portal_element(driver, play_el):
            _log_portal(logging.INFO, "clicked play control", matched, play_meta)
            return True
        _log_portal(logging.WARNING, "play click failed", matched, play_meta)
        return False

    if js_ok:
        _, card_el, card_meta = _probe_portal_dom(driver, "find_card", matched, sibling_labels)
        if card_el is not None:
            handles_before = list(getattr(driver, "window_handles", None) or [])
            was_portal_auth = _is_portal_authenticated(driver)
            if not _click_portal_element(driver, card_el):
                _log_portal(logging.WARNING, "universe card click failed", matched, card_meta)
                return False
            _log_portal(logging.INFO, "selected universe card", matched, card_meta)
            wait_s = _finite_bounded_timeout(poll_timeout_s, default=2.0, min_val=0.05, max_val=5.0)

            def _wait_play() -> tuple[bool, tuple[str, Any, dict[str, object]]]:
                if _has_left_portal(driver, handles_before, was_portal_auth=was_portal_auth):
                    return True, ("left_portal", None, {"reason": "left_portal_after_card_click"})
                _, p_el, p_meta = _probe_portal_dom(driver, "find_play", matched, sibling_labels)
                return (True, ("play", p_el, p_meta)) if p_el is not None else (False, ("waiting", None, p_meta))

            outcome, _ = run_bounded_poll(
                _wait_play,
                timeout_s=wait_s,
                poll_s=0.1,
                max_timeout_s=5.0,
                wait_label="browser_universe.wait_play_after_select",
                clock_fn=lambda: time.monotonic(),
                sleep_fn=lambda s: time.sleep(s),
                emit_timeout_event=False,
            )
            kind, next_el, next_meta = outcome or ("timeout", None, {"reason": "play_poll_timeout"})
            if kind == "left_portal":
                _log_portal(logging.INFO, "navigation started", matched, next_meta)
                return True
            if kind == "play" and next_el is not None and _click_portal_element(driver, next_el):
                _log_portal(logging.INFO, "clicked play control", matched, next_meta)
                return True
            _log_portal(logging.WARNING, "play control unavailable after selecting card", matched, next_meta)
            return False
    else:
        fb_el, fb_meta = _find_direct_uid_launch_fallback(driver, matched)
        if fb_el is not None and _click_portal_element(driver, fb_el):
            _log_portal(logging.INFO, "clicked fallback link", matched, fb_meta)
            return True

    _log_portal(logging.WARNING, "no matching play/card control", matched, play_meta)
    return False


_click_portal_universe_dom = click_portal_universe_dom


def _is_tab_entered_game(driver: Any, url: str) -> bool:
    if not is_entered_game_url(url):
        return False
    if _element_if_visible(driver, By.ID, "F_Hauptframe") is not None:
        return True
    return not _is_real_selenium_driver(driver) and "action=externallogin" not in url.lower()


def wait_for_universe_entry(
    driver: Any,
    config: BrowserConfigLike,
    wait_for_manual_gate: Optional[Callable[[str], None]],
    *,
    previous_handles: Optional[list[str]] = None,
) -> bool:
    """Wait until universe navigation settles on `indexGame.es` (across open tabs)."""
    wait_s = _finite_bounded_timeout(config.timeout, default=15.0, min_val=0.05, max_val=15.0)
    prev_set = set(previous_handles or [])

    def _step() -> tuple[bool, bool]:
        _handle_antibot_or_raise(driver, config, wait_for_manual_gate)
        if find_and_switch_game_tab(driver):
            return True, True
        orig_handle = getattr(driver, "current_window_handle", None)
        handles = list(getattr(driver, "window_handles", None) or [])
        switched_away = False
        for handle in handles:
            if handle in prev_set:
                continue
            try:
                driver.switch_to.window(handle)
                switched_away = True
                _handle_antibot_or_raise(driver, config, wait_for_manual_gate)
                if is_in_game_tab(driver):
                    return True, True
                cur_new = getattr(driver, "current_url", "") or ""
                if _is_tab_entered_game(driver, cur_new):
                    return True, True
            except BROWSER_DOM_ERRORS:
                continue
        if switched_away and orig_handle in handles:
            try:
                driver.switch_to.window(orig_handle)
            except BROWSER_DOM_ERRORS:
                pass
        cur = getattr(driver, "current_url", "") or ""
        if _is_tab_entered_game(driver, cur):
            return True, True
        return False, False

    entered, _ = run_bounded_poll(
        _step,
        timeout_s=wait_s,
        poll_s=0.2,
        max_timeout_s=15.0,
        wait_label="browser_universe.wait_entry",
        clock_fn=lambda: time.monotonic(),
        sleep_fn=lambda s: time.sleep(s),
        emit_timeout_event=True,
    )
    return bool(entered)


_wait_for_universe_entry = wait_for_universe_entry


__all__ = [
    "BrowserConfigLike",
    "_click_portal_universe_dom",
    "_extract_portal_universes",
    "_handle_antibot_or_raise",
    "_resolve_universe_choice",
    "_wait_for_universe_entry",
    "click_portal_universe_dom",
    "wait_for_universe_entry",
]
