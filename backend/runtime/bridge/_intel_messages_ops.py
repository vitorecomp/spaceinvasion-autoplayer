"""Browser-side message expansion, UI-warning notification, and batched-delete helpers."""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
import logging
import re
from typing import Protocol, runtime_checkable

from backend.parsing import InboxMessage, parse_inbox_messages_html
from backend.parsing.inbox import is_confirmed_messages_page_html
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.runtime.bridge._helpers_sig import supports_kwarg
from backend.runtime.bridge._intel_messages_window import (
    record_session_main_window_handle,
    sync_session_main_window_handle,
)
from backend.runtime.bridge._message_budget import (
    MESSAGE_DELETE_MAX_CLICKS,
    MESSAGE_EXPAND_MAX_FETCHES,
    MessageSyncBudget,
)
from backend.runtime.bridge._message_hygiene import (
    normalize_message_folder,
    note_folder_deleted,
    should_batch_delete_folder,
)
from backend.session.auth import AntiBotChallengeError, detect_antibot_challenge
from backend.session.client import GameBrowserClient, RateLimitError, is_server_rate_limit_html

_LOGGER = logging.getLogger(__name__)
_STRAY_POPUP_RE = re.compile(r"closed\s+(\d+)\s+stray\s+popup", re.IGNORECASE | re.ASCII)


@runtime_checkable
class _HasExpandFetchCount(Protocol):
    @property
    def last_expand_fetch_count(self) -> int: ...


@runtime_checkable
class _HasDeleteTelemetry(Protocol):
    @property
    def last_delete_single_clicks(self) -> int: ...

    @property
    def last_deleted_server_msg_ids(self) -> tuple[str, ...]: ...


@runtime_checkable
class _HasMessageUiWarnings(Protocol):
    @property
    def last_message_ui_warnings(self) -> tuple[str, ...]: ...


def _supported_kwargs(fn: Callable[..., object], pairs: Sequence[tuple[str, object]]) -> dict[str, object]:
    return {k: v for k, v in pairs if supports_kwarg(fn, k)}


def expand_messages_html(
    client: GameBrowserClient | None,
    html: str,
    *,
    is_real_method_fn: Callable[[GameBrowserClient | None, str], bool],
    folder_type: str = "",
    known_server_msg_ids: Collection[str] = (),
    priority: str = "normal",
    max_fetches: int = MESSAGE_EXPAND_MAX_FETCHES,
    deadline_mono: float | None = None,
    clock_fn: Callable[[], float] | None = None,
    budget: MessageSyncBudget | None = None,
) -> str:
    """Invoke `client.expand_collapsed_messages_on_page` with supported optional kwargs."""
    if client is None or not is_real_method_fn(client, "expand_collapsed_messages_on_page"):
        return html
    eff_max, eff_deadline, eff_clock = max(0, int(max_fetches)), deadline_mono, clock_fn
    if budget is not None:
        avail_budget = budget.remaining_expands_for(folder_type)
        if budget.time_expired() or avail_budget <= 0:
            return html
        eff_max = avail_budget if normalize_message_folder(folder_type) == "battle" else min(eff_max, avail_budget)
        eff_deadline = budget.deadline_mono if eff_deadline is None else eff_deadline
        eff_clock = budget.clock_fn if eff_clock is None else eff_clock
    if eff_max <= 0:
        return html
    try:
        fn = client.expand_collapsed_messages_on_page
        kwargs = _supported_kwargs(
            fn,
            (
                ("max_fetches", eff_max),
                ("folder_type", folder_type),
                ("known_server_msg_ids", known_server_msg_ids),
                ("priority", priority),
                ("deadline_mono", eff_deadline),
                ("clock_fn", eff_clock),
            ),
        )
        expanded = fn(**kwargs)  # type: ignore[arg-type]
        if budget is not None:
            used = (
                max(0, int(client.last_expand_fetch_count))
                if isinstance(client, _HasExpandFetchCount)
                else (1 if isinstance(expanded, str) and expanded.strip() else 0)
            )
            budget.consume_expands_for(folder_type, used)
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


def _mark_deleted_game_messages(
    ctx: BridgeContext,
    *,
    persisted_uids: Sequence[str],
    target_msgs: Sequence[InboxMessage],
    all_complete: bool,
    deleted_ids: tuple[str, ...],
    remaining_server_ids: Collection[str] = (),
) -> None:
    if ctx.db is None:
        return
    rem_set = {str(s).strip() for s in remaining_server_ids if str(s).strip()}
    del_set = set(deleted_ids) if deleted_ids else None
    uids = [
        m.msg_uid
        for m in target_msgs
        if m.msg_uid
        and ((all_complete and not m.server_msg_id) or (bool(m.server_msg_id) and m.server_msg_id not in rem_set))
        and (del_set is None or m.server_msg_id in del_set)
    ]
    if all_complete and not rem_set and (del_set is None or len(del_set) >= len(target_msgs)):
        seen = set(uids)
        uids.extend(u for u in persisted_uids if u and u not in seen)
    if uids:
        ctx.db.mark_game_messages_deleted(uids)


def _invoke_delete_and_confirm(
    client: GameBrowserClient,
    html: str,
    server_ids: Sequence[str],
    *,
    all_complete: bool,
    folder_type: str,
    priority: str,
    eff_click_cap: int,
    budget: MessageSyncBudget | None,
) -> tuple[bool, str, tuple[str, ...], set[str]]:
    deleted, post_html = False, html
    deleted_ids: tuple[str, ...] = ()
    try:
        fn = client.delete_messages_on_current_page
        opt_pairs: list[tuple[str, object]] = [("priority", priority), ("max_checkbox_clicks", eff_click_cap)]
        if budget is not None:
            opt_pairs.extend((("deadline_mono", budget.deadline_mono), ("clock_fn", budget.clock_fn)))
        kwargs = {"all_on_page_persisted": all_complete, **_supported_kwargs(fn, opt_pairs)}
        raw_res = fn(server_ids, **kwargs)  # type: ignore[arg-type]
        if isinstance(raw_res, tuple) and len(raw_res) == 2:
            deleted = bool(raw_res[0])
            if isinstance(raw_res[1], str) and raw_res[1]:
                post_html = raw_res[1]
        if isinstance(client, _HasDeleteTelemetry):
            if budget is not None:
                budget.remaining_checkbox_clicks = max(
                    0, budget.remaining_checkbox_clicks - max(0, int(client.last_delete_single_clicks))
                )
            deleted_ids = tuple(client.last_deleted_server_msg_ids or ())
    except (RateLimitError, AntiBotChallengeError):
        raise
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to delete messages on page", exc_info=True)
        deleted = False
    page_confirmed = (
        bool(deleted)
        and isinstance(post_html, str)
        and bool(post_html.strip())
        and not is_server_rate_limit_html(post_html)
        and detect_antibot_challenge(200, post_html) is None
        and is_confirmed_messages_page_html(post_html)
    )
    remaining_sids = (
        {
            str(m.server_msg_id).strip()
            for m in parse_inbox_messages_html(post_html, folder_type=folder_type)
            if m.server_msg_id
        }
        if page_confirmed
        else set()
    )
    confirmed_deleted = page_confirmed and (not server_ids or any(sid not in remaining_sids for sid in server_ids))
    return confirmed_deleted, post_html, deleted_ids, remaining_sids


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
    budget: MessageSyncBudget | None = None,
    known_only: bool = False,
) -> tuple[bool, str]:
    """Batch-delete persisted/known messages on `internalMessages` once thresholds or force allow."""
    if budget is not None and budget.time_expired():
        return False, html
    persisted_set = {str(u).strip() for u in persisted_uids if str(u).strip()}
    known_set = {str(s).strip() for s in known_ids if str(s).strip()}
    candidate_msgs = [
        m
        for m in messages
        if (bool(m.server_msg_id) and m.server_msg_id in known_set) or ((not known_only) and bool(m.body_complete))
    ]
    complete_msgs = (
        [
            m
            for m in candidate_msgs
            if (m.msg_uid and m.msg_uid in persisted_set) or (bool(m.server_msg_id) and m.server_msg_id in known_set)
        ]
        if ctx.db is not None
        else candidate_msgs
    )
    all_complete = bool(messages) and len(complete_msgs) == len(messages)
    batch_ready = should_batch_delete_folder(
        ctx, folder_type, row_count=len(complete_msgs), now_mono=now_mono, force=force_delete
    )
    eff_click_cap = (
        max(0, min(MESSAGE_DELETE_MAX_CLICKS, budget.remaining_checkbox_clicks))
        if budget is not None
        else MESSAGE_DELETE_MAX_CLICKS
    )
    can_delete = (
        delete_after_persist
        and batch_ready
        and bool(complete_msgs)
        and (all_complete or eff_click_cap > 0)
        and client is not None
        and is_real_method_fn(client, "delete_messages_on_current_page")
    )
    if not can_delete or client is None:
        return False, html
    target_msgs = complete_msgs
    server_ids = [m.server_msg_id for m in target_msgs if m.server_msg_id]
    if not all_complete and not server_ids:
        return False, html
    confirmed_deleted, post_html, deleted_ids, remaining_sids = _invoke_delete_and_confirm(
        client,
        html,
        server_ids,
        all_complete=all_complete,
        folder_type=folder_type,
        priority=priority,
        eff_click_cap=eff_click_cap,
        budget=budget,
    )
    if confirmed_deleted:
        note_folder_deleted(ctx, folder_type, now_mono=now_mono)
        _mark_deleted_game_messages(
            ctx,
            persisted_uids=persisted_uids,
            target_msgs=target_msgs,
            all_complete=all_complete,
            deleted_ids=deleted_ids,
            remaining_server_ids=remaining_sids,
        )
    return confirmed_deleted, post_html


def delete_known_messages_before_expand(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    html: str,
    *,
    parse_messages_fn: Callable[[str], Sequence[InboxMessage]],
    is_real_method_fn: Callable[[GameBrowserClient | None, str], bool],
    folder_type: str = "",
    known_ids: Collection[str] = (),
    priority: str,
    delete_after_persist: bool,
    force_delete: bool = False,
    now_mono: float | None = None,
    budget: MessageSyncBudget | None = None,
) -> tuple[bool, str]:
    """Delete already-ingested (`known_ids`) messages on the next visit before expanding new rows."""
    if not delete_after_persist or not known_ids or (budget is not None and budget.time_expired()):
        return False, html
    pre_messages = parse_messages_fn(html)
    known_uids = [m.msg_uid for m in pre_messages if m.msg_uid and m.server_msg_id and m.server_msg_id in known_ids]
    if not known_uids:
        return False, html
    prev_w = tuple(client.last_message_ui_warnings or ()) if isinstance(client, _HasMessageUiWarnings) else ()
    deleted, post_html = delete_persisted_messages_on_page(
        ctx,
        client,
        html,
        pre_messages,
        known_uids,
        is_real_method_fn=is_real_method_fn,
        folder_type=folder_type,
        known_ids=known_ids,
        priority=priority,
        delete_after_persist=delete_after_persist,
        force_delete=force_delete,
        now_mono=now_mono,
        budget=budget,
        known_only=True,
    )
    after_w = tuple(client.last_message_ui_warnings or ()) if isinstance(client, _HasMessageUiWarnings) else ()
    if after_w != prev_w:
        raise_message_ui_warning_notice(ctx, client, folder_type=folder_type)
    return deleted, post_html


def count_confirmed_deleted_rows(
    client: GameBrowserClient,
    stored_on_page: Sequence[InboxMessage],
    *,
    post_html: str,
    folder_type: str,
    all_stored: bool,
    extra_remaining_sids: Collection[str] = (),
) -> int:
    """Count stored rows confirmed vanished after a delete POST (intersected with client telemetry)."""
    after_sids = set(extra_remaining_sids) | {
        str(m.server_msg_id).strip()
        for m in parse_inbox_messages_html(post_html, folder_type=folder_type)
        if m.server_msg_id
    }
    raw_del = client.last_deleted_server_msg_ids if isinstance(client, _HasDeleteTelemetry) else ()
    del_set = {str(s).strip() for s in (raw_del or ()) if str(s).strip()}
    return sum(
        1
        for m in stored_on_page
        if ((all_stored and not m.server_msg_id) or (bool(m.server_msg_id) and m.server_msg_id not in after_sids))
        and (not del_set or m.server_msg_id in del_set)
    )


__all__ = [
    "count_confirmed_deleted_rows",
    "delete_known_messages_before_expand",
    "delete_persisted_messages_on_page",
    "expand_messages_html",
    "raise_message_ui_warning_notice",
    "record_session_main_window_handle",
    "sync_session_main_window_handle",
]
