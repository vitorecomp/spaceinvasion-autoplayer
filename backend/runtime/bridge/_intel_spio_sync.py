"""Unread-only per-folder message auto-sync with 5-minute cooldowns and urgent decision bypass."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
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
from backend.runtime.bridge._message_budget import (
    OVERDUE_FLEET_CATCHUP_MAX_SECONDS,
    MessageSyncBudget,
    create_message_sync_budget,
    is_overdue_fleet_catchup_active,
    update_and_check_recent_recycle_fleet,
)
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


@dataclass(frozen=True)
class _FolderSyncCtx:
    ctx: BridgeContext
    state_cache: StateCacheService
    client: GameBrowserClient
    now: float
    own_coords: set[str]
    priority: str
    force: bool
    on_transport_delivery_fn: Callable[[InboxMessage], None] | None
    budget: MessageSyncBudget | None


def _is_rubble_goal_open(ctx: BridgeContext) -> bool:
    try:
        base_rs: dict[str, object] = {"universe_status": get_universe_status(ctx)}
        attach_event_rubble_stats(ctx, base_rs, space_pass_status=get_space_pass_status(ctx))
        ev = base_rs.get("rubble_event")
        return isinstance(ev, Mapping) and bool(ev.get("active", False))
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to check Rubblefields Space Pass goal state", exc_info=True)
        return False


def is_overdue_fleet_sync_due(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    now_mono: float | None = None,
) -> bool:
    """Return True when unread `fleet` messages exist and the 30m/60m `fleet` cooldown has elapsed."""
    if state is None:
        return False
    now = time.monotonic() if now_mono is None else float(now_mono)
    if safe_api_int((state.unread_messages or {}).get("fleet", 0), 0) <= 0:
        return False
    rubble_or_recycle = _is_rubble_goal_open(ctx) or update_and_check_recent_recycle_fleet(ctx, state, now_mono=now)
    return folder_cooldown_elapsed(ctx, "fleet", now_mono=now, rubble_goal_open=rubble_or_recycle)


def _open_and_ingest_folder(
    fs: _FolderSyncCtx,
    folder: str,
    *,
    expected_unread: int = 0,
) -> tuple[str, list[SpyReport], int, bool, str]:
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


def _sync_discovered_secondary_folders(
    fs: _FolderSyncCtx,
    *,
    folder_links: Sequence[tuple[str, int]],
    opened: set[str],
    spio_urgent: bool,
    battle_urgent: bool,
    rubble_goal_open: bool,
) -> tuple[int, bool, str]:
    added = 0
    any_del = False
    last_post = ""
    opened_extra = 0
    for ftype, ucnt in folder_links:
        if (
            opened_extra >= 3
            or fs.ctx.rate_limit_remaining() > 0.0
            or (fs.budget is not None and fs.budget.time_expired())
        ):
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
            continue
        opened.add(norm_ft)
        opened_extra += 1
        try:
            _html, _reps, f_ing, f_del, f_post = _open_and_ingest_folder(fs, norm_ft, expected_unread=ucnt)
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
    fs: _FolderSyncCtx,
    norm_ft: str,
    *,
    opened: set[str],
    discovered_links: list[tuple[str, int]],
    unread_total: int,
    folder_unread: int,
    allow_inbox_fallback: bool,
) -> tuple[int, bool, str]:
    try:
        html, _reps, f_ing, f_del, f_post = _open_and_ingest_folder(fs, norm_ft, expected_unread=folder_unread)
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
        and (fs.force or folder_cooldown_elapsed(fs.ctx, "inbox", now_mono=fs.now))
        and (fs.budget is None or fs.budget.try_open_folder("inbox"))
    ):
        opened.add("inbox")
        try:
            inb_html, _ir, inb_ing, inb_del, inb_post = _open_and_ingest_folder(
                fs, "inbox", expected_unread=unread_total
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
    fs: _FolderSyncCtx,
    *,
    due_folders: Sequence[str],
    unread_map: Mapping[str, int],
    unread_total: int,
    opened: set[str],
    discovered_links: list[tuple[str, int]],
) -> tuple[int, bool, str]:
    accounted_explicit = sum(
        max(0, safe_api_int(v, 0)) for k, v in unread_map.items() if str(k or "").strip().lower() not in ("", "total")
    )
    allow_inbox_fallback = bool(fs.force or unread_total > accounted_explicit)
    total_ingested = 0
    any_deleted = False
    last_post_html = ""
    for ftype in due_folders:
        if fs.ctx.rate_limit_remaining() > 0.0 or (fs.budget is not None and fs.budget.time_expired()):
            break
        norm_ft = normalize_message_folder(ftype)
        if norm_ft in opened:
            continue
        if fs.budget is not None and not fs.budget.try_open_folder(norm_ft):
            continue
        opened.add(norm_ft)
        folder_unread = max(0, safe_api_int(unread_map.get(norm_ft, unread_total if norm_ft == "inbox" else 0), 0))
        p_ing, p_del, p_post = _sync_primary_folder(
            fs,
            norm_ft,
            opened=opened,
            discovered_links=discovered_links,
            unread_total=unread_total,
            folder_unread=folder_unread,
            allow_inbox_fallback=allow_inbox_fallback,
        )
        total_ingested += p_ing
        any_deleted = any_deleted or p_del
        last_post_html = p_post or last_post_html
    return total_ingested, any_deleted, last_post_html


def _resolve_sync_folders_for_tick(
    ctx: BridgeContext,
    state: GameState,
    unread_map: Mapping[str, int],
    *,
    now: float,
    force: bool,
) -> tuple[bool, bool, list[str], bool, bool]:
    catchup_fleet = (not force) and is_overdue_fleet_catchup_active()
    rubble_goal_open = _is_rubble_goal_open(ctx) or update_and_check_recent_recycle_fleet(ctx, state, now_mono=now)
    if catchup_fleet:
        fleet_ok = max(0, safe_api_int(unread_map.get("fleet", 0), 0)) > 0 and folder_cooldown_elapsed(
            ctx, "fleet", now_mono=now, rubble_goal_open=rubble_goal_open
        )
        return True, rubble_goal_open, (["fleet"] if fleet_ok else []), False, False
    due_folders, spio_urgent, battle_urgent = select_due_message_folders(
        ctx, unread_map, now_mono=now, force=force, rubble_goal_open=rubble_goal_open
    )
    return False, rubble_goal_open, due_folders, spio_urgent, battle_urgent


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
    tick_clock = time.monotonic
    unread_map = state.unread_messages or {}
    unread_total = max(0, safe_api_int(unread_map.get("total", 0), 0))
    now = float(tick_clock())

    if ctx.last_spio_sync_at <= 0.0 and not folder_cooldown_elapsed(ctx, "spio", now_mono=now):
        note_folder_read(ctx, "spio", now_mono=0.0)

    catchup_fleet, rubble_goal_open, due_folders, spio_urgent, battle_urgent = _resolve_sync_folders_for_tick(
        ctx, state, unread_map, now=now, force=force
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

    budget = create_message_sync_budget(
        force=force,
        spio_urgent=spio_urgent,
        battle_urgent=battle_urgent,
        max_seconds=OVERDUE_FLEET_CATCHUP_MAX_SECONDS if catchup_fleet else None,
        clock_fn=tick_clock,
    )
    fs = _FolderSyncCtx(
        ctx=ctx,
        state_cache=state_cache,
        client=resolved_client,
        now=now,
        own_coords=own_planet_coords_for_ctx(ctx, state),
        priority=priority,
        force=force,
        on_transport_delivery_fn=on_transport_delivery_fn,
        budget=budget,
    )
    opened: set[str] = set()
    discovered_links: list[tuple[str, int]] = []
    total_ingested, any_deleted, last_post_html = _sync_due_primary_folders(
        fs,
        due_folders=due_folders,
        unread_map=unread_map,
        unread_total=unread_total,
        opened=opened,
        discovered_links=discovered_links,
    )
    if discovered_links and (not catchup_fleet) and (budget is None or not budget.time_expired()):
        sec_ing, sec_del, sec_post = _sync_discovered_secondary_folders(
            fs,
            folder_links=discovered_links,
            opened=opened,
            spio_urgent=spio_urgent,
            battle_urgent=battle_urgent,
            rubble_goal_open=rubble_goal_open,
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
