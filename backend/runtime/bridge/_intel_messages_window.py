"""Session main-window handle tracking for safe message popup cleanup."""

from __future__ import annotations

import threading
import time
from typing import Protocol, runtime_checkable
from weakref import WeakKeyDictionary

from backend.parsing import extract_message_folder_links
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.session.client import GameBrowserClient

_HANDLE_READ_ERRORS: tuple[type[BaseException], ...] = (AttributeError, *BRIDGE_RUNTIME_ERRORS)
_MAIN_HANDLE_LOCK = threading.Lock()
_MAIN_WINDOW_HANDLE_BY_CTX: WeakKeyDictionary[BridgeContext, str] = WeakKeyDictionary()
_FOLDER_TOTALS_BY_CTX: WeakKeyDictionary[BridgeContext, tuple[float, dict[str, int]]] = WeakKeyDictionary()
_FOLDER_TOTALS_TTL_SECONDS: float = 180.0


@runtime_checkable
class _HasMainWindowHandle(Protocol):
    main_window_handle: str


def _read_window_handles(client: GameBrowserClient | None) -> list[str]:
    if client is None:
        return []
    try:
        drv = client.driver
        if drv is not None and isinstance(drv.window_handles, (list, tuple)):
            return [h for h in drv.window_handles if isinstance(h, str) and h.strip()]
    except _HANDLE_READ_ERRORS:
        pass
    return []


def sync_session_main_window_handle(ctx: BridgeContext, client: GameBrowserClient | None) -> None:
    """Apply the bridge's pinned main window handle onto `client` (or record it once on first read)."""
    if client is None or not isinstance(client, _HasMainWindowHandle):
        return
    handles = _read_window_handles(client)
    with _MAIN_HANDLE_LOCK:
        saved = str(_MAIN_WINDOW_HANDLE_BY_CTX.get(ctx, "") or "").strip()
    if saved and (not handles or saved in handles):
        client.main_window_handle = saved
        return
    cur_main = str(client.main_window_handle or "").strip()
    if cur_main and (not handles or cur_main in handles):
        with _MAIN_HANDLE_LOCK:
            _MAIN_WINDOW_HANDLE_BY_CTX[ctx] = cur_main


def record_session_main_window_handle(ctx: BridgeContext, client: GameBrowserClient | None) -> None:
    """Persist the session's initial main game window handle once (updating only if Chrome replaced it)."""
    if client is None:
        return
    handles = _read_window_handles(client)
    with _MAIN_HANDLE_LOCK:
        saved = str(_MAIN_WINDOW_HANDLE_BY_CTX.get(ctx, "") or "").strip()
    if saved and (not handles or saved in handles):
        if isinstance(client, _HasMainWindowHandle) and not client.main_window_handle:
            client.main_window_handle = saved
        return
    cand = str(client.main_window_handle or "").strip() if isinstance(client, _HasMainWindowHandle) else ""
    if cand and handles and cand not in handles:
        cand = ""
    if not cand:
        try:
            drv = client.driver
            if drv is not None:
                raw_cur = vars(drv).get("current_window_handle")
                if not isinstance(raw_cur, str):
                    try:
                        raw_cur = drv.current_window_handle  # type: ignore[attr-defined]
                    except AttributeError:
                        raw_cur = None
                cur = raw_cur.strip() if isinstance(raw_cur, str) else ""
                cand = cur if (cur and (not handles or cur in handles)) else (handles[0] if handles else "")
        except _HANDLE_READ_ERRORS:
            cand = ""
    if not cand:
        return
    with _MAIN_HANDLE_LOCK:
        cur_saved = str(_MAIN_WINDOW_HANDLE_BY_CTX.get(ctx, "") or "").strip()
        if not cur_saved or (handles and cur_saved not in handles):
            _MAIN_WINDOW_HANDLE_BY_CTX[ctx] = cand
    if isinstance(client, _HasMainWindowHandle) and not client.main_window_handle:
        client.main_window_handle = cand


def record_inbox_folder_totals_from_html(ctx: BridgeContext, html: str) -> dict[str, int]:
    """Cache latest observed folder header totals from any `internalMessages` HTML on `ctx`."""
    if not isinstance(html, str) or not html:
        return {}
    totals: dict[str, int] = {}
    for ft, _href, _unread, tot in extract_message_folder_links(html):
        if ft:
            totals[ft] = max(0, int(tot))
    if totals:
        with _MAIN_HANDLE_LOCK:
            _FOLDER_TOTALS_BY_CTX[ctx] = (time.monotonic(), totals)
    return totals


def get_recent_inbox_folder_totals(
    ctx: BridgeContext, *, max_age_seconds: float = _FOLDER_TOTALS_TTL_SECONDS
) -> dict[str, int]:
    """Return recently observed `{folder: total}` header counts for `ctx`, or `{}` if stale/absent."""
    with _MAIN_HANDLE_LOCK:
        entry = _FOLDER_TOTALS_BY_CTX.get(ctx)
    if entry is None:
        return {}
    ts_m, totals = entry
    if (time.monotonic() - float(ts_m)) > float(max_age_seconds):
        return {}
    return dict(totals)


__all__ = [
    "get_recent_inbox_folder_totals",
    "record_inbox_folder_totals_from_html",
    "record_session_main_window_handle",
    "sync_session_main_window_handle",
]
