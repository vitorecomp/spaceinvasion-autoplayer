"""Interactive multi-folder message archival (`sync_messages`) helpers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
import time

from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.model import GameState
from backend.parsing import InboxMessage, SpyReport, extract_message_folder_links
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import redact_api_payload, sanitize_json_dict
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge._hostile_lifecycle import resolve_seconds_since_last_valid_home_observation
from backend.runtime.bridge._intel_messages import (
    extract_client_current_url,
    ingest_page_messages_for_ctx,
    own_planet_coords_for_ctx,
)
from backend.runtime.bridge._intel_messages_ops import sync_session_main_window_handle
from backend.runtime.bridge._message_budget import (
    SYNC_MESSAGES_DEFAULT_MAX_PAGES,
    SYNC_MESSAGES_DEFAULT_MAX_SECONDS,
    SYNC_MESSAGES_HOME_OBS_YIELD_SECONDS,
    SYNC_MESSAGES_MAX_PAGES_CAP,
    SYNC_MESSAGES_MAX_SECONDS_CAP,
    create_interactive_message_sync_budget,
)
from backend.runtime.bridge.state_cache import StateCacheService
from backend.session.client import GameBrowserClient

_EXTRA_MESSAGE_FOLDERS: tuple[str, ...] = ("battle", "fleet", "normal", "alliance", "admin")


@dataclass
class _MessageSyncRunState:
    ctx: BridgeContext
    state_cache: StateCacheService
    client: GameBrowserClient
    state: GameState | None
    own_coords: set[str]
    priority: str
    delete_processed: bool
    eff_max_pages: int
    deadline_mono: float
    now_fn: Callable[[], float]
    on_transport_delivery_fn: Callable[[InboxMessage], None] | None
    pages_opened: int = 0
    ingested_cnt: int = 0
    del_ok: bool = False
    yield_reason: str | None = None
    page_cap_hit: bool = False
    reports: list[SpyReport] = field(default_factory=list)
    folder_counts: dict[str, dict[str, int]] = field(default_factory=dict)


def _check_between_pass_yield(run: _MessageSyncRunState) -> str | None:
    if float(run.now_fn()) >= run.deadline_mono:
        return "max_seconds"
    if run.ctx.rate_limit_remaining() > 0.0:
        return "rate_limit"
    eff_state = run.state if run.state is not None else run.ctx.last_state
    if bool(run.ctx.bot_control.get("hostile_alert_active")) or (
        eff_state is not None and has_active_hostile_attack(eff_state)
    ):
        return "hostile_alert"
    obs_age = resolve_seconds_since_last_valid_home_observation(run.ctx)
    if obs_age is not None and obs_age > SYNC_MESSAGES_HOME_OBS_YIELD_SECONDS:
        return "home_observation_stale"
    return None


def _run_single_folder_pass(run: _MessageSyncRunState, *, ftype: str, open_arg: str) -> tuple[bool, int]:
    pass_budget = create_interactive_message_sync_budget(deadline_mono=run.deadline_mono, clock_fn=run.now_fn)
    raw_html = call_with_optional_priority(run.client.open_messages, open_arg, priority=run.priority)
    html = raw_html if isinstance(raw_html, str) else ""
    run.pages_opened += 1
    p_rep, p_ing, p_del, p_post = ingest_page_messages_for_ctx(
        run.ctx,
        run.state_cache,
        run.client,
        html,
        folder_type=ftype,
        own_coords=run.own_coords,
        priority=run.priority,
        always_persist_spy=True,
        delete_after_persist=run.delete_processed,
        on_transport_delivery_fn=run.on_transport_delivery_fn,
        budget=pass_budget,
    )
    run.reports.extend(p_rep)
    run.ingested_cnt += p_ing
    run.del_ok = run.del_ok or p_del
    folder_links = extract_message_folder_links(p_post or html)
    for ft_i, _hi, ui, ti in folder_links:
        if ft_i:
            run.folder_counts[ft_i] = {"unread": int(ui), "total": int(ti)}
    if pass_budget.time_expired():
        run.yield_reason = "max_seconds"
    return p_del, len(folder_links)


def _ingest_spio_and_inbox_pages(run: _MessageSyncRunState) -> None:
    sync_session_main_window_handle(run.ctx, run.client)
    last_del, fl_count = _run_single_folder_pass(run, ftype="spio", open_arg="spio")
    passes_done = 1
    while (
        run.yield_reason is None
        and last_del
        and run.folder_counts.get("spio", {}).get("total", 0) > 0
        and passes_done < run.eff_max_pages
    ):
        yield_why = _check_between_pass_yield(run)
        if yield_why is not None:
            run.yield_reason = yield_why
            return
        last_del, _ = _run_single_folder_pass(run, ftype="spio", open_arg="spio")
        passes_done += 1
    if (
        run.yield_reason is None
        and last_del
        and passes_done >= run.eff_max_pages
        and run.folder_counts.get("spio", {}).get("total", 0) > 0
    ):
        run.page_cap_hit = True
    if fl_count == 0 and not run.reports and run.ingested_cnt == 0 and run.yield_reason is None:
        yield_why = _check_between_pass_yield(run)
        if yield_why is not None:
            run.yield_reason = yield_why
            return
        _run_single_folder_pass(run, ftype="inbox", open_arg="")


def _sweep_extra_message_folders(run: _MessageSyncRunState) -> None:
    for ftype in _EXTRA_MESSAGE_FOLDERS:
        if run.yield_reason is not None:
            break
        ft_tot = run.folder_counts.get(ftype, {}).get("total", 0)
        if ft_tot <= 0:
            continue
        folder_cap = run.eff_max_pages if ft_tot > 12 else 1
        passes_done = 0
        last_del = False
        for _pass in range(folder_cap):
            yield_why = _check_between_pass_yield(run)
            if yield_why is not None:
                run.yield_reason = yield_why
                break
            last_del, _ = _run_single_folder_pass(run, ftype=ftype, open_arg=ftype)
            passes_done += 1
            if run.yield_reason is not None:
                break
            if not last_del or run.folder_counts.get(ftype, {}).get("total", 0) <= 0:
                break
        if (
            run.yield_reason is None
            and last_del
            and passes_done >= folder_cap
            and run.folder_counts.get(ftype, {}).get("total", 0) > 0
        ):
            run.page_cap_hit = True


def ingest_messages_for_ctx(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    client: GameBrowserClient,
    state: GameState | None,
    *,
    include_folders: bool = True,
    delete_processed: bool = False,
    priority: str = "interactive",
    max_seconds: float = SYNC_MESSAGES_DEFAULT_MAX_SECONDS,
    max_pages: int = SYNC_MESSAGES_DEFAULT_MAX_PAGES,
    clock_fn: Callable[[], float] | None = None,
    on_transport_delivery_fn: Callable[[InboxMessage], None] | None = None,
    on_publish_snapshot: Callable[[], None] | None = None,
) -> dict[str, object]:
    """Run bounded multi-folder message archival (`sync_messages` command implementation)."""
    now_fn = time.monotonic if clock_fn is None else clock_fn
    clamped_seconds = min(SYNC_MESSAGES_MAX_SECONDS_CAP, max(0.0, float(max_seconds)))
    clamped_pages = min(SYNC_MESSAGES_MAX_PAGES_CAP, max(1, int(max_pages)))
    deadline_mono = float(now_fn()) + clamped_seconds
    call_with_optional_priority(client.ensure_in_game, priority=priority)
    url_now = extract_client_current_url(client)
    if url_now:
        ctx.last_url = url_now
    own_coords = own_planet_coords_for_ctx(ctx, state)
    run = _MessageSyncRunState(
        ctx=ctx,
        state_cache=state_cache,
        client=client,
        state=state,
        own_coords=own_coords,
        priority=priority,
        delete_processed=delete_processed,
        eff_max_pages=clamped_pages,
        deadline_mono=deadline_mono,
        now_fn=now_fn,
        on_transport_delivery_fn=on_transport_delivery_fn,
    )
    _ingest_spio_and_inbox_pages(run)
    if include_folders and run.yield_reason is None:
        _sweep_extra_message_folders(run)
    if run.del_ok:
        ctx.last_synced_unread_total = 0
    if ctx.last_state is not None:
        state_cache.refresh_cached_economy(ctx.last_state)
    if on_publish_snapshot is not None:
        on_publish_snapshot()
    exhausted_reason = run.yield_reason or ("max_pages" if run.page_cap_hit else None)
    raw_reports = [asdict(r) for r in run.reports if isinstance(r, SpyReport)]
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "sync_messages",
            "synced_reports": len(raw_reports),
            "archived_messages": run.ingested_cnt,
            "deleted_in_game": run.del_ok,
            "folder_counts": run.folder_counts,
            "budget_exhausted": exhausted_reason is not None,
            "exhausted_reason": exhausted_reason,
            "pages_processed": run.pages_opened,
            "reports": redact_api_payload(raw_reports),
        }
    )
