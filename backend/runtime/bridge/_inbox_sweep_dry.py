"""Dry-run read-only pager inspection helper for `inbox_sweep`."""

from __future__ import annotations

from collections.abc import Callable

from backend.core.inbox_sweep import (
    INBOX_SWEEP_ACTION_FOLDERS,
    INBOX_SWEEP_ALL_FOLDERS,
    INBOX_SWEEP_DRY_OPEN_MIN_BUDGET_SECONDS,
    INBOX_SWEEP_SLICE_MAX_PAGES,
    INBOX_SWEEP_SLICE_MAX_SECONDS,
)
from backend.parsing import (
    extract_message_folder_links,
    inbox_pager_to_dict,
    parse_inbox_messages_html,
    parse_inbox_pager_info,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import redact_api_payload, sanitize_json_dict
from backend.runtime.bridge._inbox_sweep_ops import open_folder_page, page_known_complete_ids
from backend.runtime.bridge._intel_messages_window import (
    record_inbox_folder_totals_from_html,
    record_session_main_window_handle,
    sync_session_main_window_handle,
)
from backend.session.client import GameBrowserClient


def run_dry_sweep(
    ctx: BridgeContext,
    client: GameBrowserClient,
    *,
    own_coords: set[str],
    priority: str,
    mono_fn: Callable[[], float],
    slice_max_seconds: float = INBOX_SWEEP_SLICE_MAX_SECONDS,
    mid_check_fn: Callable[[], str | None] | None = None,
) -> dict[str, object]:
    """Read-only `inbox_sweep` inspection returning sanitized pager HTML and page-size options."""
    sync_session_main_window_handle(ctx, client)
    pagers: dict[str, dict[str, object]] = {}
    folder_counts: dict[str, dict[str, int]] = {}
    would_store = would_delete = pages_opened = 0
    deadline = mono_fn() + max(0.0, float(slice_max_seconds))

    def _inspect(folder: str) -> None:
        nonlocal would_store, would_delete, pages_opened
        html, _ = open_folder_page(client, folder, start=0, priority=priority)
        pages_opened += 1
        record_session_main_window_handle(ctx, client)
        pinfo = parse_inbox_pager_info(html, folder_type=folder, default_start=0)
        pagers[folder] = inbox_pager_to_dict(pinfo)
        record_inbox_folder_totals_from_html(ctx, html)
        for ft, _href, uc, tot in extract_message_folder_links(html):
            if ft:
                folder_counts[ft] = {"unread": int(uc), "total": int(tot)}
        msgs = parse_inbox_messages_html(html, folder_type=folder, exclude_coords=own_coords)
        known = page_known_complete_ids(ctx, folder, msgs)
        would_store += sum(1 for m in msgs if not (m.server_msg_id and m.server_msg_id in known))
        if folder in INBOX_SWEEP_ACTION_FOLDERS or bool(ctx.strategy_config.inbox_sweep_delete_personal):
            would_delete += sum(
                1 for m in msgs if bool(m.body_complete) or (bool(m.server_msg_id) and m.server_msg_id in known)
            )

    yield_reason: str | None = None
    _inspect("fleet")
    for ft in INBOX_SWEEP_ALL_FOLDERS:
        if ft == "fleet":
            continue
        if folder_counts.get(ft, {}).get("total", 0) <= 0:
            continue
        if mid_check_fn is not None and (yr := mid_check_fn()) is not None:
            yield_reason = yr
            break
        remaining = deadline - float(mono_fn())
        if remaining < INBOX_SWEEP_DRY_OPEN_MIN_BUDGET_SECONDS or pages_opened >= INBOX_SWEEP_SLICE_MAX_PAGES:
            yield_reason = "slice_budget"
            break
        _inspect(ft)

    fleet_p = pagers.get("fleet", {})
    payload: dict[str, object] = {
        "ok": True,
        "command": "inbox_sweep",
        "dry_run": True,
        "pages": pages_opened,
        "folder_counts": folder_counts,
        "pager_html": redact_api_payload(fleet_p.get("pager_html", "")),
        "page_size_options": fleet_p.get("page_size_options", []),
        "selected_page_size": fleet_p.get("selected_page_size", 0),
        "pager_offsets": fleet_p.get("pager_offsets", []),
        "pagers": redact_api_payload(pagers),
        "would_store": would_store,
        "would_delete": would_delete,
    }
    if yield_reason is not None:
        payload["yield_reason"] = yield_reason
    return sanitize_json_dict(payload)


__all__ = ["run_dry_sweep"]
