"""Value-per-browser-second catch-up ranking helpers (stdlib + core coercion only)."""

from __future__ import annotations

from collections.abc import Mapping
import math

from backend.core.coercion import coerce_finite_float, coerce_int

DEFAULT_BROWSER_SECONDS_PER_PAGE: float = 3.0
DEFAULT_DISPATCH_PAGES_BY_KIND: Mapping[str, float] = {
    "ATTACK": 3.0,
    "TRANSPORT": 3.5,
    "STATION": 3.5,
    "RECYCLE": 5.0,
    "THROTTLE_BUILDING": 3.5,
    "ESCAPE_FLIGHT": 3.5,
    "SPY": 2.0,
}
_MIN_EST_PAGES: float = 1.0
_MAX_EST_PAGES: float = 20.0


def is_blast_furnace_on_throttle(act: object) -> bool:
    """Return True when `act` is a non-P3 `THROTTLE_BUILDING` switching a Blast furnace ON (`target_id == 2`, `> 0%`)."""
    kind = str(getattr(act, "kind", "") or "").strip().upper()
    prio = str(getattr(act, "priority", "") or "").strip().upper()
    if kind != "THROTTLE_BUILDING" or prio == "P3":
        return False
    target_id = coerce_int(getattr(act, "target_id", None), 0)
    target_level = coerce_int(getattr(act, "target_level", None), 0)
    return target_id == 2 and target_level > 0


def action_cost_resource_total(act: object) -> int:
    """Return total resource sum (`pig_iron + metal + kryptonite + spice`) carried or spent by `act`."""
    cost = getattr(act, "cost", None)
    if cost is None:
        return 0
    return sum(max(0, coerce_int(getattr(cost, key, 0), 0)) for key in ("pig_iron", "metal", "kryptonite", "spice"))


def hub_convoy_cost_rph(act: object, duration_h: float | None) -> float:
    """Return gross `res/h` for a `Hub convoy:` `TRANSPORT` from `cost / duration_h` when finite."""
    if (
        str(getattr(act, "kind", "") or "").strip().upper() != "TRANSPORT"
        or not str(getattr(act, "reason", "") or "").startswith("Hub convoy:")
        or duration_h is None
        or not math.isfinite(duration_h)
        or duration_h <= 0.0
    ):
        return 0.0
    tot = action_cost_resource_total(act)
    return float(tot) / float(duration_h) if tot > 0 else 0.0


def estimated_dispatch_pages(kind: object, state: object | None = None) -> float:
    """Return estimated browser pages per dispatch for `kind`, preferring measured 7-day telemetry when present."""
    kind_u = str(kind or "").strip().upper()
    rs = getattr(state, "raid_stats", None) if state is not None else None
    if isinstance(rs, Mapping):
        pce = rs.get("page_cost_economics")
        est_map = pce.get("est_pages") if isinstance(pce, Mapping) else None
        if isinstance(est_map, Mapping):
            raw = est_map.get(kind_u)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                val = coerce_finite_float(raw, 0.0)
                if val > 0.0:
                    return min(_MAX_EST_PAGES, max(_MIN_EST_PAGES, float(val)))
    return float(DEFAULT_DISPATCH_PAGES_BY_KIND.get(kind_u, 4.0))


def estimated_dispatch_browser_seconds(kind: object, state: object | None = None) -> float:
    """Return expected wall browser-seconds to execute one `kind` action in Chrome."""
    return max(1.0, estimated_dispatch_pages(kind, state=state) * DEFAULT_BROWSER_SECONDS_PER_PAGE)


def value_per_browser_second(rph: float, kind: object, state: object | None = None) -> float:
    """Convert priced `res/h` into `res/s` per browser-second for catch-up backlog ranking."""
    eff_rph = coerce_finite_float(rph, 0.0)
    if not math.isfinite(eff_rph) or eff_rph <= 0.0:
        return 0.0
    res_per_sec = eff_rph / 3_600.0
    return res_per_sec / estimated_dispatch_browser_seconds(kind, state=state)


__all__ = [
    "DEFAULT_BROWSER_SECONDS_PER_PAGE",
    "DEFAULT_DISPATCH_PAGES_BY_KIND",
    "action_cost_resource_total",
    "estimated_dispatch_browser_seconds",
    "estimated_dispatch_pages",
    "hub_convoy_cost_rph",
    "is_blast_furnace_on_throttle",
    "value_per_browser_second",
]
