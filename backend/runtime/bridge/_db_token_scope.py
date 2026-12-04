"""Request-scoped PostgreSQL snapshot-XID caching, external XID reconciliation, and meta key scopes."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import threading
from typing import Protocol, runtime_checkable
from weakref import WeakKeyDictionary

from backend.db.store import DatabaseStore

XidSnapshotState = tuple[int, int, frozenset[int]]

NON_TELEMETRY_META_KEYS: frozenset[str] = frozenset(
    {
        "advent_calendar_state",
        "bridge_runtime_state",
        "christmas_event_state",
        "config_hand_set_seed_keys",
        "custom_planet_names",
        "economy_focus_loan_waits",
        "economy_focus_growth_progress",
        "gold_shop_state",
        "hub_truth_hold",
        "hub_truth_weight_history",
        "latest_game_state",
        "lock_hold_stats",
        "program_phase_latched",
        "runtime_stats",
        "universe_research_records",
        "urplasma_status",
    }
)

NON_CACHE_META_KEYS: frozenset[str] = frozenset(
    {
        "bridge_runtime_state",
        "latest_game_state",
        "lock_hold_stats",
        "runtime_stats",
    }
)

RAID_TARGET_META_KEYS: frozenset[str] = frozenset(
    {
        "colony_refusal_state",
        "discarded_colony_coords",
        "event_planets_state",
        "galaxy_debris_amounts",
        "space_pass_status",
        "universe_status",
    }
)


@dataclass
class XidTrackState:
    """Mutable per-domain XID watermark and non-domain own-XID filter state."""

    last_xid: int | None = None
    external_bumps: int = 0
    own_xids: set[int] | None = None
    accounted_xids: set[int] | None = None

    def ensure_sets(self) -> tuple[set[int], set[int]]:
        if self.own_xids is None:
            self.own_xids = set()
        if self.accounted_xids is None:
            self.accounted_xids = set()
        return self.own_xids, self.accounted_xids


def record_own_xid(track: XidTrackState, xid: int | None) -> None:
    """Record a local transaction's `xid8` so cross-process checks ignore same-process non-domain writes."""
    if xid is None:
        return
    own, _acc = track.ensure_sets()
    if len(own) >= 256:
        own.discard(min(own))
    own.add(xid)


def reconcile_external_xids(track: XidTrackState, xid_state: XidSnapshotState) -> int:
    """Advance external-bump counter on `track` when cross-process transactions appear in `xid_state`."""
    cur_xmin, cur_xmax, cur_xips = xid_state
    own, accounted = track.ensure_sets()
    last = track.last_xid
    if last is None:
        track.last_xid = cur_xmin
        accounted.clear()
        if cur_xmax - cur_xmin <= 4096:
            accounted.update(x for x in range(cur_xmin, cur_xmax) if x not in cur_xips)
        else:
            track.last_xid = cur_xmax
    elif cur_xmax - last > 4096:
        track.external_bumps += 1
        track.last_xid = cur_xmin
        accounted.clear()
        if cur_xmax - cur_xmin <= 4096:
            accounted.update(x for x in range(cur_xmin, cur_xmax) if x not in cur_xips)
    else:
        unseen = [x for x in range(last, cur_xmax) if x not in cur_xips and x not in own and x not in accounted]
        if unseen:
            track.external_bumps += 1
            accounted.update(unseen)
        if cur_xmin > last:
            track.last_xid = cur_xmin
    cutoff = track.last_xid
    if cutoff is not None:
        if accounted:
            track.accounted_xids = {x for x in accounted if x >= cutoff}
        if own:
            track.own_xids = {x for x in own if x >= cutoff}
    return int(track.external_bumps)


@runtime_checkable
class _HasRaidTokenProto(Protocol):
    def raid_targets_change_token(self) -> tuple[int, int, int]: ...


@runtime_checkable
class _HasMetaTokenProto(Protocol):
    def meta_change_token(self) -> tuple[int, int, int]: ...


@runtime_checkable
class _HasChangeTokenProto(Protocol):
    def change_token(self) -> tuple[int, int, int]: ...


@runtime_checkable
class _HasDbMetaProto(Protocol):
    def load_meta_json(self, key: str) -> object: ...


@runtime_checkable
class _HasCtxDbProto(Protocol):
    db: object | None


_XID_CACHE: ContextVar[dict[int, XidSnapshotState] | None] = ContextVar("_si_db_xid_cache", default=None)


@contextmanager
def db_snapshot_xid_cache_scope() -> Iterator[None]:
    """Reuse `pg_current_snapshot()` within one HTTP read cycle (invalidated immediately on local writes)."""
    existing = _XID_CACHE.get()
    if existing is not None:
        yield
        return
    cache: dict[int, XidSnapshotState] = {}
    token = _XID_CACHE.set(cache)
    try:
        yield
    finally:
        _XID_CACHE.reset(token)


def cached_snapshot_xid_state(store: DatabaseStore) -> XidSnapshotState:
    """Return `store.snapshot_xid_state()`, reusing the request-local reading inside active scope."""
    cache = _XID_CACHE.get()
    if cache is None:
        return store.snapshot_xid_state()
    sid = id(store)
    hit = cache.get(sid)
    if hit is not None:
        return hit
    val = store.snapshot_xid_state()
    cache[sid] = val
    return val


def invalidate_cached_snapshot_xid(store: DatabaseStore | None = None) -> None:
    """Clear request-scoped XID cache entries on any local DB write."""
    cache = _XID_CACHE.get()
    if cache is None:
        return
    if store is None:
        cache.clear()
    else:
        cache.pop(id(store), None)


def _to_token3(raw: object) -> tuple[int, int, int] | None:
    if isinstance(raw, tuple) and len(raw) == 3:
        return (int(raw[0]), int(raw[1]), int(raw[2]))
    return None


def read_raid_targets_change_token(db: object) -> tuple[int, int, int] | None:
    """Read `db.raid_targets_change_token()` if supported, falling back to `change_token()`."""
    if isinstance(db, _HasRaidTokenProto):
        if (tok := _to_token3(db.raid_targets_change_token())) is not None:
            return tok
    if isinstance(db, _HasChangeTokenProto):
        return _to_token3(db.change_token())
    return None


def read_meta_change_token(db: object) -> tuple[int, int, int] | None:
    """Read `db.meta_change_token()` if supported, falling back to `change_token()`."""
    if isinstance(db, _HasMetaTokenProto):
        if (tok := _to_token3(db.meta_change_token())) is not None:
            return tok
    if isinstance(db, _HasChangeTokenProto):
        return _to_token3(db.change_token())
    return None


_META_CACHE_LOCK = threading.Lock()
_META_CACHE_BY_CTX: WeakKeyDictionary[object, dict[str, tuple[tuple[int, int, int], object]]] = WeakKeyDictionary()


def load_meta_json_cached(ctx: object, key: str) -> object:
    """Load `ctx.db.load_meta_json(key)` cached against `meta_change_token()` to skip duplicate SQL."""
    db = ctx.db if isinstance(ctx, _HasCtxDbProto) else None
    if db is None or not isinstance(db, _HasDbMetaProto):
        return None
    tok = read_meta_change_token(db)
    if tok is not None:
        with _META_CACHE_LOCK:
            per_ctx = _META_CACHE_BY_CTX.get(ctx)
            hit = per_ctx.get(key) if per_ctx is not None else None
        if hit is not None and hit[0] == tok:
            val = hit[1]
            return dict(val) if isinstance(val, Mapping) else val
    loaded = db.load_meta_json(key)
    post_tok = read_meta_change_token(db) or tok
    if post_tok is not None:
        stored: object = dict(loaded) if isinstance(loaded, Mapping) else loaded
        with _META_CACHE_LOCK:
            per_ctx = _META_CACHE_BY_CTX.get(ctx)
            if per_ctx is None:
                per_ctx = {}
                _META_CACHE_BY_CTX[ctx] = per_ctx
            per_ctx[key] = (post_tok, stored)
    return loaded


__all__ = [
    "NON_CACHE_META_KEYS",
    "NON_TELEMETRY_META_KEYS",
    "RAID_TARGET_META_KEYS",
    "XidSnapshotState",
    "XidTrackState",
    "cached_snapshot_xid_state",
    "db_snapshot_xid_cache_scope",
    "invalidate_cached_snapshot_xid",
    "load_meta_json_cached",
    "read_meta_change_token",
    "read_raid_targets_change_token",
    "reconcile_external_xids",
    "record_own_xid",
]
