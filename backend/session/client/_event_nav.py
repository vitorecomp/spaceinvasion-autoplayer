"""Read-only header-bar navigation (e.g. `internalEventShop` gift bar) outside `F_Navi`."""

from __future__ import annotations

import contextlib
import re
from typing import Protocol, runtime_checkable

from selenium.webdriver.common.by import By

from backend.core.page_purpose import note_requested_page
from backend.core.page_timing import begin_page_load, dom_ipc_scope, page_nav_trigger_scope
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._guards_diag import is_renderer_timeout
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    client_monotonic,
)
from backend.session.limiter import RateLimitError

_LOOKUP_ERRORS: tuple[type[BaseException], ...] = (AttributeError, *SELENIUM_NAV_ERRORS)
_FORBIDDEN_HEADER_RE = re.compile(
    r"\b(?:urplasma|buy|purchase|spend|pay|price|cost)\b|[€$£]",
    re.IGNORECASE | re.ASCII,
)
_AUTOEVENT_RE = re.compile(r"(?:[?&])autoevent=1(?:[&#'\";\s]|$)", re.IGNORECASE | re.ASCII)


def _header_query_action(action: str) -> str:
    return "internalEventShop" if action == "internalGoldShop" else action


@runtime_checkable
class _HeaderBarClientLike(Protocol):
    driver: WebDriverLike | None

    def ensure_in_game(self, *, priority: str = "normal", force: bool = False) -> None: ...

    def navigate_menu(self, action: str, *, priority: str = "normal") -> str: ...

    def _switch_frame(self, frame_id: str) -> None: ...

    def _mark_frame_navigation(self, frame_id: str) -> str | None: ...

    def _wait_frame_ready(
        self, frame_id: str, *, expected_action: str | None = None, nav_token: str | None = None
    ) -> str: ...


def is_login_accept_overlay_blocking(driver: WebDriverLike) -> bool:
    """Return True when the daily login `#login-accept` overlay is currently displayed."""
    try:
        overlays = list(driver.find_elements(By.ID, "login-accept") or ())
    except _LOOKUP_ERRORS:
        return False
    for ov in overlays:
        with contextlib.suppress(*_LOOKUP_ERRORS):
            if bool(ov.is_displayed()):
                return True
    return False


def find_visible_header_action_element(driver: WebDriverLike, action: str) -> WebElementLike | None:
    """Locate the first displayed header element triggering `action=<action>` (never `urplasma`/`buy`)."""
    query_action = _header_query_action(action)
    exact_re = re.compile(rf"(?:[?&])action={re.escape(query_action)}(?:[&#'\";\s]|$)")
    selector = f'[onclick*="action={query_action}"], a[href*="action={query_action}"]'
    try:
        candidates = list(driver.find_elements(By.CSS_SELECTOR, selector) or ())
    except _LOOKUP_ERRORS:
        return None
    for cand in candidates:
        try:
            onclick = str(cand.get_attribute("onclick") or "")
            href = str(cand.get_attribute("href") or "")
            txt = str(cand.text or "")
            combined = f"{onclick} {href}"
            if not exact_re.search(combined):
                continue
            has_autoevent = bool(_AUTOEVENT_RE.search(combined))
            if action == "internalGoldShop" and not has_autoevent:
                continue
            if action == "internalEventShop" and has_autoevent:
                continue
            if _FORBIDDEN_HEADER_RE.search(f"{combined} {txt}"):
                continue
            if not bool(cand.is_displayed()):
                continue
            return cand
        except _LOOKUP_ERRORS:
            continue
    return None


@runtime_checkable
class _DirectHeaderBarClient(Protocol):
    def open_header_bar_action(self, action: str, *, priority: str = "interactive") -> str: ...


def open_header_bar_action_impl(
    client: _HeaderBarClientLike,
    action: str,
    *,
    priority: str = "interactive",
) -> str:
    """Open an allowlisted header-bar page (e.g. `internalEventShop`) via WebDriver DOM click."""
    if client.driver is None:
        if isinstance(client, _DirectHeaderBarClient):
            return str(client.open_header_bar_action(action, priority=priority) or "")
        raise SpaceInvasionAuthError("Browser driver is not attached.")
    client._switch_frame("F_Hauptframe")
    if (
        is_login_accept_overlay_blocking(client.driver)
        or find_visible_header_action_element(client.driver, action) is None
    ):
        # `#login-accept` only overlays `internalHome`; switch to a read-only non-home page carrying the header bar.
        client.navigate_menu("internalBuildings", priority=priority)
        client._switch_frame("F_Hauptframe")

    if (
        is_login_accept_overlay_blocking(client.driver)
        or find_visible_header_action_element(client.driver, action) is None
    ):
        raise LookupError(f"No visible header-bar trigger found for {action!r}.")

    expected_action = _header_query_action(action)
    note_requested_page(action)
    for attempt in range(2):
        begin_page_load(action)
        with contextlib.suppress(AttributeError):
            client._state.pace(priority=priority)  # type: ignore[attr-defined]
        nav_tok: str | None = None
        try:
            nav_tok = client._mark_frame_navigation("F_Hauptframe")
            with dom_ipc_scope():
                client._switch_frame("F_Hauptframe")
                target = find_visible_header_action_element(client.driver, action)
            if target is None:
                raise LookupError(f"Visible header-bar trigger for {action!r} disappeared.")
            with page_nav_trigger_scope(action, clock_fn=client_monotonic):
                target.click()
            return str(
                client._wait_frame_ready("F_Hauptframe", expected_action=expected_action, nav_token=nav_tok) or ""
            )
        except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError, LookupError):
            raise
        except SELENIUM_NAV_ERRORS as nav_exc:
            if not is_renderer_timeout(nav_exc) or attempt >= 1:
                raise
            with contextlib.suppress(AttributeError):
                client._frames.recover_renderer_timeout()  # type: ignore[attr-defined]
                landed = client._frames.try_read_landed_frame("F_Hauptframe", expected_action, nav_token=nav_tok)  # type: ignore[attr-defined]
                if landed is not None:
                    return str(landed)
    raise SpaceInvasionAuthError(f"Renderer timed out opening header action {action!r}.")


__all__ = [
    "find_visible_header_action_element",
    "is_login_accept_overlay_blocking",
    "open_header_bar_action_impl",
]
