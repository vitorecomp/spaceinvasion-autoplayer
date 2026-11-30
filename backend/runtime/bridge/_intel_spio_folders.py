"""Unread-folder opening and discovered secondary-folder crawl helpers for message sync."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import logging

from backend.core.bounded_poll import SyncBudgetTimeoutError, was_active_poll_deadline_triggered
from backend.parsing import InboxMessage, SpyReport, extract_message_folder_links
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge._intel_messages import ingest_page_messages_for_ctx
from backend.runtime.bridge._intel_messages_ops import sync_session_main_window_handle
from backend.runtime.bridge._message_budget import MessageSyncBudget
from backend.runtime.bridge._message_hygiene import (
    can_open_secondary_folder,
    clear_pending_battle_sync,
    normalize_message_folder,
    note_folder_read,
    note_folder_synced_unread,
)
from backend.runtime.bridge.state_cache import StateCacheService
from backend.session.auth import AntiBotChallengeError
from backend.session.client import GameBrowserClient, RateLimitError

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class FolderSyncContext:
    """Shared context for opening and ingesting due message folders in one tick."""

    ctx: BridgeContext
    state_cache: StateCacheService
    client: GameBrowserClient
    now: float
    own_coords: set[str]
    priority: str
    force: bool
    on_transport_delivery_fn: Callable[[InboxMessage], None] | None
    budget: MessageSyncBudget | None


def append_discovered_links(raw_html: str, discovered_links: list[tuple[str, int]]) -> None:
    """Extract positive-unread folder links from a message page into `discovered_links`."""
    for ft_link, _hr, uc, _tot in extract_message_folder_links(raw_html):
        if ft_link and uc > 0:
            discovered_links.append((ft_link, uc))


def open_and_ingest_folder(
    fs: FolderSyncContext,
    folder: str,
    *,
    expected_unread: int = 0,
) -> tuple[str, list[SpyReport], int, bool, str]:
    """Open `folder`, parse its rows, and record read/synced hygiene markers."""
    norm_ft = normalize_message_folder(folder)
    api_arg = "" if norm_ft == "inbox" else norm_ft
    sync_session_main_window_handle(fs.ctx, fs.client)
    raw_html = call_with_optional_priority(fs.client.open_messages, api_arg, priority=fs.priority)
    html = raw_html if isinstance(raw_html, str) else ""
    note_folder_read(fs.ctx, norm_ft, now_mono=fs.now)
    if norm_ft == "spio":
        fs.ctx.last_spio_sync_at = fs.now
    reports, ingested, deleted, post_html = ingest_page_messages_for_ctx(
        fs.ctx,
        fs.state_cache,
        fs.client,
        html,
        folder_type=norm_ft,
        own_coords=fs.own_coords,
        priority=fs.priority,
        force_delete=fs.force,
        now_mono=fs.now,
        on_transport_delivery_fn=fs.on_transport_delivery_fn,
        budget=fs.budget,
    )
    if not deleted and expected_unread > 0:
        note_folder_synced_unread(fs.ctx, norm_ft, expected_unread)
    if norm_ft == "spio" or reports:
        fs.ctx.pending_spy_sync = False
    if norm_ft == "battle":
        clear_pending_battle_sync(fs.ctx)
    return html, reports, ingested, deleted, post_html


def sync_discovered_secondary_folders(
    fs: FolderSyncContext,
    *,
    folder_links: Sequence[tuple[str, int]],
    opened: set[str],
    spio_urgent: bool,
    battle_urgent: bool,
    rubble_goal_open: bool,
) -> tuple[int, bool, str, bool]:
    """Crawl eligible discovered secondary message folder links up to budget."""
    added = 0
    any_del = False
    last_post = ""
    timed_out = False
    opened_extra = 0
    sec_order = {"battle": 0, "spio": 1, "fleet": 2}
    ordered_links = sorted(
        enumerate(folder_links),
        key=lambda item: (sec_order.get(normalize_message_folder(item[1][0]), 3), item[0]),
    )
    for _idx, (ftype, ucnt) in ordered_links:
        if was_active_poll_deadline_triggered() or (fs.budget is not None and fs.budget.time_expired()):
            timed_out = True
            break
        if opened_extra >= 3 or fs.ctx.rate_limit_remaining() > 0.0:
            break
        norm_ft = normalize_message_folder(ftype)
        if norm_ft in opened:
            continue
        if not can_open_secondary_folder(
            fs.ctx,
            norm_ft,
            ucnt,
            now_mono=fs.now,
            spio_urgent=spio_urgent,
            battle_urgent=battle_urgent,
            force=fs.force,
            rubble_goal_open=rubble_goal_open,
        ):
            continue
        if fs.budget is not None and not fs.budget.try_open_folder(norm_ft):
            if fs.budget.time_expired():
                timed_out = True
                break
            continue
        opened_extra += 1
        try:
            _html, _reps, f_ing, f_del, f_post = open_and_ingest_folder(fs, norm_ft, expected_unread=ucnt)
        except SyncBudgetTimeoutError:
            _LOGGER.debug("Secondary unread folder sync (%s) stopped at poll deadline", norm_ft, exc_info=True)
            timed_out = True
            break
        except (RateLimitError, AntiBotChallengeError):
            raise
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Secondary unread folder sync (%s) failed", norm_ft, exc_info=True)
            continue
        opened.add(norm_ft)
        added += f_ing
        if f_del:
            any_del = True
            last_post = f_post or last_post
    return added, any_del, last_post, timed_out
