"""Shared activation gate and staging defaults for the late-game long-horizon planner."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping

from backend.core.coercion import coerce_finite_float, coerce_int

LATE_GAME_DEFAULT_PB_DAYS: float = 14.0
LATE_GAME_DEFAULT_PB_HOURS: float = LATE_GAME_DEFAULT_PB_DAYS * 24.0
LATE_GAME_BASE_REWARD_WEEKS: int = 26
LATE_GAME_BASE_WEEKLY_DISCOUNT: float = 0.90
LATE_GAME_REWARD_WEEKS: int = 52
LATE_GAME_STAGE2_MAX_DAYS: float = 90.0
LATE_GAME_STAGE2_DISCOUNT: float = 0.97
LATE_GAME_STAGE3_DISCOUNT: float = 0.99
LATE_GAME_STAGED_REWARD_WEEKS: tuple[int, ...] = (LATE_GAME_BASE_REWARD_WEEKS, LATE_GAME_REWARD_WEEKS)
LATE_GAME_STAGED_DISCOUNTS: tuple[float, ...] = (
    LATE_GAME_BASE_WEEKLY_DISCOUNT,
    LATE_GAME_STAGE2_DISCOUNT,
    LATE_GAME_STAGE3_DISCOUNT,
)
LATE_GAME_TAU_HOURS: float = 168.0
LATE_GAME_GAMMA: float = 3.0
LATE_GAME_COLONY_RESERVE_MAX_WAIT_SECONDS: float = 7200.0


def _is_starbase_mode(valuation_mode: object) -> bool:
    return str(valuation_mode or "").strip().lower() == "starbase"


def is_late_game_payback_window(
    payback_window_days: object,
    *,
    valuation_mode: object = "starbase",
    has_end_date: bool = False,
) -> bool:
    """Return True when long-horizon Starbase mode is active (`pb > 14d` or `pb == 0`/off, no end-date)."""
    if has_end_date or not _is_starbase_mode(valuation_mode):
        return False
    pb_days = max(0.0, coerce_finite_float(payback_window_days, LATE_GAME_DEFAULT_PB_DAYS))
    return pb_days <= 0.0 or pb_days > LATE_GAME_DEFAULT_PB_DAYS + 1e-6


def is_late_game_horizon_hours(
    payback_window_hours: object,
    *,
    valuation_mode: object = "starbase",
    has_end_date: bool = False,
) -> bool:
    """Return True when simulator horizon hours correspond to late-game Starbase mode (`>336h` or `0h`)."""
    if has_end_date or not _is_starbase_mode(valuation_mode):
        return False
    pb_hours = max(0.0, coerce_finite_float(payback_window_hours, LATE_GAME_DEFAULT_PB_HOURS))
    return pb_hours <= 0.0 or pb_hours > LATE_GAME_DEFAULT_PB_HOURS + 1e-6


def resolve_late_game_horizon_defaults(
    payback_window_days: float,
    *,
    valuation_mode: str,
    has_end_date: bool,
    current_weeks: int,
    current_discount: float,
    explicit_weeks: bool,
    explicit_discount: bool,
) -> tuple[int, float]:
    """Derive staged `(reward_weeks, weekly_discount)` when widened on `payback_window_days` without overrides."""
    if not is_late_game_payback_window(payback_window_days, valuation_mode=valuation_mode, has_end_date=has_end_date):
        return int(current_weeks), float(current_discount)
    pb_days = max(0.0, coerce_finite_float(payback_window_days, LATE_GAME_DEFAULT_PB_DAYS))
    weeks = int(current_weeks) if explicit_weeks else LATE_GAME_REWARD_WEEKS
    if explicit_discount:
        discount = float(current_discount)
    elif 0.0 < pb_days <= LATE_GAME_STAGE2_MAX_DAYS + 1e-6:
        discount = LATE_GAME_STAGE2_DISCOUNT
    else:
        discount = LATE_GAME_STAGE3_DISCOUNT
    return weeks, discount


def sync_late_game_horizon_into_params(target: MutableMapping[str, object]) -> None:
    """Update staged `(reward_weeks, weekly_discount)` in-place when live policy stages or rolls back.

    Preserves any custom non-staged override while ensuring `14 -> 90 -> 180 -> 0 -> 14` transitions
    on `StrategyConfig.payback_window_days` auto-stage and roll back cleanly even when `target` was
    seeded from `DEFAULT_AI_PLANNER_PARAMS` or a previous persisted run's `params`.
    """
    val_mode = str(target.get("planner_valuation") or "starbase")
    pb_days = coerce_finite_float(target.get("payback_window_days"), LATE_GAME_DEFAULT_PB_DAYS)
    has_end = bool(str(target.get("account_end_utc") or "").strip())
    staged_w, staged_d = resolve_late_game_horizon_defaults(
        pb_days,
        valuation_mode=val_mode,
        has_end_date=has_end,
        current_weeks=LATE_GAME_BASE_REWARD_WEEKS,
        current_discount=LATE_GAME_BASE_WEEKLY_DISCOUNT,
        explicit_weeks=False,
        explicit_discount=False,
    )
    raw_w = target.get("reward_weeks")
    if raw_w is None or coerce_int(raw_w, -1) in LATE_GAME_STAGED_REWARD_WEEKS:
        target["reward_weeks"] = staged_w
    raw_d = target.get("weekly_discount")
    if raw_d is None:
        target["weekly_discount"] = staged_d
    else:
        cur_d = coerce_finite_float(raw_d, -1.0)
        if any(abs(cur_d - staged) <= 1e-6 for staged in LATE_GAME_STAGED_DISCOUNTS):
            target["weekly_discount"] = staged_d


def colony_reserve_max_wait_seconds(
    *,
    payback_window_days: object,
    valuation_mode: object = "starbase",
    has_end_date: bool = False,
) -> float | None:
    """Return the 2h colony build-reserve wait cap for hub convoys when late-game staging is active, else None."""
    if is_late_game_payback_window(payback_window_days, valuation_mode=valuation_mode, has_end_date=has_end_date):
        return LATE_GAME_COLONY_RESERVE_MAX_WAIT_SECONDS
    return None


def skip_priority_need_for_wait(
    raw_need: object,
    *,
    max_wait_seconds: float | None,
    skipped_long_wait: bool,
    kept_short_wait: bool,
) -> bool:
    """Return True when a colony's `priority_resource_need` entry belongs to a >`max_wait_seconds` build."""
    if max_wait_seconds is None:
        return False
    if isinstance(raw_need, Mapping) and "need_by_sec" in raw_need:
        need_by = coerce_finite_float(raw_need.get("need_by_sec"), 0.0)
        if need_by > max_wait_seconds + 1e-6:
            return True
        return need_by <= 0.0 and skipped_long_wait and not kept_short_wait
    return skipped_long_wait and not kept_short_wait


__all__ = [
    "LATE_GAME_BASE_REWARD_WEEKS",
    "LATE_GAME_BASE_WEEKLY_DISCOUNT",
    "LATE_GAME_COLONY_RESERVE_MAX_WAIT_SECONDS",
    "LATE_GAME_DEFAULT_PB_DAYS",
    "LATE_GAME_DEFAULT_PB_HOURS",
    "LATE_GAME_GAMMA",
    "LATE_GAME_REWARD_WEEKS",
    "LATE_GAME_STAGE2_DISCOUNT",
    "LATE_GAME_STAGE2_MAX_DAYS",
    "LATE_GAME_STAGE3_DISCOUNT",
    "LATE_GAME_STAGED_DISCOUNTS",
    "LATE_GAME_STAGED_REWARD_WEEKS",
    "LATE_GAME_TAU_HOURS",
    "colony_reserve_max_wait_seconds",
    "is_late_game_horizon_hours",
    "is_late_game_payback_window",
    "resolve_late_game_horizon_defaults",
    "skip_priority_need_for_wait",
    "sync_late_game_horizon_into_params",
]
