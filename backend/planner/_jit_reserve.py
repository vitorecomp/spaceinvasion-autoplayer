"""Generalised JIT pad-reserve calculation for waiting Hub build/research steps.

Extends the `lab-jit` principle to every waiting Hub step (`b17`, `b1`, `r1`, etc.):
reserve nothing earlier than `HUB_JIT_RESERVE_LEAD_HOURS` (48 h) before the step's
planned start, and inside the 48 h lead window reserve only the shortfall that
reliable empire mine income cannot cover between now and planned start.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import datetime as dt
import math
import time

from backend.combat._points_helpers import estimate_hourly_economy
from backend.core import catalog as game_data
from backend.core.coercion import coerce_finite_float, coerce_int, coerce_optional_finite_float, coerce_optional_int
from backend.core.coords import normalize_coords
from backend.core.model import GameState, PlannedAction, Resources
from backend.core.research_queue_state import is_research_job_active, resolve_research_ref_ts

HUB_JIT_RESERVE_LEAD_HOURS: float = 48.0
HUB_JIT_MIN_DISCOUNT_SECONDS: float = 3600.0


def _active_research_wait_seconds(state: GameState, *, now_ts: float | None = None) -> float:
    ref_ts = resolve_research_ref_ts(state, now_ts=now_ts)
    snap_ts = max(0.0, coerce_finite_float(state.timestamp, 0.0))
    elapsed = max(0.0, ref_ts - snap_ts) if (ref_ts > 0.0 and snap_ts > 0.0) else 0.0
    max_rem = 0.0
    for job in state.active_queues or ():
        if not is_research_job_active(job, ref_ts=ref_ts):
            continue
        fin_ts = coerce_optional_finite_float(job.finish_ts)
        if fin_ts is not None and fin_ts > 0.0 and ref_ts > 0.0:
            max_rem = max(max_rem, max(0.0, fin_ts - ref_ts))
            continue
        rem_raw = coerce_optional_finite_float(job.remaining_seconds)
        if rem_raw is not None and rem_raw > 0.0:
            max_rem = max(max_rem, max(0.0, rem_raw - elapsed))
    return max_rem


def resolve_plan_generated_ts(plan_result: Mapping[str, object] | None) -> float:
    """Parse ISO `generated_at` timestamp from a saved AI-Planner result (0.0 if absent/invalid)."""
    if not isinstance(plan_result, Mapping):
        return 0.0
    raw = str(plan_result.get("generated_at") or "").strip()
    if not raw:
        return 0.0
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    ts = parsed.timestamp()
    return ts if math.isfinite(ts) and ts > 0.0 else 0.0


def _action_matches_step(action: PlannedAction, step: Mapping[str, object]) -> bool:
    s_kind = str(step.get("kind") or "").strip().upper()
    s_key = str(step.get("entity_key") or "").strip().lower()
    s_lvl = coerce_optional_int(step.get("target_level"), None)
    if s_lvl is None or action.target_level is None or int(s_lvl) != int(action.target_level):
        return False
    if action.kind in ("BUILD", "WAIT_RESOURCES"):
        if s_kind != "BUILD" or action.target_id is None or s_key != f"b{int(action.target_id)}":
            return False
        s_pid = coerce_optional_int(step.get("planet_id"), None)
        s_coords = normalize_coords(str(step.get("planet_coords") or ""))
        a_coords = normalize_coords(str(action.planet_coords or ""))
        return (s_pid is not None and s_pid == int(action.planet_id)) or bool(
            s_coords and a_coords and s_coords == a_coords
        )
    if action.kind == "RESEARCH":
        if s_kind != "RESEARCH":
            return False
        if action.target_id is not None and s_key == f"r{int(action.target_id)}":
            return True
        a_name = game_data.normalize_unit_key(str(action.target_name or ""))
        s_name = game_data.normalize_unit_key(str(step.get("entity_name") or ""))
        return bool(a_name and s_name and a_name == s_name)
    return False


def _find_planned_start_remaining_seconds(
    action: PlannedAction,
    plan_result: Mapping[str, object] | None,
    *,
    now_ts: float | None = None,
) -> float | None:
    if not isinstance(plan_result, Mapping):
        return None
    raw_steps = plan_result.get("steps")
    if not isinstance(raw_steps, Sequence) or isinstance(raw_steps, (str, bytes)):
        return None
    for raw_step in raw_steps:
        if not isinstance(raw_step, Mapping) or not _action_matches_step(action, raw_step):
            continue
        start_sec = coerce_optional_finite_float(raw_step.get("start_sec"))
        if start_sec is None or start_sec < 0.0:
            return None
        gen_ts = resolve_plan_generated_ts(plan_result)
        eff_now = coerce_finite_float(now_ts, 0.0) if now_ts is not None else time.time()
        if gen_ts > 0.0 and eff_now > 0.0:
            return max(0.0, (gen_ts + start_sec) - eff_now)
        return max(0.0, start_sec)
    return None


def resolve_action_time_to_start_seconds(
    action: PlannedAction,
    *,
    state: object | None = None,
    plan_result: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> float | None:
    """Resolve remaining seconds until `action`'s planned start (or `None` if immediate/unknown)."""
    plan_rem = _find_planned_start_remaining_seconds(action, plan_result, now_ts=now_ts)
    wait_s = coerce_optional_finite_float(action.wait_seconds)
    if (wait_s is None or wait_s <= 0.0) and action.wait_hours is not None:
        wh = coerce_optional_finite_float(action.wait_hours)
        if wh is not None and wh > 0.0:
            wait_s = wh * 3600.0

    rem: float | None = plan_rem
    if rem is None:
        rem = wait_s if (wait_s is not None and wait_s > 0.0) else None
    elif rem <= 0.0 and wait_s is not None and wait_s > HUB_JIT_RESERVE_LEAD_HOURS * 3600.0:
        # Step's planned start passed, but live resource ETA is still >48h away: prevent multi-day pad deadlock.
        rem = wait_s

    if action.kind == "RESEARCH" and state is not None and isinstance(state, GameState):
        res_rem = _active_research_wait_seconds(state, now_ts=now_ts)
        if res_rem > 0.0:
            rem = max(rem or 0.0, res_rem)
    return rem


def empire_hourly_mine_income(state: object | None) -> tuple[float, float, float, float]:
    """Return conservative empire-wide net hourly mine income `(P, M, K, S)` (excludes raid loot)."""
    if not isinstance(state, GameState):
        return (0.0, 0.0, 0.0, 0.0)
    econ = estimate_hourly_economy(state)
    return (
        max(0.0, coerce_finite_float(econ.get("pig_iron_per_hr"), 0.0)),
        max(0.0, coerce_finite_float(econ.get("metal_per_hr"), 0.0)),
        max(0.0, coerce_finite_float(econ.get("kryptonite_per_hr"), 0.0)),
        max(0.0, coerce_finite_float(econ.get("spice_per_hr"), 0.0)),
    )


def compute_jit_reserve_for_cost(
    cost: Resources,
    *,
    time_to_start_s: float | None,
    hourly_income: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0),
    lead_hours: float = HUB_JIT_RESERVE_LEAD_HOURS,
) -> Resources:
    """Reserve only the shortfall income cannot cover before planned start, and nothing earlier than `lead_hours`."""
    if cost.is_zero():
        return Resources()
    if time_to_start_s is None or not math.isfinite(time_to_start_s) or time_to_start_s < HUB_JIT_MIN_DISCOUNT_SECONDS:
        return cost
    lead_s = max(0.0, float(lead_hours)) * 3600.0
    if lead_s > 0.0 and time_to_start_s > lead_s:
        return Resources()
    hours = time_to_start_s / 3600.0
    return Resources(
        pig_iron=max(0, coerce_int(cost.pig_iron, 0) - int(max(0.0, hourly_income[0]) * hours)),
        metal=max(0, coerce_int(cost.metal, 0) - int(max(0.0, hourly_income[1]) * hours)),
        kryptonite=max(0, coerce_int(cost.kryptonite, 0) - int(max(0.0, hourly_income[2]) * hours)),
        spice=max(0, coerce_int(cost.spice, 0) - int(max(0.0, hourly_income[3]) * hours)),
    )


def compute_jit_action_reserve(
    action: PlannedAction,
    *,
    cost: Resources | None = None,
    state: object | None = None,
    plan_result: Mapping[str, object] | None = None,
    now_ts: float | None = None,
    lead_hours: float = HUB_JIT_RESERVE_LEAD_HOURS,
) -> Resources:
    """Compute generalized JIT pad reserve for a waiting Hub action."""
    eff_cost = cost if cost is not None else action.cost
    if eff_cost.is_zero():
        return Resources()
    if action.executable_now or action.manual_queue_id is not None:
        return eff_cost
    rem_s = resolve_action_time_to_start_seconds(action, state=state, plan_result=plan_result, now_ts=now_ts)
    if rem_s is None or rem_s <= 0.0:
        return eff_cost
    lead_s = max(0.0, float(lead_hours)) * 3600.0
    if lead_s > 0.0 and rem_s > lead_s:
        return Resources()
    income = empire_hourly_mine_income(state)
    return compute_jit_reserve_for_cost(eff_cost, time_to_start_s=rem_s, hourly_income=income, lead_hours=lead_hours)


def resolve_early_need_jit_reserve(
    entry: Mapping[str, object],
    *,
    state: object | None = None,
    lead_hours: float = HUB_JIT_RESERVE_LEAD_HOURS,
) -> Resources:
    """Apply generalized JIT reserve to a fallback early-transport need entry."""
    raw_cost = Resources(
        pig_iron=max(0, coerce_int(entry.get("pig_iron"), 0)),
        metal=max(0, coerce_int(entry.get("metal"), 0)),
        kryptonite=max(0, coerce_int(entry.get("kryptonite"), 0)),
        spice=max(0, coerce_int(entry.get("spice"), 0)),
    )
    need_by = coerce_optional_finite_float(entry.get("need_by_sec"))
    if need_by is None or need_by <= 0.0:
        return raw_cost
    return compute_jit_reserve_for_cost(
        raw_cost,
        time_to_start_s=need_by,
        hourly_income=empire_hourly_mine_income(state),
        lead_hours=lead_hours,
    )


__all__ = [
    "HUB_JIT_MIN_DISCOUNT_SECONDS",
    "HUB_JIT_RESERVE_LEAD_HOURS",
    "compute_jit_action_reserve",
    "compute_jit_reserve_for_cost",
    "empire_hourly_mine_income",
    "resolve_action_time_to_start_seconds",
    "resolve_early_need_jit_reserve",
    "resolve_plan_generated_ts",
]
