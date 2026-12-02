"""Resumable daily / manual `inbox_sweep` multi-folder archival and verified deletion."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import time

from backend.core.inbox_sweep import (
    INBOX_SWEEP_ACTION_FOLDERS,
    INBOX_SWEEP_ALL_FOLDERS,
    INBOX_SWEEP_MIN_PAGE_BUDGET_SECONDS,
    INBOX_SWEEP_PAGE_PURPOSE,
    INBOX_SWEEP_SLICE_MAX_PAGES,
    INBOX_SWEEP_TARGET_PAGE_SIZE,
    InboxSweepRunState,
    advance_past_known_empty_folders,
    has_hit_daily_sweep_cap,
    is_scheduled_inbox_sweep_due,
    start_fresh_run,
    utc_day_and_hour,
)
from backend.core.model import GameState
from backend.core.page_purpose import command_context
from backend.parsing import InboxMessage, parse_inbox_messages_html, parse_inbox_pager_info
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, sanitize_json_dict
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge._inbox_sweep_dry import run_dry_sweep
from backend.runtime.bridge._inbox_sweep_guards import (
    check_inbox_sweep_preconditions,
    emit_personal_inbox_notifications,
    finalize_sweep_slice,
    handle_sweep_failure,
    make_sweep_mid_check_fn,
    resolve_slice_budget_for_ctx,
)
from backend.runtime.bridge._inbox_sweep_ops import (
    advance_folder_cursor,
    build_sweep_defer_payload,
    delete_current_page_from_open_dom,
    get_inbox_sweep_status,
    has_unexpanded_pending_rows,
    load_inbox_sweep_state,
    open_folder_page,
    resolve_inbox_sweep_backlog_count,
    save_inbox_sweep_state,
    update_folder_totals_from_html,
)
from backend.runtime.bridge._intel_messages import ingest_page_messages_for_ctx, own_planet_coords_for_ctx
from backend.runtime.bridge._intel_messages_ops import _HasExpandFetchCount
from backend.runtime.bridge._intel_messages_window import (
    get_recent_inbox_folder_totals,
    record_inbox_folder_totals_from_html,
    sync_session_main_window_handle,
)
from backend.runtime.bridge._ledgers_plan_eval import bind_bridge_bounded_wait_sink
from backend.runtime.bridge._message_budget import (
    MessageSyncBudget,
    create_interactive_message_sync_budget,
    grant_delete_grace_budget,
)
from backend.runtime.bridge.state_cache import StateCacheService
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError


def _sweep_one_folder_page(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    client: GameBrowserClient,
    run_state: InboxSweepRunState,
    *,
    folder: str,
    own_coords: set[str],
    priority: str,
    slice_budget: MessageSyncBudget,
    resized_folders: set[str],
    on_transport_delivery_fn: Callable[[InboxMessage], None] | None,
    should_yield_fn: Callable[[], bool] | None = None,
) -> tuple[bool, bool, int]:
    req_ps = INBOX_SWEEP_TARGET_PAGE_SIZE if (run_state.current_start == 0 and folder not in resized_folders) else None
    html, open_cnt = open_folder_page(
        client, folder, start=run_state.current_start, priority=priority, page_size=req_ps
    )
    resized_folders.add(folder)
    pages_used = open_cnt
    pager = parse_inbox_pager_info(html, folder_type=folder, default_start=run_state.current_start)
    record_inbox_folder_totals_from_html(ctx, html)
    update_folder_totals_from_html(run_state, html, pager, folder, ctx=ctx)
    if folder not in run_state.folders_touched:
        run_state.folders_touched.append(folder)

    msgs = parse_inbox_messages_html(html, folder_type=folder, exclude_coords=own_coords)
    if not msgs and (pager.total_count == 0 or (run_state.current_start == 0 and pager.next_start is None)):
        run_state.folder_index += 1
        run_state.current_start = 0
        return True, False, pages_used

    def _bell_hook(rows: Sequence[InboxMessage]) -> None:
        emit_personal_inbox_notifications(ctx, folder, rows)

    exp_before = int(client.last_expand_fetch_count) if isinstance(client, _HasExpandFetchCount) else 0
    _reps, stored_cnt, _del, post_ingest_html = ingest_page_messages_for_ctx(
        ctx,
        state_cache,
        client,
        html,
        folder_type=folder,
        own_coords=own_coords,
        priority=priority,
        always_persist_spy=(folder == "spio"),
        delete_after_persist=False,
        force_delete=False,
        on_transport_delivery_fn=on_transport_delivery_fn,
        on_newly_inserted_fn=_bell_hook,
        budget=slice_budget,
    )
    exp_after = int(client.last_expand_fetch_count) if isinstance(client, _HasExpandFetchCount) else 0
    pages_used += max(0, exp_after - exp_before) if exp_after >= exp_before else max(0, exp_after)
    run_state.stored += int(stored_cnt)

    allow_del = (folder in INBOX_SWEEP_ACTION_FOLDERS) or bool(ctx.strategy_config.inbox_sweep_delete_personal)
    eff_post_html = post_ingest_html or html
    if not allow_del:
        if has_unexpanded_pending_rows(ctx, folder, eff_post_html, own_coords=own_coords):
            return False, False, pages_used
        advance_folder_cursor(
            run_state,
            deleted_now=0,
            post_html=eff_post_html,
            pager=pager,
            folder=folder,
            own_coords=own_coords,
            ctx=ctx,
        )
        return True, True, pages_used

    if ctx.rate_limit_remaining() > 0.0 or (should_yield_fn is not None and should_yield_fn()):
        return False, False, pages_used

    del_budget = grant_delete_grace_budget(slice_budget, min_grace_seconds=5.0)
    progressed = delete_current_page_from_open_dom(
        ctx,
        client,
        run_state,
        folder=folder,
        open_html=eff_post_html,
        own_coords=own_coords,
        priority=priority,
        slice_budget=del_budget,
        pager=pager,
        should_yield_fn=should_yield_fn,
    )
    if del_budget is not slice_budget:
        slice_budget.remaining_checkbox_clicks = del_budget.remaining_checkbox_clicks
    return progressed, progressed, pages_used


def _run_sweep_loop(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    client: GameBrowserClient,
    state: GameState | None,
    run_state: InboxSweepRunState,
    *,
    own_coords: set[str],
    scheduled: bool,
    priority: str,
    slice_budget: MessageSyncBudget,
    on_transport_delivery_fn: Callable[[InboxMessage], None] | None,
    mono_fn: Callable[[], float],
    wall_fn: Callable[[], float],
) -> str:
    slice_pages = 0
    resized_folders: set[str] = set()
    call_with_optional_priority(client.ensure_in_game, priority=priority)
    sync_session_main_window_handle(ctx, client)
    mid_check = make_sweep_mid_check_fn(
        ctx, state, scheduled=scheduled, dry_run=False, wall_fn=wall_fn, mono_fn=mono_fn
    )

    eff_st = state if state is not None else ctx.last_state
    unread_map = eff_st.unread_messages if eff_st is not None else None
    boost = bool(ctx.strategy_config.full_boost_enabled)

    while run_state.folder_index < len(INBOX_SWEEP_ALL_FOLDERS):
        advance_past_known_empty_folders(
            run_state, unread_messages=unread_map, cached_folder_totals=get_recent_inbox_folder_totals(ctx)
        )
        if run_state.folder_index >= len(INBOX_SWEEP_ALL_FOLDERS):
            break
        if cap_hit := has_hit_daily_sweep_cap(run_state, full_boost=boost):
            return cap_hit
        if (
            slice_budget.time_expired()
            or (
                slice_budget.deadline_mono is not None
                and (float(slice_budget.deadline_mono) - float(mono_fn())) < INBOX_SWEEP_MIN_PAGE_BUDGET_SECONDS
            )
            or slice_pages >= INBOX_SWEEP_SLICE_MAX_PAGES
        ):
            return "slice_budget"
        if (mid_reason := mid_check()) is not None:
            return mid_reason
        folder = INBOX_SWEEP_ALL_FOLDERS[run_state.folder_index]
        views_before = ctx.page_limiter.total_views()
        progressed, completed_page, used = _sweep_one_folder_page(
            ctx,
            state_cache,
            client,
            run_state,
            folder=folder,
            own_coords=own_coords,
            priority=priority,
            slice_budget=slice_budget,
            resized_folders=resized_folders,
            on_transport_delivery_fn=on_transport_delivery_fn,
            should_yield_fn=lambda: mid_check() is not None,
        )
        eff_used = max(used, max(0, ctx.page_limiter.total_views() - views_before))
        run_state.pages += eff_used
        slice_pages += eff_used
        advance_past_known_empty_folders(
            run_state, unread_messages=unread_map, cached_folder_totals=get_recent_inbox_folder_totals(ctx)
        )
        run_state.last_slice_ts = float(wall_fn())
        save_inbox_sweep_state(ctx, run_state, ts=run_state.last_slice_ts)
        if not progressed:
            if (mid_reason := mid_check()) is not None:
                return mid_reason
            return "slice_budget"
        if cap_hit := has_hit_daily_sweep_cap(run_state, full_boost=boost):
            return cap_hit
        if (not boost) and completed_page and run_state.folder_index < len(INBOX_SWEEP_ALL_FOLDERS):
            return "slice_budget"
    return "completed"


def _execute_live_sweep_slice(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    client: GameBrowserClient,
    state: GameState | None,
    run_state: InboxSweepRunState,
    *,
    today_utc: str,
    own_coords: set[str],
    scheduled: bool,
    priority: str,
    on_transport_delivery_fn: Callable[[InboxMessage], None] | None,
    on_publish_snapshot: Callable[[], None] | None,
    mono_fn: Callable[[], float],
    wall_fn: Callable[[], float],
) -> dict[str, object]:
    slice_start_mono = float(mono_fn())
    _, slice_limit_s = resolve_slice_budget_for_ctx(ctx, state, now_ts=float(wall_fn()))
    slice_budget = create_interactive_message_sync_budget(
        deadline_mono=slice_start_mono + slice_limit_s, clock_fn=mono_fn
    )
    try:
        with (
            command_context(INBOX_SWEEP_PAGE_PURPOSE, overwrite=True),
            bind_bridge_bounded_wait_sink(ctx, command="inbox_sweep"),
        ):
            stop_reason = _run_sweep_loop(
                ctx,
                state_cache,
                client,
                state,
                run_state,
                own_coords=own_coords,
                scheduled=scheduled,
                priority=priority,
                slice_budget=slice_budget,
                on_transport_delivery_fn=on_transport_delivery_fn,
                mono_fn=mono_fn,
                wall_fn=wall_fn,
            )
    except (AntiBotChallengeError, RateLimitError, SpaceInvasionAuthError) as exc:
        reason = "antibot_challenge" if isinstance(exc, AntiBotChallengeError) else type(exc).__name__
        handle_sweep_failure(
            ctx,
            run_state,
            reason=reason,
            exc=exc,
            elapsed_s=float(mono_fn()) - slice_start_mono,
            wall_ts=float(wall_fn()),
            emit_bell=False,
        )
        raise
    except BRIDGE_RUNTIME_ERRORS as exc:
        return handle_sweep_failure(
            ctx,
            run_state,
            reason=type(exc).__name__,
            exc=exc,
            elapsed_s=float(mono_fn()) - slice_start_mono,
            wall_ts=float(wall_fn()),
        )
    return finalize_sweep_slice(
        ctx,
        run_state,
        stop_reason=stop_reason,
        today_utc=today_utc,
        elapsed_s=float(mono_fn()) - slice_start_mono,
        wall_ts=float(wall_fn()),
        delete_personal=bool(ctx.strategy_config.inbox_sweep_delete_personal),
        on_publish_snapshot=on_publish_snapshot,
    )


def run_inbox_sweep_slice(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    client: GameBrowserClient,
    state: GameState | None = None,
    *,
    dry_run: bool = False,
    scheduled: bool = False,
    priority: str = "interactive",
    on_transport_delivery_fn: Callable[[InboxMessage], None] | None = None,
    on_publish_snapshot: Callable[[], None] | None = None,
    clock_fn: Callable[[], float] | None = None,
    wall_clock_fn: Callable[[], float] | None = None,
) -> dict[str, object]:
    """Execute one bounded (`<= 18s`) resumable slice of `inbox_sweep` under `browser_lock`."""
    mono_fn = time.monotonic if clock_fn is None else clock_fn
    wall_fn = time.time if wall_clock_fn is None else wall_clock_fn
    eff_now = float(wall_fn())
    eff_mono = float(mono_fn())
    own_coords = own_planet_coords_for_ctx(ctx, state)

    allowed, guard_reason = check_inbox_sweep_preconditions(
        ctx, state, scheduled=scheduled, dry_run=dry_run, now_ts=eff_now, now_mono=eff_mono
    )
    if not allowed:
        return build_sweep_defer_payload(ctx, state, dry_run=dry_run, reason=guard_reason, now_ts=eff_now)

    if dry_run:
        _, dry_limit = resolve_slice_budget_for_ctx(ctx, state, now_ts=eff_now)
        dry_mid = make_sweep_mid_check_fn(
            ctx, state, scheduled=scheduled, dry_run=True, wall_fn=wall_fn, mono_fn=mono_fn
        )
        with (
            command_context(INBOX_SWEEP_PAGE_PURPOSE, overwrite=True),
            bind_bridge_bounded_wait_sink(ctx, command="inbox_sweep"),
        ):
            call_with_optional_priority(client.ensure_in_game, priority=priority)
            return run_dry_sweep(
                ctx,
                client,
                own_coords=own_coords,
                priority=priority,
                mono_fn=mono_fn,
                slice_max_seconds=dry_limit,
                mid_check_fn=dry_mid,
            )

    today_utc, _ = utc_day_and_hour(eff_now)
    run_state = load_inbox_sweep_state(ctx)
    if scheduled:
        backlog_count = resolve_inbox_sweep_backlog_count(ctx, run_state, state=state)
        due, due_reason = is_scheduled_inbox_sweep_due(
            run_state,
            hour_utc=int(ctx.strategy_config.inbox_sweep_hour_utc),
            now_ts=eff_now,
            full_boost=bool(ctx.strategy_config.full_boost_enabled),
            backlog_count=backlog_count,
        )
        if not due:
            return sanitize_json_dict(
                {"ok": True, "command": "inbox_sweep", "dry_run": False, "deferred": True, "reason": due_reason}
            )
    if (not run_state.active) or run_state.day_utc != today_utc:
        run_state = start_fresh_run(run_state, day_utc=today_utc)
    return _execute_live_sweep_slice(
        ctx,
        state_cache,
        client,
        state,
        run_state,
        today_utc=today_utc,
        own_coords=own_coords,
        scheduled=scheduled,
        priority=priority,
        on_transport_delivery_fn=on_transport_delivery_fn,
        on_publish_snapshot=on_publish_snapshot,
        mono_fn=mono_fn,
        wall_fn=wall_fn,
    )


__all__ = [
    "get_inbox_sweep_status",
    "load_inbox_sweep_state",
    "run_inbox_sweep_slice",
    "save_inbox_sweep_state",
]
