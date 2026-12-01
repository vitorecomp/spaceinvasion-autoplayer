"""Decomposed browser client package (`GameBrowserClient` and collaborators)."""

from __future__ import annotations

import time

from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.browser import find_and_switch_game_tab
from backend.session.client._frame_wait_diag import (
    clear_last_frame_wait_timeout_diag,
    consume_last_frame_wait_timeout_diag,
)
from backend.session.client._frames_inspect import CapturedFrame, MenuRefreshSnapshot, PageFramesSnapshot
from backend.session.client.client import GameBrowserClient
from backend.session.client.frames import FrameNavigator
from backend.session.client.galaxy import GalaxyNavigator
from backend.session.client.guards import PageGuardChecker
from backend.session.client.messages import MessageInboxOps
from backend.session.client.reader import StateSnapshotReader, extract_selected_planet_id
from backend.session.limiter import (
    _DEFAULT_PAGE_VIEW_LIMITER,
    DEFAULT_MAX_VIEWS_PER_MINUTE,
    DEFAULT_MIN_NAV_DELAY,
    DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS,
    DEFAULT_RESERVED_INTERACTIVE_VIEWS,
    PAGE_VIEW_WINDOW_SECONDS,
    RESUME_RAMP_DURATION_SECONDS,
    RESUME_RAMP_MAX_VIEWS_PER_MINUTE,
    RESUME_RAMP_MIN_GAP_SECONDS,
    PageViewLimiter,
    RateLimitError,
    _safe_bounded_float,
    _safe_clamp_cooldown,
    _safe_clamped_int,
    is_p0_limiter_priority,
    is_server_rate_limit_html,
    p0_limiter_exempt_scope,
)

SpaceInvasionClient = GameBrowserClient


def get_default_page_view_limiter() -> PageViewLimiter:
    """Return the active process-wide default `PageViewLimiter` (respecting test patches)."""
    return _DEFAULT_PAGE_VIEW_LIMITER


def reset_default_page_view_limiter() -> None:
    """Reset the active process-wide default `PageViewLimiter`."""
    _DEFAULT_PAGE_VIEW_LIMITER.reset()


def append_crash_debug_log(*_args: object, **_kwargs: object) -> list[object]:
    """Backwards-compatible no-op hook retained for tests asserting no crash-log writes."""
    return []


__all__ = [
    "AntiBotChallengeError",
    "CapturedFrame",
    "DEFAULT_MAX_VIEWS_PER_MINUTE",
    "DEFAULT_MIN_NAV_DELAY",
    "DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS",
    "DEFAULT_RESERVED_INTERACTIVE_VIEWS",
    "FrameNavigator",
    "GalaxyNavigator",
    "GameBrowserClient",
    "MenuRefreshSnapshot",
    "MessageInboxOps",
    "PAGE_VIEW_WINDOW_SECONDS",
    "PageFramesSnapshot",
    "PageGuardChecker",
    "PageViewLimiter",
    "RESUME_RAMP_DURATION_SECONDS",
    "RESUME_RAMP_MAX_VIEWS_PER_MINUTE",
    "RESUME_RAMP_MIN_GAP_SECONDS",
    "RateLimitError",
    "SpaceInvasionAuthError",
    "SpaceInvasionClient",
    "StateSnapshotReader",
    "_DEFAULT_PAGE_VIEW_LIMITER",
    "_safe_bounded_float",
    "_safe_clamp_cooldown",
    "_safe_clamped_int",
    "append_crash_debug_log",
    "clear_last_frame_wait_timeout_diag",
    "consume_last_frame_wait_timeout_diag",
    "extract_selected_planet_id",
    "find_and_switch_game_tab",
    "is_p0_limiter_priority",
    "p0_limiter_exempt_scope",
    "get_default_page_view_limiter",
    "is_server_rate_limit_html",
    "reset_default_page_view_limiter",
    "time",
]
