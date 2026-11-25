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


def _safe_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, (int, float)):
        out = float(value)
        return out if math.isfinite(out) else default
    if isinstance(value, str):
        try:
            out = float(value.strip())
        except ValueError:
            return default
        return out if math.isfinite(out) else default
    return default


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
) -> tuple[bool, float, bool]:
    """Return `(enabled, galaxy_hit_price_res, is_night)` for non-event `RECYCLE` gating."""
    enabled = bool(_read_config_value(cfg, "recycle_hit_price_enabled", True))
    quiet_window = extract_operator_quiet_hours_utc(cfg)
    is_night = is_utc_quiet_hours_active(quiet_window, now_ts=now_ts)
    price = GALAXY_HIT_NIGHT_PRICE_RES if is_night else GALAXY_HIT_DAY_PRICE_RES
    return enabled, (price if enabled else 0.0), is_night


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
    if not enabled or is_event or is_tutorial or hit_price_res <= 0.0:
        return False
    known_val = _safe_float(known_debris, 0.0)
    if known_val <= 0.0:
        # Unmeasured debris fields hold median haul < night hit price (~150k), so defer blind hits at night.
        return bool(is_night)
    eff_val = _safe_float(exp_rubble, known_val) if exp_rubble is not None else known_val
    return eff_val < float(hit_price_res) - 1e-6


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
