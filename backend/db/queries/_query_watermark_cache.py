"""Shared SQL watermark helpers and thread-safe table-scoped query caches."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import math
import threading
from typing import TypeVar

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import InstrumentedAttribute, Session

_T = TypeVar("_T")

TableWatermark = tuple[int, int, int | str, float | str]
_WM_SCOPE: ContextVar[dict[tuple[object, int, int], TableWatermark] | None] = ContextVar(
    "_si_db_watermark_scope", default=None
)


@contextmanager
def db_watermark_cache_scope() -> Iterator[None]:
    """Reuse table watermark endpoint queries within one read-only summary aggregation."""
    if _WM_SCOPE.get() is not None:
        yield
        return
    cache: dict[tuple[object, int, int], TableWatermark] = {}
    token = _WM_SCOPE.set(cache)
    try:
        yield
    finally:
        _WM_SCOPE.reset(token)


def session_bind_key(session: Session) -> object:
    """Return a stable cache key identifying the database bound to `session`."""
    try:
        bind = session.get_bind()
    except SQLAlchemyError:
        return id(session)
    url_str = str(getattr(bind, "url", "") or "")
    if url_str and ":memory:" not in url_str:
        return url_str
    return id(bind)


def _wm_ts_ms(raw: object) -> int | str:
    if raw is None:
        return 0
    try:
        val = float(raw)  # type: ignore[arg-type]
    except (ValueError, TypeError, OverflowError):
        return str(raw)
    if math.isfinite(val):
        return int(round(val * 1000.0))
    return "nan" if math.isnan(val) else ("+inf" if val > 0.0 else "-inf")


def _wm_ts_val(raw: object) -> float | str:
    if raw is None:
        return 0.0
    try:
        val = float(raw)  # type: ignore[arg-type]
    except (ValueError, TypeError, OverflowError):
        return str(raw)
    if math.isfinite(val):
        return val
    return "nan" if math.isnan(val) else ("+inf" if val > 0.0 else "-inf")


def query_table_watermark(
    session: Session,
    id_col: InstrumentedAttribute[int],
    ts_col: InstrumentedAttribute[float],
) -> TableWatermark:
    """Return `(min_id, max_id, min_ts_ms, max_ts)` via O(1) primary-key endpoint seeks."""
    scope = _WM_SCOPE.get()
    skey = (session_bind_key(session), id(id_col), id(ts_col)) if scope is not None else None
    if scope is not None and skey is not None and (hit := scope.get(skey)) is not None:
        return hit
    row = session.execute(
        select(
            func.coalesce(select(id_col).order_by(id_col.asc()).limit(1).scalar_subquery(), 0),
            func.coalesce(select(id_col).order_by(id_col.desc()).limit(1).scalar_subquery(), 0),
            func.coalesce(select(ts_col).order_by(id_col.asc()).limit(1).scalar_subquery(), 0.0),
            func.coalesce(select(ts_col).order_by(id_col.desc()).limit(1).scalar_subquery(), 0.0),
        )
    ).one()
    wm: TableWatermark = (
        int(row[0] or 0),
        int(row[1] or 0),
        _wm_ts_ms(row[2]),
        _wm_ts_val(row[3]),
    )
    if scope is not None and skey is not None:
        scope[skey] = wm
    return wm


class WatermarkedValueCache:
    """Thread-safe per-database single-slot cache keyed by table watermark and optional floor timestamp."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[object, tuple[TableWatermark, float, object]] = {}

    def get(
        self,
        bind_key: object,
        watermark: TableWatermark,
        *,
        required_floor_ts: float = 0.0,
    ) -> object | None:
        """Return cached value when `watermark` matches and cached window covers `required_floor_ts`."""
        with self._lock:
            hit = self._entries.get(bind_key)
        if hit is None:
            return None
        c_wm, c_floor, c_val = hit
        if c_wm == watermark and c_floor <= float(required_floor_ts):
            return c_val
        return None

    def get_incremental(
        self,
        bind_key: object,
        watermark: TableWatermark,
        *,
        required_floor_ts: float = 0.0,
    ) -> tuple[TableWatermark, float, object] | None:
        """Return `(cached_wm, cached_floor, cached_val)` when only `max_id` grew on an append-only table."""
        with self._lock:
            hit = self._entries.get(bind_key)
        if hit is None:
            return None
        c_wm, c_floor, c_val = hit
        if (
            c_wm[0] > 0
            and c_wm[0] == watermark[0]
            and c_wm[2] == watermark[2]
            and c_wm[1] > 0
            and watermark[1] > c_wm[1]
            and c_floor <= float(required_floor_ts)
        ):
            return c_wm, c_floor, c_val
        return None

    def put(
        self,
        bind_key: object,
        watermark: TableWatermark,
        val: object,
        *,
        floor_ts: float = 0.0,
    ) -> None:
        """Store `val` under `(bind_key, watermark, floor_ts)`."""
        with self._lock:
            self._entries[bind_key] = (watermark, float(floor_ts), val)

    def clear(self) -> None:
        """Drop all cached entries (for test isolation)."""
        with self._lock:
            self._entries.clear()


def cached_table_call(
    cache: WatermarkedValueCache,
    session: Session,
    id_col: InstrumentedAttribute[int],
    ts_col: InstrumentedAttribute[float],
    loader: Callable[[], _T],
    *,
    required_floor_ts: float = 0.0,
) -> _T:
    """Return cached result for `(session, table_watermark)` or compute via `loader()`."""
    bkey = session_bind_key(session)
    wm = query_table_watermark(session, id_col, ts_col)
    if (hit := cache.get(bkey, wm, required_floor_ts=required_floor_ts)) is not None:
        return hit  # type: ignore[return-value]
    val = loader()
    cache.put(bkey, wm, val, floor_ts=required_floor_ts)
    return val


__all__ = [
    "TableWatermark",
    "WatermarkedValueCache",
    "cached_table_call",
    "db_watermark_cache_scope",
    "query_table_watermark",
    "session_bind_key",
]
