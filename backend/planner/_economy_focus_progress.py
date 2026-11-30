"""Growth build-out step progress and per-planet Config Optimizer goal completion tracking."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.coords import normalize_coords
from backend.core.economy_focus import (
    ECONOMY_FOCUS_GROWTH,
    ECONOMY_FOCUS_RANK,
    resolve_economy_focus,
    resolve_growth_payback_days,
)
from backend.core.model import GameState, PlanetState
from backend.planner.heuristics._common import _norm_planet_type, _safe_strategy_str

_COUNTED_PLAN_STEP_KINDS: frozenset[str] = frozenset({"BUILD", "RESEARCH", "SHIPS"})


def _planet_index(state: GameState) -> tuple[dict[int, PlanetState], dict[str, PlanetState]]:
    by_id: dict[int, PlanetState] = {}
    by_coords: dict[str, PlanetState] = {}
    for planet in state.planets or ():
        pid = int(planet.planet_id)
        if pid > 0:
            by_id[pid] = planet
        nc = normalize_coords(_safe_strategy_str(planet.coords))
        if nc:
            by_coords[nc] = planet
    return by_id, by_coords


def _coerce_goals_map(raw_goals: object) -> dict[str, int]:
    out: dict[str, int] = {}
    if isinstance(raw_goals, Mapping):
        for bk, bv in raw_goals.items():
            key = str(bk or "").strip().lower()
            if key.startswith("b") and key[1:].isdigit():
                lvl = max(0, coerce_int(bv, 0))
                if lvl > 0:
                    out[key] = lvl
        return out
    if isinstance(raw_goals, Sequence) and not isinstance(raw_goals, (str, bytes)):
        for brow in raw_goals:
            if not isinstance(brow, Mapping):
                continue
            key = str(brow.get("key") or "").strip().lower()
            if key.startswith("b") and key[1:].isdigit():
                lvl = max(0, coerce_int(brow.get("target_level"), 0))
                if lvl > 0:
                    out[key] = lvl
    return out


def extract_co_building_goals_map(
    co_source: Mapping[str, object] | None,
) -> tuple[int | None, dict[int, dict[str, int]], dict[str, dict[str, int]]]:
    """Extract `(co_run_id, goals_by_pid, goals_by_coords)` from CO cache or raw CO result."""
    if not isinstance(co_source, Mapping):
        return None, {}, {}
    raw_run_id = co_source.get("run_id")
    run_id = int(raw_run_id) if isinstance(raw_run_id, int) and not isinstance(raw_run_id, bool) else None
    by_pid: dict[int, dict[str, int]] = {}
    by_coords: dict[str, dict[str, int]] = {}

    raw_by_pid = co_source.get("by_planet_id")
    raw_by_coords = co_source.get("by_coords")
    if isinstance(raw_by_pid, Mapping) or isinstance(raw_by_coords, Mapping):
        if isinstance(raw_by_pid, Mapping):
            for k_pid, entry in raw_by_pid.items():
                if not isinstance(entry, Mapping):
                    continue
                pid = coerce_int(entry.get("planet_id", k_pid), 0)
                goals = _coerce_goals_map(entry.get("goals"))
                if pid > 0 and goals:
                    by_pid[pid] = goals
        if isinstance(raw_by_coords, Mapping):
            for k_c, entry in raw_by_coords.items():
                if not isinstance(entry, Mapping):
                    continue
                nc = normalize_coords(str(entry.get("coords") or k_c or ""))
                goals = _coerce_goals_map(entry.get("goals"))
                if nc and goals:
                    by_coords[nc] = goals
        return run_id, by_pid, by_coords

    raw_res = co_source.get("result")
    res_obj: Mapping[str, object] = raw_res if isinstance(raw_res, Mapping) else co_source
    raw_planets = res_obj.get("planets")
    if isinstance(raw_planets, Sequence) and not isinstance(raw_planets, (str, bytes)):
        for p_rec in raw_planets:
            if not isinstance(p_rec, Mapping) or bool(p_rec.get("is_placeholder", False)):
                continue
            pid = coerce_int(p_rec.get("planet_id"), 0)
            nc = normalize_coords(str(p_rec.get("coords") or ""))
            goals = _coerce_goals_map(p_rec.get("buildings") or p_rec.get("target_levels"))
            if pid > 0 and goals:
                by_pid[pid] = goals
            if nc and goals:
                by_coords[nc] = goals
    return run_id, by_pid, by_coords


def step_key_for_plan_step(step: Mapping[str, object]) -> str | None:
    """Return canonical compact identity key for one counted AI-Planner step, or `None`."""
    kind = str(step.get("kind") or "").strip().upper()
    if kind not in _COUNTED_PLAN_STEP_KINDS:
        return None
    ek = str(step.get("entity_key") or "").strip().lower()
    lvl = coerce_int(step.get("target_level"), 0)
    if not ek or lvl <= 0:
        return None
    if kind == "RESEARCH":
        return f"R|0||{ek}|{lvl}"
    pid = max(0, coerce_int(step.get("planet_id"), 0))
    coords = normalize_coords(str(step.get("planet_coords") or ""))
    prefix = "B" if kind == "BUILD" else "S"
    return f"{prefix}|{pid}|{coords}|{ek}|{lvl}"


def is_plan_step_completed(
    state: GameState,
    step_key: str,
    *,
    by_id: Mapping[int, PlanetState],
    by_coords: Mapping[str, PlanetState],
) -> bool:
    """Return True when the building/research/ships target encoded by `step_key` is reached on `state`."""
    parts = step_key.split("|")
    if len(parts) != 5:
        return False
    prefix, pid_s, coords, ek, lvl_s = parts
    lvl = coerce_int(lvl_s, 0)
    if not ek or lvl <= 0:
        return False
    if prefix == "R":
        return coerce_int((state.researches or {}).get(ek, 0), 0) >= lvl
    pid = coerce_int(pid_s, 0)
    planet = by_id.get(pid) if pid > 0 else None
    if planet is None and coords:
        planet = by_coords.get(coords)
    if planet is None:
        return False
    if prefix == "B" and ek.startswith("b") and ek[1:].isdigit():
        return planet.building_level(int(ek[1:])) >= lvl
    if prefix == "S":
        return coerce_int((planet.ships or {}).get(ek, 0), 0) >= lvl
    return False


def _step_matches_planet(step_key: str, planet: PlanetState, norm_coords: str) -> bool:
    parts = step_key.split("|")
    if len(parts) != 5 or parts[0] == "R":
        return False
    pid = coerce_int(parts[1], 0)
    if pid > 0 and pid == int(planet.planet_id):
        return True
    return bool(norm_coords and parts[2] == norm_coords)


def _extract_active_step_keys(plan_result: Mapping[str, object] | None) -> list[str]:
    if not isinstance(plan_result, Mapping):
        return []
    raw_steps = plan_result.get("steps")
    if not isinstance(raw_steps, Sequence) or isinstance(raw_steps, (str, bytes)):
        return []
    keys: list[str] = []
    seen: set[str] = set()
    for step in raw_steps:
        if not isinstance(step, Mapping):
            continue
        sk = step_key_for_plan_step(step)
        if sk is not None and sk not in seen:
            seen.add(sk)
            keys.append(sk)
    return keys


def _resolve_session_steps(
    session_state: Mapping[str, object] | None,
    *,
    mode: str,
    co_run_id: int | None,
    growth_pb: float,
    active_keys: Sequence[str],
    track_growth_session: bool,
) -> tuple[set[str], bool, bool]:
    same_session = False
    if isinstance(session_state, Mapping) and session_state:
        prev_co = session_state.get("co_run_id")
        prev_co_i = int(prev_co) if isinstance(prev_co, int) and not isinstance(prev_co, bool) else None
        prev_pb = coerce_finite_float(session_state.get("growth_payback_days"), -1.0)
        prev_mode = str(session_state.get("economy_focus") or ECONOMY_FOCUS_GROWTH).strip().lower()
        same_session = (prev_mode == mode) and (prev_co_i == co_run_id) and abs(prev_pb - growth_pb) <= 1e-4
    if not track_growth_session:
        raw_seen = session_state.get("seen_steps") if isinstance(session_state, Mapping) else None
        kept = (
            {str(x) for x in raw_seen if isinstance(x, str) and x}
            if isinstance(raw_seen, Sequence) and not isinstance(raw_seen, (str, bytes))
            else set()
        )
        n90 = bool(session_state.get("notified_90_pct", False)) if isinstance(session_state, Mapping) else False
        n100 = bool(session_state.get("notified_100_pct", False)) if isinstance(session_state, Mapping) else False
        return kept, n90, n100
    if same_session and isinstance(session_state, Mapping):
        raw_seen = session_state.get("seen_steps")
        seen = (
            {str(x) for x in raw_seen if isinstance(x, str) and x}
            if isinstance(raw_seen, Sequence) and not isinstance(raw_seen, (str, bytes))
            else set()
        )
        n90 = bool(session_state.get("notified_90_pct", False))
        n100 = bool(session_state.get("notified_100_pct", False))
    else:
        seen, n90, n100 = set(), False, False
    seen.update(active_keys)
    return seen, n90, n100


def _build_planet_progress_rows(
    state: GameState,
    active_keys: Sequence[str],
    *,
    by_id: Mapping[int, PlanetState],
    by_coords: Mapping[str, PlanetState],
    goals_by_pid: Mapping[int, Mapping[str, int]],
    goals_by_coords: Mapping[str, Mapping[str, int]],
    custom_names: Mapping[str, str] | None,
) -> tuple[list[dict[str, object]], int, int]:
    names_map = custom_names if isinstance(custom_names, Mapping) else {}
    planets_out: list[dict[str, object]] = []
    reached_cnt = 0
    total_co_planets = 0
    for planet in state.planets or ():
        if _norm_planet_type(planet) in ("raid", "asteroid"):
            continue
        pid = int(planet.planet_id)
        nc = normalize_coords(_safe_strategy_str(planet.coords))
        display_name = str(names_map.get(str(pid)) or planet.name or nc or f"Planet {pid}")
        p_keys = [sk for sk in active_keys if _step_matches_planet(sk, planet, nc)]
        p_done = sum(1 for sk in p_keys if is_plan_step_completed(state, sk, by_id=by_id, by_coords=by_coords))
        p_goals = goals_by_pid.get(pid) or (goals_by_coords.get(nc) if nc else None) or {}
        has_co = bool(p_goals)
        b_total = len(p_goals)
        b_reached = 0
        lvl_rem = 0
        for bk, tgt_lvl in p_goals.items():
            cur_lvl = planet.building_level(int(bk[1:]))
            if cur_lvl >= tgt_lvl:
                b_reached += 1
            else:
                lvl_rem += tgt_lvl - cur_lvl
        p_reached = has_co and lvl_rem == 0
        if has_co:
            total_co_planets += 1
            if p_reached:
                reached_cnt += 1
        planets_out.append(
            {
                "planet_id": pid,
                "coords": nc or _safe_strategy_str(planet.coords),
                "name": display_name,
                "plan_steps_done": p_done,
                "plan_steps_total": len(p_keys),
                "has_optimizer_goals": has_co,
                "optimizer_goals_reached": p_reached,
                "optimizer_buildings_reached": b_reached,
                "optimizer_buildings_total": b_total,
                "optimizer_levels_remaining": lvl_rem,
            }
        )
    return planets_out, reached_cnt, total_co_planets


def compute_growth_buildout_progress(
    state: GameState,
    plan_result: Mapping[str, object] | None,
    *,
    co_goals: Mapping[str, object] | None = None,
    cfg: object = None,
    session_state: Mapping[str, object] | None = None,
    custom_names: Mapping[str, str] | None = None,
) -> tuple[dict[str, object], dict[str, object]]:
    """Compute replan-monotonic growth build-out step progress and per-planet Config Optimizer goal completion."""
    mode = resolve_economy_focus(cfg)
    raw_mp = plan_result.get("meta_parameters") if isinstance(plan_result, Mapping) else None
    plan_mode = resolve_economy_focus(raw_mp) if isinstance(raw_mp, Mapping) else mode
    plan_matches_focus = isinstance(plan_result, Mapping) and (plan_mode == mode)
    growth_pb = resolve_growth_payback_days(cfg)
    co_run_id, goals_by_pid, goals_by_coords = extract_co_building_goals_map(co_goals)

    by_id, by_coords = _planet_index(state)
    active_keys = _extract_active_step_keys(plan_result)
    plan_done = sum(1 for sk in active_keys if is_plan_step_completed(state, sk, by_id=by_id, by_coords=by_coords))
    plan_total = len(active_keys)
    plan_remaining = max(0, plan_total - plan_done)

    track_growth = mode in (ECONOMY_FOCUS_GROWTH, ECONOMY_FOCUS_RANK) and plan_matches_focus
    seen_steps, n90, n100 = _resolve_session_steps(
        session_state,
        mode=mode,
        co_run_id=co_run_id,
        growth_pb=growth_pb,
        active_keys=active_keys,
        track_growth_session=track_growth,
    )
    if track_growth:
        growth_done = sum(1 for sk in seen_steps if is_plan_step_completed(state, sk, by_id=by_id, by_coords=by_coords))
        growth_remaining = plan_remaining
        growth_total = growth_done + growth_remaining
        buildout_complete = growth_remaining == 0
        growth_pct = (
            100.0 if buildout_complete else (round(100.0 * growth_done / growth_total, 2) if growth_total > 0 else 0.0)
        )
    else:
        growth_done, growth_remaining, growth_total = plan_done, plan_remaining, plan_total
        buildout_complete = False
        growth_pct = round(100.0 * growth_done / growth_total, 2) if growth_total > 0 else 0.0

    planets_out, reached_cnt, total_co_planets = _build_planet_progress_rows(
        state,
        active_keys,
        by_id=by_id,
        by_coords=by_coords,
        goals_by_pid=goals_by_pid,
        goals_by_coords=goals_by_coords,
        custom_names=custom_names,
    )
    updated_session: dict[str, object] = (
        {
            "economy_focus": mode,
            "co_run_id": co_run_id,
            "growth_payback_days": growth_pb,
            "seen_steps": sorted(seen_steps),
            "notified_90_pct": n90,
            "notified_100_pct": n100,
        }
        if track_growth
        else (dict(session_state) if isinstance(session_state, Mapping) else {})
    )
    payload: dict[str, object] = {
        "economy_focus": mode,
        "plan_economy_focus": plan_mode,
        "plan_matches_focus": plan_matches_focus,
        "growth_steps_done": growth_done,
        "growth_steps_total": growth_total,
        "growth_steps_remaining": growth_remaining,
        "growth_progress_pct": growth_pct,
        "buildout_complete": buildout_complete,
        "plan_steps_completed": plan_done,
        "plan_steps_total": plan_total,
        "optimizer_goals_reached_count": reached_cnt,
        "optimizer_goals_total_planets": total_co_planets,
        "co_run_id": co_run_id,
        "planets": planets_out,
    }
    return payload, updated_session


__all__ = [
    "compute_growth_buildout_progress",
    "extract_co_building_goals_map",
    "is_plan_step_completed",
    "step_key_for_plan_step",
]
