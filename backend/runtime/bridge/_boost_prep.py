"""Bridge runtime helpers for `boost-prep`: state attachment, dashboard forecast, and T-30m bell alert.

Never activates any Bonus Inventory item; only surfaces read-only readiness telemetry and a single
bell-only warning notification with a dry-run preview command at `T-30m`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import logging
import math
import time

from backend.core.boost_prep import (
    BOOST_PREP_META_KEY,
    BOOST_PREP_NOTIFICATION_CATEGORY,
    ECONOMY_STACKING_META_KEY,
    build_boost_prep_forecast_summary,
    extract_economy_stacking_state,
    resolve_boost_prep_phase,
)
from backend.core.config import StrategyConfig
from backend.core.model import GameState
from backend.planner._starbase_counts import select_hub_planet
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS

_LOGGER = logging.getLogger(__name__)
_DRY_RUN_PREVIEW_CMD: str = 'POST /api/command {"cmd":"inventory_activate","item":"x5 1 D 00:00:00","dry_run":true}'


def load_economy_stacking_state(ctx: BridgeContext) -> dict[str, object]:
    """Load persisted `meta["economy_stacking_state"]` dict from PostgreSQL, or `{}`."""
    if ctx.db is None:
        return {}
    try:
        raw = ctx.db.load_meta_json(ECONOMY_STACKING_META_KEY)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to read %s from meta", ECONOMY_STACKING_META_KEY, exc_info=True)
        return {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def attach_boost_prep_to_state(
    ctx: BridgeContext,
    state: GameState,
    cfg: StrategyConfig,
    *,
    now_ts: float | None = None,
) -> GameState:
    """Attach `economy_stacking_state` and `boost_prep` summary onto `state.raid_stats` when active."""
    existing_stacking = extract_economy_stacking_state(state)
    stacking_state = dict(existing_stacking) if existing_stacking else load_economy_stacking_state(ctx)
    if not str(cfg.boost_day_start_utc or "").strip() and not stacking_state:
        return state
    phase = resolve_boost_prep_phase(cfg, stacking_state, now_ts=now_ts)
    if phase.phase == "off":
        return state
    summary = build_boost_prep_forecast_summary(state, cfg, stacking_state, now_ts=now_ts)
    rs = dict(state.raid_stats) if isinstance(state.raid_stats, Mapping) else {}
    rs[ECONOMY_STACKING_META_KEY] = stacking_state
    if summary is not None:
        rs["boost_prep"] = summary
    return replace(state, raid_stats=rs)


def get_boost_prep_dashboard_summary(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Return read-only `boost_prep` dashboard forecast dict, or `None` when phase is `off`."""
    if state is None:
        return None
    cfg = ctx.strategy_config
    existing_stacking = extract_economy_stacking_state(state)
    stacking_state = dict(existing_stacking) if existing_stacking else load_economy_stacking_state(ctx)
    if not str(cfg.boost_day_start_utc or "").strip() and not stacking_state:
        return None
    return build_boost_prep_forecast_summary(state, cfg, stacking_state, now_ts=now_ts)


def _format_t30_message(target_utc: str, prep_mode: str, outcome: str, summary: Mapping[str, object]) -> str:
    f100 = summary.get("furnaces_at_100", 0)
    ftot = summary.get("furnaces_total", 0)
    miss_wh = summary.get("missing_warehouses_count", 0)
    spice_pct = summary.get("hub_spice_fill_pct", 0.0)
    sb_ok = summary.get("speed_bonus_ok", True)
    raw_warn = summary.get("warnings")
    warns = [str(w) for w in raw_warn if str(w).strip()] if isinstance(raw_warn, (list, tuple)) else []
    warn_txt = f" Warnings: {'; '.join(warns)}." if warns else ""
    return (
        f"Boost-Prep readiness ({target_utc}, {prep_mode}, outcome={outcome}): "
        f"furnaces {f100}/{ftot} at 100%, pending 1.5x warehouses={miss_wh}, "
        f"Hub Spice={spice_pct}%, speed_bonus_ok={sb_ok}.{warn_txt} "
        f"Dry-run preview: {_DRY_RUN_PREVIEW_CMD}"
    )


def maybe_emit_boost_prep_t30_notification(
    ctx: BridgeContext,
    state: GameState,
    cfg: StrategyConfig,
    *,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Emit one bell-only `warning` readiness notification at `T-30m..T` (deduped strictly once per `T`)."""
    if ctx.db is None or not str(cfg.boost_day_start_utc or "").strip():
        return None
    eff_now = float(now_ts) if (now_ts is not None and math.isfinite(now_ts) and now_ts > 0.0) else time.time()
    existing_stacking = extract_economy_stacking_state(state)
    stacking_state = dict(existing_stacking) if existing_stacking else load_economy_stacking_state(ctx)
    phase = resolve_boost_prep_phase(cfg, stacking_state, now_ts=eff_now)
    if not phase.t30_notify_due or not phase.target_utc:
        return None
    try:
        saved = ctx.db.load_meta_json(BOOST_PREP_META_KEY)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to read %s from meta", BOOST_PREP_META_KEY, exc_info=True)
        saved = None
    if isinstance(saved, Mapping) and str(saved.get("notified_target_utc") or "").strip() == phase.target_utc:
        return None

    summary = build_boost_prep_forecast_summary(state, cfg, stacking_state, now_ts=eff_now) or {}
    hub = select_hub_planet(state)
    hub_coords = str(hub.coords or "") if hub is not None else ""
    message = _format_t30_message(phase.target_utc, phase.prep_mode, phase.stacking_outcome, summary)
    details: dict[str, object] = {
        "requires_action": False,
        "dry_run_only": True,
        "dry_run_command": _DRY_RUN_PREVIEW_CMD,
        "target_utc": phase.target_utc,
        "prep_mode": phase.prep_mode,
        "stacking_outcome": phase.stacking_outcome,
        "summary": summary,
    }
    try:
        rec = ctx.db.create_or_bump_notification(
            title=f"Boost-Prep T-30m readiness ({phase.target_utc})",
            message=message,
            help_prompt="",
            severity="warning",
            category=BOOST_PREP_NOTIFICATION_CATEGORY,
            action_kind="BOOST_PREP",
            planet_coords=hub_coords,
            target_name=f"x5 1 D ({phase.target_utc})",
            dedupe_key=f"boost_prep_t30:{phase.target_utc}",
            details=details,
            ts=eff_now,
        )
        ctx.db.save_meta_json(
            BOOST_PREP_META_KEY,
            {
                "notified_target_utc": phase.target_utc,
                "notified_ts": round(eff_now, 3),
                "notification_id": rec.get("id"),
            },
            ts=eff_now,
        )
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to persist boost-prep T-30m notification", exc_info=True)
        return None
    return rec


__all__ = [
    "attach_boost_prep_to_state",
    "get_boost_prep_dashboard_summary",
    "load_economy_stacking_state",
    "maybe_emit_boost_prep_t30_notification",
]
