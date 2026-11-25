"""Browser-side message expansion, UI-warning notification, and batched-delete helpers."""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
import logging
import re
import threading
from typing import Protocol, runtime_checkable
from weakref import WeakKeyDictionary

from backend.parsing import InboxMessage
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.runtime.bridge._helpers_sig import call_with_optional_priority, supports_kwarg
from backend.runtime.bridge._message_hygiene import (
    normalize_message_folder,
    note_folder_deleted,
    should_batch_delete_folder,
)
from backend.session.auth import AntiBotChallengeError
from backend.session.client import GameBrowserClient, RateLimitError

_LOGGER = logging.getLogger(__name__)
_STRAY_POPUP_RE = re.compile(r"closed\s+(\d+)\s+stray\s+popup", re.IGNORECASE | re.ASCII)
_HANDLE_READ_ERRORS: tuple[type[BaseException], ...] = (AttributeError, *BRIDGE_RUNTIME_ERRORS)
_MAIN_HANDLE_LOCK = threading.Lock()
_MAIN_WINDOW_HANDLE_BY_CTX: WeakKeyDictionary[BridgeContext, str] = WeakKeyDictionary()


@runtime_checkable
class _HasMessageUiWarnings(Protocol):
    @property
    def last_message_ui_warnings(self) -> tuple[str, ...]: ...


@runtime_checkable
class _HasMainWindowHandle(Protocol):
    main_window_handle: str


def sync_session_main_window_handle(ctx: BridgeContext, client: GameBrowserClient | None) -> None:
    """Apply the bridge's pinned main window handle onto `client` (or record it once on first read)."""
    if client is None or not isinstance(client, _HasMainWindowHandle):
        return
    handles: list[str] = []
    try:
        drv = client.driver
        if drv is not None and isinstance(drv.window_handles, (list, tuple)):
            handles = [h for h in drv.window_handles if isinstance(h, str) and h.strip()]
    except _HANDLE_READ_ERRORS:
        handles = []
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
    handles: list[str] = []
    try:
        drv = client.driver
        if drv is not None and isinstance(drv.window_handles, (list, tuple)):
            handles = [h for h in drv.window_handles if isinstance(h, str) and h.strip()]
    except _HANDLE_READ_ERRORS:
        handles = []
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


def expand_messages_html(
    client: GameBrowserClient | None,
    html: str,
    *,
    is_real_method_fn: Callable[[GameBrowserClient | None, str], bool],
    folder_type: str = "",
    known_server_msg_ids: Collection[str] = (),
    priority: str = "normal",
) -> str:
    """Invoke `client.expand_collapsed_messages_on_page` with supported optional kwargs."""
    if client is None or not is_real_method_fn(client, "expand_collapsed_messages_on_page"):
        return html
    try:
        fn = client.expand_collapsed_messages_on_page
        kwargs: dict[str, object] = {}
        if supports_kwarg(fn, "folder_type"):
            kwargs["folder_type"] = folder_type
        if supports_kwarg(fn, "known_server_msg_ids"):
            kwargs["known_server_msg_ids"] = known_server_msg_ids
        if supports_kwarg(fn, "priority"):
            kwargs["priority"] = priority
        expanded = fn(**kwargs)  # type: ignore[arg-type]
        if isinstance(expanded, str) and expanded.strip():
            return expanded
    except (RateLimitError, AntiBotChallengeError):
        raise
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to expand collapsed messages on page", exc_info=True)
    return html


def raise_message_ui_warning_notice(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    *,
    folder_type: str,
) -> None:
    """Emit one deduped console notification when any visible message UI control failed scroll+retry."""
    if ctx.db is None or not isinstance(client, _HasMessageUiWarnings):
        return
    try:
        warnings = tuple(str(w).strip() for w in (client.last_message_ui_warnings or ()) if str(w).strip())
    except BRIDGE_RUNTIME_ERRORS:
        return
    if not warnings:
        return
    norm_ft = normalize_message_folder(folder_type)
    stray_closed = sum(int(m.group(1)) for w in warnings if (m := _STRAY_POPUP_RE.search(w)))
    try:
        ctx.db.create_or_bump_notification(
            title=f"Message UI control skipped ({norm_ft})",
            message=(
                f"Message read notice in '{norm_ft}' ({len(warnings)} issue(s)"
                + (f", {stray_closed} stray popup(s) closed" if stray_closed > 0 else "")
                + f"): {warnings[0]}"
            ),
            help_prompt="Check the Messages page in Chrome if this recurs.",
            severity="warning",
            category="message_ui",
            dedupe_key=f"messages:ui_control:{norm_ft}",
            details={
                "folder_type": norm_ft,
                "stray_popups_closed": stray_closed,
                "warnings": list(warnings[:6]),
            },
        )
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record message UI warning notification", exc_info=True)


def delete_persisted_messages_on_page(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    html: str,
    messages: Sequence[InboxMessage],
    persisted_uids: Sequence[str],
    *,
    is_real_method_fn: Callable[[GameBrowserClient | None, str], bool],
    folder_type: str = "",
    known_ids: Collection[str] = (),
    priority: str,
    delete_after_persist: bool,
    force_delete: bool = False,
    now_mono: float | None = None,
) -> tuple[bool, str]:
    """Batch-delete persisted/known messages on `internalMessages` once thresholds or force allow."""
    complete_msgs = [
        m for m in messages if bool(m.body_complete) or (bool(m.server_msg_id) and m.server_msg_id in known_ids)
    ]
    all_complete = len(complete_msgs) == len(messages)
    batch_ready = should_batch_delete_folder(
        ctx, folder_type, row_count=len(complete_msgs), now_mono=now_mono, force=force_delete
    )
    can_delete = (
        delete_after_persist
        and batch_ready
        and bool(complete_msgs)
        and (
            ctx.db is None
            or (all_complete and len(persisted_uids) == len(messages))
            or (not all_complete and len(persisted_uids) >= len(complete_msgs))
        )
        and client is not None
        and is_real_method_fn(client, "delete_messages_on_current_page")
    )
    if not can_delete or client is None:
        return False, html
    server_ids = [m.server_msg_id for m in complete_msgs if m.server_msg_id]
    if not all_complete and not server_ids:
        return False, html
    deleted = False
    post_html = html
    try:
        raw_res = call_with_optional_priority(
            client.delete_messages_on_current_page,
            server_ids,
            all_on_page_persisted=all_complete,
            priority=priority,
        )
        if isinstance(raw_res, tuple) and len(raw_res) == 2:
            deleted = bool(raw_res[0])
            if isinstance(raw_res[1], str) and raw_res[1]:
                post_html = raw_res[1]
    except (RateLimitError, AntiBotChallengeError):
        raise
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to delete messages on page", exc_info=True)
        deleted = False
    if deleted:
        note_folder_deleted(ctx, folder_type, now_mono=now_mono)
    if deleted and ctx.db is not None and persisted_uids:
        if all_complete:
            ctx.db.mark_game_messages_deleted(persisted_uids)
        else:
            complete_uids = [m.msg_uid for m in complete_msgs if m.msg_uid]
            if complete_uids:
                ctx.db.mark_game_messages_deleted(complete_uids)
    return deleted, post_html


__all__ = [
    "delete_persisted_messages_on_page",
    "expand_messages_html",
    "raise_message_ui_warning_notice",
    "record_session_main_window_handle",
    "sync_session_main_window_handle",
]
