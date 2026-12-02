"""State persistence, dry-run pager inspection, and page cursor helpers for `inbox_sweep`."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
import logging
import re
import threading
import time
from weakref import WeakKeyDictionary

from backend.core.inbox_sweep import (
    INBOX_SWEEP_META_KEY,
    InboxSweepRunState,
    compute_inbox_sweep_backlog,
    is_scheduled_inbox_sweep_due,
    sweep_state_from_dict,
    sweep_state_to_dict,
)
from backend.core.model import GameState
from backend.parsing import (
    InboxMessage,
    InboxPagerInfo,
    extract_message_folder_links,
    parse_inbox_messages_html,
    parse_inbox_pager_info,
)
from backend.parsing.inbox import inbox_message_requires_detail, is_confirmed_messages_page_html
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, sanitize_json_dict
from backend.runtime.bridge._helpers_sig import supports_kwarg
from backend.runtime.bridge._hostile_lifecycle import (
    resolve_bridge_now_wall,
    resolve_seconds_since_last_valid_home_observation,
)
from backend.runtime.bridge._intel_messages import is_real_client_method
from backend.runtime.bridge._intel_messages_ops import count_confirmed_deleted_rows, delete_persisted_messages_on_page
from backend.runtime.bridge._intel_messages_window import record_inbox_folder_totals_from_html
from backend.runtime.bridge._message_budget import MessageSyncBudget
from backend.session.client import GameBrowserClient, is_server_rate_limit_html

_CHECKBOX_SID_RE = re.compile(r'name=["\']check_(\d+)["\']', re.IGNORECASE | re.ASCII)

_LOGGER = logging.getLogger(__name__)
_MEM_LOCK = threading.Lock()
_MEM_STATE: WeakKeyDictionary[BridgeContext, InboxSweepRunState] = WeakKeyDictionary()


def load_inbox_sweep_state(ctx: BridgeContext, *, mem_only: bool = False) -> InboxSweepRunState:
    """Load persisted `InboxSweepRunState` from PostgreSQL `meta`, falling back to memory."""
    if not mem_only and ctx.db is not None:
        try:
            raw = ctx.db.load_meta_json(INBOX_SWEEP_META_KEY)
            if raw is not None:
                st = sweep_state_from_dict(raw)
                with _MEM_LOCK:
                    _MEM_STATE[ctx] = st
                return st
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed reading %s meta", INBOX_SWEEP_META_KEY, exc_info=True)
    with _MEM_LOCK:
        cur = _MEM_STATE.get(ctx)
        return sweep_state_from_dict(sweep_state_to_dict(cur)) if cur is not None else InboxSweepRunState()


def save_inbox_sweep_state(ctx: BridgeContext, state_data: InboxSweepRunState, *, ts: float | None = None) -> None:
    """Persist `InboxSweepRunState` to memory and PostgreSQL `meta`."""
    with _MEM_LOCK:
        _MEM_STATE[ctx] = state_data
    if ctx.db is not None:
        try:
            ctx.db.save_meta_json(INBOX_SWEEP_META_KEY, sweep_state_to_dict(state_data), ts=ts)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed persisting %s meta", INBOX_SWEEP_META_KEY, exc_info=True)


def resolve_inbox_sweep_backlog_count(
    ctx: BridgeContext, sweep_state: InboxSweepRunState, *, state: GameState | None = None
) -> int:
    """Resolve live unread + active persisted sweep backlog count for `ctx`."""
    eff_state = state if state is not None else ctx.last_state
    unread = eff_state.unread_messages if eff_state is not None else None
    state_ts = max(0.0, float(eff_state.timestamp)) if eff_state is not None else 0.0
    return compute_inbox_sweep_backlog(
        sweep_state,
        unread_messages=unread,
        delete_personal=bool(ctx.strategy_config.inbox_sweep_delete_personal),
        state_ts=state_ts,
    )


def get_inbox_sweep_status(
    ctx: BridgeContext, *, mem_only: bool = False, now_ts: float | None = None
) -> dict[str, object]:
    """Return non-browser `/bot_status` summary of daily `inbox_sweep` readiness."""
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    cfg_hour = int(ctx.strategy_config.inbox_sweep_hour_utc)
    st = load_inbox_sweep_state(ctx, mem_only=mem_only)
    boost = bool(ctx.strategy_config.full_boost_enabled)
    backlog = resolve_inbox_sweep_backlog_count(ctx, st)
    due, reason = is_scheduled_inbox_sweep_due(
        st, hour_utc=cfg_hour, now_ts=eff_now, full_boost=boost, backlog_count=backlog
    )
    return {
        "enabled": cfg_hour >= 0,
        "hour_utc": cfg_hour,
        "delete_personal": bool(ctx.strategy_config.inbox_sweep_delete_personal),
        "due": bool(due),
        "active": bool(st.active),
        "done_day_utc": st.done_day_utc,
        "reason": reason,
        "pages": int(st.pages),
        "stored": int(st.stored),
        "deleted": int(st.deleted),
        "seconds": round(float(st.seconds), 2),
    }


def open_folder_page(
    client: GameBrowserClient,
    folder: str,
    *,
    start: int,
    priority: str,
    page_size: int | None = None,
) -> tuple[str, int]:
    """Open one folder list page via `client.open_messages` with optional `start`/`page_size`."""
    fn = client.open_messages
    kwargs: dict[str, object] = {}
    if supports_kwarg(fn, "priority"):
        kwargs["priority"] = priority
    if supports_kwarg(fn, "start"):
        kwargs["start"] = max(0, int(start))
    if page_size is not None and int(page_size) >= 10 and supports_kwarg(fn, "page_size"):
        kwargs["page_size"] = int(page_size)
    raw = fn(folder, **kwargs)  # type: ignore[arg-type]
    return (raw if isinstance(raw, str) else ""), 1


def stored_uids_for_page(ctx: BridgeContext, folder: str, msgs: Sequence[InboxMessage]) -> list[str]:
    """Return persisted `msg_uid` strings on the page currently stored in PostgreSQL."""
    _ = folder
    if ctx.db is None or not msgs:
        return []
    want = sorted({m.msg_uid for m in msgs if m.msg_uid})
    found = ctx.db.get_existing_game_message_uids(want) if want else set()
    return [uid for uid in want if uid in found]


def page_known_complete_ids(ctx: BridgeContext, folder: str, msgs: Sequence[InboxMessage]) -> frozenset[str]:
    """Query DB completeness specifically for `server_msg_id` values visible on the current page."""
    if ctx.db is None:
        return frozenset()
    page_sids = sorted({m.server_msg_id for m in msgs if m.server_msg_id})
    if not page_sids:
        return frozenset()
    fn = ctx.db.get_known_complete_server_msg_ids
    if supports_kwarg(fn, "server_msg_ids"):
        return fn(folder_type=folder, server_msg_ids=page_sids)
    return fn(folder_type=folder)


def _sync_ctx_unread_messages(ctx: BridgeContext, observed_unread: Mapping[str, int]) -> None:
    if not observed_unread:
        return
    with ctx.state_lock:
        if not isinstance(ctx.last_state, GameState):
            return
        merged = dict(ctx.last_state.unread_messages or {})
        changed = False
        for ft, uc in observed_unread.items():
            val = max(0, int(uc))
            if merged.get(ft) != val:
                merged[ft] = val
                changed = True
        if changed:
            was_recorded = ctx.last_state is ctx.last_recorded_state_obj
            ctx.last_state = replace(ctx.last_state, unread_messages=merged)
            if was_recorded:
                ctx.last_recorded_state_obj = ctx.last_state


def update_folder_totals_from_html(
    run_state: InboxSweepRunState,
    html: str,
    pager: InboxPagerInfo,
    folder: str,
    *,
    ctx: BridgeContext | None = None,
) -> None:
    """Update `run_state.folder_totals` and optionally `ctx.last_state.unread_messages` from HTML counters."""
    observed_unread: dict[str, int] = {}
    for ft, _href, uc, tot in extract_message_folder_links(html):
        if ft:
            run_state.folder_totals[ft] = max(0, int(tot))
            observed_unread[ft] = max(0, int(uc))
    if pager.total_count is not None:
        tot_val = max(0, int(pager.total_count))
        run_state.folder_totals[folder] = tot_val
        if tot_val == 0:
            observed_unread[folder] = 0
    if ctx is not None and observed_unread:
        _sync_ctx_unread_messages(ctx, observed_unread)


def advance_folder_cursor(
    run_state: InboxSweepRunState,
    *,
    deleted_now: int,
    post_html: str,
    pager: InboxPagerInfo,
    folder: str,
    own_coords: set[str],
    ctx: BridgeContext | None = None,
) -> None:
    """Advance `run_state` folder index / `start` offset after ingest and optional deletion."""
    post_pager = parse_inbox_pager_info(post_html, folder_type=folder, default_start=run_state.current_start)
    update_folder_totals_from_html(run_state, post_html, post_pager, folder, ctx=ctx)
    post_msgs = parse_inbox_messages_html(post_html, folder_type=folder, exclude_coords=own_coords)
    tot_now = post_pager.total_count
    if tot_now == 0 or (not post_msgs and run_state.current_start == 0 and post_pager.next_start is None):
        run_state.folder_index += 1
        run_state.current_start = 0
        return
    if deleted_now > 0:
        if not post_msgs and run_state.current_start > 0:
            run_state.current_start = 0
        return
    next_s = post_pager.next_start if post_pager.next_start is not None else pager.next_start
    if next_s is not None:
        run_state.current_start = int(next_s)
    else:
        run_state.folder_index += 1
        run_state.current_start = 0


def _extract_dom_checkbox_sids(html: str) -> set[str]:
    return {m.strip() for m in _CHECKBOX_SID_RE.findall(html or "") if m.strip()}


def _read_open_messages_dom_html(client: GameBrowserClient, fallback_html: str) -> str:
    if client.driver is not None and is_real_client_method(client, "read_page_frames"):
        try:
            snap = client.read_page_frames(frame="F_Hauptframe", include_html=True)
            sel_html = str(snap.selected_html or "")
            if sel_html.strip():
                return sel_html
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Live DOM frame read fallback to open HTML", exc_info=True)
    return fallback_html


def delete_current_page_from_open_dom(
    ctx: BridgeContext,
    client: GameBrowserClient,
    run_state: InboxSweepRunState,
    *,
    folder: str,
    open_html: str,
    own_coords: set[str],
    priority: str,
    slice_budget: MessageSyncBudget,
    pager: InboxPagerInfo,
    should_yield_fn: Callable[[], bool] | None = None,
) -> bool:
    """Verify stored messages against the open page's live DOM checkboxes, delete, confirm, and advance cursor."""
    dom_html = _read_open_messages_dom_html(client, open_html)
    if (not is_confirmed_messages_page_html(dom_html)) or is_server_rate_limit_html(dom_html):
        return False
    checkbox_sids = _extract_dom_checkbox_sids(dom_html)
    dom_msgs = parse_inbox_messages_html(dom_html, folder_type=folder, exclude_coords=own_coords)
    present_msgs = [
        m for m in dom_msgs if (not checkbox_sids) or (bool(m.server_msg_id) and m.server_msg_id in checkbox_sids)
    ]
    known_ids = page_known_complete_ids(ctx, folder, present_msgs)
    stored_uids = stored_uids_for_page(ctx, folder, present_msgs)
    uid_set = set(stored_uids)
    stored_on_page = [
        m
        for m in present_msgs
        if (ctx.db is None and (m.body_complete or m.server_msg_id in known_ids))
        or (m.msg_uid in uid_set)
        or (bool(m.server_msg_id) and m.server_msg_id in known_ids)
    ]
    if not stored_on_page:
        advance_folder_cursor(
            run_state, deleted_now=0, post_html=dom_html, pager=pager, folder=folder, own_coords=own_coords, ctx=ctx
        )
        return True

    if (
        slice_budget.time_expired()
        or ctx.rate_limit_remaining() > 0.0
        or (should_yield_fn is not None and should_yield_fn())
    ):
        return False

    del_ok, post_del_html = delete_persisted_messages_on_page(
        ctx,
        client,
        dom_html,
        dom_msgs,
        stored_uids,
        is_real_method_fn=is_real_client_method,
        folder_type=folder,
        known_ids=known_ids,
        priority=priority,
        delete_after_persist=True,
        force_delete=True,
        budget=slice_budget,
        known_only=True,
    )
    if (not del_ok) or not is_confirmed_messages_page_html(post_del_html) or is_server_rate_limit_html(post_del_html):
        return False
    deleted_now = count_confirmed_deleted_rows(
        client,
        stored_on_page,
        post_html=post_del_html,
        folder_type=folder,
        all_stored=bool(dom_msgs) and len(stored_on_page) == len(dom_msgs),
        extra_remaining_sids=_extract_dom_checkbox_sids(post_del_html),
    )
    run_state.deleted += deleted_now
    post_eff = post_del_html or dom_html
    record_inbox_folder_totals_from_html(ctx, post_eff)
    advance_folder_cursor(
        run_state,
        deleted_now=deleted_now,
        post_html=post_eff,
        pager=pager,
        folder=folder,
        own_coords=own_coords,
        ctx=ctx,
    )
    return True


def build_sweep_defer_payload(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    dry_run: bool,
    reason: str,
    now_ts: float,
) -> dict[str, object]:
    """Build sanitized deferred `inbox_sweep` response, including watch obs age when stale."""
    payload: dict[str, object] = {
        "ok": True,
        "command": "inbox_sweep",
        "dry_run": bool(dry_run),
        "deferred": True,
        "reason": reason,
    }
    if reason == "watch_home_stale":
        eff_now = resolve_bridge_now_wall(ctx, state if state is not None else ctx.last_state, now_ts)
        payload["seconds_since_last_valid_home_observation"] = resolve_seconds_since_last_valid_home_observation(
            ctx, now_ts=eff_now
        )
    return sanitize_json_dict(payload)


def has_unexpanded_pending_rows(ctx: BridgeContext, folder: str, html: str, *, own_coords: set[str]) -> bool:
    """Return True when the open list page still holds unexpanded rows requiring detail fetch."""
    msgs = parse_inbox_messages_html(html, folder_type=folder, exclude_coords=own_coords)
    if not msgs:
        return False
    known = page_known_complete_ids(ctx, folder, msgs)
    uids = set(stored_uids_for_page(ctx, folder, msgs))
    return any(
        (not m.body_complete)
        and inbox_message_requires_detail(m, folder_type=folder)
        and (m.msg_uid not in uids)
        and not (m.server_msg_id and m.server_msg_id in known)
        for m in msgs
    )


__all__ = [
    "advance_folder_cursor",
    "build_sweep_defer_payload",
    "delete_current_page_from_open_dom",
    "get_inbox_sweep_status",
    "has_unexpanded_pending_rows",
    "load_inbox_sweep_state",
    "open_folder_page",
    "page_known_complete_ids",
    "resolve_inbox_sweep_backlog_count",
    "save_inbox_sweep_state",
    "stored_uids_for_page",
    "update_folder_totals_from_html",
]
