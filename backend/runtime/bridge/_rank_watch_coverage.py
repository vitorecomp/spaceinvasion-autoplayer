"""Internal daily page-coverage persistence for `rank_watch` (isolated from manual `toplist_read`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import logging
import threading
from weakref import WeakKeyDictionary

from backend.core.coercion import coerce_optional_int
from backend.core.model import GameState
from backend.core.rank_watch import ToplistSample, utc_day_key
from backend.parsing.toplist import ToplistPage, resolve_toplist_place_for_rank
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_float, safe_api_int
from backend.runtime.bridge._helpers_sig import supports_kwarg
from backend.runtime.bridge._intel_messages import is_real_client_method
from backend.session.client import GameBrowserClient

_LOGGER = logging.getLogger(__name__)
META_RANK_WATCH_STATUS: str = "rank_watch_status"
META_RANK_WATCH_COVERAGE: str = "rank_watch_daily_coverage"
MAX_DAILY_SYNC_ATTEMPTS: int = 3
DAILY_RETRY_COOLDOWN_SECONDS: float = 15.0 * 60.0

_EMPTY_RW_STATUS: dict[str, object] = {
    "day_utc": "",
    "read_ts": 0.0,
    "own_rank": None,
    "pages_read": 0,
    "targets_stored": 0,
    "last_result": "",
}


@dataclass(frozen=True)
class DailyCoverage:
    """Typed daily `rank_watch` coverage state, kept independent from manual `toplist_read`."""

    day_utc: str = ""
    covered_places: tuple[int, ...] = ()
    place_options: tuple[int, ...] = ()
    player_type: str = "1"
    truncated: bool = False
    pages_read: int = 0
    targets_stored: int = 0
    attempts: int = 0
    last_attempt_ts: float = 0.0

    def to_meta(self) -> dict[str, object]:
        """Serialize `DailyCoverage` into a JSON-safe `meta` payload."""
        return {
            "day_utc": self.day_utc,
            "covered_places": list(self.covered_places),
            "place_options": list(self.place_options),
            "player_type": self.player_type,
            "truncated": self.truncated,
            "pages_read": self.pages_read,
            "targets_stored": self.targets_stored,
            "attempts": self.attempts,
            "last_attempt_ts": self.last_attempt_ts,
        }


@dataclass
class _RankWatchRuntime:
    hydrated: bool = False
    status: dict[str, object] = field(default_factory=lambda: dict(_EMPTY_RW_STATUS))
    coverage: DailyCoverage = field(default_factory=DailyCoverage)
    mem_samples: list[ToplistSample] = field(default_factory=list)


_RW_LOCK = threading.Lock()
_RW_BY_CTX: WeakKeyDictionary[BridgeContext, _RankWatchRuntime] = WeakKeyDictionary()


def _rw_rt(ctx: BridgeContext) -> _RankWatchRuntime:
    with _RW_LOCK:
        if (rt := _RW_BY_CTX.get(ctx)) is None:
            rt = _RankWatchRuntime()
            _RW_BY_CTX[ctx] = rt
        return rt


def _clean_place_tuple(raw: object) -> tuple[int, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ()
    out: set[int] = set()
    for item in raw:
        val = coerce_optional_int(item, None)
        if val is not None and val >= 0:
            out.add(int(val))
    return tuple(sorted(out))


def normalize_status(raw: object) -> dict[str, object]:
    """Normalize persisted or cached public `rank_watch_status` dict."""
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


def normalize_coverage(raw: object) -> DailyCoverage:
    """Normalize persisted or cached `DailyCoverage` metadata."""
    if isinstance(raw, DailyCoverage):
        return raw
    if not isinstance(raw, Mapping):
        return DailyCoverage()
    pt = bounded_api_str(raw.get("player_type"), default="1")[:8].strip() or "1"
    return DailyCoverage(
        day_utc=bounded_api_str(raw.get("day_utc"), default="")[:16],
        covered_places=_clean_place_tuple(raw.get("covered_places")),
        place_options=_clean_place_tuple(raw.get("place_options")),
        player_type=pt,
        truncated=bool(raw.get("truncated", False)),
        pages_read=max(0, safe_api_int(raw.get("pages_read"), 0)),
        targets_stored=max(0, safe_api_int(raw.get("targets_stored"), 0)),
        attempts=max(0, safe_api_int(raw.get("attempts"), 0)),
        last_attempt_ts=round(max(0.0, safe_api_float(raw.get("last_attempt_ts"), 0.0)), 3),
    )


def hydrate_rank_watch_state(ctx: BridgeContext) -> tuple[dict[str, object], DailyCoverage]:
    """Return normalized `(status, coverage)` hydrating once from `ctx.db` metadata."""
    rt = _rw_rt(ctx)
    with _RW_LOCK:
        hydrated = rt.hydrated
        cached_st = dict(rt.status)
        cached_cov = rt.coverage
    if hydrated or ctx.db is None:
        return cached_st, cached_cov
    try:
        st_norm = normalize_status(ctx.db.load_meta_json(META_RANK_WATCH_STATUS))
    except BRIDGE_RUNTIME_ERRORS:
        st_norm = normalize_status(cached_st)
    try:
        cov_norm = normalize_coverage(ctx.db.load_meta_json(META_RANK_WATCH_COVERAGE))
    except BRIDGE_RUNTIME_ERRORS:
        cov_norm = cached_cov
    with _RW_LOCK:
        rt.status = dict(st_norm)
        rt.coverage = cov_norm
        rt.hydrated = True
    return dict(st_norm), cov_norm


def get_rank_watch_cache_sig_values(ctx: BridgeContext) -> tuple[object, ...]:
    """Return compact cache signature tuple under `_RW_LOCK`."""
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


def append_mem_samples(ctx: BridgeContext, samples: Sequence[ToplistSample]) -> int:
    """Append in-memory Total toplist samples when DB is absent."""
    if not samples:
        return 0
    rt = _rw_rt(ctx)
    with _RW_LOCK:
        rt.mem_samples.extend(samples)
    return len(samples)


def list_mem_samples(ctx: BridgeContext) -> list[ToplistSample]:
    """Return a shallow copy of in-memory Total toplist samples."""
    rt = _rw_rt(ctx)
    with _RW_LOCK:
        return list(rt.mem_samples)


def save_rank_watch_state(
    ctx: BridgeContext,
    *,
    status: Mapping[str, object],
    coverage: DailyCoverage,
    ts: float,
) -> dict[str, object]:
    """Persist daily `(status, coverage)` in memory and PostgreSQL meta."""
    st_norm = normalize_status(status)
    rt = _rw_rt(ctx)
    with _RW_LOCK:
        rt.status = dict(st_norm)
        rt.coverage = coverage
        rt.hydrated = True
    if ctx.db is not None:
        try:
            ctx.db.save_meta_json(META_RANK_WATCH_STATUS, st_norm, ts=ts)
            ctx.db.save_meta_json(META_RANK_WATCH_COVERAGE, coverage.to_meta(), ts=ts)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to persist rank_watch daily state", exc_info=True)
    ctx.invalidate_dashboard_cache()
    return st_norm


def required_daily_places(
    own_rank: int | None,
    *,
    place_options: Sequence[int] = (),
    truncated: bool = False,
) -> tuple[int, ...]:
    """Return required `page_place` offsets for today's daily Total `rank_watch` crawl."""
    req = [0]
    if not truncated and own_rank is not None and own_rank > 100:
        if place_options:
            target = resolve_toplist_place_for_rank(own_rank, place_options)
            if target is not None and target > 0:
                req.append(int(target))
        else:
            req.append(((int(own_rank) - 1) // 100) * 100)
    return tuple(sorted(set(req)))


def resolve_stored_page_place(page: ToplistPage, fallback_place: int) -> int:
    """Trust `page.place` when explicitly present (including `0` fallback for out-of-range requests)."""
    has_page_zero_rows = bool(page.entries) and page.entries[0].rank <= 100
    if page.place >= 0 and (page.place > 0 or bool(page.place_options) or has_page_zero_rows):
        return int(page.place)
    return max(0, int(fallback_place))


def is_today_coverage_complete(
    cur: Mapping[str, object],
    cov: DailyCoverage,
    *,
    today_utc: str,
    own_rank: int | None,
) -> bool:
    """Return `True` only when today's daily crawl (not manual `toplist_read`) covered all required places."""
    if cov.day_utc == today_utc:
        req = required_daily_places(own_rank, place_options=cov.place_options, truncated=cov.truncated)
        covered = set(cov.covered_places)
        return all(place in covered for place in req)
    if str(cur.get("day_utc") or "") == today_utc:
        req = required_daily_places(own_rank)
        return str(cur.get("last_result") or "").startswith("ok:") and safe_api_int(cur.get("pages_read"), 0) >= len(
            req
        )
    return False


def persist_sync_outcome(
    ctx: BridgeContext,
    *,
    today_utc: str,
    prev_completed_day: str,
    eff_now: float,
    own_rank: int | None,
    covered: set[int],
    place_options: tuple[int, ...],
    player_type: str,
    truncated: bool,
    pages_read: int,
    stored_total: int,
    attempts: int,
) -> None:
    """Update daily coverage & public status, marking `day_utc` complete only when no required place is missing."""
    req = required_daily_places(own_rank, place_options=place_options, truncated=truncated)
    missing = [place for place in req if place not in covered]
    complete = not missing
    cov_out = DailyCoverage(
        day_utc=today_utc,
        covered_places=tuple(sorted(covered)),
        place_options=place_options,
        player_type=player_type,
        truncated=truncated,
        pages_read=pages_read,
        targets_stored=stored_total,
        attempts=attempts,
        last_attempt_ts=eff_now,
    )
    day_val = today_utc if complete else (prev_completed_day if prev_completed_day != today_utc else "")
    last_res = (
        f"ok:{pages_read}p/{stored_total}rows"
        if complete
        else f"partial:{pages_read}p/missing_{','.join(map(str, missing))}"
    )
    save_rank_watch_state(
        ctx,
        status={
            "day_utc": day_val,
            "read_ts": eff_now,
            "own_rank": own_rank,
            "pages_read": pages_read,
            "targets_stored": stored_total,
            "last_result": last_res,
        },
        coverage=cov_out,
        ts=eff_now,
    )


def resolve_own_rank_from_ctx(ctx: BridgeContext, state: GameState | None) -> int | None:
    """Return active account rank from `state` or cached `ctx.rank_samples`."""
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


def open_toplist_page2(
    client: GameBrowserClient,
    target_place: int,
    *,
    point_type: str,
    player_type: str,
    priority: str,
) -> str:
    """Open paginated `internalToplist` page via mocked or Selenium client helper."""
    if not is_real_client_method(client, "open_toplist_page"):
        return ""
    fn = client.open_toplist_page
    if supports_kwarg(fn, "priority"):
        raw = fn(target_place, point_type=point_type, player_type=player_type, priority=priority)
    else:
        raw = fn(target_place)
    return raw if isinstance(raw, str) else ""


def rollup_rank_samples_daily(
    rank_samples: Sequence[object],
    *,
    universe_id: int | None = None,
) -> list[dict[str, object]]:
    """Roll up in-memory `rank_samples` to one latest snapshot per UTC day (oldest first)."""
    f_uid = (
        universe_id if (isinstance(universe_id, int) and not isinstance(universe_id, bool) and universe_id > 0) else 0
    )
    by_day: dict[str, tuple[float, dict[str, object]]] = {}
    for row in rank_samples:
        if not isinstance(row, Mapping):
            continue
        ts_v = safe_api_float(row.get("ts"), 0.0)
        if ts_v <= 0.0 or ts_v > 32_503_680_000.0:
            continue
        r_uid = coerce_optional_int(row.get("universe_id"), None)
        if f_uid > 0 and r_uid is not None and r_uid > 0 and r_uid != f_uid:
            continue
        day = utc_day_key(ts_v)
        prev = by_day.get(day)
        if prev is None or ts_v >= prev[0]:
            by_day[day] = (ts_v, {"day_utc": day, **dict(row)})
    return [by_day[d][1] for d in sorted(by_day)]


__all__ = [
    "DAILY_RETRY_COOLDOWN_SECONDS",
    "DailyCoverage",
    "MAX_DAILY_SYNC_ATTEMPTS",
    "META_RANK_WATCH_COVERAGE",
    "META_RANK_WATCH_STATUS",
    "append_mem_samples",
    "get_rank_watch_cache_sig_values",
    "hydrate_rank_watch_state",
    "is_today_coverage_complete",
    "list_mem_samples",
    "open_toplist_page2",
    "persist_sync_outcome",
    "required_daily_places",
    "resolve_own_rank_from_ctx",
    "resolve_stored_page_place",
    "rollup_rank_samples_daily",
    "save_rank_watch_state",
]
