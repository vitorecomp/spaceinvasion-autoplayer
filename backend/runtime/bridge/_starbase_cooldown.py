"""In-memory per-context 2-hour cooldown cache for Starbase gather `STATION` dispatches."""

from __future__ import annotations

import threading
import time
from weakref import WeakKeyDictionary

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.runtime.bridge._context import BridgeContext
from backend.session.executor import ExecutionResult

_SB_GATHER_LOCK = threading.Lock()
_SB_GATHER_COOLDOWNS_BY_CTX: WeakKeyDictionary[BridgeContext, dict[int, float]] = WeakKeyDictionary()


def record_starbase_station_cooldown(ctx: BridgeContext, planet_id: int, ts: float | None = None) -> None:
    """Record a 2-hour per-colony cooldown for an executed Starbase gather `STATION` flight."""
    pid = coerce_int(planet_id, 0)
    if pid <= 0:
        return
    now = coerce_finite_float(ts, 0.0) if ts is not None else time.time()
    if now <= 0.0:
        now = time.time()
    with _SB_GATHER_LOCK:
        per_ctx = _SB_GATHER_COOLDOWNS_BY_CTX.get(ctx)
        if per_ctx is None:
            per_ctx = {}
            _SB_GATHER_COOLDOWNS_BY_CTX[ctx] = per_ctx
        if now > per_ctx.get(pid, 0.0):
            per_ctx[pid] = now


def record_starbase_gather_cooldown_if_executed(ctx: BridgeContext, res: ExecutionResult, *, dry_run: bool) -> None:
    """Record gather cooldown when `res` is a live executed Starbase gather `STATION` action."""
    if not res.executed or dry_run or res.action.kind != "STATION":
        return
    if not str(res.action.reason or "").startswith("Starbase program:"):
        return
    sb_pid = coerce_int(res.action.planet_id, 0)
    if sb_pid > 0:
        record_starbase_station_cooldown(ctx, sb_pid)


def get_starbase_station_cooldowns(ctx: BridgeContext) -> dict[int, float]:
    """Return latest Starbase gather `STATION` timestamps recorded in memory for `ctx`."""
    with _SB_GATHER_LOCK:
        per_ctx = _SB_GATHER_COOLDOWNS_BY_CTX.get(ctx)
        return dict(per_ctx) if per_ctx is not None else {}
