"""SpaceInvasion Classic shipyard unit timing and 48-hour queue-package clamp helpers."""

from __future__ import annotations

from collections.abc import Mapping
import math

from backend.core import catalog

MAX_SHIPYARD_QUEUE_SECONDS: float = 48.0 * 3600.0  # 172,800 s


def shipyard_time_divisor(wf_level: int, micro_level: int = 0, speedup: float = 1.0) -> float:
    """Return effective shipyard speed divisor ``max(1, b9) * 2^b17 * speedup``."""
    b9_mult = float(max(1, catalog.safe_int(wf_level, 0)))
    b17_clamped = max(0, min(60, catalog.safe_int(micro_level, 0)))
    micro_mult = float(2**b17_clamped)
    sp = (
        float(speedup) if isinstance(speedup, (int, float)) and math.isfinite(float(speedup)) and speedup > 0.0 else 1.0
    )
    return max(1.0, b9_mult * micro_mult * sp)


def _resolve_ship_base_build_seconds(ship_key_or_id: int | str) -> float | None:
    if isinstance(ship_key_or_id, bool):
        return None
    slug: str | None = None
    if isinstance(ship_key_or_id, int):
        slug = catalog.SHIP_SLUG_BY_KEY.get(f"s{ship_key_or_id}")
    else:
        raw = str(ship_key_or_id or "").strip()
        if not raw:
            return None
        if raw.isascii() and raw.isdigit():
            slug = catalog.SHIP_SLUG_BY_KEY.get(f"s{int(raw)}")
        else:
            slug = catalog.resolve_ship_slug(raw) or raw
    if not slug:
        return None
    info = catalog.SHIPS.get(slug) or catalog.resolve_unit("ships", slug)
    if not isinstance(info, Mapping):
        return None
    raw_base = info.get("base_build_time_s")
    if not isinstance(raw_base, (int, float)) or isinstance(raw_base, bool):
        return None
    base_s = float(raw_base)
    return base_s if math.isfinite(base_s) and base_s > 0.0 else None


def ship_unit_build_seconds(
    ship_key_or_id: int | str,
    *,
    wf_level: int,
    micro_level: int = 0,
    speedup: float = 1.0,
) -> float | None:
    """Return build duration in seconds for a single unit of ``ship_key_or_id``."""
    base_s = _resolve_ship_base_build_seconds(ship_key_or_id)
    if base_s is None:
        return None
    divisor = shipyard_time_divisor(wf_level, micro_level, speedup)
    unit_s = base_s / divisor
    return unit_s if math.isfinite(unit_s) and unit_s > 0.0 else None


def max_ship_order_quantity_48h(
    ship_key_or_id: int | str,
    *,
    wf_level: int,
    micro_level: int = 0,
    speedup: float = 1.0,
) -> int | None:
    """Return ``max(1, floor(48h / unit_build_time_s))`` for a single shipyard order package."""
    unit_s = ship_unit_build_seconds(ship_key_or_id, wf_level=wf_level, micro_level=micro_level, speedup=speedup)
    if unit_s is None:
        return None
    # Small float tolerance avoids losing an exact boundary unit to IEEE rounding.
    units = int(math.floor((MAX_SHIPYARD_QUEUE_SECONDS + 1e-9) / unit_s))
    return max(1, units)


def clamp_ship_build_quantity(
    qty: int,
    ship_key_or_id: int | str,
    *,
    wf_level: int,
    micro_level: int = 0,
    speedup: float = 1.0,
) -> int:
    """Clamp requested ship quantity to the 48-hour queue package limit (minimum 1)."""
    wanted = max(1, catalog.cap_json_int(catalog.safe_int(qty, 1)))
    max_units = max_ship_order_quantity_48h(
        ship_key_or_id,
        wf_level=wf_level,
        micro_level=micro_level,
        speedup=speedup,
    )
    if max_units is None:
        return wanted
    return max(1, min(wanted, max_units))


def max_ship_order_quantity_before_end(
    ship_key_or_id: int | str,
    *,
    wf_level: int,
    micro_level: int = 0,
    speedup: float = 1.0,
    queued_hours: float = 0.0,
    rem_end_hours: float | None = None,
) -> int | None:
    """Return max whole ships completing strictly at/before ``rem_end_hours`` (`None` when no end date)."""
    if rem_end_hours is None:
        return None
    if rem_end_hours <= 0.0:
        return 0
    unit_s = ship_unit_build_seconds(
        ship_key_or_id,
        wf_level=wf_level,
        micro_level=micro_level,
        speedup=speedup,
    )
    if unit_s is None or unit_s <= 0.0:
        return 0
    avail_s = float(rem_end_hours) * 3600.0 - max(0.0, float(queued_hours)) * 3600.0
    if avail_s + 1e-6 < unit_s:
        return 0
    return max(0, int(math.floor((avail_s + 1e-6) / unit_s)))


def clamp_ship_quantity_for_end_date(
    qty: int,
    ship_key_or_id: int | str,
    *,
    wf_level: int,
    micro_level: int = 0,
    speedup: float = 1.0,
    queued_hours: float = 0.0,
    rem_end_hours: float | None = None,
) -> int:
    """Clamp ``qty`` so queued work + order finishes at/before ``rem_end_hours`` (``0`` if none fits)."""
    wanted = max(0, int(qty))
    if wanted <= 0 or rem_end_hours is None:
        return wanted
    max_fit = max_ship_order_quantity_before_end(
        ship_key_or_id,
        wf_level=wf_level,
        micro_level=micro_level,
        speedup=speedup,
        queued_hours=queued_hours,
        rem_end_hours=rem_end_hours,
    )
    return wanted if max_fit is None else min(wanted, max_fit)


__all__ = [
    "MAX_SHIPYARD_QUEUE_SECONDS",
    "clamp_ship_build_quantity",
    "clamp_ship_quantity_for_end_date",
    "max_ship_order_quantity_before_end",
    "max_ship_order_quantity_48h",
    "ship_unit_build_seconds",
    "shipyard_time_divisor",
]
