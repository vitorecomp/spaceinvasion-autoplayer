"""Adapters bridging balanced-lab research ranking and hub working reserves to `research_queue`."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.hostile_alerts import resolve_starbase_hub_planet_id
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.planner import research_program
from backend.planner._jit_reserve import compute_jit_action_reserve
from backend.planner.research_queue import (
    DEFAULT_LAB_UPGRADE_DEFER_HOURS,
    DEFAULT_MAX_IDLE_MINUTES,
    ResearchQueueEntry,
    build_research_queue,
    next_planned_lab_upgrade_eta_seconds,
    research_value,
    select_normal_research_candidate,
)

VALUED_ENGINE_MAX_HOURS: float = 10.0  # <=10h at Lab 12 x20 under the 100-day basic cliff (r5<=14, r4<=13)
VALUED_ENGINE_KEYS: tuple[str, ...] = ("r5", "r4")  # r5=Diffusion engine, r4=Rocket engine


@dataclass(frozen=True)
class ValuedResearchCandidate:
    """Single valued normal-research step ordered by Class B `value / lab_hour`."""

    rkey: str
    target_id: int
    name: str
    next_level: int
    goal_level: int
    source: str
    duration_seconds: float
    cost: Resources
    affordable: bool
    offer_ready: bool
    action_href: str | None
    label: str
    value: float = 0.0
    value_per_lab_hour: float = 0.0


def _entry_to_candidate(entry: ResearchQueueEntry, *, goal_level: int) -> ValuedResearchCandidate:
    src = "engine" if entry.research_key in VALUED_ENGINE_KEYS else "optimizer"
    return ValuedResearchCandidate(
        rkey=entry.research_key,
        target_id=entry.target_id,
        name=entry.research_name,
        next_level=entry.target_level,
        goal_level=max(entry.target_level, goal_level),
        source=src,
        duration_seconds=entry.lab_seconds,
        cost=entry.cost,
        affordable=entry.state == "next",
        offer_ready=entry.state != "blocked",
        action_href=entry.action_href,
        label=f"{entry.research_name} L{entry.target_level}",
        value=entry.value,
        value_per_lab_hour=entry.value_per_lab_hour,
    )


def rank_valued_normal_research_candidates(
    state: GameState,
    config: object,
    *,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    lab_planet: PlanetState,
    existing_plan: Sequence[PlannedAction] = (),
    min_duration_seconds: float = 0.0,
    now_ts: float | None = None,
) -> list[ValuedResearchCandidate]:
    """Return next-level Class B valued research candidates ordered by `value / lab_hour`."""
    _ = lab_planet
    queue = build_research_queue(
        state,
        config,
        planned_research_rows=planned_research_rows,
        existing_plan=existing_plan,
        now_ts=now_ts,
    )
    max_lvl_by_rk: dict[str, int] = {}
    first_by_rk: dict[str, ResearchQueueEntry] = {}
    for e in queue:
        if e.entry_class != "B":
            continue
        max_lvl_by_rk[e.research_key] = max(max_lvl_by_rk.get(e.research_key, 0), e.target_level)
        if e.research_key not in first_by_rk:
            first_by_rk[e.research_key] = e
    out: list[ValuedResearchCandidate] = []
    for e in first_by_rk.values():
        if e.lab_seconds < min_duration_seconds:
            continue
        out.append(_entry_to_candidate(e, goal_level=max_lvl_by_rk.get(e.research_key, e.target_level)))
    out.sort(key=lambda c: (-c.value_per_lab_hour, c.duration_seconds, c.target_id, c.next_level))
    return out


def entry_to_planned_research_action(
    lab_planet: PlanetState,
    entry: ResearchQueueEntry,
    *,
    reason: str,
    priority: str = "P2",
) -> PlannedAction:
    """Build a `RESEARCH` `PlannedAction` from a `ResearchQueueEntry`."""
    return PlannedAction(
        priority=priority,
        kind="RESEARCH",
        planet_id=int(lab_planet.planet_id),
        planet_coords=str(lab_planet.coords or ""),
        target_id=entry.target_id,
        target_name=entry.research_name,
        target_level=entry.target_level,
        cost=entry.cost,
        missing=Resources(),
        reason=reason,
        executable_now=bool(entry.can_start_now),
        action_href=entry.action_href if entry.can_start_now else None,
    )


def select_valued_normal_research_action(
    state: GameState,
    config: object,
    *,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    lab_planet: PlanetState,
    existing_plan: Sequence[PlannedAction] = (),
    ai_plan_result: Mapping[str, object] | None = None,
    min_duration_seconds: float = 0.0,
    now_ts: float | None = None,
) -> tuple[PlannedAction, float, str] | None:
    """Return best startable normal research `(action, dur_s, label)` via queue + detour rule."""
    queue = build_research_queue(
        state,
        config,
        planned_research_rows=planned_research_rows,
        existing_plan=existing_plan,
        now_ts=now_ts,
    )
    if min_duration_seconds > 0.0:
        queue = [e for e in queue if e.lab_seconds >= min_duration_seconds]
    max_idle_m = getattr(config, "research_max_idle_minutes", DEFAULT_MAX_IDLE_MINUTES)
    defer_h = max(
        0.0,
        coerce_finite_float(
            getattr(config, "research_lab_upgrade_defer_hours", DEFAULT_LAB_UPGRADE_DEFER_HOURS),
            DEFAULT_LAB_UPGRADE_DEFER_HOURS,
        ),
    )
    next_lab_eta_s = next_planned_lab_upgrade_eta_seconds(state, lab_planet, ai_plan_result, now_ts=now_ts)
    picked, _blocker, _wait_s, pick_why = select_normal_research_candidate(
        queue,
        max_idle_minutes=float(max_idle_m if max_idle_m is not None else DEFAULT_MAX_IDLE_MINUTES),
        next_higher_lab_eta_s=next_lab_eta_s,
        lab_upgrade_defer_hours=defer_h,
        now_ts=now_ts,
    )
    if picked is None:
        return None
    act = entry_to_planned_research_action(lab_planet, picked, reason=pick_why)
    return act, picked.lab_seconds, f"{picked.research_name} L{picked.target_level}"


def compute_hub_research_reserve_costs(
    state: GameState,
    config: object,
    *,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
    plan_result: Mapping[str, object] | None = None,
) -> list[Resources]:
    """Reserve the next `waiting_resources` research entry's cost on the hub pad."""
    if not bool(getattr(config, "allow_research", True)):
        return []
    hub_id = resolve_starbase_hub_planet_id(state)
    lab_planet = research_program.select_lab_planet(state)
    if hub_id is None or lab_planet is None or int(lab_planet.planet_id) != int(hub_id):
        return []
    share = max(0.0, min(1.0, coerce_finite_float(getattr(config, "research_urplasma_lab_share", 0.30), 0.30)))
    if share >= 1.0:
        return []
    queue = build_research_queue(
        state, config, planned_research_rows=planned_research_rows, existing_plan=(), now_ts=now_ts
    )
    already_planned = {
        (coerce_int(a.target_id, 0), coerce_int(a.target_level, 0))
        for a in existing_plan
        if a.kind == "RESEARCH"
        and coerce_int(a.planet_id, 0) == int(hub_id)
        and a.cost is not None
        and not a.cost.is_zero()
    }
    reserves: list[Resources] = []
    for entry in queue:
        if entry.state != "waiting_resources" or (entry.target_id, entry.target_level) in already_planned:
            continue
        if not entry.cost.is_zero():
            probe = PlannedAction(
                priority="P1",
                kind="RESEARCH",
                planet_id=int(hub_id),
                planet_coords=str(lab_planet.coords),
                target_id=entry.target_id,
                target_name=entry.research_name,
                target_level=entry.target_level,
                cost=entry.cost,
                reason="",
                executable_now=False,
            )
            eff = compute_jit_action_reserve(
                probe, cost=entry.cost, state=state, plan_result=plan_result, now_ts=now_ts
            )
            if not eff.is_zero():
                reserves.append(eff)
            break
    return reserves


def compute_hub_research_reserved_total(
    state: GameState,
    config: object,
    *,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
    plan_result: Mapping[str, object] | None = None,
) -> Resources | None:
    """Return total `waiting_resources` research reserve on the hub pad, or `None`."""
    costs = compute_hub_research_reserve_costs(
        state,
        config,
        planned_research_rows=planned_research_rows,
        existing_plan=existing_plan,
        now_ts=now_ts,
        plan_result=plan_result,
    )
    if not costs:
        return None
    return Resources(
        sum(c.pig_iron for c in costs),
        sum(c.metal for c in costs),
        sum(c.kryptonite for c in costs),
        sum(c.spice for c in costs),
    )


def add_lab_research_reserve_to_map(
    state: GameState,
    config: object,
    resv_by_pid: dict[int, list[int]],
    *,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> None:
    """Add waiting research reserves onto `lab_planet`'s reservation bucket."""
    lab_p = research_program.select_lab_planet(state)
    if lab_p is None:
        return
    tot = compute_hub_research_reserved_total(
        state, config, planned_research_rows=planned_research_rows, existing_plan=existing_plan, now_ts=now_ts
    )
    if tot is None:
        return
    buf = resv_by_pid.setdefault(int(lab_p.planet_id), [0, 0, 0, 0])
    for idx, amt in enumerate((tot.pig_iron, tot.metal, tot.kryptonite, tot.spice)):
        buf[idx] += max(0, int(amt))


def append_starbase_sink_with_research_reserve(
    plan: list[PlannedAction],
    state: GameState,
    state_for_plan: GameState,
    config: object,
    *,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    merchant_status: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> None:
    """Append Starbase sink orders while reserving Hub working research costs."""
    from backend.planner import starbase_program
    from backend.planner.economy_focus import compute_growth_sink_extra_reserve, is_rank_sink_paused_for_merchant

    if is_rank_sink_paused_for_merchant(config, merchant_status, now_ts=now_ts):
        return
    sb_res_cost = compute_hub_research_reserved_total(
        state, config, planned_research_rows=planned_research_rows, existing_plan=plan, now_ts=now_ts
    )
    eff_res, _ = compute_growth_sink_extra_reserve(state, plan, config, base_reserve=sb_res_cost, now_ts=now_ts)
    plan.extend(
        starbase_program.plan_starbase_program_actions(
            state_for_plan,
            config,
            existing_plan=plan,
            reserved_cost=eff_res,
            include_factory=False,
            include_squadron=False,
            include_sink=True,
            now_ts=now_ts,
        )
    )


def attach_save_cargo_reserves_with_research(
    state: GameState,
    actions: Sequence[PlannedAction],
    config: StrategyConfig,
    *,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    extra_plan: Sequence[PlannedAction] = (),
    extra_reserves: Mapping[str, Resources | Iterable[Resources]] | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Attach Escape/Fleetsave cargo reserves with Hub research working reserves included."""
    from backend.planner._save_cargo import attach_save_cargo_reserves, hold_night_standing_save_for_starbase_flush

    res_costs = compute_hub_research_reserve_costs(
        state,
        config,
        planned_research_rows=planned_research_rows,
        existing_plan=[*extra_plan, *actions],
        now_ts=now_ts,
    )
    merged: dict[str, Resources | Iterable[Resources]] = dict(extra_reserves or {})
    if res_costs:
        prev_res = merged.get("research")
        merged["research"] = (
            [prev_res, *res_costs]
            if isinstance(prev_res, Resources)
            else ([*prev_res, *res_costs] if prev_res is not None else res_costs)
        )
    attached = attach_save_cargo_reserves(
        state, actions, config, extra_plan=extra_plan, extra_reserves=merged, now_ts=now_ts
    )
    return hold_night_standing_save_for_starbase_flush(state, attached, config, extra_plan=extra_plan, now_ts=now_ts)


def merge_ai_plan_research_rows(
    plan_result: Mapping[str, object] | None,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
) -> list[dict[str, object]]:
    """Merge AI-Planner RESEARCH steps and explicit co-planned rows by max target level."""
    by_key: dict[str, dict[str, object]] = {}
    for src, key_field, lvl_field, name_field, default_src in (
        (planned_research_rows or (), "key", "planned_level", "name", "horizon optimizer"),
        (
            (plan_result.get("steps") if isinstance(plan_result, Mapping) else ()) or (),
            "entity_key",
            "target_level",
            "entity_name",
            "horizon optimizer",
        ),
    ):
        if not isinstance(src, Sequence) or isinstance(src, (str, bytes)):
            continue
        for raw in src:
            if not isinstance(raw, Mapping):
                continue
            if key_field == "entity_key" and str(raw.get("kind") or "").strip().upper() != "RESEARCH":
                continue
            rk = str(raw.get(key_field) or raw.get("research_key") or raw.get("key") or "").strip().lower()
            lvl = coerce_int(raw.get(lvl_field) or raw.get("level"), default=0)
            if not rk or lvl <= 0:
                continue
            prev = by_key.get(rk)
            if prev is None or lvl > coerce_int(prev.get("planned_level"), default=0):
                by_key[rk] = {
                    "key": rk,
                    "name": str(raw.get(name_field) or raw.get("name") or "").strip(),
                    "planned_level": lvl,
                    "set_by": str(raw.get("set_by") or default_src).strip() or default_src,
                }
    return list(by_key.values())


select_planned_co_research_action = select_valued_normal_research_action

__all__ = [
    "VALUED_ENGINE_KEYS",
    "VALUED_ENGINE_MAX_HOURS",
    "ValuedResearchCandidate",
    "append_starbase_sink_with_research_reserve",
    "attach_save_cargo_reserves_with_research",
    "compute_hub_research_reserve_costs",
    "compute_hub_research_reserved_total",
    "entry_to_planned_research_action",
    "merge_ai_plan_research_rows",
    "rank_valued_normal_research_candidates",
    "research_value",
    "select_planned_co_research_action",
    "select_valued_normal_research_action",
]
