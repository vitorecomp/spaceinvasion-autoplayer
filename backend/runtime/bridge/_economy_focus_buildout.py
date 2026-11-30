"""Bridge persistence, live payload assembly, and 90%/100% milestone bells for Growth build-out."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.economy_focus import (
    ECONOMY_FOCUS_BUILDOUT_90PCT_EVENT_KIND,
    ECONOMY_FOCUS_BUILDOUT_COMPLETE_EVENT_KIND,
    ECONOMY_FOCUS_BUILDOUT_COMPLETE_MSG,
    ECONOMY_FOCUS_GROWTH_PROGRESS_META_KEY,
    is_growth_or_rank_economy_focus,
    is_rank_economy_focus,
)
from backend.core.model import GameState
from backend.planner.economy_focus import compute_growth_buildout_progress
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.runtime.bridge._ledgers_plan_eval import record_runtime_event
from backend.runtime.bridge._planner_jobs_state import get_config_optimizer_building_goals

_LOGGER = logging.getLogger(__name__)


def load_growth_buildout_session(ctx: BridgeContext) -> dict[str, object]:
    """Load persisted `meta['economy_focus_growth_progress']` session state, or `{}`."""
    if ctx.db is None:
        return {}
    try:
        raw = ctx.db.load_meta_json(ECONOMY_FOCUS_GROWTH_PROGRESS_META_KEY)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to load %s from meta", ECONOMY_FOCUS_GROWTH_PROGRESS_META_KEY, exc_info=True)
        return {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def reset_growth_buildout_session(ctx: BridgeContext, *, eff_now: float) -> None:
    """Clear persisted growth build-out session state when starting a new Growth switch."""
    if ctx.db is None:
        return
    try:
        ctx.db.save_meta_json(ECONOMY_FOCUS_GROWTH_PROGRESS_META_KEY, {}, ts=eff_now)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to reset %s in meta", ECONOMY_FOCUS_GROWTH_PROGRESS_META_KEY, exc_info=True)


def compact_buildout_planets(progress: Mapping[str, object]) -> list[dict[str, object]]:
    """Return compact per-planet optimizer goal summary list for telemetry events."""
    raw = progress.get("planets")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    out: list[dict[str, object]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        out.append(
            {
                "planet_id": coerce_int(item.get("planet_id"), 0),
                "coords": str(item.get("coords") or ""),
                "name": str(item.get("name") or ""),
                "reached": bool(item.get("optimizer_goals_reached", False)),
                "has_goals": bool(item.get("has_optimizer_goals", False)),
                "rem": coerce_int(item.get("optimizer_levels_remaining"), 0),
                "plan_done": coerce_int(item.get("plan_steps_done"), 0),
                "plan_total": coerce_int(item.get("plan_steps_total"), 0),
            }
        )
    return out


def _emit_milestone(
    ctx: BridgeContext,
    *,
    kind: str,
    title: str,
    message: str,
    details: dict[str, object],
    dedupe_key: str,
    eff_now: float,
    target_name: str = "Growth",
) -> None:
    record_runtime_event(ctx, kind, source="economy_focus", message=message, details=details, ts=eff_now)
    if ctx.db is None:
        return
    try:
        ctx.db.create_or_bump_notification(
            title=title,
            message=message,
            help_prompt="",
            severity="info",
            category=kind,
            action_kind="ECONOMY_FOCUS",
            target_name=target_name,
            dedupe_key=dedupe_key,
            details=details,
            requires_action=False,
            ts=eff_now,
        )
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to persist %s notification", kind, exc_info=True)


def evaluate_and_notify_growth_buildout(
    ctx: BridgeContext,
    state: GameState,
    active_plan_result: Mapping[str, object] | None,
    cfg: StrategyConfig,
    *,
    eff_now: float,
    persist: bool = True,
) -> dict[str, object]:
    """Compute growth build-out progress, persist session state, and emit 90%/100% non-action bells."""
    prev_session = load_growth_buildout_session(ctx)
    co_goals = get_config_optimizer_building_goals(ctx)
    progress, updated_session = compute_growth_buildout_progress(
        state,
        active_plan_result,
        co_goals=co_goals,
        cfg=cfg,
        session_state=prev_session,
        custom_names=ctx.custom_planet_names,
    )
    if not persist or ctx.db is None:
        return progress

    if is_growth_or_rank_economy_focus(cfg) and bool(progress.get("plan_matches_focus")):
        done = coerce_int(progress.get("growth_steps_done"), 0)
        total = coerce_int(progress.get("growth_steps_total"), 0)
        rem = coerce_int(progress.get("growth_steps_remaining"), 0)
        pct = coerce_finite_float(progress.get("growth_progress_pct"), 0.0)
        reached_p = coerce_int(progress.get("optimizer_goals_reached_count"), 0)
        total_p = coerce_int(progress.get("optimizer_goals_total_planets"), 0)
        co_run_id = progress.get("co_run_id")
        base_details: dict[str, object] = {
            "requires_action": False,
            "growth_steps_done": done,
            "growth_steps_total": total,
            "growth_steps_remaining": rem,
            "growth_progress_pct": pct,
            "optimizer_goals_reached_count": reached_p,
            "optimizer_goals_total_planets": total_p,
            "co_run_id": co_run_id,
        }
        rank_mode = is_rank_economy_focus(cfg)
        mode_lbl = "Rank" if rank_mode else "Growth"
        if bool(progress.get("buildout_complete")) and not bool(updated_session.get("notified_100_pct")):
            msg = (
                f"Rank build-out complete: optimizer building goals reached ({done}/{total} plan steps; "
                f"{reached_p}/{total_p} planets at optimizer goals). Switch back to Starbases when ready to smelt."
                if rank_mode
                else (
                    f"{ECONOMY_FOCUS_BUILDOUT_COMPLETE_MSG} "
                    f"({done}/{total} growth steps; {reached_p}/{total_p} planets at optimizer goals)."
                )
            )
            _emit_milestone(
                ctx,
                kind=ECONOMY_FOCUS_BUILDOUT_COMPLETE_EVENT_KIND,
                title=f"{mode_lbl} build-out complete",
                message=msg,
                details={**base_details, "milestone": "complete"},
                dedupe_key=f"{ECONOMY_FOCUS_BUILDOUT_COMPLETE_EVENT_KIND}:{co_run_id}:{int(eff_now)}",
                eff_now=eff_now,
                target_name=mode_lbl,
            )
            updated_session["notified_100_pct"] = True
            updated_session["notified_90_pct"] = True
        elif total > 0 and done * 100 >= 90 * total and not bool(updated_session.get("notified_90_pct")):
            msg = (
                f"{mode_lbl} build-out reached {pct:.1f}% ({done}/{total} growth steps, {rem} remaining; "
                f"{reached_p}/{total_p} planets at optimizer goals)."
            )
            _emit_milestone(
                ctx,
                kind=ECONOMY_FOCUS_BUILDOUT_90PCT_EVENT_KIND,
                title=f"{mode_lbl} build-out 90% complete",
                message=msg,
                details={**base_details, "milestone": "90pct"},
                dedupe_key=f"{ECONOMY_FOCUS_BUILDOUT_90PCT_EVENT_KIND}:{co_run_id}:{int(eff_now)}",
                eff_now=eff_now,
                target_name=mode_lbl,
            )
            updated_session["notified_90_pct"] = True

    if updated_session != prev_session:
        try:
            ctx.db.save_meta_json(ECONOMY_FOCUS_GROWTH_PROGRESS_META_KEY, updated_session, ts=eff_now)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to persist %s to meta", ECONOMY_FOCUS_GROWTH_PROGRESS_META_KEY, exc_info=True)
    return progress


def build_growth_buildout_payload(
    ctx: BridgeContext,
    state: GameState | None,
    active_result: Mapping[str, object] | None,
    *,
    cfg: StrategyConfig | None = None,
    custom_names: Mapping[str, str] | None = None,
) -> dict[str, object] | None:
    """Build live `growth_buildout` view payload for `ai_planner_get` without mutating DB state."""
    if state is None:
        return None
    eff_cfg = cfg if cfg is not None else ctx.strategy_config
    names = custom_names if custom_names is not None else ctx.custom_planet_names
    progress, _ = compute_growth_buildout_progress(
        state,
        active_result,
        co_goals=get_config_optimizer_building_goals(ctx),
        cfg=eff_cfg,
        session_state=load_growth_buildout_session(ctx),
        custom_names=names,
    )
    return progress


__all__ = [
    "build_growth_buildout_payload",
    "compact_buildout_planets",
    "evaluate_and_notify_growth_buildout",
    "load_growth_buildout_session",
    "reset_growth_buildout_session",
]
