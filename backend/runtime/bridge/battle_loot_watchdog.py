"""Zero-booked-loot battle watchdog emitting one deduped bell notification per 6h regression window."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import time

from backend.core.battle_loot_fallback import (
    WATCHDOG_DEDUPE_SECONDS,
    WATCHDOG_MIN_ZERO_LOOT_WINS,
    WATCHDOG_WINDOW_SECONDS,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float

_LOGGER = logging.getLogger(__name__)
BATTLE_LOOT_WATCHDOG_META_KEY: str = "battle_loot_watchdog"


def _load_watchdog_state(ctx: BridgeContext) -> float:
    if ctx.db is None:
        return 0.0
    try:
        raw = ctx.db.load_meta_json(BATTLE_LOOT_WATCHDOG_META_KEY)
        if isinstance(raw, Mapping):
            return max(0.0, safe_api_float(raw.get("last_notified_at"), 0.0))
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed loading battle_loot_watchdog state", exc_info=True)
    return 0.0


def _save_watchdog_state(ctx: BridgeContext, *, last_notified_at: float, now_ts: float) -> None:
    if ctx.db is None:
        return
    try:
        ctx.db.save_meta_json(
            BATTLE_LOOT_WATCHDOG_META_KEY,
            {"last_notified_at": round(float(last_notified_at), 3)},
            ts=float(now_ts),
        )
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed saving battle_loot_watchdog state", exc_info=True)


def check_battle_loot_watchdog(
    ctx: BridgeContext,
    *,
    now_ts: float | None = None,
    window_seconds: float = WATCHDOG_WINDOW_SECONDS,
    min_zero_loot_wins: int = WATCHDOG_MIN_ZERO_LOOT_WINS,
    dedupe_seconds: float = WATCHDOG_DEDUPE_SECONDS,
) -> bool:
    """Emit one warning bell notification when >= 3 won battle reports inside 6h lack booked 4-resource loot."""
    if ctx.db is None:
        return False
    eff_now = time.time() if now_ts is None else float(now_ts)
    eff_win = max(60.0, float(window_seconds))
    since_ts = max(0.0, eff_now - eff_win)
    count, est_speq, sample_ids, _newest = ctx.db.get_recent_missing_detail_battle_wins(
        since_ts=since_ts,
        now_ts=eff_now,
    )
    if count < max(1, int(min_zero_loot_wins)):
        return False

    eff_dedupe = max(60.0, float(dedupe_seconds))
    last_notified = _load_watchdog_state(ctx)
    if last_notified > 0.0 and (eff_now - last_notified) < eff_dedupe:
        return False

    dedupe_bucket = int(eff_now // eff_dedupe)
    est_label = f"{round(est_speq):,}" if est_speq > 0.0 else "unknown"
    ctx.db.create_or_bump_notification(
        title="Battle reports missing detailed loot",
        message=(
            f"{count} won battle report(s) in the last {int(round(eff_win / 3600.0))}h landed with "
            f"zero booked loot (rounds=0, headline ~{est_label} SpEq). Verify hover/popup report expansion."
        ),
        help_prompt=(
            "Inspect `internalMessages&type=battle` hover (`[data-bsum]`) and `showBattleReport` popup selectors, "
            "and check per-tick expand budget prioritization."
        ),
        severity="warning",
        category="battle_loot_missing",
        action_kind="",
        dedupe_key=f"battle_loot_missing:{dedupe_bucket}",
        details={
            "window_seconds": eff_win,
            "missing_win_count": count,
            "estimated_spice_eq": est_speq,
            "sample_server_msg_ids": list(sample_ids),
            "requires_action": False,
        },
        requires_action=False,
        dedupe_window_seconds=eff_dedupe,
        ts=eff_now,
    )
    _save_watchdog_state(ctx, last_notified_at=eff_now, now_ts=eff_now)
    return True


__all__ = [
    "BATTLE_LOOT_WATCHDOG_META_KEY",
    "check_battle_loot_watchdog",
]
