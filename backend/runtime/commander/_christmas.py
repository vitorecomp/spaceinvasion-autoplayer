"""Post-tick guarded automation hooks for the Christmas Event Gift-O-Mat and EV gift buyer."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import time
from typing import Protocol, runtime_checkable

import requests

from backend.core.christmas_spend_policy import (
    choose_christmas_shop_auto_spend,
    resolve_reducible_active_research_remaining_seconds,
)
from backend.core.coercion import coerce_optional_finite_float
from backend.core.model import GameState, PlannedAction
from backend.core.quiet_hours import is_quiet_hours_utc
from backend.runtime.commander._gold_shop import maybe_run_gold_shop_maintenance
from backend.runtime.commander._inbox_sweep import (
    has_higher_priority_work_for_inbox_sweep,
)
from backend.runtime.commander._types import BotControlSnapshot, CommanderApiLike
from backend.runtime.commander_client import GameApiError


@runtime_checkable
class _AutoSpendCfgProto(Protocol):
    christmas_auto_spend_auto: bool
    allow_raids: bool
    boost_day_start_utc: str
    operator_quiet_hours_utc: str


@runtime_checkable
class _AllowResearchProto(Protocol):
    allow_research: bool


@runtime_checkable
class _SpeedupStateProto(Protocol):
    speedup_factor: object


@runtime_checkable
class _RaidStatsStateProto(Protocol):
    raid_stats: object


def maybe_trigger_gift_o_mat(
    api: CommanderApiLike,
    *,
    snapshot: BotControlSnapshot,
    state: GameState | object,
    next_action: PlannedAction | None,
    control_stops: Sequence[str] = (),
    effective_live: bool,
    probation_active: bool,
    logger: logging.Logger,
) -> bool:
    """Collect/start one free Gift-O-Mat cycle when live, due, off probation, and priority-clear."""
    if not effective_live or control_stops or probation_active:
        return False
    if (
        snapshot.paused
        or snapshot.captcha_blocked
        or snapshot.login_blocked
        or snapshot.browser_restart_in_progress
        or snapshot.stale_resume_observe_only
    ):
        return False
    adv = snapshot.advent_calendar
    if isinstance(adv, Mapping) and bool(adv.get("daily_login_bonus_present")):
        return False
    ch = snapshot.christmas_event
    if not isinstance(ch, Mapping) or not bool(ch.get("enabled", True)) or not bool(ch.get("due")):
        return False
    if has_higher_priority_work_for_inbox_sweep(
        state,  # type: ignore[arg-type]
        next_action,
        hostile_alert_active=snapshot.hostile_alert_active,
        now_ts=time.time(),
    ):
        return False
    try:
        resp = api.send_command({"command": "run_gift_o_mat", "dry_run": False, "auto": True})
    except (requests.RequestException, GameApiError) as exc:
        logger.warning("[CMD] Scheduled Gift-O-Mat run failed (ignored safely): %s", exc)
        return False
    if isinstance(resp, Mapping) and bool(resp.get("executed")):
        logger.info(
            "[CMD] Gift-O-Mat %s (%sh): %s",
            resp.get("outcome") or "executed",
            resp.get("hours") or ch.get("configured_hours") or 2,
            resp.get("reward_text") or "ok",
        )
        return True
    return False


def _resolve_allow_research(snapshot: BotControlSnapshot, strategy_cfg: object | None) -> bool:
    if isinstance(strategy_cfg, _AllowResearchProto):
        return bool(strategy_cfg.allow_research)
    raw = snapshot.strategy_config_raw
    if isinstance(raw, Mapping):
        return bool(raw.get("allow_research", True))
    return True


def _resolve_auto_spend_cfg(
    snapshot: BotControlSnapshot,
    strategy_cfg: object | None,
) -> tuple[bool, bool, str, str]:
    if isinstance(strategy_cfg, _AutoSpendCfgProto):
        return (
            bool(strategy_cfg.christmas_auto_spend_auto),
            bool(strategy_cfg.allow_raids),
            str(strategy_cfg.boost_day_start_utc or ""),
            str(strategy_cfg.operator_quiet_hours_utc or ""),
        )
    raw = snapshot.strategy_config_raw
    if isinstance(raw, Mapping):
        return (
            bool(raw.get("christmas_auto_spend_auto", False)),
            bool(raw.get("allow_raids", False)),
            str(raw.get("boost_day_start_utc") or ""),
            str(raw.get("operator_quiet_hours_utc") or ""),
        )
    return False, False, "", ""


def maybe_auto_spend_christmas_gifts_in_batch(
    api: CommanderApiLike,
    *,
    snapshot: BotControlSnapshot,
    state: GameState | object,
    next_action: PlannedAction | None,
    strategy_cfg: object | None = None,
    control_stops: Sequence[str] = (),
    effective_live: bool,
    probation_active: bool,
    logger: logging.Logger,
    now_ts: float | None = None,
) -> bool:
    """Spend at most one EV-optimal Event Shop offer when enabled, safe, and off cooldown."""
    if not effective_live or control_stops or probation_active:
        return False
    if (
        snapshot.paused
        or snapshot.captcha_blocked
        or snapshot.login_blocked
        or snapshot.browser_restart_in_progress
        or snapshot.stale_resume_observe_only
    ):
        return False
    adv = snapshot.advent_calendar
    if isinstance(adv, Mapping) and bool(adv.get("daily_login_bonus_present")):
        return False
    ch = snapshot.christmas_event
    if not isinstance(ch, Mapping):
        return False
    enabled, allow_raids, boost_day, quiet_win = _resolve_auto_spend_cfg(snapshot, strategy_cfg)
    if not enabled:
        return False
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    if is_quiet_hours_utc(quiet_win, now_ts=eff_now):
        return False
    if has_higher_priority_work_for_inbox_sweep(
        state,  # type: ignore[arg-type]
        next_action,
        hostile_alert_active=snapshot.hostile_alert_active,
        now_ts=eff_now,
    ):
        return False
    sp_val = coerce_optional_finite_float(state.speedup_factor) if isinstance(state, _SpeedupStateProto) else None
    raw_rs = state.raid_stats if isinstance(state, _RaidStatsStateProto) else None
    raw_stacking = raw_rs.get("economy_stacking_state") if isinstance(raw_rs, Mapping) else None
    stacking_state = raw_stacking if isinstance(raw_stacking, Mapping) else None
    rem_res = resolve_reducible_active_research_remaining_seconds(state, now_ts=eff_now)
    allow_research = _resolve_allow_research(snapshot, strategy_cfg)
    decision = choose_christmas_shop_auto_spend(
        ch,
        enabled=enabled,
        allow_raids=allow_raids,
        speedup_factor=sp_val,
        active_research_remaining_seconds=rem_res,
        hold_for_research_reduction=allow_research,
        boost_day_start_utc=boost_day,
        stacking_state=stacking_state,
        now_ts=eff_now,
    )
    if decision is None:
        return False
    try:
        resp = api.send_command(
            {
                "command": "buy_christmas_offer",
                "tier": decision.tier,
                "idx": decision.idx,
                "amount": decision.amount,
                "dry_run": False,
            }
        )
    except (requests.RequestException, GameApiError) as exc:
        logger.warning("[CMD] Auto-spend Event Shop buy failed (ignored safely): %s", exc)
        return False
    if isinstance(resp, Mapping) and bool(resp.get("executed")):
        logger.info(
            "[CMD] Christmas Shop auto-spend (%s): %sx '%s' for %s %s (%s)",
            decision.reason,
            decision.amount,
            decision.offer_name,
            decision.total_cost,
            decision.tier_color,
            decision.category,
        )
        return True
    return False


def run_christmas_maintenance_hooks(
    api: CommanderApiLike,
    *,
    snapshot: BotControlSnapshot,
    state: GameState | object,
    next_action: PlannedAction | None,
    strategy_cfg: object | None = None,
    control_stops: Sequence[str] = (),
    effective_live: bool,
    probation_active: bool,
    logger: logging.Logger,
) -> None:
    """Run guarded Gift-O-Mat and EV gift auto-spend maintenance hooks after tick actions."""
    if maybe_trigger_gift_o_mat(
        api,
        snapshot=snapshot,
        state=state,
        next_action=next_action,
        control_stops=control_stops,
        effective_live=effective_live,
        probation_active=probation_active,
        logger=logger,
    ):
        return
    if maybe_auto_spend_christmas_gifts_in_batch(
        api,
        snapshot=snapshot,
        state=state,
        next_action=next_action,
        strategy_cfg=strategy_cfg,
        control_stops=control_stops,
        effective_live=effective_live,
        probation_active=probation_active,
        logger=logger,
    ):
        return
    maybe_run_gold_shop_maintenance(
        api,
        snapshot=snapshot,
        state=state,
        next_action=next_action,
        strategy_cfg=strategy_cfg,
        control_stops=control_stops,
        effective_live=effective_live,
        probation_active=probation_active,
        logger=logger,
    )


__all__ = [
    "maybe_auto_spend_christmas_gifts_in_batch",
    "maybe_trigger_gift_o_mat",
    "run_christmas_maintenance_hooks",
]
