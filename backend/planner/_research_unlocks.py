"""Catalog-driven required research unlock chain resolver (Class A entries)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
import re
import time
from typing import Protocol, TypeVar, cast

from backend.core import catalog
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, normalize_planet_type
from backend.core.research_queue_state import (
    active_research_offers_suppressed,
    is_research_job_active,
    resolve_research_ref_ts,
)
from backend.planner import research_program
from backend.planner._spy_safety_research import spy_safety_research_needed

_PRIORITY_COLONIZE_SHIPS: frozenset[str] = frozenset({"small-fighter", "small-transport", "spy-probe", "colony-ship"})


@dataclass(frozen=True)
class UnlockSpec:
    """Required unlock goal metadata derived from catalog requirements."""

    rkey: str
    goal_level: int
    weight: float
    reason: str
    urgent: bool = False


def _add_goal(
    goals: dict[str, int],
    reasons: dict[str, list[str]],
    weights: dict[str, float],
    urgent_keys: set[str],
    rkey: str,
    level: int,
    *,
    why: str,
    weight: float,
    urgent: bool = False,
) -> None:
    if rkey not in catalog.RESEARCH_BY_ID or level <= 0:
        return
    if level > goals.get(rkey, 0):
        goals[rkey] = level
    weights[rkey] = max(weights.get(rkey, 0.0), weight)
    if urgent:
        urgent_keys.add(rkey)
    bucket = reasons.setdefault(rkey, [])
    if why and why not in bucket:
        bucket.append(why)


def _expand_transitive_catalog_prereqs(
    goals: dict[str, int],
    reasons: dict[str, list[str]],
    weights: dict[str, float],
    urgent_keys: set[str],
) -> None:
    """Expand transitive catalog research dependencies cleanly until fixed point."""
    changed = True
    while changed:
        changed = False
        for rk, g_lvl in list(goals.items()):
            if g_lvl <= 0:
                continue
            r_info = catalog.RESEARCH_BY_ID.get(rk)
            if not isinstance(r_info, Mapping):
                continue
            parent_name = str(r_info.get("name") or rk)
            parent_w = weights.get(rk, 1.0)
            parent_u = rk in urgent_keys
            for req in r_info.get("requirements") or ():
                if not isinstance(req, Mapping):
                    continue
                if str(req.get("category") or "").strip().lower() != "research":
                    continue
                dep_slug = str(req.get("slug") or req.get("name") or "").strip()
                dep_lvl = max(0, coerce_int(req.get("level"), 0))
                dep_info = catalog.resolve_unit("research", dep_slug)
                dep_id = str((dep_info or {}).get("id") or "")
                if dep_id not in catalog.RESEARCH_BY_ID or dep_lvl <= 0:
                    continue
                if dep_lvl > goals.get(dep_id, 0) or (parent_w * 1.25) > weights.get(dep_id, 0.0):
                    changed = True
                _add_goal(
                    goals,
                    reasons,
                    weights,
                    urgent_keys,
                    dep_id,
                    dep_lvl,
                    why=f"Prereq for {parent_name}",
                    weight=parent_w * 1.25,
                    urgent=parent_u,
                )


def _collect_unit_requirements(
    category: str,
    slug_or_id: str | int,
    *,
    why: str,
    weight: float,
    urgent: bool,
    goals: dict[str, int],
    reasons: dict[str, list[str]],
    weights: dict[str, float],
    urgent_keys: set[str],
) -> None:
    from backend.planner.heuristics._opening_guards import _collect_research_chain_into

    chain: dict[str, int] = {}
    _collect_research_chain_into(category, slug_or_id, chain)
    for rk, lvl in chain.items():
        _add_goal(goals, reasons, weights, urgent_keys, rk, lvl, why=why, weight=weight, urgent=urgent)


def _collect_shipyard_and_fleet_unlocks(
    state: GameState,
    config: StrategyConfig,
    *,
    lab_b8: int,
    rem_end_h: float | None,
    active_inc: Mapping[str, int],
    goals: dict[str, int],
    reasons: dict[str, list[str]],
    weights: dict[str, float],
    urgent_keys: set[str],
) -> bool:
    from backend.planner.heuristics._end_date import fleet_research_fits_end_date, resolve_end_date_shipyard_targets
    from backend.planner.heuristics._opening_guards import pre_colony_research_gate

    pre_col_lock, pre_col_allowed = pre_colony_research_gate(state, config, active_inc)
    if pre_col_lock:
        for rk, lvl in pre_col_allowed.items():
            _add_goal(
                goals,
                reasons,
                weights,
                urgent_keys,
                rk,
                lvl,
                why="Unlock Colony ship",
                weight=55_000.0,
                urgent=True,
            )
        return True

    if bool(getattr(config, "allow_shipyard", True)) or bool(getattr(config, "allow_colonize", False)):
        _collect_unit_requirements(
            "buildings",
            9,
            why="Unlock Weapons factory",
            weight=60_000.0,
            urgent=True,
            goals=goals,
            reasons=reasons,
            weights=weights,
            urgent_keys=urgent_keys,
        )
    if bool(getattr(config, "allow_shipyard", True)):
        non_raid = [p for p in (state.planets or ()) if normalize_planet_type(p) != "raid"]
        has_asteroid = any(normalize_planet_type(p) == "asteroid" for p in non_raid)
        for ship_slug, target_cnt in resolve_end_date_shipyard_targets(state, config).items():
            if target_cnt <= 0:
                continue
            if (
                ship_slug == "solar-cells"
                and bool(getattr(config, "forbid_planetary_solar", False))
                and not has_asteroid
            ):
                continue
            s_info = catalog.SHIPS.get(ship_slug) or catalog.resolve_unit("ships", ship_slug)
            s_name = str(s_info.get("name") or ship_slug) if isinstance(s_info, Mapping) else ship_slug
            _collect_unit_requirements(
                "ships",
                ship_slug,
                why=f"Unlock {s_name}",
                weight=15_000.0,
                urgent=False,
                goals=goals,
                reasons=reasons,
                weights=weights,
                urgent_keys=urgent_keys,
            )
    raw_fleet_res = getattr(config, "fleet_research_targets", None)
    if isinstance(raw_fleet_res, Mapping):
        for raw_k, raw_lvl in raw_fleet_res.items():
            info = catalog.resolve_unit("research", str(raw_k))
            rk = str((info or {}).get("id") or "")
            lvl = max(0, coerce_int(raw_lvl, 0))
            if (
                rk in catalog.RESEARCH_BY_ID
                and lvl > 0
                and fleet_research_fits_end_date(state, rk, lvl, active_inc, lab_b8=lab_b8, rem_end_h=rem_end_h)
            ):
                _add_goal(
                    goals,
                    reasons,
                    weights,
                    urgent_keys,
                    rk,
                    lvl,
                    why="Fleet research target",
                    weight=20_000.0,
                    urgent=False,
                )
    return False


def collect_required_research_targets(
    state: GameState,
    config: object,
    *,
    lab_planet: PlanetState,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    now_ts: float | None = None,
) -> dict[str, UnlockSpec]:
    """Return catalog-derived Class A required research goals `{rkey: UnlockSpec}`."""
    if not bool(getattr(config, "allow_research", True)):
        return {}
    rem_end_h = resolve_remaining_end_hours(state, config, now_ts=now_ts)
    if rem_end_h is not None and rem_end_h <= 0.0:
        return {}
    from backend.planner.heuristics._opening_guards import _tutorial_allowed_research_goals
    from backend.planner.heuristics._queues import _active_research_increments

    cfg = cast(StrategyConfig, config)
    lab_b8 = max(1, lab_planet.building_level(8))
    active_inc = _active_research_increments(state, now_ts=now_ts)
    goals: dict[str, int] = {}
    reasons: dict[str, list[str]] = {}
    weights: dict[str, float] = {}
    urgent_keys: set[str] = set()

    tut_goals: dict[str, int] = {}
    _tutorial_allowed_research_goals(state, tut_goals)
    for rk, lvl in tut_goals.items():
        _add_goal(goals, reasons, weights, urgent_keys, rk, lvl, why="Tutorial unlock", weight=100_000.0, urgent=True)
    if research_program.program_phase_active(state, cfg):
        for rk, tgt in research_program.RESEARCH_PROGRAM_TARGETS:
            _add_goal(
                goals, reasons, weights, urgent_keys, rk, tgt, why="Research program", weight=80_000.0, urgent=True
            )
    pre_col_locked = _collect_shipyard_and_fleet_unlocks(
        state,
        cfg,
        lab_b8=lab_b8,
        rem_end_h=rem_end_h,
        active_inc=active_inc,
        goals=goals,
        reasons=reasons,
        weights=weights,
        urgent_keys=urgent_keys,
    )
    if not pre_col_locked and spy_safety_research_needed(state):
        cur_r7 = max(0, coerce_int((state.researches or {}).get("r7", 0), 0))
        _add_goal(
            goals,
            reasons,
            weights,
            urgent_keys,
            "r7",
            cur_r7 + 1,
            why="Spy safety unlock",
            weight=75_000.0,
            urgent=True,
        )
    for row in planned_research_rows or ():
        if isinstance(row, Mapping) and str(row.get("set_by") or "").strip().lower() == "horizon optimizer":
            rk = str(row.get("key") or "").strip()
            lvl = max(0, coerce_int(row.get("planned_level"), 0))
            if rk in catalog.RESEARCH_BY_ID and lvl > 0:
                _collect_unit_requirements(
                    "research",
                    rk,
                    why=f"Prereq for {str(row.get('name') or rk)}",
                    weight=30_000.0,
                    urgent=True,
                    goals=goals,
                    reasons=reasons,
                    weights=weights,
                    urgent_keys=urgent_keys,
                )

    _expand_transitive_catalog_prereqs(goals, reasons, weights, urgent_keys)

    out: dict[str, UnlockSpec] = {}
    for rk, g_lvl in goals.items():
        cur_lvl = max(0, coerce_int((state.researches or {}).get(rk, 0), 0))
        if g_lvl <= cur_lvl:
            continue
        why_list = reasons.get(rk, [])[:2]
        out[rk] = UnlockSpec(
            rkey=rk,
            goal_level=g_lvl,
            weight=weights.get(rk, 1.0),
            reason=", ".join(why_list) if why_list else "Required unlock",
            urgent=rk in urgent_keys,
        )
    return out


class _ClassAEntryProto(Protocol):
    @property
    def research_key(self) -> str: ...
    @property
    def target_level(self) -> int: ...
    @property
    def state(self) -> str: ...
    @property
    def value_per_lab_hour(self) -> float: ...
    @property
    def lab_seconds(self) -> float: ...
    @property
    def target_id(self) -> int: ...


_EntryT = TypeVar("_EntryT", bound=_ClassAEntryProto)


def topological_order_class_a(entries: Sequence[_EntryT]) -> list[_EntryT]:
    """Order Class A entries respecting catalog research prerequisites while maximizing value/hour."""
    remaining = list(entries)
    ordered: list[_EntryT] = []
    reqs_cache: dict[str, list[tuple[str, int]]] = {}
    for e in remaining:
        if e.research_key not in reqs_cache:
            r_info = catalog.RESEARCH_BY_ID.get(e.research_key) or {}
            deps: list[tuple[str, int]] = []
            for req in r_info.get("requirements") or ():
                if isinstance(req, Mapping) and str(req.get("category") or "").strip().lower() == "research":
                    d_info = catalog.resolve_unit("research", str(req.get("slug") or req.get("name") or ""))
                    d_rk = str((d_info or {}).get("id") or "")
                    d_lvl = max(0, coerce_int(req.get("level"), 0))
                    if d_rk and d_lvl > 0:
                        deps.append((d_rk, d_lvl))
            reqs_cache[e.research_key] = deps

    remaining_set = {(e.research_key, e.target_level) for e in remaining}
    while remaining:
        ready = [
            e
            for e in remaining
            if (e.research_key, e.target_level - 1) not in remaining_set
            and all(
                not any(r.research_key == d_rk and r.target_level <= d_lvl for r in remaining)
                for d_rk, d_lvl in reqs_cache.get(e.research_key, ())
            )
        ]
        pool = ready if ready else remaining
        pick = min(
            pool,
            key=lambda e: (
                0 if e.state == "next" else (1 if e.state == "waiting_resources" else 2),
                -e.value_per_lab_hour,
                e.lab_seconds,
                e.target_id,
                e.target_level,
            ),
        )
        ordered.append(pick)
        remaining.remove(pick)
        remaining_set.discard((pick.research_key, pick.target_level))
    return ordered


_QUEUE_NAME_LEVEL_RE = re.compile(
    r"^(.*?)\s*(?:\(\s*(?:Level|Lv\.?)\s*(\d+)\s*\)|(?:Level|Lv\.?)\s*(\d+))\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RunningResearchJob:
    """Resolved active research queue job with parsed level, duration, and completion timestamp."""

    rkey: str | None
    target_id: int | None
    target_level: int | None
    name: str
    duration_seconds: float | None
    finish_ts: float | None
    remaining_seconds: float | None


def format_running_research_reason(finish_ts: float | None, base_reason: str = "") -> str:
    """Format human-readable running research status with UTC completion timestamp."""
    if finish_ts is not None and finish_ts > 0.0:
        end_utc = datetime.fromtimestamp(float(finish_ts), tz=UTC).strftime("%Y-%m-%d %H:%M UTC")
        return f"Running · ends {end_utc} ({base_reason})" if base_reason else f"Running · ends {end_utc}"
    return f"Running ({base_reason})" if base_reason else "Running"


def resolve_running_research_job(state: GameState, *, now_ts: float | None = None) -> RunningResearchJob:
    """Resolve currently running research key, target level, remaining time, and finish timestamp."""
    eff_now = resolve_research_ref_ts(state, now_ts=now_ts) or time.time()
    offers_by_key = {
        str(getattr(o, "research_key", "") or "").strip(): o
        for o in (state.research_offers or ())
        if str(getattr(o, "research_key", "") or "").strip()
    }
    for q in state.active_queues or ():
        if not is_research_job_active(q, ref_ts=eff_now):
            continue
        q_name = str(getattr(q, "name", "") or "").strip()
        m = _QUEUE_NAME_LEVEL_RE.match(q_name)
        base_name = m.group(1).strip() if m else q_name
        parsed_lvl = coerce_int((m.group(2) or m.group(3)) if m else 0, 0)
        rem_raw = coerce_finite_float(getattr(q, "remaining_seconds", None), 0.0)
        rem_s = round(rem_raw, 1) if rem_raw > 0.0 else None
        fin_raw = coerce_finite_float(getattr(q, "finish_ts", None), 0.0)
        fin_ts = round(fin_raw, 3) if fin_raw > 0.0 else (round(eff_now + rem_raw, 3) if rem_raw > 0.0 else None)
        if "urplasma" in q_name.lower():
            return RunningResearchJob("r16", 16, 1, "Urplasma-extraction", rem_s, fin_ts, rem_s)
        bid = coerce_int(getattr(q, "building_id", None), 0)
        rk = f"r{bid}" if bid > 0 and f"r{bid}" in catalog.RESEARCH_BY_ID else None
        if rk is None:
            info = catalog.resolve_unit("research", base_name) or catalog.resolve_unit("research", q_name)
            rk = str((info or {}).get("id") or "") or None
        tid = int(rk[1:]) if rk and rk.startswith("r") and rk[1:].isdigit() else (bid if bid > 0 else None)
        lvl = coerce_int(getattr(q, "target_level", 0), 0) or parsed_lvl
        if lvl <= 0 and rk:
            lvl = max(0, coerce_int((state.researches or {}).get(rk, 0), 0)) + 1
        r_info = catalog.RESEARCH_BY_ID.get(rk or "") or {}
        d_name = str(r_info.get("name") or base_name or q_name)
        off_dur = coerce_finite_float(getattr(offers_by_key.get(rk or ""), "duration_seconds", 0.0), 0.0)
        dur_s = round(off_dur, 1) if off_dur > 0.0 else rem_s
        return RunningResearchJob(rk, tid, (lvl if lvl > 0 else None), d_name, dur_s, fin_ts, rem_s)
    if not active_research_offers_suppressed(state, now_ts=eff_now):
        for off in state.research_offers or ():
            if bool(getattr(off, "active", False)):
                oid = coerce_int(getattr(off, "research_id", 0), 0)
                rk = str(getattr(off, "research_key", "") or "").strip() or (f"r{oid}" if oid > 0 else None)
                lvl = coerce_int(getattr(off, "target_level", 0), 0)
                dur = coerce_finite_float(getattr(off, "duration_seconds", 0.0), 0.0)
                return RunningResearchJob(
                    rk,
                    (oid if oid > 0 else None),
                    (lvl if lvl > 0 else None),
                    str(getattr(off, "name", "") or ""),
                    (dur if dur > 0 else None),
                    None,
                    None,
                )
    return RunningResearchJob(None, None, None, "", None, None, None)
