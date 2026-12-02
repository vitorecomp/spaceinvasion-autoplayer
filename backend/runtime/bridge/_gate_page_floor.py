"""DB `plan_eval_samples` reconciliation floor for cross-boot `pages_since_previous_gate`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import logging
import threading
import time
from weakref import WeakKeyDictionary

from backend.core.page_purpose import total_galaxy_views
from backend.core.quiet_hours import is_quiet_hours_utc
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, SERVER_BOOT_ID, safe_api_float, safe_api_int

_EVENT_GATE_CLEARED: str = "gate_cleared"

_LOGGER = logging.getLogger(__name__)


@dataclass
class _GalaxyViewsGateState:
    base: int = 0
    gate_ts: float = 0.0
    baseline: int = 0


_GALAXY_LOCK = threading.Lock()
_GALAXY_BY_CTX: WeakKeyDictionary[BridgeContext, _GalaxyViewsGateState] = WeakKeyDictionary()


def _galaxy_rt(ctx: BridgeContext) -> _GalaxyViewsGateState:
    with _GALAXY_LOCK:
        rt = _GALAXY_BY_CTX.get(ctx)
        if rt is None:
            rt = _GalaxyViewsGateState(baseline=max(0, int(total_galaxy_views())))
            _GALAXY_BY_CTX[ctx] = rt
        return rt


def _extract_sample_boot_and_pages(row: Mapping[str, object]) -> tuple[float, str, int] | None:
    ts = safe_api_float(row.get("ts"), 0.0)
    if ts <= 0.0:
        return None
    empire = row.get("empire")
    if not isinstance(empire, Mapping):
        return None
    rt_blk = empire.get("runtime")
    boot_id = str(rt_blk.get("boot_id") or "").strip() if isinstance(rt_blk, Mapping) else ""
    if not boot_id:
        return None
    pages_blk = empire.get("pages")
    if not isinstance(pages_blk, Mapping):
        return None
    tot = safe_api_int(pages_blk.get("total"), -1)
    if tot < 0:
        by_p = pages_blk.get("by_purpose")
        if isinstance(by_p, Mapping):
            tot = sum(max(0, safe_api_int(v, 0)) for v in by_p.values())
        else:
            return None
    return (ts, boot_id, max(0, tot))


def compute_prior_boots_pages_from_samples(
    samples: Sequence[Mapping[str, object]],
    *,
    prev_cleared_ts: float,
    exclude_boot_id: str = "",
) -> int:
    """Sum page views from prior process boots in `plan_eval_samples` after `prev_cleared_ts`."""
    if prev_cleared_ts <= 0.0:
        return 0
    before_max: dict[str, int] = {}
    after_max: dict[str, int] = {}
    for row in samples:
        if not isinstance(row, Mapping):
            continue
        parsed = _extract_sample_boot_and_pages(row)
        if parsed is None:
            continue
        ts, boot_id, tot = parsed
        if exclude_boot_id and boot_id == exclude_boot_id:
            continue
        if ts <= prev_cleared_ts:
            before_max[boot_id] = max(before_max.get(boot_id, 0), tot)
        else:
            after_max[boot_id] = max(after_max.get(boot_id, 0), tot)
    total = 0
    for bid, hi in after_max.items():
        total += max(0, hi - before_max.get(bid, 0))
    return total


def query_prior_boots_pages_db(ctx: BridgeContext, *, prev_cleared_ts: float) -> int:
    """Query `plan_eval_samples` since `prev_cleared_ts` for prior boots' cumulative page views."""
    if ctx.db is None or prev_cleared_ts <= 0.0:
        return 0
    try:
        samples = ctx.db.get_plan_eval_samples(since_ts=max(0.0, prev_cleared_ts - 3600.0), limit=5000)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to query plan_eval_samples for gate page floor", exc_info=True)
        return 0
    return compute_prior_boots_pages_from_samples(
        samples,
        prev_cleared_ts=prev_cleared_ts,
        exclude_boot_id=SERVER_BOOT_ID,
    )


def query_galaxy_views_since_db(ctx: BridgeContext, *, prev_cleared_ts: float) -> int:
    """Count `galaxy_scan_history` rows recorded strictly after `prev_cleared_ts`."""
    if ctx.db is None:
        return 0
    try:
        return max(0, safe_api_int(ctx.db.count_galaxy_scans_since(since_ts=max(0.0, float(prev_cleared_ts))), 0))
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to query galaxy_scan_history count since gate", exc_info=True)
        return 0


def arm_galaxy_views_since_gate(ctx: BridgeContext, *, cleared_ts: float | None = None) -> None:
    """Reset the persisted galaxy-views-since-gate counter when an anti-bot gate is cleared."""
    rt = _galaxy_rt(ctx)
    cur_total = max(0, int(total_galaxy_views()))
    eff_cleared = round(max(0.0, safe_api_float(cleared_ts, 0.0)), 3) if cleared_ts is not None else 0.0
    with _GALAXY_LOCK:
        rt.base = 0
        rt.gate_ts = eff_cleared
        rt.baseline = cur_total


def compute_galaxy_views_since_gate(
    ctx: BridgeContext,
    *,
    prev_cleared_ts: float,
    allow_unbounded: bool = False,
    mem_only: bool = False,
) -> int | None:
    """Return total galaxy views since `prev_cleared_ts`, reconciled with `galaxy_scan_history`."""
    if prev_cleared_ts <= 0.0 and not allow_unbounded:
        return None
    rt = _galaxy_rt(ctx)
    cur_total = max(0, int(total_galaxy_views()))
    with _GALAXY_LOCK:
        gate_ts = float(rt.gate_ts)
        same_gate = prev_cleared_ts <= 0.0 or gate_ts <= 0.0 or abs(gate_ts - prev_cleared_ts) <= 2.0
        cur_delta = max(0, cur_total - rt.baseline)
        persisted_total = max(0, int(rt.base + cur_delta)) if same_gate else cur_delta
    if mem_only:
        return persisted_total
    db_floor = query_galaxy_views_since_db(ctx, prev_cleared_ts=max(0.0, float(prev_cleared_ts)))
    return max(persisted_total, db_floor)


def serialize_galaxy_views_since_gate(ctx: BridgeContext) -> dict[str, object]:
    """Serialize persisted galaxy-view counter fields for `runtime_state`."""
    rt = _galaxy_rt(ctx)
    cur_total = max(0, int(total_galaxy_views()))
    with _GALAXY_LOCK:
        delta = max(0, cur_total - rt.baseline)
        views_since = max(0, int(rt.base + delta))
        gate_ts = round(max(0.0, float(rt.gate_ts)), 3)
    if gate_ts > 0.0:
        views_since = max(views_since, query_galaxy_views_since_db(ctx, prev_cleared_ts=gate_ts))
    return {
        "galaxy_views_since_gate": views_since,
        "galaxy_views_since_gate_ts": gate_ts,
    }


def hydrate_galaxy_views_since_gate(ctx: BridgeContext, rt_data: Mapping[str, object]) -> None:
    """Restore persisted galaxy-view counter across restarts, reconciling against DB scans."""
    rt = _galaxy_rt(ctx)
    views_since = max(0, safe_api_int(rt_data.get("galaxy_views_since_gate"), 0))
    last_cleared_ts = round(max(0.0, safe_api_float(rt_data.get("last_gate_cleared_ts"), 0.0)), 3)
    gate_ts = round(max(0.0, safe_api_float(rt_data.get("galaxy_views_since_gate_ts"), 0.0)), 3)
    if gate_ts <= 0.0 and last_cleared_ts > 0.0:
        gate_ts = last_cleared_ts
    elif last_cleared_ts > 0.0 and last_cleared_ts > gate_ts + 2.0:
        views_since = 0
        gate_ts = last_cleared_ts
    if gate_ts > 0.0:
        views_since = max(views_since, query_galaxy_views_since_db(ctx, prev_cleared_ts=gate_ts))
    cur_total = max(0, int(total_galaxy_views()))
    with _GALAXY_LOCK:
        rt.base = views_since
        rt.gate_ts = gate_ts
        rt.baseline = cur_total


def is_quiet_hours_optional_galaxy_hit_blocked(
    ctx: BridgeContext,
    *,
    prev_cleared_ts: float = 0.0,
    now_ts: float | None = None,
) -> tuple[bool, str]:
    """Block optional galaxy hits (sweeps, recycle preflights) inside quiet hours once budget is reached."""
    if bool(ctx.strategy_config.full_boost_enabled):
        return False, ""
    eff_now = float(now_ts) if now_ts is not None else time.time()
    if not is_quiet_hours_utc(ctx.strategy_config.operator_quiet_hours_utc, now_ts=eff_now):
        return False, ""
    budget = max(0, min(2000, safe_api_int(ctx.strategy_config.quiet_hours_galaxy_hit_budget, 300)))
    views = int(compute_galaxy_views_since_gate(ctx, prev_cleared_ts=prev_cleared_ts, allow_unbounded=True) or 0)
    if views >= budget:
        return (
            True,
            f"Aborted: quiet-hours galaxy budget guard ({views} galaxy hits since last gate >= budget {budget}).",
        )
    return False, ""


def resolve_galaxy_views_since_gate(
    ctx: BridgeContext,
    *,
    last_cleared_ts: float = 0.0,
    mem_only: bool = False,
) -> int:
    """Return total galaxy views since the last cleared anti-bot gate (falling back to DB `gate_cleared`)."""
    eff_cleared = max(0.0, safe_api_float(last_cleared_ts, 0.0))
    if eff_cleared <= 0.0 and not mem_only and ctx.db is not None:
        try:
            prev_ev = ctx.db.get_latest_runtime_event(kinds=(_EVENT_GATE_CLEARED,))
            if isinstance(prev_ev, Mapping):
                eff_cleared = max(0.0, safe_api_float(prev_ev.get("ts"), 0.0))
        except BRIDGE_RUNTIME_ERRORS:
            eff_cleared = 0.0
    return int(
        compute_galaxy_views_since_gate(ctx, prev_cleared_ts=eff_cleared, allow_unbounded=True, mem_only=mem_only) or 0
    )


def parse_optional_gate_count(raw: object) -> int | None:
    """Parse an optional non-negative integer gate counter from persisted details JSON."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return max(0, safe_api_int(raw, 0))
    return None


__all__ = [
    "arm_galaxy_views_since_gate",
    "compute_galaxy_views_since_gate",
    "compute_prior_boots_pages_from_samples",
    "hydrate_galaxy_views_since_gate",
    "is_quiet_hours_optional_galaxy_hit_blocked",
    "parse_optional_gate_count",
    "query_galaxy_views_since_db",
    "query_prior_boots_pages_db",
    "resolve_galaxy_views_since_gate",
    "serialize_galaxy_views_since_gate",
]
