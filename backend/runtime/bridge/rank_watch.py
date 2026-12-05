"""Guarded UTC-daily `internalToplist` crawler (`rank_watch`) and ranking payload loader."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import time

from selenium.webdriver.common.by import By

from backend.core.hostile_alerts import is_attack_alert_active
from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.model import GameState
from backend.core.page_purpose import RANK_PAGE_KIND, page_purpose
from backend.core.quiet_hours import is_quiet_hours_utc
from backend.core.rank_watch import RANK_WATCH_PAGE_PURPOSE, ToplistSample, utc_day_key
from backend.parsing.toplist import ToplistPage, parse_toplist_html, resolve_toplist_place_for_rank
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gate_probation import get_ctx_gate_probation_status, merge_ctx_hostile_state
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge._hostile_lifecycle import get_carried_hostile_alerts
from backend.runtime.bridge._intel_messages import is_real_client_method
from backend.runtime.bridge._rank_watch_coverage import (
    DAILY_RETRY_COOLDOWN_SECONDS,
    MAX_DAILY_SYNC_ATTEMPTS,
    META_RANK_WATCH_COVERAGE,
    META_RANK_WATCH_STATUS,
    append_mem_samples,
    get_rank_watch_cache_sig_values,
    hydrate_rank_watch_state,
    is_today_coverage_complete,
    list_mem_samples,
    open_toplist_page2,
    persist_sync_outcome,
    resolve_own_rank_from_ctx,
    resolve_stored_page_place,
    rollup_rank_samples_daily,
)
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError

_LOGGER = logging.getLogger(__name__)


def get_rank_watch_status(ctx: BridgeContext) -> dict[str, object]:
    """Return cached or DB-persisted daily `rank_watch_status` summary."""
    status, _cov = hydrate_rank_watch_state(ctx)
    return status


def get_rank_watch_cache_sig(ctx: BridgeContext) -> tuple[object, ...]:
    """Return an O(1) signature tuple for dashboard `dash_static_cache_key` invalidation."""
    return get_rank_watch_cache_sig_values(ctx)


def _menu_has_toplist_link(client: GameBrowserClient) -> bool:
    try:
        drv = client.driver
    except AttributeError:
        return True
    if drv is None:
        return True
    try:
        with client._driver_lock:
            client._switch_frame("F_Navi")
            return bool(drv.find_elements(By.CSS_SELECTOR, 'a[href*="action=internalToplist"]'))
    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
        raise
    except AttributeError:
        return True
    except BRIDGE_RUNTIME_ERRORS:
        return True


def check_toplist_read_guards(
    ctx: BridgeContext,
    state: GameState | None = None,
    *,
    now_ts: float | None = None,
) -> tuple[bool, str, GameState | None]:
    """Check gate/pause, rate-limit, hostile-alert, and probation guards shared by daily & manual reads."""
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    eff_state = merge_ctx_hostile_state(ctx, state, now_ts=eff_now) or state
    if is_universe_mismatch_blocked(ctx):
        return False, "universe_mismatch", eff_state
    if ctx.bot_control.get("captcha_blocked"):
        return False, "captcha_blocked", eff_state
    if ctx.bot_control.get("login_blocked"):
        return False, "login_blocked", eff_state
    if ctx.bot_control.get("paused"):
        return False, "gate_or_paused", eff_state
    if ctx.rate_limit_remaining() > 0.0:
        return False, "rate_limited", eff_state
    if has_active_hostile_attack(eff_state, now_ts=eff_now) or bool(
        get_carried_hostile_alerts(ctx, eff_state, now_ts=eff_now)
    ):
        return False, "hostile_alert_open", eff_state
    if eff_state is not None and any(
        is_attack_alert_active(fa, now_ts=eff_now) or bool(fa.hostile) for fa in (eff_state.fleet_alerts or ())
    ):
        return False, "fleet_alert_open", eff_state
    prob = get_ctx_gate_probation_status(ctx, state=eff_state, now_ts=eff_now)
    if prob.active or prob.gate_active or prob.boot_active:
        return False, "probation_active", eff_state
    return True, "ok", eff_state


def is_rank_watch_sync_due(
    ctx: BridgeContext,
    state: GameState | None = None,
    *,
    priority: str = "normal",
    now_ts: float | None = None,
) -> tuple[bool, str, str]:
    """Return `(eligible, reason, today_utc)` enforcing UTC-day coverage, quiet hours, probation, and alert guards."""
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    today_utc = utc_day_key(eff_now)
    if priority != "normal":
        return False, "non_normal_priority", today_utc
    allowed, reason, eff_state = check_toplist_read_guards(ctx, state, now_ts=eff_now)
    if not allowed:
        return False, reason, today_utc
    if (not bool(ctx.strategy_config.full_boost_enabled)) and is_quiet_hours_utc(
        ctx.strategy_config.operator_quiet_hours_utc, now_ts=eff_now
    ):
        return False, "quiet_hours", today_utc
    cur, cov = hydrate_rank_watch_state(ctx)
    own_rank = resolve_own_rank_from_ctx(ctx, eff_state)
    if is_today_coverage_complete(cur, cov, today_utc=today_utc, own_rank=own_rank):
        return False, "already_synced_today_utc", today_utc
    if cov.day_utc == today_utc:
        if cov.attempts >= MAX_DAILY_SYNC_ATTEMPTS:
            return False, "daily_attempt_cap_reached", today_utc
        if cov.last_attempt_ts > 0.0 and 0.0 <= (eff_now - cov.last_attempt_ts) < DAILY_RETRY_COOLDOWN_SECONDS:
            return False, "retry_cooldown_active", today_utc
        return True, ("due_missing_pages" if cov.covered_places else "due_retry"), today_utc
    return True, "due", today_utc


def store_parsed_toplist_page(
    ctx: BridgeContext,
    page: ToplistPage,
    *,
    day_utc: str,
    fallback_place: int,
    point_type: str | None = None,
    ts: float,
) -> int:
    """Persist one parsed `ToplistPage` to `toplist_snapshots` (keeping Total-only memory fallback isolated)."""
    if not page.entries:
        return 0
    store_pt = str(point_type or page.point_type or "1").strip() or "1"
    page_place = resolve_stored_page_place(page, fallback_place)
    if ctx.db is not None:
        rows = [{"rank": e.rank, "name": e.name, "alliance": e.alliance, "points": e.points} for e in page.entries]
        return ctx.db.record_toplist_snapshot(rows, day_utc=day_utc, page_place=page_place, point_type=store_pt, ts=ts)
    if store_pt != "1":
        return len(page.entries)
    samples = [
        ToplistSample(ts=ts, day_utc=day_utc, rank=e.rank, name=e.name, alliance=e.alliance, points=e.points)
        for e in page.entries
    ]
    return append_mem_samples(ctx, samples)


def _fetch_page1_if_needed(
    ctx: BridgeContext,
    client: GameBrowserClient,
    *,
    today_utc: str,
    eff_now: float,
    own_rank: int | None,
    covered: set[int],
    place_options: tuple[int, ...],
    player_type: str,
    truncated: bool,
    priority: str,
) -> tuple[bool, int, int, tuple[int, ...], str, bool]:
    if 0 in covered:
        return True, 0, 0, place_options, player_type, truncated
    try:
        raw_p1 = call_with_optional_priority(client.navigate_menu, "internalToplist", priority=priority)
    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
        raise
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Daily internalToplist page 1 navigation failed", exc_info=True)
        return False, 0, 0, place_options, player_type, truncated
    page1 = parse_toplist_html(raw_p1 if isinstance(raw_p1, str) else "")
    if not page1.entries:
        return False, 0, 0, place_options, player_type, truncated
    stored1 = store_parsed_toplist_page(ctx, page1, day_utc=today_utc, fallback_place=0, point_type="1", ts=eff_now)
    covered.add(resolve_stored_page_place(page1, 0))
    opts = tuple(page1.place_options)
    p_type = page1.player_type or "1"
    is_trunc = truncated or (
        own_rank is not None
        and own_rank > 100
        and bool(opts)
        and resolve_toplist_place_for_rank(own_rank, opts) is None
    )
    return True, 1, stored1, opts, p_type, is_trunc


def _fetch_page2_if_needed(
    ctx: BridgeContext,
    client: GameBrowserClient,
    eff_state: GameState | None,
    *,
    today_utc: str,
    eff_now: float,
    target_place: int | None,
    covered: set[int],
    player_type: str,
    priority: str,
) -> tuple[int, int, ToplistPage | None]:
    if (
        target_place is None
        or target_place <= 0
        or target_place in covered
        or ctx.rate_limit_remaining() > 0.0
        or has_active_hostile_attack(eff_state, now_ts=eff_now)
    ):
        return 0, 0, None
    try:
        html2 = open_toplist_page2(client, target_place, point_type="1", player_type=player_type, priority=priority)
    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
        raise
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Daily internalToplist page %s navigation failed", target_place, exc_info=True)
        return 0, 0, None
    page2 = parse_toplist_html(html2)
    if not page2.entries:
        return 0, 0, page2
    stored2 = store_parsed_toplist_page(
        ctx, page2, day_utc=today_utc, fallback_place=target_place, point_type="1", ts=eff_now
    )
    return 1, stored2, page2


def sync_rank_watch_if_due(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    state: GameState | None = None,
    *,
    priority: str = "normal",
    now_ts: float | None = None,
) -> bool:
    """Read required `internalToplist` pages (page 1 + own rank page) once per UTC day under `rank_watch`."""
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    eligible, _rsn, today_utc = is_rank_watch_sync_due(ctx, state, priority=priority, now_ts=eff_now)
    if not eligible or client is None or not is_real_client_method(client, "navigate_menu"):
        return False
    if not _menu_has_toplist_link(client):
        return False

    eff_state = merge_ctx_hostile_state(ctx, state, now_ts=eff_now) or state
    own_rank = resolve_own_rank_from_ctx(ctx, eff_state)
    cur_st, cur_cov = hydrate_rank_watch_state(ctx)
    prev_day = str(cur_st.get("day_utc") or "")
    same_day = cur_cov.day_utc == today_utc
    covered: set[int] = set(cur_cov.covered_places) if same_day else set()
    place_options: tuple[int, ...] = cur_cov.place_options if same_day else ()
    player_type = cur_cov.player_type if same_day else "1"
    truncated = cur_cov.truncated if same_day else False
    pages_read = cur_cov.pages_read if same_day else 0
    stored_total = cur_cov.targets_stored if same_day else 0
    attempts = (cur_cov.attempts if same_day else 0) + 1
    pages_now = 0

    def _save_progress() -> None:
        persist_sync_outcome(
            ctx,
            today_utc=today_utc,
            prev_completed_day=prev_day,
            eff_now=eff_now,
            own_rank=own_rank,
            covered=covered,
            place_options=place_options,
            player_type=player_type,
            truncated=truncated,
            pages_read=pages_read,
            stored_total=stored_total,
            attempts=attempts,
        )

    with page_purpose(RANK_WATCH_PAGE_PURPOSE, rank=RANK_PAGE_KIND):
        try:
            ok1, p1_cnt, p1_rows, place_options, player_type, truncated = _fetch_page1_if_needed(
                ctx,
                client,
                today_utc=today_utc,
                eff_now=eff_now,
                own_rank=own_rank,
                covered=covered,
                place_options=place_options,
                player_type=player_type,
                truncated=truncated,
                priority=priority,
            )
            if not ok1:
                return False
            pages_now += p1_cnt
            pages_read += p1_cnt
            stored_total += p1_rows
            target_place = None if truncated else resolve_toplist_place_for_rank(own_rank, place_options)
            p2_cnt, p2_rows, page2 = _fetch_page2_if_needed(
                ctx,
                client,
                eff_state,
                today_utc=today_utc,
                eff_now=eff_now,
                target_place=target_place,
                covered=covered,
                player_type=player_type,
                priority=priority,
            )
            if page2 is not None and page2.entries and target_place is not None:
                actual_p2 = resolve_stored_page_place(page2, target_place)
                pages_now += p2_cnt
                pages_read += p2_cnt
                stored_total += p2_rows
                covered.add(actual_p2)
                if actual_p2 != target_place and page2.place_options and target_place > max(page2.place_options):
                    truncated = True
        finally:
            _save_progress()
    return pages_now > 0


def load_rank_watch_inputs_for_ctx(
    ctx: BridgeContext,
    *,
    now_ts: float | None = None,
) -> tuple[list[ToplistSample], list[dict[str, object]] | None, dict[str, object]]:
    """Return `(toplist_samples, merged_own_samples, sync_status)` for `build_ranking_evolution`."""
    status = get_rank_watch_status(ctx)
    if ctx.db is None:
        return list_mem_samples(ctx), None, status
    try:
        top_rows = ctx.db.get_toplist_watch_samples(point_type="1", window_days=15, now_ts=now_ts)
    except BRIDGE_RUNTIME_ERRORS:
        top_rows = []
    try:
        own_win = ctx.db.get_rank_watch_own_window(window_days=15, now_ts=now_ts)
    except BRIDGE_RUNTIME_ERRORS:
        own_win = []
    merged_own: list[dict[str, object]] | None = None
    if own_win or ctx.rank_samples:
        by_ts: dict[float, dict[str, object]] = {}
        for row in (*own_win, *ctx.rank_samples):
            if isinstance(row, Mapping):
                ts_v = safe_api_float(row.get("ts"), 0.0)
                if ts_v > 0.0:
                    by_ts[ts_v] = dict(row)
        merged_own = [by_ts[k] for k in sorted(by_ts)] if by_ts else None
    return top_rows, merged_own, status


def load_rank_daily_history_for_ctx(
    ctx: BridgeContext,
    *,
    universe_id: int | None = None,
) -> list[dict[str, object]]:
    """Load full UTC-daily rank history from DB, falling back to `ctx.rank_samples` rollup."""
    if ctx.db is not None:
        try:
            rows = ctx.db.get_rank_history_daily(universe_id=universe_id)
        except BRIDGE_RUNTIME_ERRORS:
            rows = []
        if rows:
            return rows
    return rollup_rank_samples_daily(ctx.rank_samples, universe_id=universe_id)


__all__ = [
    "DAILY_RETRY_COOLDOWN_SECONDS",
    "MAX_DAILY_SYNC_ATTEMPTS",
    "META_RANK_WATCH_COVERAGE",
    "META_RANK_WATCH_STATUS",
    "check_toplist_read_guards",
    "get_rank_watch_cache_sig",
    "get_rank_watch_status",
    "is_rank_watch_sync_due",
    "load_rank_daily_history_for_ctx",
    "load_rank_watch_inputs_for_ctx",
    "store_parsed_toplist_page",
    "sync_rank_watch_if_due",
]
