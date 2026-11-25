"""AI-Planner optional account end-date horizon, clock-shrinking payback, and Teleporter exemption helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from typing import Protocol, runtime_checkable

from backend.core.account_end import (
    extract_account_end_utc,
    normalize_account_end_utc,
    parse_account_end_utc_ts,
    resolve_ref_now_ts,
    resolve_remaining_end_hours,
)
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.planner._starbase_counts import count_docked_starbases, count_in_flight_starbases, select_hub_planet
from backend.planner._starbase_horizon import estimate_queued_starbases_before_end
from backend.planner._starbase_prices import STARBASE_RECIPE
from backend.planner.ai._sim_types import Vec4, build_sim_horizon_and_rates
from backend.planner.ai._types import PATH_HOURS_PER_WEEK, GameStateLike


@runtime_checkable
class AccountEndConfigLike(Protocol):
    """Structural config interface exposing ``account_end_utc`` without ``getattr``."""

    account_end_utc: str


@runtime_checkable
class _PaybackDaysLike(Protocol):
    payback_window_days: float


@runtime_checkable
class _TeleporterAutoLike(Protocol):
    teleporter_pair_auto: bool


def account_end_settings_effective_key(source: object) -> str:
    """Return canonical UTC ``account_end_utc`` key for AI-Planner drift checks and param sync."""
    if isinstance(source, AccountEndConfigLike):
        return normalize_account_end_utc(source.account_end_utc, strict=False)
    if isinstance(source, Mapping):
        return normalize_account_end_utc(source.get("account_end_utc", ""), strict=False)
    return ""


def resolve_ai_end_date_context(
    state: object | None,
    *,
    cfg: Mapping[str, object],
    target_config: Mapping[str, object],
    starbase_config: object | None,
) -> tuple[str, float | None]:
    """Return ``(canonical_end_utc, remaining_end_hours_or_none)`` at ``state.timestamp``."""
    raw_end = cfg.get("account_end_utc")
    end_utc = normalize_account_end_utc(raw_end, strict=False) if raw_end is not None else ""
    if not end_utc and isinstance(starbase_config, AccountEndConfigLike):
        end_utc = normalize_account_end_utc(starbase_config.account_end_utc, strict=False)
    if not end_utc:
        raw_meta = target_config.get("meta_parameters")
        if isinstance(raw_meta, Mapping):
            end_utc = normalize_account_end_utc(raw_meta.get("account_end_utc", ""), strict=False)
    if not end_utc:
        return "", None
    end_ts = parse_account_end_utc_ts(end_utc)
    if end_ts is None or not math.isfinite(end_ts):
        return "", None
    raw_now = cfg.get("now_ts")
    explicit_now = coerce_finite_float(raw_now, 0.0) if raw_now is not None else 0.0
    ref_now = resolve_ref_now_ts(state, explicit_now if explicit_now > 0.0 else None)
    return end_utc, max(0.0, (end_ts - ref_now) / 3600.0)


def is_teleporter_experiment_step(step: Mapping[str, object]) -> bool:
    """Return True when step belongs to the Teleporter experiment exemption (`b18`, `b17<=2` prereq, `r14`)."""
    # Teleporter experiment exemption: keep Teleporter pair (`b18`, `b17<=2`) and Teleportation (`r14`) exempt.
    key = str(step.get("key") or "").strip().lower()
    if key in ("b18", "r14"):
        return True
    return bool(step.get("is_teleporter_prereq", False))


def effective_payback_window_hours(
    base_payback_hours: float,
    *,
    horizon_hours: float,
    clock: float,
    has_end_date: bool,
) -> float:
    """Return ``min(payback_window_hours, max(0.0, horizon_hours - clock))`` when an end date is set."""
    base = max(0.0, float(base_payback_hours))
    if base <= 0.0:
        return 0.0
    if not has_end_date:
        return base
    return min(base, max(0.0, float(horizon_hours) - float(clock)))


def build_capped_horizon_suffix(
    weeks: int,
    discount: float,
    hours_per_week: float,
    merchant_rates_in_spice: Mapping[str, float],
    resource_keys: Sequence[str],
    horizon_cap_hours: float | None,
) -> tuple[tuple[float, ...], tuple[float, ...], Vec4, float]:
    """Return ``(week_weights, suffix_discounted_hours, merchant_rates, effective_horizon_hours)``."""
    week_weights, base_suffix, m_rates = build_sim_horizon_and_rates(
        weeks, discount, hours_per_week, merchant_rates_in_spice, resource_keys
    )
    raw_horizon = float(weeks) * float(hours_per_week)
    if horizon_cap_hours is None or horizon_cap_hours >= raw_horizon:
        return week_weights, base_suffix, m_rates, raw_horizon
    eff_horizon = max(0.0, float(horizon_cap_hours))
    suffix = [0.0] * (weeks + 1)
    for week in range(weeks - 1, -1, -1):
        w_start = float(week) * float(hours_per_week)
        w_end = min(eff_horizon, float(week + 1) * float(hours_per_week))
        suffix[week] = suffix[week + 1] + max(0.0, w_end - w_start) * week_weights[week]
    return week_weights, tuple(suffix), m_rates, eff_horizon


def remaining_discounted_hours_with_cap(
    hour: float,
    *,
    horizon_hours: float,
    reward_weeks: int,
    week_weights: Sequence[float],
    suffix_discounted_hours: Sequence[float],
) -> float:
    """Return discounted remaining hours from ``hour`` to ``horizon_hours`` (partial terminal week safe)."""
    if hour >= horizon_hours:
        return 0.0
    if hour <= 0.0:
        return float(suffix_discounted_hours[0]) if suffix_discounted_hours else 0.0
    week = int(hour // PATH_HOURS_PER_WEEK)
    if week >= reward_weeks:
        return 0.0
    week_end = min(horizon_hours, float(week + 1) * PATH_HOURS_PER_WEEK)
    in_week = max(0.0, week_end - hour)
    return float(week_weights[week]) * in_week + float(suffix_discounted_hours[week + 1])


def sync_end_date_into_params(target: dict[str, object], cfg: object) -> None:
    """Sync canonical ``account_end_utc`` from runtime ``cfg`` into AI-Planner job params."""
    end_utc = extract_account_end_utc(cfg)
    if end_utc:
        target["account_end_utc"] = end_utc
    else:
        target["account_end_utc"] = ""


def resolve_runner_horizon_args(
    state: object | None,
    *,
    cfg: Mapping[str, object],
    target_config: Mapping[str, object],
    starbase_config: object | None,
    base_pb_hours: float,
) -> tuple[str, float | None, int, float | None, float]:
    """Return ``(end_utc, rem_end_h, eff_reward_weeks, horizon_cap_hours, price_pb_hours)``."""
    base_weeks = max(1, coerce_int(cfg.get("reward_weeks"), 26))
    end_utc, rem_end_h = resolve_ai_end_date_context(
        state, cfg=cfg, target_config=target_config, starbase_config=starbase_config
    )
    if rem_end_h is None:
        return "", None, base_weeks, None, base_pb_hours
    base_horizon_h = float(base_weeks) * PATH_HOURS_PER_WEEK
    h_cap = min(base_horizon_h, rem_end_h)
    eff_weeks = max(1, math.ceil(h_cap / PATH_HOURS_PER_WEEK)) if h_cap > 0.0 else 1
    price_pb_hours = min(base_pb_hours, rem_end_h) if base_pb_hours > 0.0 else 0.0
    return end_utc, rem_end_h, eff_weeks, h_cap, price_pb_hours


def estimate_end_date_starbase_meta(
    state: GameStateLike,
    *,
    best_run: Mapping[str, object],
    end_utc: str,
    rem_end_h: float | None,
    min_wf: int = 13,
) -> dict[str, object]:
    """Build optional end-date summary metadata (`account_end_utc`, `end_hours_left`, `expected_starbases_at_end`)."""
    if not end_utc or rem_end_h is None:
        return {}
    hub = select_hub_planet(state)
    min_wf_eff = max(1, coerce_int(min_wf, 13))
    docked = count_docked_starbases(state)
    in_flight = count_in_flight_starbases(state)
    q_done, cap_left = estimate_queued_starbases_before_end(state, rem_end_h=rem_end_h, min_wf=min_wf_eff)
    if hub is not None and coerce_int(hub.building_level(9), 0) < min_wf_eff and rem_end_h <= 0.0:
        cap_left = 0
    raw_stock = best_run.get("final_stock")
    payable = 0
    if isinstance(raw_stock, Sequence) and not isinstance(raw_stock, (str, bytes)) and len(raw_stock) >= 4:
        payable = min(
            max(0, int(coerce_finite_float(raw_stock[pos], 0.0) // float(STARBASE_RECIPE[pos]))) for pos in (1, 2, 3)
        )
    expected = docked + in_flight + q_done + min(payable, cap_left)
    return {
        "account_end_utc": end_utc,
        "end_hours_left": round(max(0.0, float(rem_end_h)), 2),
        "expected_starbases_at_end": int(expected),
    }


def step_kept_under_end_date(
    step: Mapping[str, object],
    *,
    rem_end_h: float | None,
    payback_window_days: float,
    teleporter_auto: bool = True,
) -> bool:
    """Return True if a planned step remains eligible under the active ``rem_end_h`` cutoff."""
    if rem_end_h is None:
        return True
    ek = str(step.get("entity_key") or step.get("key") or "").strip().lower()
    tgt_lvl = coerce_int(step.get("target_level"), 0)
    tele_exempt = (
        bool(step.get("is_teleporter_prereq", False))
        or ek in ("b18", "r14")
        or (ek == "b17" and tgt_lvl <= 2 and teleporter_auto)
    )
    # Teleporter experiment exemption: keep Teleporter pair (b18, b17<=2) and Teleportation (r14) exempt.
    if tele_exempt:
        return True
    if rem_end_h <= 0.0:
        return False
    raw_pb = step.get("payback_days")
    pb_d = coerce_finite_float(raw_pb, -1.0) if raw_pb is not None else -1.0
    if payback_window_days > 0.0 and pb_d >= 0.0 and pb_d * 24.0 > rem_end_h + 1e-6:
        return False
    kind = str(step.get("kind") or "").strip().upper()
    raw_dur_s = step.get("duration_sec")
    dur_h = coerce_finite_float(raw_dur_s, 0.0) / 3600.0 if raw_dur_s is not None else 0.0
    if kind == "RESEARCH" and ek not in ("r1", "r2") and dur_h > rem_end_h + 1e-6:
        return False
    return True


def resolve_end_date_filter_params(config: object | None) -> tuple[float, bool]:
    """Return ``(payback_window_days, teleporter_pair_auto)`` cleanly without ``getattr``."""
    pb_days = coerce_finite_float(config.payback_window_days, 14.0) if isinstance(config, _PaybackDaysLike) else 14.0
    if isinstance(config, Mapping):
        pb_days = coerce_finite_float(config.get("payback_window_days"), pb_days)
    tele_auto = bool(config.teleporter_pair_auto) if isinstance(config, _TeleporterAutoLike) else True
    if isinstance(config, Mapping) and "teleporter_pair_auto" in config:
        tele_auto = bool(config.get("teleporter_pair_auto", True))
    return pb_days, tele_auto


def filter_steps_for_end_date(
    state: object,
    steps: Sequence[object],
    config: object | None,
    *,
    now_ts: float | None = None,
) -> list[object]:
    """Filter live plan steps so P1 unblock transports skip steps dropped by ``account_end_utc``."""
    rem_end_h = resolve_remaining_end_hours(state, config, now_ts=now_ts)
    if rem_end_h is None:
        return list(steps)
    pb_days, tele_auto = resolve_end_date_filter_params(config)
    return [
        st
        for st in steps
        if isinstance(st, Mapping)
        and step_kept_under_end_date(st, rem_end_h=rem_end_h, payback_window_days=pb_days, teleporter_auto=tele_auto)
    ]


__all__ = [
    "AccountEndConfigLike",
    "account_end_settings_effective_key",
    "build_capped_horizon_suffix",
    "effective_payback_window_hours",
    "estimate_end_date_starbase_meta",
    "estimate_queued_starbases_before_end",
    "filter_steps_for_end_date",
    "is_teleporter_experiment_step",
    "remaining_discounted_hours_with_cap",
    "resolve_ai_end_date_context",
    "resolve_end_date_filter_params",
    "resolve_runner_horizon_args",
    "step_kept_under_end_date",
    "sync_end_date_into_params",
]
