"""Row 5b-168h (`economy_focus='growth'`) colony loan wait tracker, FIFO-1 sink reserve, and plan progress."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import time

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.economy_focus import (
    LOAN_SHORT_REPORT_THRESHOLD_HOURS,
    effective_loan_starvation_hours,
    is_growth_or_rank_economy_focus,
    is_rank_economy_focus,
)
from backend.core.merchant_status import is_merchant_window_closed
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.planner._economy_focus_progress import (
    compute_growth_buildout_progress as compute_growth_buildout_progress,
)
from backend.planner._economy_focus_progress import (
    extract_co_building_goals_map as extract_co_building_goals_map,
)
from backend.planner._late_game_policy import normalize_ai_focus_and_horizon as normalize_ai_focus_and_horizon
from backend.planner.heuristics._common import _norm_planet_type, _safe_strategy_str
from backend.planner.heuristics._end_date import lender_end_date_limits, pick_eligible_lender_step
from backend.planner.heuristics._hub_lender_pool import (
    in_flight_hub_loan_dests,
    is_hub_lender_qualified,
    is_hub_loan_action,
    resolve_now_ts,
)
from backend.planner.heuristics._hub_lender_reserve import _builder_ready_within

_LOAN_BUFFER_MULT: float = 1.03
_COUNTED_PLAN_STEP_KINDS: frozenset[str] = frozenset({"BUILD", "RESEARCH", "SHIPS"})


@dataclass(frozen=True)
class ColonyLoanWaitEntry:
    """One non-hub colony currently waiting on a Hub M/K/S loan for a ready step."""

    planet_id: int
    coords: str
    step_key: str
    label: str
    first_short_ts: float
    age_hours: float
    missing: Resources
    want: Resources


@dataclass(frozen=True)
class ColonyLoanWaitSnapshot:
    """Point-in-time summary of loan-short colonies and any active FIFO-1 starvation reserve."""

    active_waits: dict[str, dict[str, object]]
    entries: tuple[ColonyLoanWaitEntry, ...]
    short_gt24h_count: int
    oldest_short_hours: float
    starved_planet_id: int | None
    starved_step_key: str | None
    starvation_reserve: Resources


def add_resources(*items: Resources | None) -> Resources:
    """Sum non-negative resource bundles into a new `Resources` instance."""
    pig = met = kry = spi = 0
    for item in items:
        if item is None:
            continue
        pig += max(0, int(item.pig_iron))
        met += max(0, int(item.metal))
        kry += max(0, int(item.kryptonite))
        spi += max(0, int(item.spice))
    return Resources(pig_iron=pig, metal=met, kryptonite=kry, spice=spi)


def planned_hub_loan_reserved_cost(hub_planet_id: int, actions: Sequence[PlannedAction]) -> Resources:
    """Return total cargo committed to executable `P1` Hub loan `TRANSPORT` actions leaving `hub_planet_id`."""
    pig = met = kry = spi = 0
    for act in actions:
        if not act.executable_now or int(act.planet_id) != int(hub_planet_id):
            continue
        if not is_hub_loan_action(act):
            continue
        pig += max(0, int(act.cost.pig_iron))
        met += max(0, int(act.cost.metal))
        kry += max(0, int(act.cost.kryptonite))
        spi += max(0, int(act.cost.spice))
    return Resources(pig_iron=pig, metal=met, kryptonite=kry, spice=spi)


def _loan_want_mks(missing: Resources) -> Resources:
    return Resources(
        pig_iron=0,
        metal=math.ceil(missing.metal * _LOAN_BUFFER_MULT) if missing.metal > 0 else 0,
        kryptonite=math.ceil(missing.kryptonite * _LOAN_BUFFER_MULT) if missing.kryptonite > 0 else 0,
        spice=math.ceil(missing.spice * _LOAN_BUFFER_MULT) if missing.spice > 0 else 0,
    )


def _extract_prev_first_short_ts(
    prev_waits: Mapping[str, object] | None,
    planet_id: int,
    step_key: str,
    ref_now: float,
) -> float:
    if not isinstance(prev_waits, Mapping):
        return ref_now
    raw_entry = prev_waits.get(str(planet_id))
    if not isinstance(raw_entry, Mapping):
        return ref_now
    if str(raw_entry.get("step_key") or "").strip() != step_key:
        return ref_now
    prev_ts = coerce_finite_float(raw_entry.get("first_short_ts"), 0.0)
    if prev_ts <= 0.0:
        return ref_now
    return min(ref_now, prev_ts)


def _planned_loan_targets(hub_id: int, existing_plan: Sequence[PlannedAction]) -> tuple[set[int], set[str]]:
    pids: set[int] = set()
    coords: set[str] = set()
    for act in existing_plan:
        if not act.executable_now or int(act.planet_id) != int(hub_id) or not is_hub_loan_action(act):
            continue
        if act.target_id is not None and int(act.target_id) > 0:
            pids.add(int(act.target_id))
        norm_c = normalize_coords(extract_coords_from_text(_safe_strategy_str(act.target_name)))
        if norm_c:
            coords.add(norm_c)
    return pids, coords


def _build_colony_wait_entry(
    state: GameState,
    dest: PlanetState,
    existing_plan: Sequence[PlannedAction],
    *,
    prev_waits: Mapping[str, object] | None,
    ref_now: float,
    max_pb: float,
    tele_auto: bool,
    planned_pids: set[int],
    planned_coords: set[str],
    in_flight_dests: set[str],
) -> ColonyLoanWaitEntry | None:
    norm_dest = normalize_coords(_safe_strategy_str(dest.coords))
    if (
        dest.planet_id in planned_pids
        or (norm_dest and norm_dest in planned_coords)
        or (norm_dest and norm_dest in in_flight_dests)
        or not _builder_ready_within(state, dest, existing_plan, ref_now)
    ):
        return None
    found = pick_eligible_lender_step(dest, existing_plan, max_payback_days=max_pb, teleporter_auto=tele_auto)
    if found is None:
        return None
    step, _is_cap, _pb_days, step_label = found
    if max(0, int(step.missing.pig_iron)) > 0:
        return None
    if (
        max(0, int(step.missing.metal)) <= 0
        and max(0, int(step.missing.kryptonite)) <= 0
        and max(0, int(step.missing.spice)) <= 0
    ):
        return None
    step_key = f"b{coerce_int(step.target_id, 0)}:{coerce_int(step.target_level, 0)}"
    first_ts = _extract_prev_first_short_ts(prev_waits, dest.planet_id, step_key, ref_now)
    return ColonyLoanWaitEntry(
        planet_id=int(dest.planet_id),
        coords=norm_dest or _safe_strategy_str(dest.coords),
        step_key=step_key,
        label=step_label,
        first_short_ts=first_ts,
        age_hours=max(0.0, (ref_now - first_ts) / 3600.0),
        missing=step.missing,
        want=_loan_want_mks(step.missing),
    )


def evaluate_colony_loan_waits(
    state: GameState,
    existing_plan: Sequence[PlannedAction],
    cfg: StrategyConfig,
    *,
    prev_waits: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> ColonyLoanWaitSnapshot:
    """Track funded colony steps waiting on Hub M/K/S loans and compute the FIFO-1 starvation reserve."""
    empty = ColonyLoanWaitSnapshot({}, (), 0, 0.0, None, None, Resources())
    hub, qualified = is_hub_lender_qualified(state, cfg)
    if hub is None or not qualified:
        return empty
    ref_now = resolve_now_ts(state, now_ts)
    rem_end_h, max_pb = lender_end_date_limits(state, cfg, ref_now)
    if rem_end_h is not None and rem_end_h <= 0.0:
        return empty

    norm_hub = normalize_coords(_safe_strategy_str(hub.coords))
    in_flight_dests = in_flight_hub_loan_dests(state, norm_hub)
    planned_pids, planned_coords = _planned_loan_targets(hub.planet_id, existing_plan)
    tele_auto = bool(getattr(cfg, "teleporter_pair_auto", True))

    entries: list[ColonyLoanWaitEntry] = []
    active_waits: dict[str, dict[str, object]] = {}
    for dest in state.planets or ():
        if dest.planet_id == hub.planet_id or _norm_planet_type(dest) in ("raid", "asteroid"):
            continue
        entry = _build_colony_wait_entry(
            state,
            dest,
            existing_plan,
            prev_waits=prev_waits,
            ref_now=ref_now,
            max_pb=max_pb,
            tele_auto=tele_auto,
            planned_pids=planned_pids,
            planned_coords=planned_coords,
            in_flight_dests=in_flight_dests,
        )
        if entry is None:
            continue
        entries.append(entry)
        active_waits[str(entry.planet_id)] = {
            "step_key": entry.step_key,
            "first_short_ts": round(entry.first_short_ts, 3),
            "coords": entry.coords,
            "label": entry.label,
        }

    entries.sort(key=lambda e: (-e.age_hours, e.first_short_ts, e.planet_id))
    short_gt24h = sum(1 for e in entries if e.age_hours > LOAN_SHORT_REPORT_THRESHOLD_HOURS)
    oldest_h = round(entries[0].age_hours, 2) if entries else 0.0
    threshold_h = effective_loan_starvation_hours(cfg)
    if is_growth_or_rank_economy_focus(cfg) and threshold_h > 0.0 and entries and entries[0].age_hours >= threshold_h:
        oldest = entries[0]
        starved_pid, starved_key, starvation_reserve = oldest.planet_id, oldest.step_key, oldest.want
    else:
        starved_pid, starved_key, starvation_reserve = None, None, Resources()

    return ColonyLoanWaitSnapshot(
        active_waits=active_waits,
        entries=tuple(entries),
        short_gt24h_count=short_gt24h,
        oldest_short_hours=oldest_h,
        starved_planet_id=starved_pid,
        starved_step_key=starved_key,
        starvation_reserve=starvation_reserve,
    )


def extract_fifo1_starved_pid(
    prev_waits: Mapping[str, object] | None, cfg: StrategyConfig, now_ts: float
) -> int | None:
    """Return the single oldest persisted waiting `planet_id` meeting the FIFO-1 starvation threshold."""
    if not is_growth_or_rank_economy_focus(cfg) or not isinstance(prev_waits, Mapping):
        return None
    threshold_h = effective_loan_starvation_hours(cfg)
    if threshold_h <= 0.0 or not math.isfinite(now_ts) or now_ts <= 0.0:
        return None
    best: tuple[float, int] | None = None
    for raw_pid, raw_entry in prev_waits.items():
        if not isinstance(raw_entry, Mapping):
            continue
        pid = coerce_int(raw_pid, 0)
        first_ts = coerce_finite_float(raw_entry.get("first_short_ts"), 0.0)
        if pid <= 0 or first_ts <= 0.0:
            continue
        age_h = max(0.0, (now_ts - first_ts) / 3600.0)
        if age_h < threshold_h:
            continue
        cand = (-age_h, pid)
        if best is None or cand < best:
            best = cand
    return best[1] if best is not None else None


def compute_plan_step_progress(state: GameState, plan_result: Mapping[str, object] | None) -> tuple[int, int]:
    """Return `(steps_completed, steps_total)` for `plan_result['steps']` against live `state`."""
    if not isinstance(plan_result, Mapping):
        return 0, 0
    raw_steps = plan_result.get("steps")
    if not isinstance(raw_steps, Sequence) or isinstance(raw_steps, (str, bytes)):
        return 0, 0
    by_id: dict[int, PlanetState] = {int(p.planet_id): p for p in (state.planets or ())}
    by_coords: dict[str, PlanetState] = {
        nc: p for p in (state.planets or ()) if (nc := normalize_coords(_safe_strategy_str(p.coords)))
    }
    researches = state.researches or {}
    completed = total = 0
    for step in raw_steps:
        if not isinstance(step, Mapping):
            continue
        kind = str(step.get("kind") or "").strip().upper()
        if kind not in _COUNTED_PLAN_STEP_KINDS:
            continue
        entity_key = str(step.get("entity_key") or "").strip()
        target_level = coerce_int(step.get("target_level"), 0)
        if not entity_key or target_level <= 0:
            continue
        total += 1
        if kind == "RESEARCH":
            if coerce_int(researches.get(entity_key, 0), 0) >= target_level:
                completed += 1
            continue
        pid = coerce_int(step.get("planet_id"), 0)
        coords = normalize_coords(str(step.get("planet_coords") or ""))
        planet = by_id.get(pid) if pid > 0 else None
        if planet is None and coords:
            planet = by_coords.get(coords)
        if planet is None:
            continue
        if kind == "BUILD" and entity_key.startswith("b") and entity_key[1:].isdigit():
            if planet.building_level(int(entity_key[1:])) >= target_level:
                completed += 1
        elif kind == "SHIPS":
            if coerce_int((planet.ships or {}).get(entity_key, 0), 0) >= target_level:
                completed += 1
    return completed, total


def compute_rank_lender_horizon_reserve(wait_snap: ColonyLoanWaitSnapshot) -> Resources:
    """Sum M/K/S shortfalls (+3% buffer) for ALL funded colony steps inside the lender horizon (`rank` mode)."""
    if not wait_snap.entries:
        return Resources()
    return add_resources(*(entry.want for entry in wait_snap.entries))


def is_rank_sink_paused_for_merchant(
    cfg: object,
    merchant_status: Mapping[str, object] | None,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True when `'rank'` mode should pause the leftover `s16` sink during an active Merchant window."""
    if not is_rank_economy_focus(cfg):
        return False
    if not isinstance(merchant_status, Mapping) or not bool(merchant_status.get("active")):
        return False
    eff_now = float(now_ts) if (now_ts is not None and math.isfinite(float(now_ts))) else time.time()
    return not is_merchant_window_closed(merchant_status, now_ts=eff_now)


def compute_growth_sink_extra_reserve(
    state: GameState,
    existing_plan: Sequence[PlannedAction],
    cfg: object,
    *,
    base_reserve: Resources | None = None,
    prev_waits: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> tuple[Resources, ColonyLoanWaitSnapshot | None]:
    """Combine `base_reserve` with planned Hub loans and colony sink reserve in `'growth'` / `'rank'` modes."""
    if not is_growth_or_rank_economy_focus(cfg) or not isinstance(cfg, StrategyConfig):
        return add_resources(base_reserve), None
    hub, qualified = is_hub_lender_qualified(state, cfg)
    if hub is None or not qualified:
        return add_resources(base_reserve), None
    waits_src: Mapping[str, object] | None = prev_waits
    if waits_src is None:
        rs = getattr(state, "raid_stats", None)
        raw_w = rs.get("economy_focus_loan_waits") if isinstance(rs, Mapping) else None
        waits_src = raw_w if isinstance(raw_w, Mapping) else None
    wait_snap = evaluate_colony_loan_waits(state, existing_plan, cfg, prev_waits=waits_src, now_ts=now_ts)
    loan_res = planned_hub_loan_reserved_cost(hub.planet_id, existing_plan)
    colony_res = (
        compute_rank_lender_horizon_reserve(wait_snap) if is_rank_economy_focus(cfg) else wait_snap.starvation_reserve
    )
    return add_resources(base_reserve, loan_res, colony_res), wait_snap


__all__ = [
    "ColonyLoanWaitEntry",
    "ColonyLoanWaitSnapshot",
    "add_resources",
    "compute_growth_buildout_progress",
    "compute_growth_sink_extra_reserve",
    "compute_plan_step_progress",
    "compute_rank_lender_horizon_reserve",
    "evaluate_colony_loan_waits",
    "extract_co_building_goals_map",
    "extract_fifo1_starved_pid",
    "is_rank_sink_paused_for_merchant",
    "normalize_ai_focus_and_horizon",
    "planned_hub_loan_reserved_cost",
]
