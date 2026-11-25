"""Unread-only per-folder message auto-sync with 5-minute cooldowns and urgent decision bypass."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import logging
import time

from backend.core.model import GameState
from backend.parsing import InboxMessage, SpyReport, extract_message_folder_links, parse_unread_banner_count
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._event_calendar import attach_event_rubble_stats
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_int
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge._hostile_battle_events import finalize_pending_battle_sync
from backend.runtime.bridge._intel_messages import (
    ingest_page_messages_for_ctx,
    is_real_client_method,
    own_planet_coords_for_ctx,
)
from backend.runtime.bridge._intel_messages_ops import sync_session_main_window_handle
from backend.runtime.bridge._ledgers_universe import get_universe_status
from backend.runtime.bridge._message_hygiene import (
    can_open_secondary_folder,
    clear_pending_battle_sync,
    folder_cooldown_elapsed,
    normalize_message_folder,
    note_folder_read,
    note_folder_synced_unread,
    select_due_message_folders,
)
from backend.runtime.bridge._space_pass import get_space_pass_status
from backend.runtime.bridge.state_cache import StateCacheService
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError

_LOGGER = logging.getLogger(__name__)


def _is_rubble_goal_open(ctx: BridgeContext) -> bool:
    try:
        base_rs: dict[str, object] = {"universe_status": get_universe_status(ctx)}
        attach_event_rubble_stats(ctx, base_rs, space_pass_status=get_space_pass_status(ctx))
        ev = base_rs.get("rubble_event")
        return isinstance(ev, Mapping) and bool(ev.get("active", False))
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to check Rubblefields Space Pass goal state", exc_info=True)
        return False


def _open_and_ingest_folder(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    client: GameBrowserClient,
    folder: str,
    *,
    now: float,
    own_coords: set[str],
    priority: str,
    force_delete: bool = False,
    expected_unread: int = 0,
    on_transport_delivery_fn: Callable[[InboxMessage], None] | None,
) -> tuple[str, list[SpyReport], int, bool, str]:
    norm_ft = normalize_message_folder(folder)
    api_arg = "" if norm_ft == "inbox" else norm_ft
    sync_session_main_window_handle(ctx, client)
    raw_html = call_with_optional_priority(client.open_messages, api_arg, priority=priority)
    html = raw_html if isinstance(raw_html, str) else ""
    note_folder_read(ctx, norm_ft, now_mono=now)
    if norm_ft == "spio":
        ctx.last_spio_sync_at = now
    reports, ingested, deleted, post_html = ingest_page_messages_for_ctx(
        ctx,
        state_cache,
        client,
        html,
        folder_type=norm_ft,
        own_coords=own_coords,
        priority=priority,
        force_delete=force_delete,
        now_mono=now,
        on_transport_delivery_fn=on_transport_delivery_fn,
    )
    if not deleted and expected_unread > 0:
        note_folder_synced_unread(ctx, norm_ft, expected_unread)
    if norm_ft == "spio" or reports:
        ctx.pending_spy_sync = False
    if norm_ft == "battle":
        clear_pending_battle_sync(ctx)
    return html, reports, ingested, deleted, post_html


def _sync_discovered_secondary_folders(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    client: GameBrowserClient,
    *,
    folder_links: Sequence[tuple[str, int]],
    opened: set[str],
    now: float,
    spio_urgent: bool,
    battle_urgent: bool,
    rubble_goal_open: bool,
    force: bool,
    own_coords: set[str],
    priority: str,
    on_transport_delivery_fn: Callable[[InboxMessage], None] | None,
) -> tuple[int, bool, str]:
    added = 0
    any_del = False
    last_post = ""
    opened_extra = 0
    for ftype, ucnt in folder_links:
        if opened_extra >= 3 or ctx.rate_limit_remaining() > 0.0:
            break
        norm_ft = normalize_message_folder(ftype)
        if norm_ft in opened:
            continue
        if not can_open_secondary_folder(
            ctx,
            norm_ft,
            ucnt,
            now_mono=now,
            spio_urgent=spio_urgent,
            battle_urgent=battle_urgent,
            force=force,
            rubble_goal_open=rubble_goal_open,
        ):
            continue
        opened.add(norm_ft)
        opened_extra += 1
        try:
            _html, _reps, f_ing, f_del, f_post = _open_and_ingest_folder(
                ctx,
                state_cache,
                client,
                norm_ft,
                now=now,
                own_coords=own_coords,
                priority=priority,
                force_delete=force,
                expected_unread=ucnt,
                on_transport_delivery_fn=on_transport_delivery_fn,
            )
            added += f_ing
            if f_del:
                any_del = True
                last_post = f_post or last_post
        except (RateLimitError, AntiBotChallengeError):
            raise
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Secondary unread folder sync (%s) failed", norm_ft, exc_info=True)
    return added, any_del, last_post


def _resolve_sync_client(
    client: GameBrowserClient | None,
    *,
    get_client: Callable[[], GameBrowserClient] | None,
    ignore_auth_error: bool,
) -> GameBrowserClient | None:
    if client is None and get_client is not None:
        try:
            client = get_client()
        except (RateLimitError, AntiBotChallengeError):
            raise
        except SpaceInvasionAuthError:
            if ignore_auth_error:
                return None
            raise
    if client is None or not is_real_client_method(client, "open_messages"):
        return None
    return client


def _sync_primary_folder(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    client: GameBrowserClient,
    norm_ft: str,
    *,
    opened: set[str],
    discovered_links: list[tuple[str, int]],
    now: float,
    unread_total: int,
    folder_unread: int,
    allow_inbox_fallback: bool,
    force: bool,
    own_coords: set[str],
    priority: str,
    on_transport_delivery_fn: Callable[[InboxMessage], None] | None,
) -> tuple[int, bool, str]:
    try:
        html, _reps, f_ing, f_del, f_post = _open_and_ingest_folder(
            ctx,
            state_cache,
            client,
            norm_ft,
            now=now,
            own_coords=own_coords,
            priority=priority,
            force_delete=force,
            expected_unread=folder_unread,
            on_transport_delivery_fn=on_transport_delivery_fn,
        )
    except (RateLimitError, AntiBotChallengeError):
        raise
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to open messages folder %s", norm_ft, exc_info=True)
        return 0, False, ""

    total_ing = f_ing
    any_del = f_del
    last_post = f_post if f_del else ""
    if norm_ft != "inbox" or f_ing == 0:
        for ft_link, _hr, uc, _tot in extract_message_folder_links(f_post or html):
            if ft_link and uc > 0:
                discovered_links.append((ft_link, uc))
    if (
        allow_inbox_fallback
        and f_ing == 0
        and norm_ft in ("spio", "battle")
        and unread_total > 0
        and "inbox" not in opened
        and (force or folder_cooldown_elapsed(ctx, "inbox", now_mono=now))
    ):
        opened.add("inbox")
        try:
            inb_html, _ir, inb_ing, inb_del, inb_post = _open_and_ingest_folder(
                ctx,
                state_cache,
                client,
                "inbox",
                now=now,
                own_coords=own_coords,
                priority=priority,
                force_delete=force,
                expected_unread=unread_total,
                on_transport_delivery_fn=on_transport_delivery_fn,
            )
            total_ing += inb_ing
            if inb_del:
                any_del = True
                last_post = inb_post or last_post
            if inb_ing == 0:
                for ft_link, _hr, uc, _tot in extract_message_folder_links(inb_post or inb_html):
                    if ft_link and uc > 0:
                        discovered_links.append((ft_link, uc))
        except (RateLimitError, AntiBotChallengeError):
            raise
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Fallback inbox sync failed", exc_info=True)
    return total_ing, any_del, last_post


def _sync_due_primary_folders(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    client: GameBrowserClient,
    *,
    due_folders: Sequence[str],
    unread_map: Mapping[str, int],
    unread_total: int,
    opened: set[str],
    discovered_links: list[tuple[str, int]],
    now: float,
    force: bool,
    own_coords: set[str],
    priority: str,
    on_transport_delivery_fn: Callable[[InboxMessage], None] | None,
) -> tuple[int, bool, str]:
    accounted_explicit = sum(
        max(0, safe_api_int(v, 0)) for k, v in unread_map.items() if str(k or "").strip().lower() not in ("", "total")
    )
    allow_inbox_fallback = bool(force or unread_total > accounted_explicit)
    total_ingested = 0
    any_deleted = False
    last_post_html = ""
    for ftype in due_folders:
        if ctx.rate_limit_remaining() > 0.0:
            break
        norm_ft = normalize_message_folder(ftype)
        if norm_ft in opened:
            continue
        opened.add(norm_ft)
        folder_unread = max(0, safe_api_int(unread_map.get(norm_ft, unread_total if norm_ft == "inbox" else 0), 0))
        p_ing, p_del, p_post = _sync_primary_folder(
            ctx,
            state_cache,
            client,
            norm_ft,
            opened=opened,
            discovered_links=discovered_links,
            now=now,
            unread_total=unread_total,
            folder_unread=folder_unread,
            allow_inbox_fallback=allow_inbox_fallback,
            force=force,
            own_coords=own_coords,
            priority=priority,
            on_transport_delivery_fn=on_transport_delivery_fn,
        )
        total_ingested += p_ing
        any_deleted = any_deleted or p_del
        last_post_html = p_post or last_post_html
    return total_ingested, any_deleted, last_post_html


def sync_spio_if_unread_for_ctx(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    client: GameBrowserClient | None,
    state: GameState,
    *,
    force: bool = False,
    priority: str = "normal",
    get_client: Callable[[], GameBrowserClient] | None = None,
    ignore_auth_error: bool = False,
    on_transport_delivery_fn: Callable[[InboxMessage], None] | None = None,
    on_persist_runtime_state: Callable[[], None] | None = None,
) -> int:
    """Sync unread message folders under per-folder cadence (`spio` urgent, `battle` 5m, `fleet` 30m/60m)."""
    unread_map = state.unread_messages or {}
    unread_total = max(0, safe_api_int(unread_map.get("total", 0), 0))
    now = time.monotonic()

    if ctx.last_spio_sync_at <= 0.0 and not folder_cooldown_elapsed(ctx, "spio", now_mono=now):
        note_folder_read(ctx, "spio", now_mono=0.0)

    rubble_goal_open = _is_rubble_goal_open(ctx)
    due_folders, spio_urgent, battle_urgent = select_due_message_folders(
        ctx,
        unread_map,
        now_mono=now,
        force=force,
        rubble_goal_open=rubble_goal_open,
    )
    if not due_folders:
        if unread_total < ctx.last_synced_unread_total:
            ctx.last_synced_unread_total = max(0, unread_total)
        return 0
    if ctx.rate_limit_remaining() > 0.0:
        return 0

    resolved_client = _resolve_sync_client(client, get_client=get_client, ignore_auth_error=ignore_auth_error)
    if resolved_client is None:
        return 0

    own_coords = own_planet_coords_for_ctx(ctx, state)
    opened: set[str] = set()
    discovered_links: list[tuple[str, int]] = []
    total_ingested, any_deleted, last_post_html = _sync_due_primary_folders(
        ctx,
        state_cache,
        resolved_client,
        due_folders=due_folders,
        unread_map=unread_map,
        unread_total=unread_total,
        opened=opened,
        discovered_links=discovered_links,
        now=now,
        force=force,
        own_coords=own_coords,
        priority=priority,
        on_transport_delivery_fn=on_transport_delivery_fn,
    )
    if discovered_links:
        sec_ing, sec_del, sec_post = _sync_discovered_secondary_folders(
            ctx,
            state_cache,
            resolved_client,
            folder_links=discovered_links,
            opened=opened,
            now=now,
            spio_urgent=spio_urgent,
            battle_urgent=battle_urgent,
            rubble_goal_open=rubble_goal_open,
            force=force,
            own_coords=own_coords,
            priority=priority,
            on_transport_delivery_fn=on_transport_delivery_fn,
        )
        total_ingested += sec_ing
        any_deleted = any_deleted or sec_del
        last_post_html = sec_post or last_post_html

    if any_deleted:
        ctx.last_synced_unread_total = 0
        if last_post_html:
            _ = parse_unread_banner_count(last_post_html)
    else:
        ctx.last_synced_unread_total = max(0, unread_total)
    finalize_pending_battle_sync(ctx, opened_battle=("battle" in opened))
    if on_persist_runtime_state is not None:
        on_persist_runtime_state()
    return total_ingested
