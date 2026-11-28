"""Space Pass reward classifiers, task deadline windows, and claim-hold research starter."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
import math
import re
import time
from zoneinfo import ZoneInfo

from backend.core import catalog
from backend.core._merchant_sources import parse_assistant_duration_seconds
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.core.research_queue_state import is_research_job_active
from backend.planner.research_program import (
    RESEARCH_PROGRAM_TARGETS,
    TELEPORTER_EXPERIMENT_EXEMPT_RESEARCH_KEYS,
    is_research_running,
    research_level_hours,
    resolve_program_step_cost,
    select_lab_planet,
)

_BERLIN_TZ = ZoneInfo("Europe/Berlin")
CLAIM_HOLD_DEADLINE_BUFFER_SECONDS: float = 36.0 * 3600.0
CLAIM_HOLD_HARD_RELEASE_BUFFER_SECONDS: float = 12.0 * 3600.0

_TIMED_ASSISTANT_RE = re.compile(
    r"\b(?:assistant\s+pack|assistent(?:en)?[-\s]*paket|merchant(?:\s+(?:assistant|pack))?|handels?\s*assistent(?:en)?|händler|haendler)\b",
    re.IGNORECASE,
)
_MULTI_PROD_RE = re.compile(r"\b(?:multi[-\s]*production|mehrfach[-\s]*produktion)\b", re.IGNORECASE)
_RESEARCH_REDUCTION_RE = re.compile(
    r"\b(?:research\s+time\s+reduction|forschungszeit[-\s]*verk(?:ü|u)rzung)\b", re.IGNORECASE
)
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_DMY_DOT_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(?:(\d{4}))?")
_DM_WORD_RE = re.compile(r"\b(\d{1,2})\.?\s+([A-Za-zÄÖÜäöüß]+)(?:\s+(\d{4}))?", re.UNICODE)

_MONTH_MAP: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "januar": 1,
    "feb": 2,
    "february": 2,
    "februar": 2,
    "mar": 3,
    "march": 3,
    "märz": 3,
    "maerz": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "mai": 5,
    "jun": 6,
    "june": 6,
    "juni": 6,
    "jul": 7,
    "july": 7,
    "juli": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "okt": 10,
    "oktober": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
    "dez": 12,
    "dezember": 12,
}


def _reward_strings(task: Mapping[str, object]) -> list[str]:
    raw = task.get("free_rewards")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    return [item for item in raw if isinstance(item, str) and item.strip()]


def is_timed_assistant_reward(task: Mapping[str, object]) -> bool:
    """Return True only when `task.free_rewards` grants a timed Merchant/Assistant pack."""
    return any(bool(_TIMED_ASSISTANT_RE.search(item)) for item in _reward_strings(task))


def has_multi_production_reward(task: Mapping[str, object]) -> bool:
    """Return True when `task.free_rewards` grants a Multi-Production boost."""
    return any(bool(_MULTI_PROD_RE.search(item)) for item in _reward_strings(task))


def parse_research_reduction_seconds(task: Mapping[str, object]) -> float | None:
    """Return duration in seconds for any research time reduction in `task.free_rewards`, or `None`."""
    best = 0.0
    for item in _reward_strings(task):
        if not _RESEARCH_REDUCTION_RE.search(item):
            continue
        dur = parse_assistant_duration_seconds(item, require_keyword=False)
        if dur is not None and dur > best:
            best = dur
    return best if best > 0.0 else None


def is_held_space_pass_reward(task: Mapping[str, object]) -> bool:
    """Return True when `task.free_rewards` qualifies for smart Space Pass claim-hold timing."""
    return (
        is_timed_assistant_reward(task)
        or has_multi_production_reward(task)
        or parse_research_reduction_seconds(task) is not None
    )


def _infer_year_end_ts(month: int, day: int, explicit_year: int | None, ref_dt: datetime) -> float | None:
    years = [explicit_year] if explicit_year is not None else [ref_dt.year - 1, ref_dt.year, ref_dt.year + 1]
    best_ts: float | None = None
    best_dist = math.inf
    ref_ts = ref_dt.timestamp()
    for yr in years:
        try:
            end_dt = datetime(yr, month, day, tzinfo=_BERLIN_TZ) + timedelta(days=1)
        except ValueError:
            continue
        dist = abs(end_dt.timestamp() - ref_ts)
        if dist < best_dist:
            best_dist = dist
            best_ts = end_dt.timestamp()
    return best_ts


def parse_space_pass_task_end_ts(period: str, *, ref_ts: float) -> float | None:
    """Parse `period` (Europe/Berlin inclusive end day -> next 00:00) into UTC epoch seconds."""
    text = str(period or "").strip()
    if not text:
        return None
    ref_dt = datetime.fromtimestamp(ref_ts, tz=_BERLIN_TZ)
    if "daily" in text.lower() or "täglich" in text.lower():
        return (datetime(ref_dt.year, ref_dt.month, ref_dt.day, tzinfo=_BERLIN_TZ) + timedelta(days=1)).timestamp()
    candidates: list[float] = []
    for m in _ISO_DATE_RE.finditer(text):
        if (ts := _infer_year_end_ts(int(m.group(2)), int(m.group(3)), int(m.group(1)), ref_dt)) is not None:
            candidates.append(ts)
    for m in _DM_WORD_RE.finditer(text):
        if (month := _MONTH_MAP.get(m.group(2).strip().lower())) is None:
            continue
        yr = int(m.group(3)) if m.group(3) else None
        if (ts := _infer_year_end_ts(month, int(m.group(1)), yr, ref_dt)) is not None:
            candidates.append(ts)
    for m in _DMY_DOT_RE.finditer(text):
        yr = int(m.group(3)) if m.group(3) else None
        if (ts := _infer_year_end_ts(int(m.group(2)), int(m.group(1)), yr, ref_dt)) is not None:
            candidates.append(ts)
    return max(candidates) if candidates else None


def resolve_space_pass_end_ts(space_pass_status: Mapping[str, object] | None) -> float | None:
    """Return season end timestamp from `read_ts + runtime.seconds` when available."""
    if not isinstance(space_pass_status, Mapping):
        return None
    read_ts = coerce_finite_float(space_pass_status.get("read_ts"), 0.0)
    runtime = space_pass_status.get("runtime")
    secs = coerce_int(runtime.get("seconds"), 0) if isinstance(runtime, Mapping) else 0
    return round(read_ts + float(secs), 3) if read_ts > 0.0 and secs > 0 else None


def resolve_task_deadline_window(
    task: Mapping[str, object],
    *,
    space_pass_status: Mapping[str, object] | None,
    now_ts: float,
) -> tuple[float | None, float | None, float | None, float | None]:
    """Return `(task_end, pass_end, soft_release_ts, hard_release_ts)` for a Space Pass task."""
    task_end = parse_space_pass_task_end_ts(str(task.get("period") or ""), ref_ts=now_ts)
    pass_end = resolve_space_pass_end_ts(space_pass_status)
    ends = [ts for ts in (task_end, pass_end) if ts is not None]
    earliest_end = min(ends) if ends else None
    if earliest_end is None:
        return task_end, pass_end, None, None
    soft_ts = round(earliest_end - CLAIM_HOLD_DEADLINE_BUFFER_SECONDS, 3)
    hard_ts = round(earliest_end - CLAIM_HOLD_HARD_RELEASE_BUFFER_SECONDS, 3)
    return task_end, pass_end, soft_ts, hard_ts


def active_research_remaining_seconds(state: GameState | None, *, now_ts: float) -> float:
    """Return remaining seconds on the active account research queue, or `0.0` when idle."""
    if state is None:
        return 0.0
    best = 0.0
    for q in state.active_queues or ():
        if not is_research_job_active(q, ref_ts=now_ts):
            continue
        if "urplasma" in str(getattr(q, "name", "") or "").lower():
            continue
        rem = 0.0
        if q.finish_ts is not None:
            fin = coerce_finite_float(q.finish_ts, 0.0)
            if fin > 0.0:
                rem = max(0.0, fin - now_ts)
        if rem <= 0.0 and q.remaining_seconds is not None:
            rem = max(0.0, coerce_finite_float(q.remaining_seconds, 0.0))
        if rem > best:
            best = rem
    return best


def needed_research_seconds_for_hold(
    space_pass_status: Mapping[str, object] | None,
    *,
    now_ts: float,
    include_pre_window: bool = False,
) -> float:
    """Return max research-reduction seconds among active uncollected Space Pass holds."""
    if not isinstance(space_pass_status, Mapping):
        return 0.0
    raw_tasks = space_pass_status.get("tasks")
    if not isinstance(raw_tasks, Sequence) or isinstance(raw_tasks, (str, bytes)):
        return 0.0
    raw_claimed = space_pass_status.get("claimed_keys")
    claimed = (
        {str(k).strip().lower() for k in raw_claimed if isinstance(k, str) and k.strip()}
        if isinstance(raw_claimed, Sequence) and not isinstance(raw_claimed, (str, bytes))
        else set()
    )
    need = 0.0
    for task in raw_tasks:
        if not isinstance(task, Mapping) or bool(task.get("free_collected", False)):
            continue
        name = str(task.get("name") or "").strip()
        period = str(task.get("period") or "").strip()
        if not name or f"{' '.join(period.lower().split())}|{' '.join(name.lower().split())}" in claimed:
            continue
        done, goal = coerce_int(task.get("done"), -1), coerce_int(task.get("goal"), 0)
        if goal <= 0 or done < goal:
            continue
        red_s = parse_research_reduction_seconds(task) or 0.0
        if red_s <= 0.0:
            continue
        _te, _pe, soft_ts, hard_ts = resolve_task_deadline_window(
            task, space_pass_status=space_pass_status, now_ts=now_ts
        )
        if hard_ts is not None and now_ts >= hard_ts:
            continue
        if not include_pre_window and has_multi_production_reward(task) and (soft_ts is None or now_ts < soft_ts):
            continue
        if red_s > need:
            need = red_s
    return need


def _needed_research_seconds_for_window(space_pass_status: Mapping[str, object] | None, *, now_ts: float) -> float:
    return needed_research_seconds_for_hold(space_pass_status, now_ts=now_ts, include_pre_window=False)


def _collect_planned_research_candidates(
    state: GameState,
    cfg: StrategyConfig,
    ai_plan_result: Mapping[str, object] | None,
) -> list[tuple[str, int]]:
    order: list[str] = []
    best_target: dict[str, int] = {}

    def _push(raw_key: object, target_lvl: int) -> None:
        info = catalog.resolve_unit("research", raw_key)
        rkey = str((info or {}).get("id") or "").strip()
        if not rkey or target_lvl <= 0:
            return
        if rkey not in best_target:
            order.append(rkey)
            best_target[rkey] = target_lvl
        elif target_lvl > best_target[rkey]:
            best_target[rkey] = target_lvl

    for rkey, tgt in RESEARCH_PROGRAM_TARGETS:
        _push(rkey, tgt)
    if isinstance(ai_plan_result, Mapping) and isinstance((steps := ai_plan_result.get("steps")), Sequence):
        for step in steps:
            if not isinstance(step, Mapping) or str(step.get("kind") or "").strip().upper() != "RESEARCH":
                continue
            raw_key = step.get("key") or step.get("research_key") or step.get("entity_key")
            tgt = coerce_int(step.get("target_level") or step.get("level_to") or step.get("level"), 0)
            _push(raw_key, tgt)
    raw_targets = getattr(cfg, "fleet_research_targets", None)
    if isinstance(raw_targets, Mapping):
        for k, v in raw_targets.items():
            _push(k, coerce_int(v, 0))
    return [(rkey, best_target[rkey]) for rkey in order]


def _build_executable_claim_hold_research(
    state: GameState,
    cfg: StrategyConfig,
    lab: PlanetState,
    rkey: str,
    target_lvl: int,
    *,
    required_s: float,
    now_ts: float,
) -> PlannedAction | None:
    cur_lvl = max(0, coerce_int((state.researches or {}).get(rkey, 0), 0))
    if cur_lvl >= target_lvl:
        return None
    next_lvl = cur_lvl + 1
    if catalog.missing_prerequisites("research", rkey, buildings=lab.buildings, researches=state.researches):
        return None
    speedup = max(1.0, coerce_finite_float(getattr(state, "speedup_factor", 1.0), 1.0))
    dur_s = research_level_hours(max(1, lab.building_level(8)), speedup, rkey, next_lvl) * 3600.0
    if dur_s + 1e-6 < required_s:
        return None
    if rkey not in TELEPORTER_EXPERIMENT_EXEMPT_RESEARCH_KEYS:
        rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=now_ts)
        if rem_end_h is not None and (rem_end_h <= 0.0 or (dur_s / 3600.0) > rem_end_h + 1e-6):
            return None
    cost, offer = resolve_program_step_cost(state, lab, rkey, next_lvl)
    missing = lab.resources.missing(cost)
    if not missing.is_zero() or cost.is_zero():
        return None
    is_lab_active = state.active_planet_id is not None and int(lab.planet_id) == int(state.active_planet_id)
    href: str | None = None
    if is_lab_active:
        if offer is None or coerce_int(offer.target_level, next_lvl) != next_lvl or not bool(offer.can_research):
            return None
        href = str(offer.research_href or "").strip() or None
        if href is None:
            return None
    elif not bool(cfg.allow_multi_planet):
        return None
    r_info = catalog.RESEARCH_BY_ID.get(rkey) or {}
    r_name = str(r_info.get("name") or rkey)
    return PlannedAction(
        priority="P1",
        kind="RESEARCH",
        planet_id=int(lab.planet_id),
        planet_coords=str(lab.coords or ""),
        target_id=int(rkey[1:]),
        target_name=r_name,
        target_level=next_lvl,
        cost=cost,
        missing=Resources(),
        reason=(
            f"Research program (Space Pass claim hold): {r_name} L{next_lvl} "
            f"({dur_s / 86400.0:.1f}d >= {required_s / 86400.0:.1f}d cut)"
        ),
        executable_now=True,
        action_href=href,
    )


def plan_claim_hold_research_action(
    state: GameState,
    cfg: StrategyConfig,
    *,
    space_pass_status: Mapping[str, object] | None = None,
    ai_plan_result: Mapping[str, object] | None = None,
    existing_plan: Sequence[PlannedAction] = (),
    research_queue_busy: bool | None = None,
    lab_planet: PlanetState | None = None,
    now_ts: float | None = None,
) -> PlannedAction | None:
    """Start a planned, affordable research `>= reduction` inside the Space Pass release window."""
    if not bool(cfg.allow_research) or not bool(cfg.space_pass_auto_claim):
        return None
    busy = is_research_running(state, now_ts=now_ts) if research_queue_busy is None else bool(research_queue_busy)
    if busy or any(str(a.kind or "").strip().upper() == "RESEARCH" for a in existing_plan):
        return None
    eff_now = float(now_ts) if isinstance(now_ts, (int, float)) and math.isfinite(float(now_ts)) else time.time()
    required_s = _needed_research_seconds_for_window(space_pass_status, now_ts=eff_now)
    if required_s <= 0.0 or active_research_remaining_seconds(state, now_ts=eff_now) >= required_s:
        return None
    lab = select_lab_planet(state) if lab_planet is None else lab_planet
    if lab is None:
        return None
    for rkey, target_lvl in _collect_planned_research_candidates(state, cfg, ai_plan_result):
        act = _build_executable_claim_hold_research(
            state,
            cfg,
            lab,
            rkey,
            target_lvl,
            required_s=required_s,
            now_ts=eff_now,
        )
        if act is not None:
            return act
    return None


__all__ = [
    "CLAIM_HOLD_DEADLINE_BUFFER_SECONDS",
    "CLAIM_HOLD_HARD_RELEASE_BUFFER_SECONDS",
    "active_research_remaining_seconds",
    "has_multi_production_reward",
    "is_held_space_pass_reward",
    "is_timed_assistant_reward",
    "parse_research_reduction_seconds",
    "parse_space_pass_task_end_ts",
    "plan_claim_hold_research_action",
    "resolve_space_pass_end_ts",
    "resolve_task_deadline_window",
]
