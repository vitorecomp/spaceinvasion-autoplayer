"""Post-tick guarded automation hooks for Gold Chests opening and Gold Market EV spending."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import threading
import time
from typing import Protocol, runtime_checkable
from weakref import WeakKeyDictionary

import requests

from backend.core.christmas_spend_policy import resolve_reducible_active_research_remaining_seconds
from backend.core.coercion import coerce_finite_float, coerce_int, coerce_optional_finite_float
from backend.core.gold_shop_spend_policy import (
    AUTO_ERROR_COOLDOWN_SECONDS,
    choose_gold_chest_open_batch,
    choose_gold_market_auto_spend,
)
from backend.core.model import GameState, PlannedAction
from backend.core.quiet_hours import is_quiet_hours_utc
from backend.runtime.commander._inbox_sweep import has_higher_priority_work_for_inbox_sweep
from backend.runtime.commander._types import BotControlSnapshot, CommanderApiLike
from backend.runtime.commander_client import GameApiError

GOLD_SHOP_REFRESH_INTERVAL_SECONDS: float = 900.0
GOLD_HEADER_ACTIVE_MAX_AGE_SECONDS: float = 3600.0

_REFRESH_LOCK = threading.Lock()
_LAST_REFRESH_BY_API: WeakKeyDictionary[object, float] = WeakKeyDictionary()
_LAST_REFRESH_BY_ID: dict[int, float] = {}


@runtime_checkable
class _GoldAutoCfgProto(Protocol):
    christmas_auto_spend_auto: bool
    allow_raids: bool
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


def _get_refresh_attempt_ts(api: object) -> float:
    with _REFRESH_LOCK:
        try:
            if (hit := _LAST_REFRESH_BY_API.get(api)) is not None:
                return hit
        except TypeError:
            pass
        return _LAST_REFRESH_BY_ID.get(id(api), 0.0)


def _set_refresh_attempt_ts(api: object, ts: float) -> None:
    with _REFRESH_LOCK:
        try:
            _LAST_REFRESH_BY_API[api] = ts
            return
        except TypeError:
            pass
        if len(_LAST_REFRESH_BY_ID) >= 256:
            _LAST_REFRESH_BY_ID.clear()
        _LAST_REFRESH_BY_ID[id(api)] = ts


def _resolve_allow_research(snapshot: BotControlSnapshot, strategy_cfg: object | None) -> bool:
    if isinstance(strategy_cfg, _AllowResearchProto):
        return bool(strategy_cfg.allow_research)
    raw = snapshot.strategy_config_raw
    if isinstance(raw, Mapping):
        return bool(raw.get("allow_research", True))
    return True


def _resolve_cfg(snapshot: BotControlSnapshot, strategy_cfg: object | None) -> tuple[bool, bool, str]:
    if isinstance(strategy_cfg, _GoldAutoCfgProto):
        return (
            bool(strategy_cfg.christmas_auto_spend_auto),
            bool(strategy_cfg.allow_raids),
            str(strategy_cfg.operator_quiet_hours_utc or ""),
        )
    raw = snapshot.strategy_config_raw
    if isinstance(raw, Mapping):
        return (
            bool(raw.get("christmas_auto_spend_auto", False)),
            bool(raw.get("allow_raids", False)),
            str(raw.get("operator_quiet_hours_utc") or ""),
        )
    return False, False, ""


def _read_gold_shop(api: CommanderApiLike, explicit: Mapping[str, object] | None) -> Mapping[str, object] | None:
    if isinstance(explicit, Mapping):
        return explicit
    try:
        ctrl = api.get_bot_control()
    except (requests.RequestException, GameApiError):
        return None
    raw_gs = ctrl.get("gold_shop") if isinstance(ctrl, Mapping) else None
    return raw_gs if isinstance(raw_gs, Mapping) else None


def _is_gold_event_active(gs: Mapping[str, object], *, state: GameState | object, eff_now: float) -> bool:
    if coerce_int(gs.get("unopened_chests"), 0) > 0:
        return True
    if isinstance(state, _RaidStatsStateProto) and isinstance(state.raid_stats, Mapping):
        er = state.raid_stats.get("event_rubble")
        tc = er.get("treasure_chests") if isinstance(er, Mapping) else None
        if isinstance(tc, Mapping) and "active" in tc:
            return bool(tc.get("active"))
    gold_seen = coerce_finite_float(gs.get("gold_seen_ts"), 0.0)
    return (
        gs.get("gold_balance") is not None
        and gold_seen > 0.0
        and (eff_now - gold_seen) <= GOLD_HEADER_ACTIVE_MAX_AGE_SECONDS
    )


def _refresh_stale_gold_shop(
    api: CommanderApiLike,
    gs: Mapping[str, object],
    *,
    state: GameState | object,
    eff_now: float,
    logger: logging.Logger,
) -> tuple[Mapping[str, object], bool]:
    shop_seen = coerce_finite_float(gs.get("shop_last_seen_ts"), 0.0)
    last_err = coerce_finite_float(gs.get("last_error_ts"), 0.0)
    if not _is_gold_event_active(gs, state=state, eff_now=eff_now):
        return gs, False
    if shop_seen > 0.0 and (eff_now - shop_seen) < GOLD_SHOP_REFRESH_INTERVAL_SECONDS:
        return gs, False
    if last_err > 0.0 and (eff_now - last_err) < AUTO_ERROR_COOLDOWN_SECONDS:
        return gs, False
    last_try = _get_refresh_attempt_ts(api)
    if last_try > 0.0 and (eff_now - last_try) < GOLD_SHOP_REFRESH_INTERVAL_SECONDS:
        return gs, False
    _set_refresh_attempt_ts(api, eff_now)
    try:
        nav_resp = api.send_command({"command": "navigate", "action": "internalGoldShop"})
    except (requests.RequestException, GameApiError) as exc:
        logger.warning("[CMD] Periodic Gold Shop inspect failed (ignored safely): %s", exc)
        return gs, False
    if isinstance(nav_resp, Mapping) and bool(nav_resp.get("ok")):
        refreshed = _read_gold_shop(api, None)
        return (refreshed, True) if refreshed is not None else (gs, True)
    return gs, False


def _try_open_chests(
    api: CommanderApiLike, gs: Mapping[str, object], *, eff_now: float, logger: logging.Logger
) -> bool:
    batch = choose_gold_chest_open_batch(gs, enabled=True, now_ts=eff_now)
    if batch is None:
        return False
    try:
        resp = api.send_command({"command": "open_gold_chests", "batch_size": batch, "dry_run": False})
    except (requests.RequestException, GameApiError) as exc:
        logger.warning("[CMD] Auto open_gold_chests failed (ignored safely): %s", exc)
        return False
    if isinstance(resp, Mapping) and bool(resp.get("executed")):
        logger.info(
            "[CMD] Opened %sx Gold chests (%s -> %s; Gold %s -> %s)",
            batch,
            resp.get("chests_before"),
            resp.get("chests_after"),
            resp.get("gold_before"),
            resp.get("gold_after"),
        )
        return True
    return False


def _try_spend_gold(
    api: CommanderApiLike,
    gs: Mapping[str, object],
    *,
    state: GameState | object,
    allow_raids: bool,
    allow_research: bool,
    eff_now: float,
    logger: logging.Logger,
) -> bool:
    sp_val = coerce_optional_finite_float(state.speedup_factor) if isinstance(state, _SpeedupStateProto) else None
    rem_res = resolve_reducible_active_research_remaining_seconds(state, now_ts=eff_now)
    decision = choose_gold_market_auto_spend(
        gs,
        enabled=True,
        allow_raids=allow_raids,
        speedup_factor=sp_val,
        active_research_remaining_seconds=rem_res,
        hold_for_research_reduction=allow_research,
        now_ts=eff_now,
    )
    if decision is None:
        return False
    try:
        resp = api.send_command(
            {"command": "buy_gold_market_offer", "idx": decision.idx, "amount": decision.amount, "dry_run": False}
        )
    except (requests.RequestException, GameApiError) as exc:
        logger.warning("[CMD] Auto buy_gold_market_offer failed (ignored safely): %s", exc)
        return False
    if isinstance(resp, Mapping) and bool(resp.get("executed")):
        logger.info(
            "[CMD] Gold Market auto-spend (%s): %sx '%s' for %s Gold (%s)",
            decision.reason,
            decision.amount,
            decision.offer_name,
            decision.total_cost,
            decision.category,
        )
        return True
    return False


def maybe_run_gold_shop_maintenance(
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
    gold_shop: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> bool:
    """Auto-refresh stale Gold Shop, open unopened chests (`10/5/1`), or EV-spend free Gold."""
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
    if isinstance(snapshot.advent_calendar, Mapping) and bool(
        snapshot.advent_calendar.get("daily_login_bonus_present")
    ):
        return False
    enabled, allow_raids, quiet_win = _resolve_cfg(snapshot, strategy_cfg)
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    if not enabled or is_quiet_hours_utc(quiet_win, now_ts=eff_now):
        return False
    if has_higher_priority_work_for_inbox_sweep(
        state,  # type: ignore[arg-type]
        next_action,
        hostile_alert_active=snapshot.hostile_alert_active,
        now_ts=eff_now,
    ):
        return False
    if (gs := _read_gold_shop(api, gold_shop)) is None:
        return False
    gs, refreshed = _refresh_stale_gold_shop(api, gs, state=state, eff_now=eff_now, logger=logger)
    if _try_open_chests(api, gs, eff_now=eff_now, logger=logger):
        return True
    if refreshed:
        return True
    allow_research = _resolve_allow_research(snapshot, strategy_cfg)
    return _try_spend_gold(
        api,
        gs,
        state=state,
        allow_raids=allow_raids,
        allow_research=allow_research,
        eff_now=eff_now,
        logger=logger,
    )


__all__ = [
    "GOLD_HEADER_ACTIVE_MAX_AGE_SECONDS",
    "GOLD_SHOP_REFRESH_INTERVAL_SECONDS",
    "maybe_run_gold_shop_maintenance",
]
