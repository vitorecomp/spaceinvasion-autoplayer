"""Just-in-time Research lab (`b8`) schedule math and live-reconciliation deferral helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import datetime as dt
from typing import Protocol, runtime_checkable

from backend.core import catalog as game_data
from backend.core.coercion import coerce_finite_float, coerce_int, coerce_optional_finite_float, coerce_optional_int
from backend.core.coords import normalize_coords
from backend.core.quiet_hours import minute_in_quiet_window, normalize_quiet_hours_utc, parse_quiet_window_minutes
from backend.core.research_queue_state import (
    active_research_offers_suppressed,
    is_research_job_active,
    resolve_research_ref_ts,
)
from backend.planner.ai._types import (
    GameStateLike,
    PlanetLike,
    parse_queue_remaining_seconds,
    resolve_research_job_key_and_target,
    safe_speedup,
)
from backend.planner.config_optimizer import build_monotonic_base_times, building_time_divisor, research_catalog

LAB_JIT_BUFFER_HOURS: float = 6.0
LAB_JIT_LEAD_HOURS: float = 48.0
_QUIET_PRE_START_MARGIN_SECONDS: float = 60.0


@runtime_checkable
class _QuietHoursConfigLike(Protocol):
    """Structural protocol for config objects carrying `operator_quiet_hours_utc`."""

    @property
    def operator_quiet_hours_utc(self) -> str: ...


@dataclass(frozen=True, slots=True)
class LabJitSchedule:
    """UTC epoch schedule for a JIT Research lab upgrade chain under an active research job."""

    research_end_ts: float
    chain_build_seconds: float
    buffer_seconds: float
    lead_seconds: float
    nominal_start_ts: float
    planned_start_ts: float
    reserve_start_ts: float


def extract_quiet_hours_utc(source: object | None) -> str:
    """Safely extract and normalize `operator_quiet_hours_utc` from a config or mapping."""
    raw: object = ""
    if isinstance(source, Mapping):
        raw = source.get("operator_quiet_hours_utc", "")
    elif isinstance(source, _QuietHoursConfigLike):
        raw = source.operator_quiet_hours_utc
    if not isinstance(raw, str) or not raw.strip():
        return ""
    try:
        return normalize_quiet_hours_utc(raw)
    except ValueError:
        return ""


def pull_before_quiet_hours(ts: float, quiet_hours_utc: str) -> float:
    """Shift UTC epoch `ts` to 1 minute before quiet hours open when `ts` falls inside `quiet_hours_utc`."""
    if ts <= 0.0 or not quiet_hours_utc:
        return ts
    try:
        window = parse_quiet_window_minutes(quiet_hours_utc)
    except ValueError:
        return ts
    if window is None:
        return ts
    utc_dt = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc)
    if not minute_in_quiet_window(utc_dt.hour * 60 + utc_dt.minute, quiet_hours_utc):
        return ts
    start_m, end_m = window
    cur_s = (utc_dt.hour * 3600.0) + (utc_dt.minute * 60.0) + float(utc_dt.second) + (utc_dt.microsecond / 1_000_000.0)
    start_s = float(start_m) * 60.0
    if start_m < end_m:
        elapsed = cur_s - start_s
    else:
        elapsed = (cur_s - start_s) if cur_s >= start_s else (cur_s + (86_400.0 - start_s))
    return max(0.0, ts - elapsed - _QUIET_PRE_START_MARGIN_SECONDS)


def compute_lab_jit_schedule(
    research_end_ts: float,
    chain_build_seconds: float,
    *,
    buffer_seconds: float = LAB_JIT_BUFFER_HOURS * 3600.0,
    lead_seconds: float = LAB_JIT_LEAD_HOURS * 3600.0,
    quiet_hours_utc: str = "",
) -> LabJitSchedule:
    """Compute nominal start, quiet-hours-adjusted planned start, and reserve-window start epochs."""
    eff_build = max(0.0, float(chain_build_seconds))
    eff_buf = max(0.0, float(buffer_seconds))
    eff_lead = max(0.0, float(lead_seconds))
    norm_quiet = extract_quiet_hours_utc({"operator_quiet_hours_utc": quiet_hours_utc}) if quiet_hours_utc else ""
    nominal_start_ts = float(research_end_ts) - eff_build - eff_buf
    planned_start_ts = pull_before_quiet_hours(nominal_start_ts, norm_quiet) if nominal_start_ts > 0.0 else 0.0
    return LabJitSchedule(
        research_end_ts=float(research_end_ts),
        chain_build_seconds=eff_build,
        buffer_seconds=eff_buf,
        lead_seconds=eff_lead,
        nominal_start_ts=nominal_start_ts,
        planned_start_ts=planned_start_ts,
        reserve_start_ts=planned_start_ts - eff_lead,
    )


def _cached_base_seconds(cache: dict[str, dict[int, float]], key: str, level: int) -> float:
    if key not in cache:
        raw = game_data.BUILDING_BY_ID.get(int(key[1:])) if key.startswith("b") else game_data.RESEARCH_BY_ID.get(key)
        lmap = raw.get("levels") or {} if isinstance(raw, Mapping) else {}
        top = max(int((raw.get("max_table_level") if isinstance(raw, Mapping) else 0) or len(lmap)), level)
        cache[key] = build_monotonic_base_times(lmap, top) if lmap else {}
    return float(cache[key].get(level, 0.0))


def active_research_remaining_seconds(state: GameStateLike | None, *, now_ts: float | None = None) -> float:
    """Return wall-clock remaining seconds on any active global research job at `now_ts` (0.0 if idle)."""
    if state is None:
        return 0.0
    ref_ts = resolve_research_ref_ts(state, now_ts=now_ts)
    snap_ts = max(0.0, coerce_finite_float(state.timestamp, 0.0))
    elapsed = max(0.0, ref_ts - snap_ts) if (ref_ts > 0.0 and snap_ts > 0.0) else 0.0
    speedup = safe_speedup(state, {})
    lab_b8 = max((p.building_level(8) for p in (state.planets or ())), default=0)
    name_to_rkey = {game_data.normalize_unit_key(str(info["name"])): str(rkey) for rkey, info in research_catalog()}
    base_cache: dict[str, dict[int, float]] = {}
    max_rem, seen_res = 0.0, set[tuple[str, int]]()

    for job in state.active_queues or ():
        if not is_research_job_active(job, ref_ts=ref_ts):
            continue
        rkey, _cur, tgt = resolve_research_job_key_and_target(
            str(job.name or ""), job.target_level, name_to_rkey, state.researches or {}
        )
        if rkey:
            seen_res.add((rkey, tgt))
        fin_ts = coerce_optional_finite_float(job.finish_ts)
        if fin_ts is not None and fin_ts > 0.0 and ref_ts > 0.0:
            rem_s = max(0.0, fin_ts - ref_ts)
        else:
            fb_s = (
                max(1.0, game_data.research_seconds(_cached_base_seconds(base_cache, rkey, tgt), lab_b8, speedup))
                if rkey
                else 0.0
            )
            rem_s = max(0.0, parse_queue_remaining_seconds(job, state_ts=snap_ts, fallback_seconds=fb_s) - elapsed)
        max_rem = max(max_rem, rem_s)

    if not active_research_offers_suppressed(state, now_ts=ref_ts):
        for roff in state.research_offers or ():
            if not roff.active:
                continue
            rkey = str(roff.research_key or "").strip()
            if rkey and rkey in game_data.RESEARCH_BY_ID:
                cur = max(0, int((state.researches or {}).get(rkey, 0) or 0))
                tgt = max(cur + 1, coerce_int(roff.target_level, cur + 1))
                if (rkey, tgt) not in seen_res:
                    est_s = max(
                        1.0, game_data.research_seconds(_cached_base_seconds(base_cache, rkey, tgt), lab_b8, speedup)
                    )
                    max_rem = max(max_rem, max(0.0, est_s - elapsed))
    return round(max_rem, 2)


def planned_lab_chain_build_seconds(
    state: GameStateLike,
    lab_planet: PlanetLike,
    steps: Sequence[Mapping[str, object]],
    *,
    in_flight_b8_level: int = 0,
) -> float:
    """Sum exact build seconds for all remaining planned `b8` levels on `lab_planet`."""
    cur_eff = max(lab_planet.building_level(8), max(0, int(in_flight_b8_level)))
    lab_pid, lab_coords = int(lab_planet.planet_id), normalize_coords(str(lab_planet.coords or ""))
    max_tgt = cur_eff
    for step in steps:
        if str(step.get("kind") or "").strip().upper() != "BUILD" or str(step.get("entity_key") or "").strip() != "b8":
            continue
        step_pid = coerce_optional_int(step.get("planet_id"), None)
        step_coords = normalize_coords(str(step.get("planet_coords") or ""))
        if not ((step_pid is not None and step_pid == lab_pid) or (lab_coords and step_coords == lab_coords)):
            continue
        max_tgt = max(max_tgt, coerce_int(step.get("target_level"), 0))
    if max_tgt <= cur_eff:
        return 0.0
    divisor = float(
        building_time_divisor(lab_planet.building_level(7), lab_planet.building_level(17), safe_speedup(state, {}))
    )
    base_cache: dict[str, dict[int, float]] = {}
    return round(
        sum(
            max(1.0, _cached_base_seconds(base_cache, "b8", lvl) / max(1e-9, divisor))
            for lvl in range(cur_eff + 1, max_tgt + 1)
        ),
        2,
    )


def is_lab_upgrade_deferred_live(
    state: GameStateLike,
    lab_planet: PlanetLike | None,
    steps: Sequence[Mapping[str, object]],
    config: object | None,
    *,
    in_flight_b8_level: int = 0,
    now_ts: float | None = None,
    buffer_hours: float = LAB_JIT_BUFFER_HOURS,
    lead_hours: float = LAB_JIT_LEAD_HOURS,
) -> bool:
    """Return True when Hub `b8` should be deferred (no build or reserve) until the JIT lead window."""
    if lab_planet is None:
        return False
    rem_s = active_research_remaining_seconds(state, now_ts=now_ts)
    if rem_s <= 0.0:
        return False
    chain_build_s = planned_lab_chain_build_seconds(state, lab_planet, steps, in_flight_b8_level=in_flight_b8_level)
    if chain_build_s <= 0.0:
        return False
    buf_s, lead_s = max(0.0, float(buffer_hours)) * 3600.0, max(0.0, float(lead_hours)) * 3600.0
    ref_ts = resolve_research_ref_ts(state, now_ts=now_ts)
    if ref_ts > 0.0:
        sched = compute_lab_jit_schedule(
            ref_ts + rem_s,
            chain_build_s,
            buffer_seconds=buf_s,
            lead_seconds=lead_s,
            quiet_hours_utc=extract_quiet_hours_utc(config),
        )
        return ref_ts < sched.reserve_start_ts
    return rem_s > chain_build_s + buf_s + lead_s


def deferred_lab_planet_target(
    state: GameStateLike,
    lab_planet: PlanetLike | None,
    steps: Sequence[Mapping[str, object]],
    config: object | None,
    in_flight_buildings: Mapping[int, Mapping[str, int]],
    *,
    now_ts: float | None = None,
) -> tuple[int, str] | None:
    """Return `(planet_id, normalized_coords)` of `lab_planet` when Hub `b8` is JIT-deferred, else `None`."""
    if lab_planet is None:
        return None
    lab_pid = int(lab_planet.planet_id)
    in_fl_b8 = in_flight_buildings.get(lab_pid, {}).get("b8", 0)
    if not is_lab_upgrade_deferred_live(state, lab_planet, steps, config, in_flight_b8_level=in_fl_b8, now_ts=now_ts):
        return None
    return lab_pid, normalize_coords(str(lab_planet.coords or ""))


def is_step_deferred_lab_build(
    step: Mapping[str, object],
    entity_key: str,
    deferred_lab: tuple[int, str] | None,
) -> bool:
    """Return True when `step` is a `b8` build targeting the JIT-deferred `lab_planet`."""
    if deferred_lab is None or entity_key != "b8":
        return False
    lab_pid, lab_coords = deferred_lab
    step_pid = coerce_optional_int(step.get("planet_id"), None)
    if step_pid is not None:
        return step_pid == lab_pid
    step_coords = normalize_coords(str(step.get("planet_coords") or ""))
    return bool(lab_coords and step_coords == lab_coords)


__all__ = [
    "LAB_JIT_BUFFER_HOURS",
    "LAB_JIT_LEAD_HOURS",
    "LabJitSchedule",
    "active_research_remaining_seconds",
    "compute_lab_jit_schedule",
    "deferred_lab_planet_target",
    "extract_quiet_hours_utc",
    "is_lab_upgrade_deferred_live",
    "is_step_deferred_lab_build",
    "planned_lab_chain_build_seconds",
    "pull_before_quiet_hours",
]
