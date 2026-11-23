"""Persisted `internalStatistics` ("My Statistics", overall sheet) bridge helpers."""

from __future__ import annotations

from collections.abc import Mapping
import time

from backend.parsing.statistics import (
    extract_game_statistics_counters,
    normalize_game_statistics_record,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float


def get_game_statistics(ctx: BridgeContext) -> dict[str, object] | None:
    """Return the latest persisted `internalStatistics` snapshot, or `None` before first read."""
    if ctx.db is not None:
        stored = ctx.db.get_game_statistics()
        return dict(stored) if isinstance(stored, Mapping) else None
    return dict(ctx.game_statistics_mem) if isinstance(ctx.game_statistics_mem, Mapping) else None


def record_game_statistics(
    ctx: BridgeContext,
    stats: Mapping[str, object],
    *,
    ts: float | None = None,
) -> dict[str, object] | None:
    """Persist a parsed `internalStatistics` snapshot with its `read_ts` to `meta` or memory."""
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    if ctx.db is not None:
        saved = ctx.db.record_game_statistics(stats, ts=eff_now)
        ctx.game_statistics_mem = dict(saved) if isinstance(saved, Mapping) else None
        return dict(saved) if isinstance(saved, Mapping) else None
    normalized = normalize_game_statistics_record(stats, read_ts=eff_now)
    ctx.game_statistics_mem = dict(normalized) if isinstance(normalized, Mapping) else None
    return dict(normalized) if isinstance(normalized, Mapping) else None


def get_game_stats_for_plan_eval(ctx: BridgeContext) -> dict[str, int | float] | None:
    """Return integer counters (plus `read_ts`) for `plan_eval_samples.empire_json['game_stats']`."""
    return extract_game_statistics_counters(get_game_statistics(ctx))


class _LedgerGameStatsMixin:
    """Delegation mixin keeping `LedgerTelemetryService` well under 400 LOC."""

    _ctx: BridgeContext

    def get_game_statistics_locked(self) -> dict[str, object] | None:
        return get_game_statistics(self._ctx)

    def record_game_statistics_locked(
        self, stats: Mapping[str, object], *, ts: float | None = None
    ) -> dict[str, object] | None:
        return record_game_statistics(self._ctx, stats, ts=ts)


__all__ = [
    "_LedgerGameStatsMixin",
    "get_game_statistics",
    "get_game_stats_for_plan_eval",
    "record_game_statistics",
]
