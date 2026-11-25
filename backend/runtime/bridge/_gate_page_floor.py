"""DB `plan_eval_samples` reconciliation floor for cross-boot `pages_since_previous_gate`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging

from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, SERVER_BOOT_ID, safe_api_float, safe_api_int

_LOGGER = logging.getLogger(__name__)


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


__all__ = ["compute_prior_boots_pages_from_samples", "query_prior_boots_pages_db"]
