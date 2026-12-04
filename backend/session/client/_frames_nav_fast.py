"""Direct-URL fast path for standard parameterless SpaceInvasion Classic menu pages."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from backend.core.bounded_poll import SyncBudgetTimeoutError
from backend.core.page_timing import NavWaitState, begin_page_load
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._frames_p0_fast import log_slow_frame_timing_if_needed, mark_tracked_frame
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, is_real_selenium_driver
from backend.session.client._state import ClientSessionState
from backend.session.limiter import RateLimitError

_DIRECT_URL_MENU_ACTIONS: frozenset[str] = frozenset(
    {
        "internalHome",
        "internalBuildings",
        "internalResearch",
        "internalWeaponFactory",
        "internalEconomy",
        "internalMessages",
        "internalFleet",
        "internalEventShop",
        "internalShop",
        "internalUniverse",
        "internalTransmitter",
        "internalSpacePass",
        "internalSynth",
        "internalSpecs",
        "internalTrade",
        "internalToplist",
        "internalSettings",
    }
)
DIRECT_URL_MENU_ACTIONS: frozenset[str] = _DIRECT_URL_MENU_ACTIONS


class _DirectMenuNavProto(Protocol):
    def resolve_sid_query(self) -> str: ...
    def build_internal_url(self, query: str) -> str: ...
    def open_frame_url_with_retry(
        self, target_url: str, *, expected_action: str, frame_id: str = "F_Hauptframe"
    ) -> str: ...


def try_navigate_menu_direct_url(
    state: ClientSessionState,
    nav: _DirectMenuNavProto,
    action: str,
    *,
    priority: str,
) -> str | None:
    """Load allowlisted parameterless `action` via `location.href` on real Chrome when `sid` is available."""
    if action not in _DIRECT_URL_MENU_ACTIONS or not is_real_selenium_driver(state.driver):
        return None
    try:
        sid_query = nav.resolve_sid_query()
    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError, SyncBudgetTimeoutError):
        mark_tracked_frame(state, None)
        raise
    except SELENIUM_NAV_ERRORS:
        mark_tracked_frame(state, None)
        return None
    if not sid_query:
        return None
    begin_page_load(action)
    state.pace(priority=priority)
    target_url = nav.build_internal_url(f"action={action}&{sid_query}")
    return nav.open_frame_url_with_retry(target_url, expected_action=action)


def finish_frame_wait_log(
    driver: object,
    nav_st: NavWaitState,
    pk: str,
    ready: object,
    allow_ok: bool,
    nav_info: Mapping[str, object] | None,
    slept_s: float,
    wait_s: float,
) -> None:
    """Finalize `nav_st` load-wall timing (`trig_s + wait_s`) and emit `frame_wait.slow` when slow."""
    nav_st.poll_sleep_s, nav_st.succeeded = slept_s, True
    nav_st.nav_timing = nav_st.nav_timing if nav_info is None else nav_info
    nav_st.page_kind = pk
    trig_s = max(0.0, nav_st.trigger_elapsed_s)
    nav_st.load_wall_s = trig_s + wait_s
    log_slow_frame_timing_if_needed(
        driver, pk, ready, allow_ok, nav_info, nav_st.load_wall_s, slept_s, trig_s=trig_s, wait_s=wait_s
    )


__all__ = [
    "DIRECT_URL_MENU_ACTIONS",
    "_DIRECT_URL_MENU_ACTIONS",
    "finish_frame_wait_log",
    "try_navigate_menu_direct_url",
]
