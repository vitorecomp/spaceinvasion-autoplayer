"""Galaxy-hit pricing, UTC quiet-hours night evaluation, and preflight cache constants (stdlib only)."""

from __future__ import annotations

from collections.abc import Mapping
import math

from backend.core.quiet_hours import is_quiet_hours_utc

GALAXY_HIT_DAY_PRICE_RES: float = 4_000.0
GALAXY_HIT_NIGHT_PRICE_RES: float = 150_000.0
RECYCLE_PREFLIGHT_CACHE_SECONDS: float = 1800.0
ATTACK_PREFLIGHT_CACHE_SECONDS: float = 300.0
SPACIA_FRESH_SPY_SKIP_SECONDS: float = 1800.0


def _read_config_value(cfg: object, key: str, default: object) -> object:
    if cfg is None:
        return default
    if isinstance(cfg, Mapping):
        return cfg.get(key, default)
    try:
        mapping = vars(cfg)
    except TypeError:
        return default
    return mapping.get(key, default)


def extract_operator_quiet_hours_utc(cfg: object) -> str:
    """Safely read `operator_quiet_hours_utc` from config without duplicating or requiring the field."""
    raw = _read_config_value(cfg, "operator_quiet_hours_utc", "")
    return str(raw).strip() if raw is not None else ""


def is_utc_quiet_hours_active(window: object, *, now_ts: float | None) -> bool:
    """Return True iff explicit UTC `now_ts` falls inside `[start, end)` of `'HH:MM-HH:MM'` `window`."""
    if now_ts is None or isinstance(now_ts, bool) or not math.isfinite(float(now_ts)) or float(now_ts) <= 0.0:
        return False
    return is_quiet_hours_utc(window, now_ts=float(now_ts))


def resolve_recycle_galaxy_hit_price_res(
    cfg: object | None,
    *,
    now_ts: float | None,
    state_or_stats: object | None = None,
    resource_weights: Mapping[str, float] | None = None,
) -> tuple[bool, float, bool]:
    """Return `(enabled, galaxy_hit_price_res, is_night)` via the unified UTC `view_price` gate."""
    from backend.core._view_price import (  # lazy import avoids cycle
        MAX_VIEW_PRICE_RES,
        MIN_VIEW_PRICE_RES,
        resolve_recycle_view_price_gate,
    )
    from backend.core._view_price_weighted import scale_view_price_res

    if state_or_stats is None and (
        now_ts is None or isinstance(now_ts, bool) or not math.isfinite(float(now_ts)) or float(now_ts) <= 0.0
    ):
        enabled = bool(_read_config_value(cfg, "recycle_hit_price_enabled", True))
        if not enabled:
            return False, 0.0, False
        day_p = float(
            scale_view_price_res(
                GALAXY_HIT_DAY_PRICE_RES,
                None,
                resource_weights,
                min_raw_price=MIN_VIEW_PRICE_RES,
                max_price=MAX_VIEW_PRICE_RES,
            )
        )
        return True, day_p, False
    enabled, price, is_night = resolve_recycle_view_price_gate(
        state_or_stats, cfg, now_ts=now_ts, resource_weights=resource_weights
    )
    return enabled, (float(price) if enabled else 0.0), is_night


def should_reject_recycle_by_galaxy_hit_price(
    *,
    known_debris: int | float,
    exp_rubble: float | None = None,
    hit_price_res: float,
    is_night: bool,
    is_event: bool = False,
    is_tutorial: bool = False,
    enabled: bool = True,
) -> bool:
    """Return True when a non-event `RECYCLE` is below the day/night galaxy-hit price (or unmeasured at night)."""
    from backend.core._view_price import should_reject_recycle_by_view_price  # lazy import avoids cycle

    return should_reject_recycle_by_view_price(
        known_debris=known_debris,
        exp_rubble=exp_rubble,
        view_price_res=hit_price_res,
        is_quiet_bucket=is_night,
        is_event=is_event,
        is_tutorial=is_tutorial,
        enabled=enabled,
    )


__all__ = [
    "ATTACK_PREFLIGHT_CACHE_SECONDS",
    "GALAXY_HIT_DAY_PRICE_RES",
    "GALAXY_HIT_NIGHT_PRICE_RES",
    "RECYCLE_PREFLIGHT_CACHE_SECONDS",
    "SPACIA_FRESH_SPY_SKIP_SECONDS",
    "extract_operator_quiet_hours_utc",
    "is_utc_quiet_hours_active",
    "resolve_recycle_galaxy_hit_price_res",
    "should_reject_recycle_by_galaxy_hit_price",
]
