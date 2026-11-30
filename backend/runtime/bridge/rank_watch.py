"""Guarded UTC-daily `internalToplist` crawler (`rank_watch`) and ranking payload loader."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import logging
import threading
import time
from weakref import WeakKeyDictionary

from selenium.webdriver.common.by import By

from backend.core.coercion import coerce_optional_int
from backend.core.hostile_alerts import is_attack_alert_active
from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.model import GameState
from backend.core.page_purpose import RANK_PAGE_KIND, page_purpose
from backend.core.quiet_hours import is_quiet_hours_utc
from backend.core.rank_watch import RANK_WATCH_PAGE_PURPOSE, ToplistSample, utc_day_key
from backend.parsing.toplist import ToplistPage, parse_toplist_html, resolve_toplist_place_for_rank
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gate_probation import get_ctx_gate_probation_status, merge_ctx_hostile_state
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_float, safe_api_int
from backend.runtime.bridge._helpers_sig import call_with_optional_priority, supports_kwarg
from backend.runtime.bridge._hostile_lifecycle import get_carried_hostile_alerts
from backend.runtime.bridge._intel_messages import is_real_client_method
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError

_LOGGER = logging.getLogger(__name__)
META_RANK_WATCH_STATUS: str = "rank_watch_status"
_EMPTY_RW_STATUS: dict[str, object] = {
    "day_utc": "",
    "read_ts": 0.0,
    "own_rank": None,
    "pages_read": 0,
    "targets_stored": 0,
    "last_result": "",
}


@dataclass
class _RankWatchRuntime:
    hydrated: bool = False
    status: dict[str, object] = field(default_factory=lambda: dict(_EMPTY_RW_STATUS))
    mem_samples: list[ToplistSample] = field(default_factory=list)


_RW_LOCK = threading.Lock()
_RW_BY_CTX: WeakKeyDictionary[BridgeContext, _RankWatchRuntime] = WeakKeyDictionary()


def _rw_rt(ctx: BridgeContext) -> _RankWatchRuntime:
    with _RW_LOCK:
        if (rt := _RW_BY_CTX.get(ctx)) is None:
            rt = _RankWatchRuntime()
            _RW_BY_CTX[ctx] = rt
        return rt


def _normalize_status(raw: object) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        return dict(_EMPTY_RW_STATUS)
    rk = coerce_optional_int(raw.get("own_rank"), None)
    return {
        "day_utc": bounded_api_str(raw.get("day_utc"), default="")[:16],
        "read_ts": round(max(0.0, safe_api_float(raw.get("read_ts"), 0.0)), 3),
        "own_rank": int(rk) if (rk is not None and rk > 0) else None,
        "pages_read": max(0, safe_api_int(raw.get("pages_read"), 0)),
        "targets_stored": max(0, safe_api_int(raw.get("targets_stored"), 0)),
        "last_result": bounded_api_str(raw.get("last_result"), default="")[:200],
    }


def get_rank_watch_status(ctx: BridgeContext) -> dict[str, object]:
    """Return cached or DB-persisted daily `rank_watch_status` summary."""
    rt = _rw_rt(ctx)
    with _RW_LOCK:
        hydrated = rt.hydrated
        cached = dict(rt.status)
    if not hydrated and ctx.db is not None:
        try:
            loaded = ctx.db.load_meta_json(META_RANK_WATCH_STATUS)
            norm = _normalize_status(loaded)
        except BRIDGE_RUNTIME_ERRORS:
            norm = _normalize_status(cached)
        with _RW_LOCK:
            rt.status = dict(norm)
            rt.hydrated = True
        return dict(norm)
    return cached


def get_rank_watch_cache_sig(ctx: BridgeContext) -> tuple[object, ...]:
    """Return an O(1) signature tuple for dashboard `dash_static_cache_key` invalidation."""
    rt = _rw_rt(ctx)
    with _RW_LOCK:
        st = rt.status
        return (
            st.get("day_utc"),
            st.get("read_ts"),
            st.get("pages_read"),
            st.get("targets_stored"),
            len(rt.mem_samples),
        )


def _record_status(ctx: BridgeContext, status: Mapping[str, object], *, ts: float) -> dict[str, object]:
    norm = _normalize_status(status)
    rt = _rw_rt(ctx)
    with _RW_LOCK:
        rt.status = dict(norm)
        rt.hydrated = True
    if ctx.db is not None:
        try:
            ctx.db.save_meta_json(META_RANK_WATCH_STATUS, norm, ts=ts)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to persist %s", META_RANK_WATCH_STATUS, exc_info=True)
    ctx.invalidate_dashboard_cache()
    return norm


def _resolve_own_rank(ctx: BridgeContext, state: GameState | None) -> int | None:
    if state is not None:
        rk = coerce_optional_int(state.account_rank, None)
        if rk is not None and rk > 0:
            return int(rk)
    for row in reversed(ctx.rank_samples):
        if isinstance(row, Mapping):
            rk = coerce_optional_int(row.get("server_rank"), None)
            if rk is not None and rk > 0:
                return int(rk)
    return None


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
    """Return `(eligible, reason, today_utc)` enforcing UTC-day, quiet-hours, probation, and alert guards."""
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    today_utc = utc_day_key(eff_now)
    if priority != "normal":
        return False, "non_normal_priority", today_utc
    allowed, reason, _eff_state = check_toplist_read_guards(ctx, state, now_ts=eff_now)
    if not allowed:
        return False, reason, today_utc
    if is_quiet_hours_utc(ctx.strategy_config.operator_quiet_hours_utc, now_ts=eff_now):
        return False, "quiet_hours", today_utc
    cur = get_rank_watch_status(ctx)
    if str(cur.get("day_utc") or "") == today_utc:
        return False, "already_synced_today_utc", today_utc
    if ctx.db is not None:
        try:
            if ctx.db.get_toplist_latest_day_utc(point_type="1") == today_utc:
                _record_status(ctx, {**cur, "day_utc": today_utc, "last_result": "already_in_db"}, ts=eff_now)
                return False, "already_recorded_today_utc", today_utc
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed querying latest toplist day", exc_info=True)
    return True, "due", today_utc


def _open_page2(
    client: GameBrowserClient,
    target_place: int,
    *,
    point_type: str,
    player_type: str,
    priority: str,
) -> str:
    if not is_real_client_method(client, "open_toplist_page"):
        return ""
    fn = client.open_toplist_page
    if supports_kwarg(fn, "priority"):
        raw = fn(target_place, point_type=point_type, player_type=player_type, priority=priority)
    else:
        raw = fn(target_place)
    return raw if isinstance(raw, str) else ""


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
    page_place = page.place if page.place > 0 else fallback_place
    if ctx.db is not None:
        rows = [{"rank": e.rank, "name": e.name, "alliance": e.alliance, "points": e.points} for e in page.entries]
        return ctx.db.record_toplist_snapshot(rows, day_utc=day_utc, page_place=page_place, point_type=store_pt, ts=ts)
    if store_pt != "1":
        return len(page.entries)
    rt = _rw_rt(ctx)
    samples = [
        ToplistSample(ts=ts, day_utc=day_utc, rank=e.rank, name=e.name, alliance=e.alliance, points=e.points)
        for e in page.entries
    ]
    with _RW_LOCK:
        rt.mem_samples.extend(samples)
    return len(samples)


def sync_rank_watch_if_due(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    state: GameState | None = None,
    *,
    priority: str = "normal",
    now_ts: float | None = None,
) -> bool:
    """Read `internalToplist` (page 1 + own rank page) at most once per UTC day under `rank_watch`."""
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    eligible, _rsn, today_utc = is_rank_watch_sync_due(ctx, state, priority=priority, now_ts=eff_now)
    if not eligible:
        return False
    if client is None or not is_real_client_method(client, "navigate_menu"):
        return False
    if not _menu_has_toplist_link(client):
        return False

    eff_state = merge_ctx_hostile_state(ctx, state, now_ts=eff_now) or state
    own_rank = _resolve_own_rank(ctx, eff_state)
    pages_read = 0
    stored_total = 0
    with page_purpose(RANK_WATCH_PAGE_PURPOSE, rank=RANK_PAGE_KIND):
        try:
            raw_p1 = call_with_optional_priority(client.navigate_menu, "internalToplist", priority=priority)
        except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
            raise
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Daily internalToplist page 1 navigation failed", exc_info=True)
            return False
        html1 = raw_p1 if isinstance(raw_p1, str) else ""
        page1 = parse_toplist_html(html1)
        if not page1.entries:
            return False
        pages_read += 1
        stored_total += store_parsed_toplist_page(
            ctx, page1, day_utc=today_utc, fallback_place=0, point_type="1", ts=eff_now
        )

        target_place = resolve_toplist_place_for_rank(own_rank, page1.place_options)
        if (
            target_place is not None
            and target_place > 0
            and target_place != page1.place
            and ctx.rate_limit_remaining() <= 0.0
            and not has_active_hostile_attack(eff_state, now_ts=eff_now)
        ):
            try:
                html2 = _open_page2(
                    client, target_place, point_type="1", player_type=page1.player_type, priority=priority
                )
            except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
                raise
            except BRIDGE_RUNTIME_ERRORS:
                _LOGGER.debug("Daily internalToplist page %s navigation failed", target_place, exc_info=True)
                html2 = ""
            page2 = parse_toplist_html(html2)
            if page2.entries:
                pages_read += 1
                stored_total += store_parsed_toplist_page(
                    ctx, page2, day_utc=today_utc, fallback_place=target_place, point_type="1", ts=eff_now
                )

    _record_status(
        ctx,
        {
            "day_utc": today_utc,
            "read_ts": eff_now,
            "own_rank": own_rank,
            "pages_read": pages_read,
            "targets_stored": stored_total,
            "last_result": f"ok:{pages_read}p/{stored_total}rows",
        },
        ts=eff_now,
    )
    return True


def load_rank_watch_inputs_for_ctx(
    ctx: BridgeContext,
    *,
    now_ts: float | None = None,
) -> tuple[list[ToplistSample], list[dict[str, object]] | None, dict[str, object]]:
    """Return `(toplist_samples, merged_own_samples, sync_status)` for `build_ranking_evolution`."""
    status = get_rank_watch_status(ctx)
    if ctx.db is None:
        rt = _rw_rt(ctx)
        with _RW_LOCK:
            samples = list(rt.mem_samples)
        return samples, None, status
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


__all__ = [
    "META_RANK_WATCH_STATUS",
    "check_toplist_read_guards",
    "get_rank_watch_cache_sig",
    "get_rank_watch_status",
    "is_rank_watch_sync_due",
    "load_rank_watch_inputs_for_ctx",
    "store_parsed_toplist_page",
    "sync_rank_watch_if_due",
]
