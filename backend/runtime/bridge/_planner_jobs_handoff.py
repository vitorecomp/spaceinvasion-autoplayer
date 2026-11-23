"""AI-Planner unlock latch persistence and cold-start initialization helpers."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import time

from backend.core.config import StrategyConfig
from backend.core.model import GameState
from backend.core.planet_limit import count_normal_planets_owned
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_int

_LOGGER = logging.getLogger(__name__)


def persist_ai_planner_latch(ctx: BridgeContext, latched: bool) -> None:
    """Persist `ai_planner_latched` inside DB `runtime_state` without clobbering other fields."""
    ctx.ai_planner_latched = bool(latched)
    db = ctx.db
    if db is None:
        return
    try:
        raw_rt = db.load_runtime_state()
        rt_payload: dict[str, object] = dict(raw_rt) if isinstance(raw_rt, Mapping) else {}
        rt_payload["ai_planner_latched"] = bool(latched)
        db.save_runtime_state(rt_payload, ts=time.time())
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to persist ai_planner_latched", exc_info=True)


def _read_persisted_latch(ctx: BridgeContext) -> bool | None:
    if isinstance(ctx.ai_planner_latched, bool):
        return ctx.ai_planner_latched
    if ctx.db is not None:
        try:
            raw_rt = ctx.db.load_runtime_state()
            if isinstance(raw_rt, Mapping) and isinstance(raw_rt.get("ai_planner_latched"), bool):
                ctx.ai_planner_latched = bool(raw_rt["ai_planner_latched"])
                return ctx.ai_planner_latched
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to read ai_planner_latched from runtime_state", exc_info=True)
    return None


def resolve_ai_planner_latch(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    cfg: StrategyConfig,
    colonies_owned: int,
    effective_limit: int,
    has_plan: bool,
    allow_write: bool = True,
) -> bool:
    """Resolve `ai_planner_latched` with one-time setting-based cold-start init and sticky unlock."""
    latched = _read_persisted_latch(ctx)
    if latched is None:
        if state is not None:
            setting_max = max(1, safe_api_int(cfg.max_planets, 11))
            owned_normal = count_normal_planets_owned(state)
            init_latched = bool(has_plan and owned_normal >= setting_max)
            if allow_write:
                persist_ai_planner_latch(ctx, init_latched)
            latched = init_latched
        else:
            latched = False

    unlocked = bool(latched) or (colonies_owned >= effective_limit)
    if allow_write and not latched and unlocked and has_plan:
        persist_ai_planner_latch(ctx, True)
        latched = True
    return bool(latched)
