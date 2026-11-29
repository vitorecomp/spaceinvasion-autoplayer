"""Bridge persistence helper for deterministic Starbase-unlock (`r15 >= 2` / `s16`) payback transitions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, replace
import logging

from backend.core.model import GameState
from backend.core.payback_stage import (
    STARBASE_PAYBACK_META_KEY,
    STARBASE_UNLOCK_PAYBACK_DAYS,
    should_advance_starbase_payback,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.runtime.bridge._ledgers_plan_eval import record_runtime_event

_LOGGER = logging.getLogger(__name__)


def maybe_promote_payback_on_starbase_unlock(
    ctx: BridgeContext,
    state: GameState,
    *,
    persist_runtime_fn: Callable[[], None] | None = None,
) -> bool:
    """Advance `payback_window_days` 14 -> 30 once when Imperial starbase unlocks cleanly in DB/config."""
    cfg_fast = ctx.strategy_config
    if not should_advance_starbase_payback(state, cfg_fast):
        return False

    promoted = False
    with ctx.state_lock:
        cfg_now = ctx.strategy_config
        already_promoted = False
        if ctx.db is not None:
            try:
                already_promoted = bool(ctx.db.load_meta_json(STARBASE_PAYBACK_META_KEY))
            except BRIDGE_RUNTIME_ERRORS:
                _LOGGER.debug("Failed loading %s meta flag", STARBASE_PAYBACK_META_KEY, exc_info=True)
        if not should_advance_starbase_payback(state, cfg_now, already_promoted=already_promoted):
            return False
        new_cfg = replace(cfg_now, payback_window_days=STARBASE_UNLOCK_PAYBACK_DAYS)
        ctx.strategy_config = new_cfg
        if ctx.db is not None:
            try:
                ctx.db.save_strategy_config_snapshot(asdict(new_cfg))
                ctx.db.save_meta_json(STARBASE_PAYBACK_META_KEY, True)
            except BRIDGE_RUNTIME_ERRORS:
                _LOGGER.warning("Failed persisting Starbase-unlock payback=30d transition", exc_info=True)
        ctx.invalidate_dashboard_cache()
        promoted = True

    if promoted:
        record_runtime_event(
            ctx,
            "starbase_payback_unlock",
            source="bridge",
            message=(
                f"Imperial starbase unlocked (`r15 >= 2` / `s16`); promoted payback_window_days "
                f"14.0 -> {STARBASE_UNLOCK_PAYBACK_DAYS:.1f}"
            ),
            details={"payback_window_days": STARBASE_UNLOCK_PAYBACK_DAYS},
        )
        if persist_runtime_fn is not None:
            persist_runtime_fn()
    return promoted


__all__ = ["maybe_promote_payback_on_starbase_unlock"]
