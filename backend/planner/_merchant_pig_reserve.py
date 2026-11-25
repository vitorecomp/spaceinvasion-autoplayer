"""Per-planet Pig iron lookahead reserve for colony bulk Merchant trades (AI plan window or heuristic next-2)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
import math

from backend.combat._points_helpers import estimate_planet_hourly_economy
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.catalog import building_cost
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.model import GameState, PlanetState, PlannedAction, Resources, normalize_planet_type
from backend.planner._merchant_inflow import res_amount
from backend.planner.ai._end_date import filter_steps_for_end_date
from backend.planner.ai._reconcile_helpers import _resolve_in_flight_buildings, _resolve_in_flight_research
from backend.planner.graph.common import resolve_building_id, resolve_research_key

HEURISTIC_LOOKAHEAD_STEPS: int = 2
_MAX_PLAN_ELAPSED_SECONDS: float = 7.0 * 86_400.0
_PRIO_ORDER: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
_HEURISTIC_STEP_KINDS: frozenset[str] = frozenset({"BUILD", "WAIT_RESOURCES", "RESEARCH"})


@dataclass(frozen=True)
class PlanetPigKeep:
    """Pig iron reserve breakdown for one planet during colony bulk Merchant conversion."""

    p01_pig: int
    upcoming_pig: int
    net_pig_income: int
    upcoming_keep: int
    floor_pig: int
    steps_counted: int

    @property
    def planned_kept(self) -> int:
        return self.p01_pig + self.upcoming_keep

    @property
    def total_kept(self) -> int:
        return self.p01_pig + self.upcoming_keep + self.floor_pig


def _extract_plan_ts(plan_result: Mapping[str, object]) -> float:
    for key in ("updated_ts", "created_ts", "generated_ts"):
        val = coerce_finite_float(plan_result.get(key), 0.0)
        if val > 0.0:
            return val
    summary_m = plan_result.get("summary")
    if isinstance(summary_m, Mapping):
        ls_ts = coerce_finite_float(summary_m.get("live_snapshot_ts"), 0.0)
        if ls_ts > 0.0:
            return ls_ts
    raw_iso = plan_result.get("generated_at")
    if isinstance(raw_iso, str) and raw_iso.strip():
        try:
            ts_v = datetime.fromisoformat(raw_iso.strip().replace("Z", "+00:00")).timestamp()
            if math.isfinite(ts_v) and ts_v > 0.0:
                return float(ts_v)
        except ValueError:
            return 0.0
    return 0.0


def _step_start_seconds(step: Mapping[str, object]) -> float:
    raw_sec = step.get("start_sec")
    if raw_sec is not None:
        return max(0.0, coerce_finite_float(raw_sec, 0.0))
    raw_hr = step.get("start_hours")
    if raw_hr is not None:
        return max(0.0, coerce_finite_float(raw_hr, 0.0) * 3600.0)
    return 0.0


def _step_pig_cost(step: Mapping[str, object], *, kind: str, bid: int | None, target_level: int) -> int:
    raw_cost = step.get("cost")
    if isinstance(raw_cost, Mapping):
        return max(0, coerce_int(raw_cost.get("pig_iron"), 0))
    if isinstance(raw_cost, Resources):
        return max(0, int(raw_cost.pig_iron))
    if kind == "BUILD" and bid is not None and target_level > 0:
        return max(0, int(building_cost(bid, target_level).get("pig_iron", 0)))
    return 0


@dataclass(frozen=True)
class PlanetPigLookahead:
    """Invariant Pig iron demand from planned steps over horizon and near-term windows."""

    window_pig: int
    short_pig: int
    window_steps: int
    short_steps: int


def _p01_step_keys(p01_actions: Sequence[PlannedAction]) -> set[tuple[int, str, int, int]]:
    keys: set[tuple[int, str, int, int]] = set()
    for act in p01_actions:
        tid = int(act.target_id) if act.target_id is not None else 0
        tlvl = int(act.target_level) if act.target_level is not None else 0
        if tid <= 0 or tlvl <= 0:
            continue
        pid = int(act.planet_id)
        if act.kind in ("BUILD", "WAIT_RESOURCES"):
            keys.add((pid, "BUILD", tid, tlvl))
        elif act.kind == "RESEARCH":
            keys.add((0, "RESEARCH", tid, tlvl))
        elif act.kind == "BUILD_SHIP":
            keys.add((pid, "SHIPS", tid, tlvl))
    return keys


def _select_lab_planet_id(state: GameState) -> int | None:
    non_raid = [p for p in state.planets if normalize_planet_type(p) != "raid"]
    if not non_raid:
        return None
    active_pid = int(state.active_planet_id) if state.active_planet_id is not None else 0
    best = max(
        non_raid,
        key=lambda p: (p.building_level(8), 1 if int(p.planet_id) == active_pid else 0),
    )
    return int(best.planet_id) if best.building_level(8) >= 1 else None


def _step_matches_planet(step: Mapping[str, object], planet: PlanetState, *, lab_pid: int | None, kind: str) -> bool:
    pid = int(planet.planet_id)
    s_pid = coerce_int(step.get("planet_id"), 0)
    if s_pid > 0:
        return s_pid == pid
    s_coords_raw = str(step.get("planet_coords") or step.get("coords") or "").strip()
    if s_coords_raw and s_coords_raw.lower() != "account":
        s_coords = normalize_coords(s_coords_raw)
        p_coords = normalize_coords(planet.coords)
        if s_coords and p_coords:
            return s_coords == p_coords
    s_name = str(step.get("planet_name") or "").strip().lower()
    if s_name and s_name != "account" and planet.name:
        return s_name == planet.name.strip().lower()
    if kind == "RESEARCH":
        return lab_pid is not None and lab_pid == pid
    return False


def _upcoming_pig_windows_from_ai_steps(
    state: GameState,
    planet: PlanetState,
    steps: Sequence[object],
    *,
    p01_keys: set[tuple[int, str, int, int]],
    in_flight_buildings: Mapping[int, Mapping[str, int]],
    in_flight_research: Mapping[str, int],
    lab_pid: int | None,
    elapsed_sec: float,
    window_sec: float,
    short_sec: float = 0.0,
) -> PlanetPigLookahead:
    pid = int(planet.planet_id)
    in_flight_b = in_flight_buildings.get(pid, {})
    researches = state.researches if isinstance(state.researches, Mapping) else {}
    total_pig = 0
    short_pig = 0
    counted = 0
    short_counted = 0
    for raw_step in steps:
        if not isinstance(raw_step, Mapping) or bool(raw_step.get("completed")):
            continue
        kind = str(raw_step.get("kind") or "BUILD").strip().upper() or "BUILD"
        if kind not in ("BUILD", "RESEARCH", "SHIPS"):
            continue
        if not _step_matches_planet(raw_step, planet, lab_pid=lab_pid, kind=kind):
            continue
        rel_start = _step_start_seconds(raw_step) - elapsed_sec
        if rel_start > window_sec + 1e-6:
            continue

        entity_key = str(raw_step.get("entity_key") or raw_step.get("target_id") or "").strip().lower()
        entity_name = str(raw_step.get("entity_name") or raw_step.get("target_name") or "").strip()
        target_level = coerce_int(raw_step.get("target_level"), 0)
        bid: int | None = None
        if kind == "BUILD":
            bid = resolve_building_id(entity_key, entity_name)
            if bid is not None and target_level > 0:
                if planet.building_level(bid) >= target_level or in_flight_b.get(f"b{bid}", 0) >= target_level:
                    continue
                if (pid, "BUILD", bid, target_level) in p01_keys:
                    continue
        elif kind == "RESEARCH":
            rkey = resolve_research_key(entity_key, entity_name)
            if rkey is not None and target_level > 0:
                rid = int(rkey[1:]) if rkey[1:].isdigit() else 0
                if researches.get(rkey, 0) >= target_level or in_flight_research.get(rkey, 0) >= target_level:
                    continue
                if rid > 0 and (0, "RESEARCH", rid, target_level) in p01_keys:
                    continue
        elif kind == "SHIPS":
            sid = int(entity_key[1:]) if entity_key.startswith("s") and entity_key[1:].isdigit() else 0
            if sid > 0 and target_level > 0 and (pid, "SHIPS", sid, target_level) in p01_keys:
                continue

        pig_cost = _step_pig_cost(raw_step, kind=kind, bid=bid, target_level=target_level)
        if pig_cost > 0:
            total_pig += pig_cost
            counted += 1
            if short_sec > 0.0 and rel_start <= short_sec + 1e-6:
                short_pig += pig_cost
                short_counted += 1
    return PlanetPigLookahead(total_pig, short_pig, counted, short_counted)


def _upcoming_pig_from_heuristic_plan(
    planet: PlanetState,
    existing_plan: Sequence[PlannedAction],
    *,
    p01_keys: set[tuple[int, str, int, int]],
    max_steps: int = HEURISTIC_LOOKAHEAD_STEPS,
) -> tuple[int, int]:
    pid = int(planet.planet_id)
    candidates: list[tuple[int, int, PlannedAction]] = []
    for idx, act in enumerate(existing_plan):
        if int(act.planet_id) != pid or act.priority in ("P0", "P1") or act.kind not in _HEURISTIC_STEP_KINDS:
            continue
        tid = int(act.target_id) if act.target_id is not None else 0
        tlvl = int(act.target_level) if act.target_level is not None else 0
        key = (0, "RESEARCH", tid, tlvl) if act.kind == "RESEARCH" else (pid, "BUILD", tid, tlvl)
        if tid > 0 and tlvl > 0 and key in p01_keys:
            continue
        candidates.append((_PRIO_ORDER.get(act.priority, 9), idx, act))
    candidates.sort(key=lambda row: (row[0], row[1]))
    total_pig = 0
    counted = 0
    for _, _, act in candidates[:max_steps]:
        pig_cost = res_amount(act.cost, "pig_iron")
        total_pig += pig_cost
        counted += 1
    return total_pig, counted


def _ai_step_scan_params(
    state: GameState,
    ai_plan_result: Mapping[str, object],
    *,
    now_ts: float,
) -> tuple[float, Mapping[int, Mapping[str, int]], Mapping[str, int], int | None]:
    plan_ts = _extract_plan_ts(ai_plan_result)
    eff_now = now_ts if now_ts > 0.0 else coerce_finite_float(state.timestamp, 0.0)
    elapsed_sec = (
        eff_now - plan_ts
        if (plan_ts > 0.0 and eff_now > 0.0 and 0.0 <= (eff_now - plan_ts) <= _MAX_PLAN_ELAPSED_SECONDS)
        else 0.0
    )
    in_flight_b, _ = _resolve_in_flight_buildings(state)
    in_flight_r, _ = _resolve_in_flight_research(state)
    return elapsed_sec, in_flight_b, in_flight_r, _select_lab_planet_id(state)


def compute_planet_pig_keep(
    state: GameState,
    planet: PlanetState,
    cfg: StrategyConfig,
    *,
    p01_pig: int,
    p01_actions: Sequence[PlannedAction] = (),
    existing_plan: Sequence[PlannedAction] = (),
    ai_plan_result: Mapping[str, object] | None = None,
    now_ts: float = 0.0,
) -> PlanetPigKeep:
    """Compute Pig iron to keep on `planet` before bulk conversion (current step + upcoming lookahead + floor)."""
    floor_pig = max(0, int(cfg.merchant_pig_floor))
    base_p01 = max(0, int(p01_pig))
    keep_hours = max(0.0, coerce_finite_float(cfg.merchant_pig_keep_hours, 24.0))
    eff_now_override = now_ts if now_ts > 0.0 else None
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=eff_now_override)
    if rem_end_h is not None:
        keep_hours = min(keep_hours, rem_end_h)
    if keep_hours <= 0.0:
        return PlanetPigKeep(base_p01, 0, 0, 0, floor_pig, 0)

    p01_keys = _p01_step_keys(p01_actions)
    raw_steps = ai_plan_result.get("steps") if isinstance(ai_plan_result, Mapping) else None
    if isinstance(raw_steps, Sequence) and not isinstance(raw_steps, (str, bytes)) and len(raw_steps) > 0:
        assert isinstance(ai_plan_result, Mapping)
        filtered_steps = filter_steps_for_end_date(state, raw_steps, cfg, now_ts=eff_now_override)
        elapsed_sec, in_flight_b, in_flight_r, lab_pid = _ai_step_scan_params(state, ai_plan_result, now_ts=now_ts)
        look = _upcoming_pig_windows_from_ai_steps(
            state,
            planet,
            filtered_steps,
            p01_keys=p01_keys,
            in_flight_buildings=in_flight_b,
            in_flight_research=in_flight_r,
            lab_pid=lab_pid,
            elapsed_sec=elapsed_sec,
            window_sec=keep_hours * 3600.0,
        )
        upcoming_pig, counted = look.window_pig, look.window_steps
    else:
        upcoming_pig, counted = _upcoming_pig_from_heuristic_plan(planet, existing_plan, p01_keys=p01_keys)

    if upcoming_pig <= 0:
        return PlanetPigKeep(base_p01, 0, 0, 0, floor_pig, counted)

    econ = estimate_planet_hourly_economy(state, planet)
    pig_hr = coerce_finite_float(econ.get("pig_iron_per_hr"), 0.0)
    net_income_f = max(0.0, pig_hr * keep_hours)
    upcoming_keep = max(0, math.ceil(float(upcoming_pig) - net_income_f))
    return PlanetPigKeep(base_p01, upcoming_pig, round(net_income_f), upcoming_keep, floor_pig, counted)


def compute_empire_pig_lookahead_map(
    state: GameState,
    planets: Sequence[PlanetState],
    cfg: StrategyConfig,
    *,
    waiting_ai: Sequence[PlannedAction],
    ready_ai: Sequence[PlannedAction],
    ai_plan_result: Mapping[str, object] | None,
    now_ts: float,
    short_hours: float = 2.0,
) -> dict[int, PlanetPigLookahead]:
    """Map colony IDs to invariant Pig demand over `[window, short]` horizons (no `cur_b2_pct` coupling)."""
    keep_hours = max(0.0, coerce_finite_float(cfg.merchant_pig_keep_hours, 24.0))
    eff_short_hours = max(0.0, float(short_hours))
    eff_now_override = now_ts if now_ts > 0.0 else None
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=eff_now_override)
    if rem_end_h is not None:
        keep_hours = min(keep_hours, rem_end_h)
        eff_short_hours = min(eff_short_hours, rem_end_h)
    raw_steps = ai_plan_result.get("steps") if isinstance(ai_plan_result, Mapping) else None
    if keep_hours <= 0.0 or not isinstance(raw_steps, Sequence) or isinstance(raw_steps, (str, bytes)) or not raw_steps:
        return {p.planet_id: PlanetPigLookahead(0, 0, 0, 0) for p in planets}
    assert isinstance(ai_plan_result, Mapping)
    filtered_steps = filter_steps_for_end_date(state, raw_steps, cfg, now_ts=eff_now_override)
    p01_keys = _p01_step_keys([*ready_ai, *waiting_ai])
    elapsed_sec, in_flight_b, in_flight_r, lab_pid = _ai_step_scan_params(state, ai_plan_result, now_ts=now_ts)
    return {
        p.planet_id: _upcoming_pig_windows_from_ai_steps(
            state,
            p,
            filtered_steps,
            p01_keys=p01_keys,
            in_flight_buildings=in_flight_b,
            in_flight_research=in_flight_r,
            lab_pid=lab_pid,
            elapsed_sec=elapsed_sec,
            window_sec=keep_hours * 3600.0,
            short_sec=eff_short_hours * 3600.0,
        )
        for p in planets
    }


def compute_empire_pig_keep_map(
    state: GameState,
    planets: Sequence[PlanetState],
    cfg: StrategyConfig,
    *,
    waiting_ai: Sequence[PlannedAction],
    ready_ai: Sequence[PlannedAction],
    ai_plan_result: Mapping[str, object],
    now_ts: float,
) -> dict[int, int]:
    """Map each colony ID to upcoming Pig iron keep required by scheduled AI steps."""
    all_actions = [*ready_ai, *waiting_ai]
    p01_pig_by_pid: dict[int, int] = {}
    for act in waiting_ai:
        p01_pig_by_pid[act.planet_id] = p01_pig_by_pid.get(act.planet_id, 0) + res_amount(act.cost, "pig_iron")
    return {
        p.planet_id: compute_planet_pig_keep(
            state,
            p,
            cfg,
            p01_pig=p01_pig_by_pid.get(p.planet_id, 0),
            p01_actions=all_actions,
            ai_plan_result=ai_plan_result,
            now_ts=now_ts,
        ).upcoming_keep
        for p in planets
    }


__all__ = [
    "HEURISTIC_LOOKAHEAD_STEPS",
    "PlanetPigKeep",
    "PlanetPigLookahead",
    "compute_empire_pig_keep_map",
    "compute_empire_pig_lookahead_map",
    "compute_planet_pig_keep",
]
