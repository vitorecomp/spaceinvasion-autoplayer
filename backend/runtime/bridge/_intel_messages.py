"""Message inbox ingestion, spy-report persistence, and safe client-method helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
import logging
import time

from backend.combat.debris_targets import compute_post_recycle_debris
from backend.core.coords import normalize_coords, parse_coords
from backend.core.model import GameState
from backend.parsing import InboxMessage, SpyReport, parse_inbox_messages_html, parse_spy_messages_html
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import (
    BRIDGE_RUNTIME_ERRORS,
    bounded_api_str,
    safe_api_float,
    safe_api_int,
)
from backend.runtime.bridge._hostile_battle_events import record_defense_battle_reports_on_ingest
from backend.runtime.bridge._intel_messages_ops import (
    delete_known_messages_before_expand,
    delete_persisted_messages_on_page,
    expand_messages_html,
    raise_message_ui_warning_notice,
    record_session_main_window_handle,
    sync_session_main_window_handle,
)
from backend.runtime.bridge._intel_messages_window import record_inbox_folder_totals_from_html
from backend.runtime.bridge._message_budget import MessageSyncBudget
from backend.runtime.bridge._message_detail_fallback import reconcile_messages_with_detail_fallback
from backend.runtime.bridge.battle_loot_watchdog import check_battle_loot_watchdog
from backend.runtime.bridge.state_cache import StateCacheService
from backend.session.client import GameBrowserClient

_LOGGER = logging.getLogger(__name__)


_NON_SPY_FALLBACK_CATEGORIES: frozenset[str] = frozenset(
    {
        "fleet_return",
        "battle_report",
        "recycle_report",
        "fleet_transport",
        "colonize_report",
        "counter_spy",
    }
)


def _has_defined_callable(obj: object, attr_name: str) -> bool:
    for cls in type(obj).__mro__:
        if attr_name in cls.__dict__:
            val = cls.__dict__[attr_name]
            return callable(val) or isinstance(val, (classmethod, staticmethod))
    try:
        obj_dict = vars(obj)
    except TypeError:
        return False
    return attr_name in obj_dict and callable(obj_dict[attr_name])


def is_real_client_method(client: GameBrowserClient | None, attr_name: str) -> bool:
    """Return True when `client` directly implements `attr_name` (not an auto-created Mock child)."""
    if client is None:
        return False
    try:
        inst_dict = vars(client)
    except TypeError:
        inst_dict = {}
    if "unittest.mock" in type(client).__module__:
        if attr_name in inst_dict:
            return callable(inst_dict[attr_name])
        children = inst_dict.get("_mock_children")
        if isinstance(children, Mapping) and attr_name in children:
            return callable(children[attr_name])
        wraps = inst_dict.get("_mock_wraps")
        if wraps is not None:
            return _has_defined_callable(wraps, attr_name)
        return False
    return _has_defined_callable(client, attr_name)


def extract_client_current_url(client: GameBrowserClient | None) -> str:
    """Safely extract `client.driver.current_url` as a string without using `getattr`."""
    if client is None:
        return ""
    try:
        drv = client.driver
    except AttributeError:
        return ""
    if drv is None:
        return ""
    try:
        raw_url = drv.current_url
    except BRIDGE_RUNTIME_ERRORS:
        return ""
    return str(raw_url or "")


def own_planet_coords_for_ctx(ctx: BridgeContext, state: GameState | None = None) -> set[str]:
    """Collect normalized coordinates of all owned planets from `state` and cached `ctx.last_state`."""
    coords: set[str] = set()
    for src in (state, ctx.last_state):
        if src is None:
            continue
        for planet in src.planets:
            nc = normalize_coords(planet.coords or "")
            if nc:
                coords.add(nc)
    return coords


def persist_spy_reports_for_ctx(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    reports: Sequence[SpyReport],
    *,
    exclude_coords: set[str] | None = None,
) -> int:
    """Persist parsed spy reports to DB (or in-memory raid targets fallback)."""
    if not reports:
        return 0
    excl = exclude_coords if exclude_coords is not None else own_planet_coords_for_ctx(ctx)
    filtered = [
        rep
        for rep in reports
        if normalize_coords(rep.target_coords) and normalize_coords(rep.target_coords) not in excl
    ]
    if not filtered:
        return 0
    now_ts = round(time.time(), 3)
    if ctx.db is not None:
        for rep in filtered:
            ctx.db.record_spy_report(rep, ts=now_ts)
        if any(rep.researches for rep in filtered):
            ctx.db.refresh_universe_research_max(
                own_researches=(ctx.last_state.researches if ctx.last_state is not None else None),
                own_nick=(ctx.last_state.nickname if ctx.last_state is not None else ""),
                source="spy_report",
                ts=now_ts,
            )
        state_cache.refresh_raid_targets_locked(limit=100)
        return len(filtered)
    by_coords: dict[str, dict[str, object]] = {
        normalize_coords(str(r.get("coords") or r.get("target_coords") or "")): dict(r)
        for r in ctx.raid_targets
        if (r.get("coords") or r.get("target_coords"))
    }
    for rep in filtered:
        norm_tc = normalize_coords(rep.target_coords)
        prev = by_coords.get(norm_tc, {})
        is_spacia = bool(rep.is_spacia or prev.get("is_spacia", False))
        status_color = str(prev.get("status_color") or ("yellow" if is_spacia else "light_red"))
        by_coords[norm_tc] = {
            "coords": norm_tc,
            "owner": rep.owner or str(prev.get("owner") or ""),
            "planet_name": rep.planet_name or str(prev.get("planet_name") or ""),
            "status_color": status_color,
            "is_inactive": bool(prev.get("is_inactive", False) or is_spacia or status_color == "yellow"),
            "is_spacia": is_spacia,
            "has_debris": bool(prev.get("has_debris", False)),
            "points": prev.get("points"),
            "resources": asdict(rep.resources),
            "fleet": dict(rep.fleet),
            "defense": dict(rep.defense),
            "dug_in": bool(rep.dug_in),
            "last_scanned_ts": max(safe_api_float(prev.get("last_scanned_ts"), 0.0), now_ts),
            "last_spied_ts": now_ts,
            "has_spy_intel": True,
            "blocked_until_ts": safe_api_float(prev.get("blocked_until_ts"), 0.0),
            "block_reason": bounded_api_str(prev.get("block_reason") or "", default=""),
            "bash_hits": safe_api_int(prev.get("bash_hits"), 0),
            "last_blocked_ts": safe_api_float(prev.get("last_blocked_ts"), 0.0),
        }
    ctx.raid_targets = state_cache.enrich_raid_targets(list(by_coords.values())[:100])
    return len(filtered)


def _extract_page_spy_reports(
    html: str,
    messages: Sequence[InboxMessage],
    *,
    folder_type: str,
    excl: set[str],
) -> list[SpyReport]:
    non_spy_ids = {m.server_msg_id for m in messages if m.server_msg_id and m.category != "spy_report"}
    f_low = (folder_type or "").strip().lower()
    page_spy: list[SpyReport] = (
        [
            rep
            for rep in parse_spy_messages_html(html, exclude_coords=excl)
            if not (rep.server_msg_id and rep.server_msg_id in non_spy_ids)
        ]
        if f_low in ("", "spio", "inbox")
        else []
    )
    seen_keys = {(normalize_coords(r.target_coords) or r.target_coords, r.server_msg_id) for r in page_spy}
    for msg in messages:
        if msg.spy_report is None:
            continue
        rk = (
            normalize_coords(msg.spy_report.target_coords) or msg.spy_report.target_coords,
            msg.spy_report.server_msg_id,
        )
        if rk not in seen_keys:
            seen_keys.add(rk)
            page_spy.append(msg.spy_report)
    return page_spy


def _select_reports_to_persist(
    ctx: BridgeContext,
    messages: Sequence[InboxMessage],
    newly_inserted: Sequence[InboxMessage],
    page_spy_reports: list[SpyReport],
    *,
    always_persist_spy: bool,
) -> list[SpyReport]:
    if ctx.db is None or always_persist_spy or not messages:
        return page_spy_reports
    reports_out: list[SpyReport] = []
    seen_new: set[tuple[str, str]] = set()
    for msg in newly_inserted:
        if msg.spy_report is None:
            continue
        rk = (
            normalize_coords(msg.spy_report.target_coords) or msg.spy_report.target_coords,
            msg.spy_report.server_msg_id,
        )
        if rk not in seen_new:
            seen_new.add(rk)
            reports_out.append(msg.spy_report)
    if (
        not any(m.spy_report is not None for m in messages)
        and page_spy_reports
        and not any(m.category in _NON_SPY_FALLBACK_CATEGORIES for m in messages)
    ):
        return page_spy_reports
    return reports_out


def _process_newly_inserted_side_effects(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    newly_inserted: Sequence[InboxMessage],
    *,
    excl: set[str],
    on_transport_delivery_fn: Callable[[InboxMessage], None] | None,
) -> None:
    record_defense_battle_reports_on_ingest(ctx, newly_inserted, excl=excl)
    debris_changed = False
    for msg in newly_inserted:
        if msg.category == "fleet_transport" and on_transport_delivery_fn is not None:
            try:
                on_transport_delivery_fn(msg)
            except BRIDGE_RUNTIME_ERRORS:
                _LOGGER.warning("Transport delivery hook failed", exc_info=True)
        if ctx.db is None:
            continue
        mc = normalize_coords(msg.coords or "")
        if not mc:
            continue
        parsed = msg.parsed_data if isinstance(msg.parsed_data, Mapping) else {}
        if msg.category == "battle_report" and bool(parsed.get("has_debris")):
            ctx.db.set_target_debris(mc, True)
            debris_changed = True
        elif msg.category == "recycle_report":
            prev_deb = ctx.galaxy_debris_amounts.get(mc)
            if prev_deb is None:
                prev_deb = ctx.db.get_galaxy_debris_amounts().get(mc)
            rpig, rmet, rkry, rspi = compute_post_recycle_debris(parsed, prev_deb, msg.body_text)
            if (rpig + rmet + rkry + rspi) > 0:
                ctx.galaxy_debris_amounts[mc] = {
                    "pig_iron": rpig,
                    "metal": rmet,
                    "kryptonite": rkry,
                    "spice": rspi,
                }
                ctx.db.set_target_debris(mc, True, debris_amounts=(rpig, rmet, rkry, rspi))
            else:
                ctx.db.set_target_debris(mc, False)
                ctx.galaxy_debris_amounts.pop(mc, None)
            if (p_mc := parse_coords(mc, strict_bounds=True)) is not None:
                ctx.preflight_galaxy_system_cache.pop((p_mc.galaxy, p_mc.system), None)
            debris_changed = True
    if debris_changed:
        state_cache.refresh_raid_targets_locked(limit=None)


def ingest_page_messages_for_ctx(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    client: GameBrowserClient | None,
    html: str,
    *,
    folder_type: str = "",
    own_coords: set[str] | None = None,
    priority: str = "normal",
    always_persist_spy: bool = False,
    delete_after_persist: bool = True,
    force_delete: bool = False,
    now_mono: float | None = None,
    on_transport_delivery_fn: Callable[[InboxMessage], None] | None = None,
    on_newly_inserted_fn: Callable[[Sequence[InboxMessage]], None] | None = None,
    budget: MessageSyncBudget | None = None,
) -> tuple[list[SpyReport], int, bool, str]:
    """Parse, persist, trigger side-effects, and batch-delete persisted inbox messages on one page."""
    if not isinstance(html, str) or not html.strip():
        return ([], 0, False, "")
    record_inbox_folder_totals_from_html(ctx, html)
    excl = own_coords if own_coords is not None else own_planet_coords_for_ctx(ctx)
    known_ids: frozenset[str] = frozenset()
    if ctx.db is not None:
        try:
            known_ids = ctx.db.get_known_complete_server_msg_ids(folder_type=folder_type or None)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to query known complete server_msg_ids", exc_info=True)
    sync_session_main_window_handle(ctx, client)
    pre_deleted, pre_html = delete_known_messages_before_expand(
        ctx,
        client,
        html,
        parse_messages_fn=lambda raw: parse_inbox_messages_html(raw, folder_type=folder_type, exclude_coords=excl),
        is_real_method_fn=is_real_client_method,
        folder_type=folder_type,
        known_ids=known_ids,
        priority=priority,
        delete_after_persist=delete_after_persist,
        force_delete=force_delete,
        now_mono=now_mono,
        budget=budget,
    )
    expand_source_html = pre_html if (pre_deleted and pre_html.strip()) else html
    had_expand_room = budget is None or (not budget.time_expired() and budget.remaining_expands_for(folder_type) > 0)
    eff_html = expand_messages_html(
        client,
        expand_source_html,
        is_real_method_fn=is_real_client_method,
        folder_type=folder_type,
        known_server_msg_ids=known_ids,
        priority=priority,
        budget=budget,
    )
    record_session_main_window_handle(ctx, client)
    messages = parse_inbox_messages_html(eff_html, folder_type=folder_type, exclude_coords=excl)
    resolved_messages, persistable, fallback_ready_ids = reconcile_messages_with_detail_fallback(
        ctx,
        client,
        post_messages=messages,
        folder_type=folder_type,
        known_ids=known_ids,
        pre_html=expand_source_html,
        had_expand_room=had_expand_room,
    )
    page_spy_reports = _extract_page_spy_reports(eff_html, resolved_messages, folder_type=folder_type, excl=excl)
    persisted_uids: list[str] = []
    newly_inserted: list[InboxMessage] = list(persistable)
    if ctx.db is not None and persistable:
        persisted_uids, newly_inserted = ctx.db.record_game_messages(persistable)
    reports_to_persist = _select_reports_to_persist(
        ctx, resolved_messages, newly_inserted, page_spy_reports, always_persist_spy=always_persist_spy
    )
    if reports_to_persist:
        persist_spy_reports_for_ctx(ctx, state_cache, reports_to_persist, exclude_coords=excl)
    _process_newly_inserted_side_effects(
        ctx, state_cache, newly_inserted, excl=excl, on_transport_delivery_fn=on_transport_delivery_fn
    )
    if newly_inserted and on_newly_inserted_fn is not None:
        on_newly_inserted_fn(newly_inserted)
    if ctx.db is not None and any(m.category == "battle_report" for m in newly_inserted):
        check_battle_loot_watchdog(ctx)
    deleted, post_html = delete_persisted_messages_on_page(
        ctx,
        client,
        eff_html,
        resolved_messages,
        persisted_uids,
        is_real_method_fn=is_real_client_method,
        folder_type=folder_type,
        known_ids=known_ids | fallback_ready_ids,
        priority=priority,
        delete_after_persist=delete_after_persist,
        force_delete=force_delete,
        now_mono=now_mono,
        budget=budget,
    )
    raise_message_ui_warning_notice(ctx, client, folder_type=folder_type)
    ingested_count = max(len(reports_to_persist), len(newly_inserted))
    return (page_spy_reports, ingested_count, bool(pre_deleted or deleted), post_html)
