"""Targeted Spacia galaxy-view breakdown & checks-per-100-views formatting for mission scoreboard."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from scripts._plan_outcomes_metrics import PageSample, Period, pages_by_purpose

SWEEP_GALAXY_PURPOSES: frozenset[str] = frozenset(
    {"galaxy", "scan_galaxy", "galaxy_sweep", "auto_sweep", "manual_sweep", "sweep"}
)


def normalize_galaxy_view_kind(purpose: str) -> str:
    """Bucket a `page_purpose` label into `targeted_spacia`, `sweep`, `recycle`, `attack`, `spy`, `alien`, or `other`."""
    low = str(purpose or "").strip().lower()
    if low == "targeted_spacia":
        return "targeted_spacia"
    if low in SWEEP_GALAXY_PURPOSES:
        return "sweep"
    if low in ("recycle", "attack", "spy"):
        return low
    if low.startswith("alien"):
        return "alien"
    return "other"


def galaxy_views_for_period(
    galaxy_page_samples: Sequence[PageSample], period: Period, *, gates_detected: int = 0
) -> dict[str, object]:
    """Per-period `internalGalaxy` hits broken down by normalized caller kind + gate check rate."""
    if not any(period.holds(ts) for ts, _, _ in galaxy_page_samples):
        return {
            "has_galaxy_views_ledger": False,
            "total": float("nan"),
            "non_sweep_total": float("nan"),
            "targeted_views": float("nan"),
            "checks_per_100_targeted_views": float("nan"),
            "by_kind": {},
        }
    by_kind: dict[str, float] = {}
    for raw_k, cnt in pages_by_purpose(galaxy_page_samples, period).items():
        bucket = normalize_galaxy_view_kind(raw_k)
        by_kind[bucket] = by_kind.get(bucket, 0.0) + float(cnt)
    ordered = dict(sorted(by_kind.items(), key=lambda item: (-item[1], item[0])))
    total = sum(ordered.values())
    targeted_views = float(ordered.get("targeted_spacia", 0.0))
    checks_100 = (100.0 * float(gates_detected) / targeted_views) if targeted_views > 0.0 else float("nan")
    return {
        "has_galaxy_views_ledger": True,
        "total": total,
        "non_sweep_total": total - ordered.get("sweep", 0.0),
        "targeted_views": targeted_views,
        "checks_per_100_targeted_views": checks_100,
        "by_kind": ordered,
    }


def targeted_checks_for_window(
    page_samples: Sequence[PageSample], window: Period, *, gates_detected: int
) -> tuple[float, float]:
    """Return `(targeted_views, checks_per_100_targeted_views)` across `window`."""
    targeted = float(pages_by_purpose(page_samples, window).get("targeted_spacia", 0.0))
    checks_100 = (100.0 * float(gates_detected) / targeted) if targeted > 0.0 else float("nan")
    return targeted, checks_100


def format_galaxy_views_day_line(gv: Mapping[str, object], num_fn: Callable[..., str]) -> str:
    """Format daily `galaxy hits by kind` scoreboard line with checks per 100 targeted views."""
    if not bool(gv.get("has_galaxy_views_ledger")):
        return "-"
    by_k = gv.get("by_kind")
    gv_parts = (
        ", ".join(f"{k} {int(float(v)):,}" for k, v in by_k.items() if isinstance(v, (int, float)))
        if isinstance(by_k, Mapping) and by_k
        else "-"
    )
    tv = gv.get("targeted_views")
    chk_tail = (
        f", {num_fn(gv.get('checks_per_100_targeted_views'), digits=2)} checks/100 targeted"
        if isinstance(tv, (int, float)) and not isinstance(tv, bool) and float(tv) > 0.0
        else ""
    )
    return f"{num_fn(gv.get('total'))} (non-sweep {num_fn(gv.get('non_sweep_total'))}{chk_tail}): {gv_parts}"


def format_targeted_header_line(ge: Mapping[str, object], num_fn: Callable[..., str]) -> str:
    """Format top-level `targeted spacia views` scoreboard summary line."""
    return (
        f"    targeted spacia views      {num_fn(ge.get('targeted_views'))} targeted "
        f"({num_fn(ge.get('checks_per_100_targeted_views'), digits=2)} checks/100 targeted views)"
    )
