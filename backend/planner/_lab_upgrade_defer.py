"""Scheduled Research lab upgrade lookup and over-100d research deferral helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import datetime as dt
import math
import time
from typing import Protocol

from backend.core import catalog
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.coords import normalize_coords
from backend.core.model import GameState, PlanetState, Resources


class QueueEntryDeferLike(Protocol):
    """Minimal research queue entry interface for lab-upgrade deferral checks."""

    @property
    def position(self) -> int: ...

    @property
    def research_key(self) -> str: ...

    @property
    def research_name(self) -> str: ...

    @property
    def target_level(self) -> int: ...

    @property
    def entry_class(self) -> str: ...

    @property
    def state(self) -> str: ...

    @property
    def can_start_now(self) -> bool: ...

    @property
    def lab_seconds(self) -> float: ...


def allow_research_without_offer(
    state: GameState,
    config: object,
    *,
    is_lab_active: bool,
    allow_multi: bool,
) -> bool:
    """Return True when research starts use planner's own pad/idle math instead of cached offers."""
    planner_mode_norm = str(getattr(config, "planner_mode", "priority") or "").strip().lower()
    multi_planet_account = len(state.planets) > 1 and allow_multi
    return bool(
        getattr(config, "ai_adaptive_execution", False)
        or planner_mode_norm == "ai_planner"
        or multi_planet_account
        or not is_lab_active
    )


def fmt_dur_short(seconds: float | None) -> str:
    """Format duration in seconds into compact ``s``/``min``/``h``/``d`` units."""
    if seconds is None or not math.isfinite(seconds) or seconds < 0.0:
        return "ETA unknown"
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{max(1, round(s / 60.0))} min"
    if s < 48 * 3600:
        return f"{seconds / 3600.0:.1f}h"
    return f"{seconds / 86400.0:.1f}d"


def is_over_speedup_cliff(research_key: str, target_level: int) -> bool:
    """Return True when ``(research_key, target_level)`` base time exceeds the 100d speedup cutoff."""
    levels = (catalog.RESEARCH_BY_ID.get(str(research_key or "").strip()) or {}).get("levels")
    row = levels.get(coerce_int(target_level, 0)) if isinstance(levels, Mapping) else None
    base_s = coerce_finite_float(row.get("base_time_s") if isinstance(row, Mapping) else None, 0.0)
    return base_s > catalog.RESEARCH_SPEEDUP_MAX_BASE_SECONDS


def _resolve_ai_plan_base_ts(ai_plan_result: Mapping[str, object], fallback_ts: float) -> float:
    summary = ai_plan_result.get("summary")
    if isinstance(summary, Mapping):
        snap_ts = coerce_finite_float(summary.get("live_snapshot_ts"), 0.0)
        if snap_ts > 0.0:
            return snap_ts
    gen_raw = ai_plan_result.get("generated_at")
    if isinstance(gen_raw, str) and gen_raw.strip():
        try:
            return dt.datetime.fromisoformat(gen_raw.strip()).timestamp()
        except ValueError:
            pass
    return fallback_ts


def _ai_step_finish_seconds(step: Mapping[str, object]) -> float | None:
    fin = coerce_finite_float(step.get("finish_sec"), -1.0)
    if fin >= 0.0:
        return fin
    fin_h = coerce_finite_float(step.get("finish_hours"), -1.0)
    if fin_h >= 0.0:
        return fin_h * 3600.0
    st = coerce_finite_float(step.get("start_sec"), -1.0)
    dur = coerce_finite_float(step.get("duration_sec"), -1.0)
    if st >= 0.0 and dur >= 0.0:
        return st + dur
    return None


def next_planned_lab_upgrade_eta_seconds(
    state: GameState,
    lab_planet: PlanetState | None,
    ai_plan_result: Mapping[str, object] | None,
    *,
    now_ts: float | None = None,
) -> float | None:
    """Return shortest ETA in seconds to a higher scheduled Research lab level on ``lab_planet``."""
    if lab_planet is None:
        return None
    eff_now = float(now_ts) if now_ts is not None else (coerce_finite_float(state.timestamp, 0.0) or time.time())
    cur_b8 = max(0, lab_planet.building_level(8))
    lab_pid = int(lab_planet.planet_id)
    lab_coords = normalize_coords(str(lab_planet.coords or ""))
    etas: list[float] = []

    for job in state.active_queues or ():
        if str(job.category or "").lower() != "building":
            continue
        is_lab_job = job.building_id == 8 or "research lab" in str(job.name or "").lower()
        if not is_lab_job or coerce_int(job.target_level, 0) <= cur_b8:
            continue
        q_coords = normalize_coords(str(job.origin_coords or ""))
        if q_coords and lab_coords and q_coords != lab_coords:
            continue
        if job.finish_ts is not None and math.isfinite(float(job.finish_ts)):
            etas.append(max(0.0, float(job.finish_ts) - eff_now))
        elif job.remaining_seconds is not None and math.isfinite(float(job.remaining_seconds)):
            etas.append(max(0.0, float(job.remaining_seconds)))

    if isinstance(ai_plan_result, Mapping):
        raw_steps = ai_plan_result.get("steps")
        if isinstance(raw_steps, Sequence) and not isinstance(raw_steps, (str, bytes)):
            base_ts = _resolve_ai_plan_base_ts(ai_plan_result, eff_now)
            for step in raw_steps:
                if not isinstance(step, Mapping):
                    continue
                if str(step.get("kind") or "").upper() != "BUILD":
                    continue
                if str(step.get("entity_key") or "").strip() != "b8":
                    continue
                if coerce_int(step.get("target_level"), 0) <= cur_b8:
                    continue
                step_pid = coerce_int(step.get("planet_id"), 0)
                step_coords = normalize_coords(str(step.get("planet_coords") or ""))
                if step_pid != lab_pid and not (lab_coords and step_coords == lab_coords):
                    continue
                fin_sec = _ai_step_finish_seconds(step)
                if fin_sec is None:
                    continue
                eta_s = (base_ts + fin_sec) - eff_now
                if eta_s >= -3600.0:
                    etas.append(max(0.0, eta_s))
    return min(etas) if etas else None


def pick_shorter_startable_entry[T: QueueEntryDeferLike](
    candidates: Sequence[T],
    cliff_lab_seconds: float,
) -> T | None:
    """Pick the highest-ranked startable shorter entry, preferring entries below the 100d cliff."""
    non_cliff = [
        e
        for e in candidates
        if e.state == "next"
        and e.can_start_now
        and e.lab_seconds < cliff_lab_seconds
        and not is_over_speedup_cliff(e.research_key, e.target_level)
    ]
    if non_cliff:
        return non_cliff[0]
    shorter = [e for e in candidates if e.state == "next" and e.can_start_now and e.lab_seconds < cliff_lab_seconds]
    return shorter[0] if shorter else None


def select_when_first_ready[T: QueueEntryDeferLike](
    unblocked: Sequence[T],
    *,
    needed_hold_s: float,
    next_higher_lab_eta_s: float | None,
    lab_upgrade_defer_hours: float,
    fmt_dur_fn: Callable[[float | None], str],
) -> tuple[T, T | None, None, str]:
    """Resolve selection when ``unblocked[0]`` is ready (hold priority and lab-upgrade deferral)."""
    first_unblocked = unblocked[0]
    if needed_hold_s > 0.0:
        hold_pick = next((e for e in unblocked if e.state == "next" and e.lab_seconds >= needed_hold_s), None)
        if hold_pick is not None:
            return (
                hold_pick,
                None,
                None,
                (
                    f"#{hold_pick.position} {hold_pick.research_name} {hold_pick.target_level} "
                    f"(Space Pass >= {needed_hold_s / 86400.0:.0f}d claim-hold priority)"
                ),
            )
    defer_limit_s = max(0.0, float(lab_upgrade_defer_hours)) * 3600.0
    if (
        defer_limit_s > 0.0
        and next_higher_lab_eta_s is not None
        and next_higher_lab_eta_s <= defer_limit_s
        and first_unblocked.entry_class != "A"
        and is_over_speedup_cliff(first_unblocked.research_key, first_unblocked.target_level)
    ):
        shorter = pick_shorter_startable_entry(unblocked[1:], first_unblocked.lab_seconds)
        if shorter is not None:
            return (
                shorter,
                first_unblocked,
                None,
                (
                    f"#{first_unblocked.position} {first_unblocked.research_name} {first_unblocked.target_level} "
                    f"(>100d cliff) deferred for Lab upgrade (~{fmt_dur_fn(next_higher_lab_eta_s)}) -> "
                    f"#{shorter.position} {shorter.research_name} {shorter.target_level} started"
                ),
            )
    return (
        first_unblocked,
        None,
        None,
        f"#{first_unblocked.position} {first_unblocked.research_name} {first_unblocked.target_level}",
    )


def fmt_missing_resources(missing: Resources) -> str:
    """Format non-zero missing resources for waiting queue entries."""
    parts: list[str] = []
    for amt, label in (
        (missing.pig_iron, "Pig iron"),
        (missing.metal, "Metal"),
        (missing.kryptonite, "Kryptonite"),
        (missing.spice, "Spice"),
    ):
        if amt > 0:
            parts.append(f"{amt:,} {label}")
    return ", ".join(parts)


def compute_resource_eta_seconds(
    missing: Resources,
    rates_hr: Mapping[str, object],
) -> float | None:
    """Return max seconds until all missing resources are produced (`None` if zero inflow)."""
    if missing.is_zero():
        return 0.0
    etas: list[float] = []
    for amt, rate_key in (
        (missing.pig_iron, "pig_iron_per_hr"),
        (missing.metal, "metal_per_hr"),
        (missing.kryptonite, "kryptonite_per_hr"),
        (missing.spice, "spice_per_hr"),
    ):
        if amt <= 0:
            continue
        r_hr = coerce_finite_float(rates_hr.get(rate_key), 0.0)
        if r_hr <= 0.0:
            return None
        etas.append((float(amt) / r_hr) * 3600.0)
    return max(etas) if etas else 0.0


def offer_by_rkey(state: GameState) -> dict[str, object]:
    """Index `state.research_offers` by canonical `research_key`."""
    out: dict[str, object] = {}
    for off in state.research_offers or ():
        rk = str(getattr(off, "research_key", "") or "").strip()
        if rk:
            out[rk] = off
    return out


def offer_duration_seconds(offer: object | None, target_level: int) -> float | None:
    """Return live offer duration in seconds when `offer.target_level` matches `target_level`."""
    if offer is None:
        return None
    if coerce_int(getattr(offer, "target_level", target_level), target_level) != target_level:
        return None
    raw = coerce_finite_float(getattr(offer, "duration_seconds", 0.0), 0.0)
    return raw if raw > 0.0 else None
