"""Canonical `economy_focus` switch (`starbases` | `growth` | `rank`) and derived policy helpers.

`economy_focus` derives the effective AI-Planner payback window, valuation mode, Hub lender
withholding rule, demand-driven Blast furnace rule, and sink reserves at plan/runtime time
**without** mutating the user's saved `payback_window_days`, `planner_valuation`, or
`starbase_sink_enabled` fields:
- `"starbases"` (default): byte-identical to pre-switch behavior.
- `"growth"` (Row 5b-168h): uses `economy_focus_growth_payback_days` (default `30.0`), lets
  `hub_lender` fund colony steps before `P2` Starbase sink orders (no Starbase horizon or
  listed-sink withholding), keeps the Starbase sink ON for hourly leftovers, and activates a
  single FIFO-1 Hub sink reserve only when a funded colony step has been Hub-loan-short for at
  least `economy_focus_loan_starvation_hours` (default `168.0 h`), releasing it on funding.
- `"rank"`: orders AI-Planner steps by account-points production (`1:1:1:0` PMK valuation,
  payback cutoff OFF, still capped at Config Optimizer goals), makes Blast furnaces strictly
  demand-driven (ON only for funded non-starbase Metal needs or `>=99%`/`95%` Pig overflow,
  never for the Starbase sink), keeps the leftover Starbase sink ON using existing Metal and
  surplus Kryptonite above lender-horizon funded steps (paused while a Merchant window is
  active), and routes Merchant surplus Spice, Metal, and excess Kryptonite into Pig iron and
  Kryptonite in the plan's ratio.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol, runtime_checkable

from backend.core.coercion import coerce_finite_float
from backend.core.settings.schema import VALID_ECONOMY_FOCUS_MODES

ECONOMY_FOCUS_STARBASES: str = "starbases"
ECONOMY_FOCUS_GROWTH: str = "growth"
ECONOMY_FOCUS_RANK: str = "rank"
DEFAULT_ECONOMY_FOCUS: str = ECONOMY_FOCUS_STARBASES
DEFAULT_GROWTH_PAYBACK_DAYS: float = 30.0
DEFAULT_LOAN_STARVATION_HOURS: float = 168.0
MAX_LOAN_STARVATION_HOURS: float = 720.0
LOAN_SHORT_REPORT_THRESHOLD_HOURS: float = 24.0

ECONOMY_FOCUS_EVENT_KIND: str = "economy_focus_changed"
ECONOMY_FOCUS_SAMPLE_EVENT_KIND: str = "economy_focus_loan_wait_sample"
ECONOMY_FOCUS_LOAN_WAITS_META_KEY: str = "economy_focus_loan_waits"
ECONOMY_FOCUS_GROWTH_PROGRESS_META_KEY: str = "economy_focus_growth_progress"
ECONOMY_FOCUS_BUILDOUT_90PCT_EVENT_KIND: str = "economy_focus_buildout_90pct"
ECONOMY_FOCUS_BUILDOUT_COMPLETE_EVENT_KIND: str = "economy_focus_buildout_complete"
ECONOMY_FOCUS_BUILDOUT_COMPLETE_MSG: str = "build-out complete: Starbases and Growth now behave the same"
GROWTH_BUILDOUT_WARN_PCT: float = 90.0


@runtime_checkable
class EconomyFocusConfigLike(Protocol):
    """Structural config interface exposing `economy_focus` and companion settings."""

    economy_focus: str
    economy_focus_growth_payback_days: float
    economy_focus_loan_starvation_hours: float


@runtime_checkable
class _PaybackFieldLike(Protocol):
    payback_window_days: float


@runtime_checkable
class _SinkFieldLike(Protocol):
    starbase_sink_enabled: bool


def normalize_economy_focus(
    value: object,
    *,
    default: str = DEFAULT_ECONOMY_FOCUS,
    strict: bool = False,
) -> str:
    """Normalize `economy_focus` to `'starbases'`, `'growth'`, or `'rank'`."""
    if value is None:
        return default
    if isinstance(value, str):
        raw = value.strip().lower()
        if not raw:
            return default
        if raw in VALID_ECONOMY_FOCUS_MODES:
            return raw
    if strict:
        raise ValueError(f"Unsupported economy_focus {value!r}; expected one of {VALID_ECONOMY_FOCUS_MODES}.")
    return default


def resolve_economy_focus(source: object) -> str:
    """Resolve normalized `economy_focus` from a config object or mapping (`'starbases'` fallback)."""
    if isinstance(source, EconomyFocusConfigLike):
        return normalize_economy_focus(source.economy_focus)
    if isinstance(source, Mapping):
        return normalize_economy_focus(source.get("economy_focus"))
    raw = getattr(source, "economy_focus", None) if source is not None else None
    return normalize_economy_focus(raw)


def is_growth_economy_focus(source: object) -> bool:
    """Return True when `source` selects `'growth'` mode."""
    return resolve_economy_focus(source) == ECONOMY_FOCUS_GROWTH


def is_rank_economy_focus(source: object) -> bool:
    """Return True when `source` selects `'rank'` mode."""
    return resolve_economy_focus(source) == ECONOMY_FOCUS_RANK


def is_growth_or_rank_economy_focus(source: object) -> bool:
    """Return True when `source` selects `'growth'` or `'rank'` (lender-first, CO-capped) mode."""
    return resolve_economy_focus(source) in (ECONOMY_FOCUS_GROWTH, ECONOMY_FOCUS_RANK)


def uses_demand_driven_furnaces(source: object) -> bool:
    """Return True when Blast furnaces run strictly demand-driven (`'rank'` mode only)."""
    return is_rank_economy_focus(source)


def resolve_growth_payback_days(source: object, *, default: float = DEFAULT_GROWTH_PAYBACK_DAYS) -> float:
    """Return clamped `economy_focus_growth_payback_days` in `[0.0, 365.0]`."""
    raw: object = None
    if isinstance(source, EconomyFocusConfigLike):
        raw = source.economy_focus_growth_payback_days
    elif isinstance(source, Mapping):
        raw = source.get("economy_focus_growth_payback_days")
    elif source is not None:
        raw = getattr(source, "economy_focus_growth_payback_days", None)
    val = coerce_finite_float(raw, default) if raw is not None else float(default)
    return round(min(365.0, max(0.0, val)), 4)


def effective_payback_window_days(source: object, *, default: float = 14.0) -> float:
    """Derive effective payback window (days) without mutating `source.payback_window_days`."""
    mode = resolve_economy_focus(source)
    if mode == ECONOMY_FOCUS_RANK:
        return 0.0
    if mode == ECONOMY_FOCUS_GROWTH:
        return resolve_growth_payback_days(source)
    raw: object = None
    if isinstance(source, _PaybackFieldLike):
        raw = source.payback_window_days
    elif isinstance(source, Mapping):
        raw = source.get("payback_window_days")
    elif source is not None:
        raw = getattr(source, "payback_window_days", None)
    val = coerce_finite_float(raw, default) if raw is not None else float(default)
    return round(min(365.0, max(0.0, val)), 4)


def effective_starbase_sink_enabled(source: object, *, default: bool = True) -> bool:
    """Derive effective Starbase sink enablement (`growth`/`rank` keep leftovers sink ON when enabled)."""
    if isinstance(source, _SinkFieldLike):
        return bool(source.starbase_sink_enabled)
    if isinstance(source, Mapping):
        raw = source.get("starbase_sink_enabled")
        return bool(raw) if isinstance(raw, bool) else bool(default)
    raw_attr = getattr(source, "starbase_sink_enabled", None) if source is not None else None
    return bool(raw_attr) if isinstance(raw_attr, bool) else bool(default)


def effective_loan_starvation_hours(source: object, *, default: float = DEFAULT_LOAN_STARVATION_HOURS) -> float:
    """Return clamped FIFO-1 colony loan starvation bound in hours (`[0.0, 720.0]`; `0` disables)."""
    raw: object = None
    if isinstance(source, EconomyFocusConfigLike):
        raw = source.economy_focus_loan_starvation_hours
    elif isinstance(source, Mapping):
        raw = source.get("economy_focus_loan_starvation_hours")
    elif source is not None:
        raw = getattr(source, "economy_focus_loan_starvation_hours", None)
    val = coerce_finite_float(raw, default) if raw is not None else float(default)
    return round(min(MAX_LOAN_STARVATION_HOURS, max(0.0, val)), 2)


def hub_lender_withholds_starbase_reserve(source: object) -> bool:
    """Return True in `'starbases'` mode (today's behavior), False in `'growth'` / `'rank'` (lender first)."""
    return not is_growth_or_rank_economy_focus(source)


def economy_focus_effective_key(source: object) -> tuple[str, float]:
    """Return canonical `(mode, effective_growth_payback_days)` for AI drift detection.

    Legacy saved plan metadata lacking `economy_focus` maps to `('starbases', 30.0)` so
    existing plans in default `'starbases'` mode never trigger spurious drift.
    """
    mode = resolve_economy_focus(source)
    if mode == ECONOMY_FOCUS_RANK:
        return mode, 0.0
    growth_pb = resolve_growth_payback_days(source) if mode == ECONOMY_FOCUS_GROWTH else DEFAULT_GROWTH_PAYBACK_DAYS
    return mode, growth_pb


def format_economy_focus_label(mode: object) -> str:
    """Return human-readable label (`'Rank'`, `'Growth'`, or `'Starbases'`)."""
    norm = normalize_economy_focus(mode)
    if norm == ECONOMY_FOCUS_RANK:
        return "Rank"
    return "Growth" if norm == ECONOMY_FOCUS_GROWTH else "Starbases"


__all__ = [
    "DEFAULT_ECONOMY_FOCUS",
    "DEFAULT_GROWTH_PAYBACK_DAYS",
    "DEFAULT_LOAN_STARVATION_HOURS",
    "ECONOMY_FOCUS_BUILDOUT_90PCT_EVENT_KIND",
    "ECONOMY_FOCUS_BUILDOUT_COMPLETE_EVENT_KIND",
    "ECONOMY_FOCUS_BUILDOUT_COMPLETE_MSG",
    "ECONOMY_FOCUS_EVENT_KIND",
    "ECONOMY_FOCUS_GROWTH",
    "ECONOMY_FOCUS_GROWTH_PROGRESS_META_KEY",
    "ECONOMY_FOCUS_LOAN_WAITS_META_KEY",
    "ECONOMY_FOCUS_RANK",
    "ECONOMY_FOCUS_SAMPLE_EVENT_KIND",
    "ECONOMY_FOCUS_STARBASES",
    "EconomyFocusConfigLike",
    "GROWTH_BUILDOUT_WARN_PCT",
    "LOAN_SHORT_REPORT_THRESHOLD_HOURS",
    "MAX_LOAN_STARVATION_HOURS",
    "VALID_ECONOMY_FOCUS_MODES",
    "economy_focus_effective_key",
    "effective_loan_starvation_hours",
    "effective_payback_window_days",
    "effective_starbase_sink_enabled",
    "format_economy_focus_label",
    "hub_lender_withholds_starbase_reserve",
    "is_growth_economy_focus",
    "is_growth_or_rank_economy_focus",
    "is_rank_economy_focus",
    "normalize_economy_focus",
    "resolve_economy_focus",
    "resolve_growth_payback_days",
    "uses_demand_driven_furnaces",
]
